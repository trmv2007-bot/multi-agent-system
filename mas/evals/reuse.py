"""The ``reuse`` eval suite: an extraction is paid for once, and says so.

Every case runs the real code over a temporary ledger. Two shapes appear:

* **A real research run** over a scripted web and the stub provider, twice. The
  second run meets the same snapshot, the same question and the same model, so
  its extraction must come from the stored record: zero ``extract`` calls, the
  claims recorded against the new run, and ``claims.reused`` in the trace. The
  same shape measures a changed question and a changed model, which must both
  force a fresh extraction rather than answer from a stale record.
* **A direct extraction** through :func:`mas.agents.extractor.extract_claims`
  with a scripted supervisor, for the provenance fields a claim carries and the
  coverage floor's retry, which are cheaper to pin at that level than through a
  whole graph.

The web is a Python function and the model is scripted, so every case is
deterministic and offline. What each case measures is the promise phase 16
makes:

* the same text, prompt and model is extracted once and read afterwards;
* a changed prompt hash or model id is a different key and a fresh call;
* a reused claim carries the earlier extraction's time and model;
* a zero-claim extraction over a long document retries exactly once, with the
  stricter instruction, and then accepts the result;
* a short document with no claims does not retry;
* the run summary says how many claims were extracted and how many were reused.

Case spec keys: ``scenario`` — which case below to run.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from mas.agents.context import AgentContext
from mas.agents.extractor import extract_claims
from mas.contracts import digest, utc_now
from mas.evals.ledger import ScriptedSupervisor
from mas.ledger.models import SnapshotText
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.providers.stub import STUB_SOURCES
from mas.runtime.engine import RunFailed, RunStore
from mas.runtime.research import EXTERNAL_PERMISSIONS, research_graph
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.tools import Registry, Tool
from mas.tools.fetch import FetchInput, FetchResult
from mas.tools.search import SearchHit, SearchInput, SearchOutcome
from mas.trace import TraceStore

PAGE_URL: Final = STUB_SOURCES[0].url
PAGE_TEXT: Final = STUB_SOURCES[0].text
PAGE_CLAIMS: Final = len(STUB_SOURCES[0].claims)
"""The Acme results page: three claims the stub extractor returns."""
PLAIN_URL: Final = "https://fixture.test/unknown-registry"
QUESTION: Final = "How did Acme's revenue change in 2021?"
OTHER_QUESTION: Final = "How many people does Acme employ?"
LONG_UNKNOWN_TEXT: Final = (
    "The registry published a page about vehicle registrations. " * 20
)
"""Over 500 characters, and the stub extractor has nothing to say about it."""
SHORT_UNKNOWN_TEXT: Final = "A note without a checkable sentence."
MODEL_A: Final = "stub-scripted"
MODEL_B: Final = "stub-other"


def run_reuse(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one reuse case and return what was observed."""
    scenario = str(spec.get("scenario", ""))
    handler = _SCENARIOS.get(scenario)
    if handler is None:
        raise ValueError(f"unknown reuse scenario {scenario!r}")
    return handler(Path(workdir))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@dataclass
class _Recorder:
    searches: list[str] = field(default_factory=list)
    fetches: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Ran:
    settings: Settings
    trace: TraceStore
    store: RunStore
    run_id: str
    state: RunState
    error: str | None = None


def _settings(workdir: Path, *, model: str = MODEL_A) -> Settings:
    base = load_settings(environ={"MAS_PROVIDER": "stub"}, env_file=None)
    return base.model_copy(
        update={
            "provider": "stub",
            "stub": base.stub.model_copy(update={"model": model}),
            "trace_dir": workdir / "traces",
            "ledger_dir": workdir / "ledger",
            "state_dir": workdir / "state",
            "build_dir": workdir / "builds",
            "breadth": base.breadth.model_copy(update={"enabled": False}),
        }
    )


def _page(url: str, text: str) -> FetchResult:
    body = text.encode("utf-8")
    return FetchResult(
        url=url,
        final_url=url,
        status=200,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=hashlib.sha256(body).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=bool(text.strip()),
    )


