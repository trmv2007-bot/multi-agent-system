"""The ``cache`` eval suite: a second run over the same page costs no request.

Every case runs the real gate — the real :func:`~mas.runtime.breadth.capture_page`,
the real ``SnapshotStore``, the real ``SourceCache``, the real extract, validate
and write nodes — over a scripted web that counts its own requests. The model is
the stub provider, so the run is deterministic and offline; the network is a
Python function that records the URL it was asked for and returns a fixed page.

What each case measures is a promise a person is relying on:

* the second run over the same URL makes **zero** requests, reuses the earlier
  capture, and says how old it is;
* past the window, it fetches again;
* the run-level ``fresh`` flag bypasses the cache and refetches;
* a 403 is never cached, so the next run asks again;
* a fragment, tracking parameters and case differences hit one entry, while a
  meaningful query parameter does not;
* a corrupt object turns a hit into a miss, and the refetch repairs it;
* ``prune`` deletes nothing without ``--yes``, keeps every object a claim cites,
  and reports both counts;
* the evidence payload carries ``age_s`` and ``reused`` for a reused source and a
  fresh one alike, and a reused source's claim cites its capture time, not the
  run's.

The switch-off case is there for the same reason: with ``MAS_CACHE__ENABLED``
false the run must fetch as it did before phase 15, while the index keeps being
written, so a later run can still reuse those captures.

Case spec keys: ``scenario`` (which case below) and, for the parameterised ones,
the page the scripted search returns. Breadth is disabled in this suite's
settings on purpose: the wider search issues its own queries and fetches its own
pages, and this suite counts gather fetches.

Case spec keys:

* ``scenario`` — which case below to run.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from mas.contracts import digest, format_ts, utc_now
from mas.ledger.cache import SourceCache, normalise_url, parse_ts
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
"""The Acme 2021 results page: the stub extractor knows it and returns three claims."""

PAGE_TEXT: Final = STUB_SOURCES[0].text

PLAIN_URL: Final = "https://fixture.test/plain-2021"
PLAIN_TEXT: Final = (
    "Vehicle registrations were reported by a trade body. "
    "The body did not publish a share, a period or a denominator."
)
"""A page the stub extractor has nothing to say about: captured, no claims."""

QUESTION: Final = "How did Acme's revenue change in 2021?"
HTTP_ERROR_THRESHOLD: Final = 400
WEEK_S: Final = 7 * 24 * 60 * 60


def run_cache(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one cache case and return what was observed."""
    scenario = str(spec.get("scenario", ""))
    handler = _SCENARIOS.get(scenario)
    if handler is None:
        raise ValueError(f"unknown cache scenario {scenario!r}")
    return handler(Path(workdir))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@dataclass
class _Recorder:
    """Every request the scripted web received, in order."""

    searches: list[str] = field(default_factory=list)
    fetches: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Ran:
    """One finished (or failed) run, and the stores it wrote."""

    settings: Settings
    trace: TraceStore
    store: RunStore
    run_id: str
    state: RunState
    error: str | None = None


def _settings(workdir: Path, *, max_age_s: float = WEEK_S, enabled: bool = True) -> Settings:
    base = load_settings(environ={"MAS_PROVIDER": "stub"}, env_file=None)
    return base.model_copy(
        update={
            "provider": "stub",
            "trace_dir": workdir / "traces",
            "ledger_dir": workdir / "ledger",
            "state_dir": workdir / "state",
            "build_dir": workdir / "builds",
            "cache": base.cache.model_copy(update={"enabled": enabled, "max_age_s": max_age_s}),
            "breadth": base.breadth.model_copy(update={"enabled": False}),
        }
    )


def _page(url: str, text: str, *, status: int = 200) -> FetchResult:
    body = text.encode("utf-8")
    ok = status < HTTP_ERROR_THRESHOLD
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
        extractor_ok=ok and bool(text.strip()),
        warnings=() if ok else ("the scripted web answered an error",),
        title="",
    )


