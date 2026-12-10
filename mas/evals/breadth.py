"""The ``breadth`` eval suite: the bounded second look, offline and scripted.

Every case runs the real phase-11 code — the deterministic selector, the query
builder, the node, the real extract and validate agents, the real consistency
detector and the real writer — with the stub provider standing in for the
model and a scripted web standing in for the network. The only things fixed are
the answers a model would give and the pages a search would return.

The ten cases are the phase's acceptance properties: a single-source numeric
claim widens and flips the run to conflicted; a two-member group triggers
nothing; a captured URL is not fetched again; both caps hold and overflow is
counted; a short budget skips before any query; finding nothing is an honest
``no_new_sources`` and not a failure; a 404 does not fail the run; extraction
and validation failures are recorded per source; the line appears in the API
detail and the CLI output; and a run with breadth disabled is the pre-phase
run.

Case spec keys:

* ``scenario`` — which case below to run;
* ``question`` — the question; the stub recognises ``[breadth]`` for the page
  that says 7.1% and lets the wider search find the page that says 7.4%;
* ``texts`` — claim texts for the selection scenario.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any, Final

from mas.api.manager import RunManager
from mas.contracts import digest, new_claim_id, utc_now
from mas.ledger.models import Claim, finalise_verdict
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.providers.stub import (
    CONFLICT_SOURCES,
    STUB_SOURCES,
    StubProvider,
    stub_fetch,
    stub_registry,
)
from mas.providers.types import Messages, ProviderError
from mas.runtime.breadth import (
    BreadthNode,
    breadth_query_plan,
    select_breadth_targets,
)
from mas.runtime.engine import RunContext, RunStore
from mas.runtime.queries import MAX_QUERY_CHARS, MAX_QUERY_WORDS, fits_budget
from mas.runtime.research import EXTERNAL_PERMISSIONS, research_graph
from mas.runtime.state import RunState, SourceRef
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.tools import Registry, Tool
from mas.tools.fetch import FetchInput, FetchResult
from mas.tools.search import SearchHit, SearchInput, SearchOutcome
from mas.trace import TraceStore

TRACKER_URL: Final = CONFLICT_SOURCES[0].url
AGENCY_URL: Final = CONFLICT_SOURCES[1].url
TRACKER_TEXT: Final = CONFLICT_SOURCES[0].text
AGENCY_TEXT: Final = CONFLICT_SOURCES[1].text
HTTP_ERROR_THRESHOLD: Final = 400
MISSING_URL: Final = "https://fixture.test/breadth-missing"
EXTRACT_FAIL_URL: Final = "https://fixture.test/breadth-extract-fail"
VALIDATE_FAIL_URL: Final = "https://fixture.test/breadth-validate-fail"
EXTRACT_FAIL_MARKER: Final = "[[extract-fail]]"
VALIDATE_FAIL_MARKER: Final = "[[validate-fail]]"
BREADTH_QUESTION: Final = "[breadth] How did US battery electric vehicle sales change in 2024?"
ACME_QUESTION: Final = "How did Acme's revenue change in 2021?"
OLD_NODES: Final = ["plan", "gather", "extract", "validate", "consistency", "write", "finish"]


@dataclass
class _Recorder:
    """Every tool call the run made, in order."""

    searches: list[str] = field(default_factory=list)
    fetches: list[str] = field(default_factory=list)


@dataclass
class _Ran:
    settings: Settings
    trace: TraceStore
    store: RunStore
    state: RunState
    run_id: str
    recorder: _Recorder


def run_breadth(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one breadth case and return what was observed."""
    scenario = str(spec.get("scenario", ""))
    handler = _SCENARIOS.get(scenario)
    if handler is None:
        raise ValueError(f"unknown breadth scenario {scenario!r}")
    return handler(spec, Path(workdir))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _settings(workdir: Path, *, breadth: bool = True) -> Settings:
    base = load_settings(environ={"MAS_PROVIDER": "stub"}, env_file=None)
    breadth_settings = base.breadth.model_copy(update={"enabled": breadth})
    return base.model_copy(
        update={
            "provider": "stub",
            "trace_dir": workdir / "traces",
            "ledger_dir": workdir / "ledger",
            "state_dir": workdir / "state",
            "build_dir": workdir / "builds",
            "breadth": breadth_settings,
        }
    )