def _registry(recorder: _Recorder, *, url: str, text: str) -> Registry:
    def search_tool(query: str, *, max_results: int = 6, timeout_s: float = 5.0) -> SearchOutcome:
        del max_results, timeout_s
        recorder.searches.append(query)
        return SearchOutcome(
            query=query,
            provider="stub-eval",
            results=(SearchHit(title="fixture", url=url, snippet=""),),
        )

    def fetch_tool(
        url: str,
        *,
        max_bytes: int = 5_000_000,
        timeout_s: float = 5.0,
        allow_private: bool = False,
    ) -> FetchResult:
        del max_bytes, timeout_s, allow_private
        recorder.fetches.append(url)
        return _page(url, text)

    registry = Registry(permissions=EXTERNAL_PERMISSIONS)
    registry.register(
        Tool(
            name="search",
            fn=search_tool,
            description="The scripted search (reuse eval).",
            input_model=SearchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=fetch_tool,
            description="The scripted web (reuse eval).",
            input_model=FetchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    return registry


def _run(
    settings: Settings,
    *,
    registry: Registry,
    question: str,
) -> _Ran:
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(question))
    state = RunState.new(question, mode="research", run_id=run_id)
    graph = research_graph(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=registry,
        max_sources=1,
    )
    error: str | None = None
    try:
        state = asyncio.run(graph.run(state))
    except RunFailed as exc:
        error = str(exc)
        state = store.load_state(run_id)
    return _Ran(settings=settings, trace=trace, store=store, run_id=run_id, state=state, error=error)


def _requests(trace: TraceStore, run_id: str, role: str) -> int:
    return sum(
        1
        for event in trace.read(run_id)
        if event.kind == "model.request" and getattr(event.payload, "role", "") == role
    )


def _events(trace: TraceStore, run_id: str, kind: str) -> int:
    return sum(1 for event in trace.read(run_id) if event.kind == kind)


def _observe(ran: _Ran) -> dict[str, Any]:
    return {
        "run_id": ran.run_id,
        "status": ran.state.status,
        "error": ran.error,
        "question": ran.state.question,
        "counters": ran.state.counters.model_dump(mode="json"),
        "claims": [claim_id for claim_id in ran.state.claims],
        "extract_calls": _requests(ran.trace, ran.run_id, "extract"),
        "validate_calls": _requests(ran.trace, ran.run_id, "validate"),
        "events": [event.kind for event in ran.trace.read(ran.run_id)],
        "reused_events": [
            event.payload.model_dump(mode="json")
            for event in ran.trace.read(ran.run_id)
            if event.kind == "claims.reused"
        ],
        "retry_events": [
            event.payload.model_dump(mode="json")
            for event in ran.trace.read(ran.run_id)
            if event.kind == "extraction.retried"
        ],
        "answer": ran.state.answer.text if ran.state.answer else "",
        "notes": list(ran.state.notes),
    }


def _close(ran: _Ran) -> None:
    ran.store.close()
    ran.trace.close()


def _ledger_claims(settings: Settings, run_id: str) -> list[dict[str, Any]]:
    ledger = LedgerStore(settings.ledger_dir, run_id)
    return [claim.model_dump(mode="json") for claim in ledger.claims()]


def _document(
    runs: Sequence[_Ran],
    *,
    settings: Settings,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "runs": [_observe(ran) for ran in runs],
        "claims": [_ledger_claims(settings, ran.run_id) for ran in runs],
        "extraction_records": len(
            tuple((settings.ledger_dir / "extractions").glob("*.json"))
        )
        if (settings.ledger_dir / "extractions").is_dir()
        else 0,
    }
    if extra:
        document.update(dict(extra))
    return document


def _run_twice(
    settings: Settings,
    *,
    url: str,
    text: str,
    questions: tuple[str, str] = (QUESTION, QUESTION),
) -> tuple[list[_Ran], list[_Recorder]]:
    runs: list[_Ran] = []
    recorders: list[_Recorder] = []
    for question in questions:
        recorder = _Recorder()
        ran = _run(
            settings,
            registry=_registry(recorder, url=url, text=text),
            question=question,
        )
        runs.append(ran)
        recorders.append(recorder)
    return runs, recorders


# ---------------------------------------------------------------------------
# Direct extraction (no graph): provenance and the coverage floor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _DirectRun:
    run_id: str
    outcome: Any
    supervisor: ScriptedSupervisor
    trace: TraceStore
    ledger: LedgerStore


def _direct(
    workdir: Path,
    *,
    text: str,
    question: str,
    scripts: Sequence[Mapping[str, Any]],
    settings: Settings | None = None,
) -> list[_DirectRun]:
    """Two direct extractions over one snapshot, each in its own run and ledger."""
    settings = settings or load_settings(environ={}, env_file=None)
    trace = TraceStore(workdir / "traces")
    snapshots = SnapshotStore(workdir / "ledger")
    fetch = _page(PLAIN_URL, text)
    captured = snapshots.put(fetch, trace=trace, run_id=None)
    snapshot = SnapshotText(source_id=captured.source_id, sha256=captured.sha256, text=text)
    runs: list[_DirectRun] = []
    for script in scripts:
        run_id = trace.start_run("reuse")
        ledger = LedgerStore(workdir / "ledger", run_id, trace=trace, snapshots=snapshots)
        supervisor = ScriptedSupervisor(script, settings)
        ctx = AgentContext(
            supervisor=supervisor,
            settings=settings,
            trace=trace,
            run_id=run_id,
            ledger=ledger,
        )
        outcome = extract_claims(ctx, question, snapshot)
        runs.append(
            _DirectRun(
                run_id=run_id,
                outcome=outcome,
                supervisor=supervisor,
                trace=trace,
                ledger=ledger,
            )
        )
    return runs


def _direct_observe(run: _DirectRun) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "extract_calls": len(run.supervisor.requests),
        "reused": run.outcome.reused,
        "retried": run.outcome.retried,
        "attempts": run.outcome.attempts,
        "extracted_at": run.outcome.extracted_at,
        "model": run.outcome.extracted_by,
        "prompt_hash": run.outcome.prompt_hash,
        "key": run.outcome.key,
        "kept": run.outcome.kept,
        "events": [event.kind for event in run.trace.read(run.run_id)],
        "claims": [record.model_dump(mode="json") for record in run.ledger.records()],
        "audits": [audit.model_dump(mode="json") for audit in run.ledger.audits()],
    }


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def _scene_second_run(workdir: Path) -> Mapping[str, Any]:
    """Case 1: the same text, prompt and model is not extracted twice."""
    settings = _settings(workdir)
    runs, _ = _run_twice(settings, url=PAGE_URL, text=PAGE_TEXT)
    document = _document(runs, settings=settings)
    for ran in runs:
        _close(ran)
    return document