def _registry(
    recorder: _Recorder,
    *,
    urls: Sequence[str],
    status: int = 200,
    texts: Mapping[str, str] | None = None,
) -> Registry:
    """A search that always answers ``urls`` and a fetch that records the request."""
    pages = dict(texts or {})

    def search_tool(query: str, *, max_results: int = 6, timeout_s: float = 5.0) -> SearchOutcome:
        del max_results, timeout_s
        recorder.searches.append(query)
        return SearchOutcome(
            query=query,
            provider="stub-eval",
            results=tuple(SearchHit(title="fixture", url=url, snippet="") for url in urls),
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
        return _page(url, pages.get(url, PAGE_TEXT), status=status)

    registry = Registry(permissions=EXTERNAL_PERMISSIONS)
    registry.register(
        Tool(
            name="search",
            fn=search_tool,
            description="The scripted search (cache eval).",
            input_model=SearchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=fetch_tool,
            description="The scripted web (cache eval).",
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
    max_sources: int = 1,
    fresh: bool = False,
) -> _Ran:
    """One real research run over the scripted web, with its cache decision."""
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(QUESTION))
    state = RunState.new(QUESTION, mode="research", run_id=run_id)
    state.fresh = fresh
    graph = research_graph(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=registry,
        max_sources=max_sources,
    )
    error: str | None = None
    try:
        state = asyncio.run(graph.run(state))
    except RunFailed as exc:
        error = str(exc)
        state = store.load_state(run_id)
    return _Ran(
        settings=settings,
        trace=trace,
        store=store,
        run_id=run_id,
        state=state,
        error=error,
    )


def _observe(ran: _Ran, recorder: _Recorder) -> dict[str, Any]:
    """What one run did, as the document a check reads."""
    events = list(ran.trace.read(ran.run_id))
    return {
        "run_id": ran.run_id,
        "status": ran.state.status,
        "error": ran.error,
        "outcome": ran.state.outcome,
        "fresh": ran.state.fresh,
        "searches": len(recorder.searches),
        "fetches": list(recorder.fetches),
        "requests": len(recorder.fetches),
        "sources": [source.model_dump(mode="json") for source in ran.state.sources],
        "sources_reused": ran.state.counters.sources_reused,
        "captured": ran.state.analysis_counts()[0],
        "analysed": ran.state.analysis_counts()[1],
        "claims": list(ran.state.claims),
        "answer_text": ran.state.answer.text if ran.state.answer else "",
        "notes": list(ran.state.notes),
        "events": [event.kind for event in events],
        "reused_events": [
            event.payload.model_dump() for event in events if event.kind == "source.reused"
        ],
        "missed_events": [
            event.payload.model_dump() for event in events if event.kind == "source.cache_missed"
        ],
        "bypassed_events": [
            event.payload.model_dump() for event in events if event.kind == "cache.bypassed"
        ],
    }


def _close(ran: _Ran) -> None:
    ran.store.close()
    ran.trace.close()


def _run_twice(
    settings: Settings,
    *,
    urls: Sequence[str],
    fresh: bool = False,
    status: int = 200,
) -> list[dict[str, Any]]:
    """Two runs over the same pages, each with its own request recorder."""
    observed: list[dict[str, Any]] = []
    for index in range(2):
        recorder = _Recorder()
        ran = _run(
            settings,
            registry=_registry(recorder, urls=urls, status=status),
            fresh=fresh and index == 1,
        )
        observed.append(_observe(ran, recorder))
        _close(ran)
    return observed


def _age_index(ledger_dir: Path, days: float) -> int:
    """Move every capture back by ``days``: an index from an older run.

    Both the index line and the snapshot metadata move, because they are the
    same fact written twice, and a test that aged only one of them would be
    measuring an inconsistency it created itself.
    """
    cache = SourceCache(ledger_dir)
    entries = cache.entries()
    shift = timedelta(days=days)
    lines: list[str] = []
    for entry in entries:
        captured = parse_ts(entry.fetched_at)
        moved_at = (captured - shift) if captured is not None else None
        moved = (
            entry
            if moved_at is None
            else entry.model_copy(update={"fetched_at": format_ts(moved_at)})
        )
        lines.append(moved.model_dump_json())
        meta_path = cache.meta_path(entry.sha256)
        if moved_at is None or not meta_path.is_file():
            continue
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
        payload["fetched_at"] = format_ts(moved_at)
        meta_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if cache.index_path.is_file():
        cache.index_path.write_text("\n".join(lines) + "\n" if lines else "", encoding="utf-8")
    return len(lines)


def _corrupt_objects(ledger_dir: Path) -> int:
    """Replace every stored object's bytes, leaving its address in place."""
    objects = ledger_dir / "objects"
    count = 0
    for path in sorted(objects.glob("*.txt")) if objects.is_dir() else []:
        path.write_bytes(b"the bytes that were here are gone")
        count += 1
    return count


def _document(
    runs: Sequence[Mapping[str, Any]],
    *,
    settings: Settings,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    cache = SourceCache(settings.ledger_dir)
    stats = cache.stats(max_age_s=settings.cache.max_age_s)
    document: dict[str, Any] = {
        "runs": list(runs),
        "requests": [run["requests"] for run in runs],
        "cache": stats.model_dump(mode="json"),
        "index_urls": sorted({entry.url for entry in cache.entries()}),
        "index_entries": stats.entries,
    }
    if extra:
        document.update(extra)
    return document


def _capture_time(settings: Settings, sha256: str) -> str:
    """The capture timestamp the store holds for one object, or ``""``."""
    if not sha256:
        return ""
    meta = SourceCache(settings.ledger_dir).meta_path(sha256)
    if not meta.is_file():
        return ""
    try:
        return str(json.loads(meta.read_text(encoding="utf-8")).get("fetched_at", ""))
    except ValueError:  # pragma: no cover - a damaged meta is not this suite's subject
        return ""


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def _scene_reuse(workdir: Path) -> Mapping[str, Any]:
    """Case 1: the same URL twice inside the window costs one request, not two."""
    settings = _settings(workdir)
    runs = _run_twice(settings, urls=[PAGE_URL])
    same_capture = (
        bool(runs[0]["sources"])
        and bool(runs[1]["sources"])
        and (runs[0]["sources"][0]["source_id"] == runs[1]["sources"][0]["source_id"])
    )
    return _document(runs, settings=settings, extra={"same_capture": same_capture})


def _scene_expired(workdir: Path) -> Mapping[str, Any]:
    """Case 2: past the window, the page is fetched again."""
    settings = _settings(workdir)
    recorder = _Recorder()
    first = _run(settings, registry=_registry(recorder, urls=[PAGE_URL]))
    runs = [_observe(first, recorder)]
    _close(first)
    aged = _age_index(settings.ledger_dir, days=8)
    recorder = _Recorder()
    second = _run(settings, registry=_registry(recorder, urls=[PAGE_URL]))
    runs.append(_observe(second, recorder))
    _close(second)
    return _document(runs, settings=settings, extra={"aged_entries": aged})


def _scene_fresh(workdir: Path) -> Mapping[str, Any]:
    """Case 3: the run-level fresh flag refuses the cache and refetches."""
    settings = _settings(workdir)
    runs = _run_twice(settings, urls=[PAGE_URL], fresh=True)
    return _document(runs, settings=settings)


def _scene_error(workdir: Path) -> Mapping[str, Any]:
    """Case 4: a 403 is not a capture, so the next run asks again."""
    settings = _settings(workdir)
    runs = _run_twice(settings, urls=[PAGE_URL], status=403)
    return _document(runs, settings=settings)


def _scene_normalise(workdir: Path) -> Mapping[str, Any]:
    """Case 5: spelling and tracking differ, the page is the same; ``?id=8`` is not."""
    settings = _settings(workdir)
    spellings = [
        "https://fixture.test/acme-2021-results?utm_source=newsletter#summary",
        "https://WWW.FIXTURE.TEST/acme-2021-results/?gclid=abc123",
        "https://fixture.test/acme-2021-results?utm_source=newsletter#summary",
        "https://fixture.test/acme-2021-results?id=8",
    ]
    runs: list[dict[str, Any]] = []
    for url in spellings:
        recorder = _Recorder()
        ran = _run(settings, registry=_registry(recorder, urls=[url]))
        runs.append({**_observe(ran, recorder), "requested_url": url})
        _close(ran)
    return _document(
        runs,
        settings=settings,
        extra={"normalised": [normalise_url(url) for url in spellings]},
    )


def _scene_corrupt(workdir: Path) -> Mapping[str, Any]:
    """Case 6: a corrupt object is a miss, and the refetch repairs it."""
    settings = _settings(workdir)
    recorder = _Recorder()
    first = _run(settings, registry=_registry(recorder, urls=[PAGE_URL]))
    runs = [_observe(first, recorder)]
    _close(first)
    damaged = _corrupt_objects(settings.ledger_dir)
    recorder = _Recorder()
    second = _run(settings, registry=_registry(recorder, urls=[PAGE_URL]))
    runs.append(_observe(second, recorder))
    _close(second)
    cache = SourceCache(settings.ledger_dir)
    return _document(
        runs,
        settings=settings,
        extra={
            "damaged_objects": damaged,
            "verify_after": [cache.verify_object(entry.sha256) for entry in cache.entries()],
        },
    )


def _scene_prune(workdir: Path) -> Mapping[str, Any]:
    """Case 7: a dry run deletes nothing; a real run keeps what a claim cites."""
    settings = _settings(workdir)
    recorder = _Recorder()
    ran = _run(
        settings,
        registry=_registry(recorder, urls=[PAGE_URL, PLAIN_URL], texts={PLAIN_URL: PLAIN_TEXT}),
        max_sources=2,
    )
    observed = _observe(ran, recorder)
    run_id = ran.run_id
    _close(ran)
    _age_index(settings.ledger_dir, days=40)
    cache = SourceCache(settings.ledger_dir)
    before = cache.stats()
    dry = cache.prune(older_than_days=30, dry_run=True)
    after_dry = cache.stats()
    real = cache.prune(older_than_days=30, dry_run=False)
    after_real = cache.stats()
    ledger = LedgerStore(settings.ledger_dir, run_id)
    cited = sorted({record.claim.source_sha256 for record in ledger.records()})
    return {
        "run": observed,
        "cited_shas": cited,
        "cited_objects_captured": [
            source["sha256"] for source in observed["sources"] if source.get("sha256") in set(cited)
        ],
        "before": before.model_dump(mode="json"),
        "dry": dry.model_dump(mode="json"),
        "after_dry": after_dry.model_dump(mode="json"),
        "real": real.model_dump(mode="json"),
        "after_real": after_real.model_dump(mode="json"),
        "supported_claims": len(ledger.supported_claims()),
    }


def _scene_evidence(workdir: Path) -> Mapping[str, Any]:
    """Case 8: the payload carries age_s and reused, and cites the capture time."""
    from mas.api.manager import RunManager

    settings = _settings(workdir)
    runs: list[dict[str, Any]] = []
    run_ids: list[str] = []
    for _ in range(2):
        recorder = _Recorder()
        ran = _run(settings, registry=_registry(recorder, urls=[PAGE_URL]))
        runs.append(_observe(ran, recorder))
        run_ids.append(ran.run_id)
        _close(ran)
        if len(run_ids) == 1:
            _age_index(settings.ledger_dir, days=2)
    manager = RunManager(settings)
    try:
        manager.start()
        fresh_source = manager.sources(run_ids[0])["sources"][0]
        reused_source = manager.sources(run_ids[1])["sources"][0]
        reused_claim_id = runs[1]["claims"][0] if runs[1]["claims"] else ""
        fresh_claim_id = runs[0]["claims"][0] if runs[0]["claims"] else ""
        reused_claim = manager.claim(run_ids[1], reused_claim_id) if reused_claim_id else None
        fresh_claim = manager.claim(run_ids[0], fresh_claim_id) if fresh_claim_id else None
        capture_time = _capture_time(settings, str(reused_source.get("sha256", "")))
        reused_evidence = (reused_claim or {}).get("evidence", {})
        run_time = (reused_claim or {}).get("claim", {}).get("created_at", "")
        summary = manager.summary(manager.state(run_ids[1]))
        return _document(
            runs,
            settings=settings,
            extra={
                "fresh_source": fresh_source,
                "reused_source": reused_source,
                "fresh_claim_evidence": (fresh_claim or {}).get("evidence"),
                "reused_claim_evidence": reused_evidence,
                "capture_time": capture_time,
                "claim_cites_capture_time": bool(capture_time)
                and reused_evidence.get("captured_at") == capture_time,
                "claim_cites_run_time": bool(run_time)
                and reused_evidence.get("captured_at") == run_time,
                "summary": summary.model_dump(mode="json"),
            },
        )
    finally:
        manager.close()


def _scene_disabled(workdir: Path) -> Mapping[str, Any]:
    """The switch off: two runs, two fetches, and the index still written."""
    settings = _settings(workdir, enabled=False)
    runs = _run_twice(settings, urls=[PAGE_URL])
    return _document(runs, settings=settings)


_SCENARIOS: Final[dict[str, Callable[[Path], Mapping[str, Any]]]] = {
    "reuse": _scene_reuse,
    "expired": _scene_expired,
    "fresh": _scene_fresh,
    "error": _scene_error,
    "normalise": _scene_normalise,
    "corrupt": _scene_corrupt,
    "prune": _scene_prune,
    "evidence": _scene_evidence,
    "disabled": _scene_disabled,
}

__all__ = ["PAGE_TEXT", "PAGE_URL", "QUESTION", "run_cache"]