def _page(url: str, text: str, *, status: int = 200) -> FetchResult:
    body = text.encode("utf-8")
    return FetchResult(
        url=url,
        final_url=url,
        status=status,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=hashlib.sha256(body).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=status < HTTP_ERROR_THRESHOLD,
        warnings=() if status < HTTP_ERROR_THRESHOLD else ("the scripted web has no such page",),
        title="",
    )


def _outcome(query: str, urls: Sequence[str]) -> SearchOutcome:
    return SearchOutcome(
        query=query,
        provider="stub-eval",
        results=tuple(SearchHit(title="fixture", url=url, snippet="") for url in urls),
    )


def _registry(
    recorder: _Recorder,
    search: Callable[[str], SearchOutcome],
    fetch: Callable[[str], FetchResult],
) -> Registry:
    def search_tool(query: str, *, max_results: int = 6, timeout_s: float = 5.0) -> SearchOutcome:
        del max_results, timeout_s
        recorder.searches.append(query)
        return search(query)

    def fetch_tool(
        url: str,
        *,
        max_bytes: int = 5_000_000,
        timeout_s: float = 5.0,
        allow_private: bool = False,
    ) -> FetchResult:
        del max_bytes, timeout_s, allow_private
        recorder.fetches.append(url)
        return fetch(url)

    registry = Registry(permissions=EXTERNAL_PERMISSIONS)
    registry.register(
        Tool(
            name="search",
            fn=search_tool,
            description="The scripted search (breadth eval).",
            input_model=SearchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=fetch_tool,
            description="The scripted web (breadth eval).",
            input_model=FetchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    return registry


def _run_full(  # noqa: PLR0913 - the fixture's inputs are explicit
    workdir: Path,
    question: str,
    *,
    breadth: bool = True,
    registry: Registry | None = None,
    supervisor: Supervisor | None = None,
    recorder: _Recorder | None = None,
) -> _Ran:
    settings = _settings(workdir, breadth=breadth)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(question))
    graph = research_graph(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=registry,
        supervisor=supervisor,
    )
    state = asyncio.run(graph.run(RunState.new(question, mode="research", run_id=run_id)))
    return _Ran(
        settings=settings,
        trace=trace,
        store=store,
        state=state,
        run_id=run_id,
        recorder=recorder or _Recorder(),
    )


def _document(ran: _Ran, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    report = ran.state.breadth
    events = [event.kind for event in ran.trace.read(ran.run_id)]
    document: dict[str, Any] = {
        "status": ran.state.status,
        "error": ran.state.error,
        "failed": ran.state.status == "failed",
        "outcome": ran.state.outcome,
        "answer_text": ran.state.answer.text if ran.state.answer else "",
        "answer_words": ran.state.answer.word_count if ran.state.answer else 0,
        "answer_citations": len(ran.state.answer.cited_claim_ids) if ran.state.answer else 0,
        "answer_reason": ran.state.answer.reason if ran.state.answer else None,
        "breadth": None if report is None else report.model_dump(mode="json"),
        "line": "" if report is None else report.line(),
        "conflict_count": len(ran.state.conflicts),
        "conflict_kinds": [record.kind for record in ran.state.conflicts],
        "conflict_values": [
            sorted(value.display for value in record.values) for record in ran.state.conflicts
        ],
        "sources": [source.model_dump(mode="json") for source in ran.state.sources],
        "sources_total": len(ran.state.sources),
        "claims_total": len(ran.state.claims),
        "verdicts": ran.state.counters.verdicts,
        "notes": ran.state.notes,
        "notes_text": "\n".join(ran.state.notes),
        "events": events,
        "breadth_queries": [
            event.payload.model_dump()
            for event in ran.trace.read(ran.run_id)
            if event.kind == "breadth.query"
        ],
        "breadth_results": [
            event.payload.model_dump()
            for event in ran.trace.read(ran.run_id)
            if event.kind == "breadth.result"
        ],
        "nodes": [
            row.name for row in ran.store.node_rows(ran.run_id) if row.status == "completed"
        ],
        "searches": list(ran.recorder.searches),
        "fetches": list(ran.recorder.fetches),
    }
    if extra:
        document.update(extra)
    return document


def _close(ran: _Ran) -> None:
    ran.store.close()
    ran.trace.close()


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def _scene_widen(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 1: one numeric claim, one targeted query, one new side, conflicted."""
    del spec
    registry = stub_registry(permissions=EXTERNAL_PERMISSIONS)
    recorder = _Recorder()
    ran = _run_full(workdir, BREADTH_QUESTION, registry=registry, recorder=recorder)
    try:
        return _document(ran)
    finally:
        _close(ran)


def _scene_two_members(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 2: the same figure from two sources is already corroborated."""
    del spec
    recorder = _Recorder()
    copy_url = "https://fixture.test/bev-tracker-copy"

    def search(query: str) -> SearchOutcome:
        return _outcome(query, [TRACKER_URL, copy_url])

    def fetch(url: str) -> FetchResult:
        return _page(url, TRACKER_TEXT)

    registry = _registry(recorder, search, fetch)
    ran = _run_full(workdir, BREADTH_QUESTION, registry=registry, recorder=recorder)
    try:
        report = ran.state.breadth
        return _document(
            ran,
            {
                "selected": [] if report is None else report.targets,
                "selected_overflow": 0 if report is None else report.overflow,
            },
        )
    finally:
        _close(ran)


def _scene_dedupe(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 3: every result points at a page the run already captured."""
    del spec
    recorder = _Recorder()

    def search(query: str) -> SearchOutcome:
        return _outcome(query, [TRACKER_URL])

    def fetch(url: str) -> FetchResult:
        return _page(url, TRACKER_TEXT)

    registry = _registry(recorder, search, fetch)
    ran = _run_full(workdir, BREADTH_QUESTION, registry=registry, recorder=recorder)
    try:
        return _document(ran, {"fetch_calls": len(recorder.fetches)})
    finally:
        _close(ran)


def _scene_caps(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 4: three eligible claims, four new URLs, both caps hold."""
    del spec
    recorder = _Recorder()
    captured = [source.url for source in STUB_SOURCES]
    new_urls = [AGENCY_URL, TRACKER_URL, MISSING_URL, "https://fixture.test/breadth-extra"]

    def search(query: str) -> SearchOutcome:
        if "different figure" in query.casefold():
            return _outcome(query, new_urls)
        return _outcome(query, captured)

    def fetch(url: str) -> FetchResult:
        if url == AGENCY_URL:
            return _page(url, AGENCY_TEXT)
        if url in {TRACKER_URL, *captured}:
            return stub_fetch(url)
        return _page(url, "", status=404)

    registry = _registry(recorder, search, fetch)
    ran = _run_full(workdir, ACME_QUESTION, registry=registry, recorder=recorder)
    try:
        return _document(ran)
    finally:
        _close(ran)


def _seed_supported(
    workdir: Path,
    *,
    text: str = TRACKER_TEXT,
    claim_text: str = (
        "Battery electric vehicle sales accounted for 7.1% of the U.S. "
        "light-duty vehicle market in 2Q24"
    ),
) -> tuple[_Ran, Claim]:
    """One supported numeric claim in a real ledger, for the node-level cases."""
    settings = _settings(workdir)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("breadth", digest("seed"))
    snapshots = SnapshotStore(settings.ledger_dir, trace=trace, run_id=run_id)
    ledger = LedgerStore(settings.ledger_dir, run_id, trace=trace, snapshots=snapshots)
    result = _page(TRACKER_URL, text)
    captured = snapshots.put(result, trace=trace, run_id=run_id)
    claim = Claim(
        claim_id=new_claim_id(),
        run_id=run_id,
        source_id=captured.source_id,
        source_sha256=captured.sha256,
        text=claim_text,
        quote=claim_text,
        quote_offset=0,
        extracted_by="scripted",
    )
    ledger.add_claim(claim, snapshot_text=text)
    version = finalise_verdict(
        claim=claim,
        version=1,
        snapshot_text=text,
        verdict="supported",
        reason="the scripted source states the figure",
        validator_model="scripted",
        evidence_quote=claim.quote,
        evidence_offset=0,
    )
    ledger.add_verdict(version)
    state = RunState.new(BREADTH_QUESTION, mode="research", run_id=run_id)
    state.claims = [claim.claim_id]
    state.add_source(
        SourceRef(
            source_id=captured.source_id,
            url=TRACKER_URL,
            final_url=TRACKER_URL,
            sha256=captured.sha256,
            analysis="analysed",
            analysis_claims=1,
        )
    )
    ran = _Ran(
        settings=settings,
        trace=trace,
        store=store,
        state=state,
        run_id=run_id,
        recorder=_Recorder(),
    )
    return ran, claim



THIRTEEN_WORD_CLAIM: Final = (
    "Battery electric vehicle sales reached 7.1% of the US light-duty market in 2Q24"
)
LONG_TOKEN_CLAIM: Final = (
    "The nationalelectricvehicleincentiveprogrammeindexrecordmarker was the "
    "highest ever recorded in 2024."
)


def _scene_shaped_plan(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 13: a 13-word claim sentence becomes two in-budget queries."""
    del spec
    ran, claim = _seed_supported(
        workdir, text=THIRTEEN_WORD_CLAIM, claim_text=THIRTEEN_WORD_CLAIM
    )
    try:
        selected = select_breadth_targets(_supported_claims(ran))
        records = breadth_query_plan(selected.targets)
        return {
            "claim_words": len(THIRTEEN_WORD_CLAIM.split()),
            "claim_chars": len(THIRTEEN_WORD_CLAIM),
            "selected": [target.claim.claim_id for target in selected.targets],
            "claim_id": claim.claim_id,
            "records": [record.model_dump(mode="json") for record in records],
            "kinds": [record.kind for record in records],
            "queries": [record.query for record in records if not record.dropped],
            "asked": [record.asked for record in records],
            "shaped": [record.shaped for record in records],
            "dropped": [record.dropped for record in records],
            "words": [record.words for record in records],
            "chars": [record.chars for record in records],
            "base_keeps_metric": "share" in (records[0].query if records else ""),
            "base_keeps_period": "2Q24" in (records[0].query if records else ""),
            "adversarial_keeps_suffix": bool(
                len(records) > 1 and records[1].query.endswith("different figure")
            ),
            "all_in_budget": all(
                fits_budget(record.query) for record in records if not record.dropped
            ),
            "budget": {"words": MAX_QUERY_WORDS, "chars": MAX_QUERY_CHARS},
        }
    finally:
        _close(ran)


def _scene_suffix_dropped(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 14: a suffix the budget cannot hold is dropped and recorded."""
    del spec
    ran, _ = _seed_supported(workdir, text=LONG_TOKEN_CLAIM, claim_text=LONG_TOKEN_CLAIM)
    try:
        selected = select_breadth_targets(_supported_claims(ran))
        records = breadth_query_plan(selected.targets)
        dropped = [record for record in records if record.dropped]
        return {
            "selected": [target.claim.claim_id for target in selected.targets],
            "kinds": [record.kind for record in records],
            "queries": [record.query for record in records if not record.dropped],
            "dropped": [record.dropped for record in records],
            "drop_reasons": [record.drop_reason for record in dropped],
            "dropped_query": dropped[0].query if dropped else "",
            "base_in_budget": bool(records and fits_budget(records[0].query)),
        }
    finally:
        _close(ran)


def _scene_shaped_retry(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 15: the claim-built query is over budget; its shaped form is searched.

    The pass never spends a request on the text every provider would challenge:
    the trace carries phase 19's shaped-retry pair before the search, and the
    record that served is marked as the fallback.
    """
    del spec
    ran, _ = _seed_supported(workdir)
    try:
        recorder = _Recorder()

        def search(query: str) -> SearchOutcome:
            return _outcome(query, [TRACKER_URL])

        def fetch(url: str) -> FetchResult:
            return _page(url, TRACKER_TEXT)

        registry = _registry(recorder, search, fetch)
        supervisor = Supervisor(
            ran.settings,
            providers={"stub": StubProvider()},
            trace=ran.trace,
            run_id=ran.run_id,
        )
        ctx = RunContext(
            settings=ran.settings,
            trace=ran.trace,
            run_id=ran.run_id,
            store=ran.store,
            ledger=LedgerStore(ran.settings.ledger_dir, ran.run_id),
            snapshots=SnapshotStore(ran.settings.ledger_dir),
            registry=registry,
            permissions=EXTERNAL_PERMISSIONS,
            supervisor=supervisor,
            budget=ran.settings.budgets.to_budget(),
            max_sources=4,
            breadth_enabled=True,
            breadth_max_seconds=45.0,
            breadth_min_remaining_s=10.0,
        )
        asyncio.run(BreadthNode().run(ran.state, ctx))
        events = list(ran.trace.read(ran.run_id))
        report = ran.state.breadth
        return {
            "searches": recorder.searches,
            "search_queries": [record.query for record in ran.state.search.queries],
            "search_shaped_retry": [
                record.shaped_retry for record in ran.state.search.queries
            ],
            "shaped_retries": ran.state.search.shaped_retries,
            "shaped_retry_events": [
                event.payload.model_dump()
                for event in events
                if event.kind == "search.shaped_retry"
            ],
            "shaped_retry_results": [
                event.payload.model_dump()
                for event in events
                if event.kind == "search.shaped_retry.result"
            ],
            "event_kinds": [event.kind for event in events],
            "query_records": []
            if report is None
            else [record.model_dump(mode="json") for record in report.query_records],
            "all_searched_in_budget": all(
                fits_budget(query)
                for query in [record.query for record in ran.state.search.queries]
            ),
        }
    finally:
        _close(ran)


def _scene_budget(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 5: too little run budget left, so the pass does not start."""
    del spec
    ran, _ = _seed_supported(workdir)
    try:
        recorder = _Recorder()

        def search(query: str) -> SearchOutcome:
            raise AssertionError(f"a skipped breadth pass searched {query!r}")

        def fetch(url: str) -> FetchResult:
            raise AssertionError(f"a skipped breadth pass fetched {url!r}")

        registry = _registry(recorder, search, fetch)
        budget = ran.settings.budgets.to_budget()
        budget.started_at = budget.clock() - (budget.deadline_s - 5.0)
        supervisor = Supervisor(
            ran.settings,
            providers={"stub": StubProvider()},
            trace=ran.trace,
            run_id=ran.run_id,
        )
        ctx = RunContext(
            settings=ran.settings,
            trace=ran.trace,
            run_id=ran.run_id,
            store=ran.store,
            ledger=LedgerStore(ran.settings.ledger_dir, ran.run_id),
            snapshots=SnapshotStore(ran.settings.ledger_dir),
            registry=registry,
            permissions=EXTERNAL_PERMISSIONS,
            supervisor=supervisor,
            budget=budget,
            breadth_enabled=True,
            breadth_max_seconds=45.0,
            breadth_min_remaining_s=30.0,
        )
        asyncio.run(BreadthNode().run(ran.state, ctx))
        return _document(ran, {"searches": recorder.searches, "fetches": recorder.fetches})
    finally:
        _close(ran)


def _scene_reservation(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 12: a fetch that would leave the new page unreadable is not made.

    The run has 25 s left; one page's analysis share is 90 s (``min(90,
    600/4)``). The search runs because there is room for a query, but the fetch
    is refused *before* the request, so no capture exists that nothing can read.
    """
    del spec
    ran, _ = _seed_supported(workdir)
    try:
        recorder = _Recorder()
        new_url = "https://fixture.test/disagreement"

        def search(query: str) -> SearchOutcome:
            return _outcome(query, [new_url])

        def fetch(url: str) -> FetchResult:
            raise AssertionError(f"a reservation-refused pass fetched {url!r}")

        registry = _registry(recorder, search, fetch)
        budget = ran.settings.budgets.to_budget()
        budget.started_at = budget.clock() - (budget.deadline_s - 25.0)
        supervisor = Supervisor(
            ran.settings,
            providers={"stub": StubProvider()},
            trace=ran.trace,
            run_id=ran.run_id,
        )
        ctx = RunContext(
            settings=ran.settings,
            trace=ran.trace,
            run_id=ran.run_id,
            store=ran.store,
            ledger=LedgerStore(ran.settings.ledger_dir, ran.run_id),
            snapshots=SnapshotStore(ran.settings.ledger_dir),
            registry=registry,
            permissions=EXTERNAL_PERMISSIONS,
            supervisor=supervisor,
            budget=budget,
            max_sources=4,
            breadth_enabled=True,
            breadth_max_seconds=45.0,
            breadth_min_remaining_s=10.0,
        )
        asyncio.run(BreadthNode().run(ran.state, ctx))
        return _document(ran, {"searches": recorder.searches, "fetches": recorder.fetches})
    finally:
        _close(ran)


def _scene_nothing(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 6: the wider search runs and finds nothing new."""
    del spec
    recorder = _Recorder()

    def search(query: str) -> SearchOutcome:
        return _outcome(query, [TRACKER_URL])

    def fetch(url: str) -> FetchResult:
        return _page(url, TRACKER_TEXT)

    registry = _registry(recorder, search, fetch)
    ran = _run_full(workdir, BREADTH_QUESTION, registry=registry, recorder=recorder)
    try:
        return _document(ran)
    finally:
        _close(ran)


def _scene_not_found(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 7: the wider search points at a page that 404s."""
    del spec
    recorder = _Recorder()

    def search(query: str) -> SearchOutcome:
        if "different figure" in query.casefold():
            return _outcome(query, [MISSING_URL])
        return _outcome(query, [TRACKER_URL])

    def fetch(url: str) -> FetchResult:
        if url == TRACKER_URL:
            return _page(url, TRACKER_TEXT)
        return _page(url, "", status=404)

    registry = _registry(recorder, search, fetch)
    ran = _run_full(workdir, BREADTH_QUESTION, registry=registry, recorder=recorder)
    try:
        return _document(ran)
    finally:
        _close(ran)


class _FaultyStub(StubProvider):
    """The stub provider with two page-local faults, for the failure case."""

    def complete(  # type: ignore[override]
        self, messages: Messages, *, role: str | None = None, **kwargs: Any
    ) -> Any:
        prompt = "\n".join(
            str(message.get("content", "")) for message in messages if message.get("content")
        )
        if role == "extract" and EXTRACT_FAIL_MARKER in prompt:
            raise ProviderError("auth", "the scripted extraction was asked to fail")
        if role == "validate" and VALIDATE_FAIL_MARKER in prompt:
            raise ProviderError("auth", "the scripted validation was asked to fail")
        return super().complete(messages, role=role, **kwargs)


def _scene_failures(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 8: one page will not extract, the next claim will not validate."""
    del spec
    recorder = _Recorder()

    def search(query: str) -> SearchOutcome:
        if "different figure" in query.casefold():
            return _outcome(query, [EXTRACT_FAIL_URL, VALIDATE_FAIL_URL])
        return _outcome(query, [TRACKER_URL])

    def fetch(url: str) -> FetchResult:
        if url == TRACKER_URL:
            return _page(url, TRACKER_TEXT)
        if url == EXTRACT_FAIL_URL:
            return _page(url, f"Halcyon Systems keeps a note about its fleet. {EXTRACT_FAIL_MARKER}")
        return _page(url, f"{AGENCY_TEXT}\n{VALIDATE_FAIL_MARKER}")

    registry = _registry(recorder, search, fetch)
    settings = _settings(workdir)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(BREADTH_QUESTION))
    supervisor = Supervisor(
        settings,
        providers={"stub": _FaultyStub()},
        trace=trace,
        run_id=run_id,
    )
    graph = research_graph(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=registry,
        supervisor=supervisor,
    )
    state = asyncio.run(graph.run(RunState.new(BREADTH_QUESTION, mode="research", run_id=run_id)))
    ran = _Ran(
        settings=settings,
        trace=trace,
        store=store,
        state=state,
        run_id=run_id,
        recorder=recorder,
    )
    try:
        return _document(ran)
    finally:
        _close(ran)


def _scene_presentation(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 9: the same line in the API detail and the CLI output."""
    del spec
    registry = stub_registry(permissions=EXTERNAL_PERMISSIONS)
    recorder = _Recorder()
    ran = _run_full(workdir, BREADTH_QUESTION, registry=registry, recorder=recorder)
    manager = RunManager(ran.settings)
    try:
        output = StringIO()
        from mas.runtime.cli import _print_report

        with redirect_stdout(output):
            _print_report(ran.settings, ran.run_id, ran.trace, ran.store)
        manager.start()
        detail = manager.detail(ran.run_id)
        return _document(
            ran,
            {
                "cli_output": output.getvalue(),
                "api_line": detail["summary"]["breadth"].get("line", ""),
                "api_status": detail["state"]["breadth"]["status"],
                "api_summary_line": detail["summary"]["breadth"].get("line", ""),
            },
        )
    finally:
        manager.close()
        _close(ran)


def _scene_disabled(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 10: with the setting off, the run is the pre-phase run."""
    del spec
    registry = stub_registry(permissions=EXTERNAL_PERMISSIONS)
    ran = _run_full(workdir, ACME_QUESTION, breadth=False, registry=registry, recorder=_Recorder())
    try:
        return _document(ran)
    finally:
        _close(ran)


def _supported_claims(ran: _Ran) -> list[Claim]:
    ledger = LedgerStore(ran.settings.ledger_dir, ran.run_id)
    return ledger.supported_claims()


_SCENARIOS: Final[dict[str, Callable[[Mapping[str, Any], Path], Mapping[str, Any]]]] = {
    "widen": _scene_widen,
    "two_members": _scene_two_members,
    "dedupe": _scene_dedupe,
    "caps": _scene_caps,
    "budget": _scene_budget,
    "reservation": _scene_reservation,
    "nothing": _scene_nothing,
    "not_found": _scene_not_found,
    "failures": _scene_failures,
    "presentation": _scene_presentation,
    "disabled": _scene_disabled,
    "shaped_plan": _scene_shaped_plan,
    "suffix_dropped": _scene_suffix_dropped,
    "shaped_retry": _scene_shaped_retry,
}


__all__ = ["run_breadth"]