def _scene_changed_prompt(workdir: Path) -> Mapping[str, Any]:
    """Case 2: a different question is a different prompt, so a fresh extraction."""
    settings = _settings(workdir)
    runs, _ = _run_twice(
        settings,
        url=PAGE_URL,
        text=PAGE_TEXT,
        questions=(QUESTION, OTHER_QUESTION),
    )
    document = _document(runs, settings=settings)
    for ran in runs:
        _close(ran)
    return document


def _scene_changed_model(workdir: Path) -> Mapping[str, Any]:
    """Case 3: a different model id is a different key, so a fresh extraction."""
    first = _settings(workdir, model=MODEL_A)
    second = first.model_copy(
        update={"stub": first.stub.model_copy(update={"model": MODEL_B})}
    )
    runs: list[_Ran] = []
    for settings in (first, second):
        recorder = _Recorder()
        runs.append(
            _run(
                settings,
                registry=_registry(recorder, url=PAGE_URL, text=PAGE_TEXT),
                question=QUESTION,
            )
        )
    document = _document(runs, settings=first)
    for ran in runs:
        _close(ran)
    return document


def _scene_provenance(workdir: Path) -> Mapping[str, Any]:
    """Case 4: a reused claim carries the earlier extraction's time and model."""
    good = {
        "text": "Acme reported revenue of 4.2 billion dollars in fiscal 2021.",
        "quote": "revenue of 4.2 billion dollars for the fiscal year 2021",
    }
    runs = _direct(
        workdir,
        text=PAGE_TEXT,
        question=QUESTION,
        scripts=[
            {"extract": [{"payload": {"claims": [good]}}]},
            # The second script is a trap: a reused extraction must not call it.
            {"extract": [{"payload": {"claims": []}}]},
        ],
    )
    return {
        "runs": [_direct_observe(run) for run in runs],
        "provenance": {
            "same_extracted_at": runs[0].outcome.extracted_at == runs[1].outcome.extracted_at,
            "same_model": runs[0].outcome.extracted_by == runs[1].outcome.extracted_by,
            "same_prompt_hash": runs[0].outcome.prompt_hash == runs[1].outcome.prompt_hash,
            "same_key": runs[0].outcome.key == runs[1].outcome.key,
        },
        "record_count": len(tuple((workdir / "ledger" / "extractions").glob("*.json")))
        if (workdir / "ledger" / "extractions").is_dir()
        else 0,
    }


def _scene_retry(workdir: Path) -> Mapping[str, Any]:
    """Case 5: a zero-claim extraction on a long text retries once, then stops."""
    settings = _settings(workdir)
    runs, _ = _run_twice(settings, url=PLAIN_URL, text=LONG_UNKNOWN_TEXT)
    document = _document(runs, settings=settings)
    for ran in runs:
        _close(ran)
    return document


def _scene_short(workdir: Path) -> Mapping[str, Any]:
    """Case 6: a short text with no claims is an answer, not a reason to retry."""
    settings = _settings(workdir)
    runs, _ = _run_twice(settings, url=PLAIN_URL, text=SHORT_UNKNOWN_TEXT)
    document = _document(runs, settings=settings)
    for ran in runs:
        _close(ran)
    return document


def _scene_summary(workdir: Path) -> Mapping[str, Any]:
    """Case 7: the counters keep extracted and reused claims apart."""
    settings = _settings(workdir)
    runs, _ = _run_twice(settings, url=PAGE_URL, text=PAGE_TEXT)
    document = _document(
        runs,
        settings=settings,
        extra={
            "summary_rows": [
                {
                    "claims_extracted": ran.state.counters.claims_extracted,
                    "claims_reused": ran.state.counters.claims_reused,
                    "extractions_reused": ran.state.counters.extractions_reused,
                }
                for ran in runs
            ]
        },
    )
    for ran in runs:
        _close(ran)
    return document


_SCENARIOS = {
    "second_run": _scene_second_run,
    "changed_prompt": _scene_changed_prompt,
    "changed_model": _scene_changed_model,
    "provenance": _scene_provenance,
    "retry": _scene_retry,
    "short": _scene_short,
    "summary": _scene_summary,
}
