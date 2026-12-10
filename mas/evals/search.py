"""The ``search`` eval suite: the provider chain, offline, against saved pages.

Every case runs the real phase-18 code — the chain, the three parsers, the
gather node and the run-state recorder — with an ``httpx.MockTransport``
standing in for the network. The fixtures are real saved pages under
``mas/evals/fixtures/search``; the challenge pages are the engines' own anomaly
and captcha responses, not descriptions of them.

The seven cases are the phase's acceptance properties:

* DuckDuckGo's saved results page parses to hits and is served by
  ``duckduckgo-html`` with no rotation;
* a challenge rotates to lite, then to Mojeek, with three recorded attempts and
  one result set;
* Mojeek's saved page parses to the same :class:`SearchHit` shape;
* all three blocked is ``search_unavailable`` with the three reasons, not an
  empty success;
* a valid zero-result page is ``no_results``, not unavailable;
* the run state carries the per-query provider, attempt counts and per-provider
  totals;
* no provider is tried twice in one chain pass.

Case spec keys:

* ``scenario`` — which case below to run (required);
* ``question`` — the run-level cases' question, when they need one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import httpx

from mas.contracts import digest, utc_now
from mas.evals.runtime import ScriptedProvider, ScriptedStep
from mas.runtime.engine import RunStore
from mas.runtime.research import (
    EXTERNAL_PERMISSIONS,
    GatherNode,
    PlanNode,
    research_context,
)
from mas.runtime.searching import SearchUnavailableError, record_search
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor, SupervisorError
from mas.tools import Registry, Tool
from mas.tools.fetch import FetchInput, FetchResult
from mas.tools.provider_health import HEALTH_FILE, ProviderHealthStore
from mas.tools.search import (
    PROVIDER_CHAIN,
    SearchAttempt,
    SearchHit,
    SearchInput,
    SearchOutcome,
    parse_mojeek,
    run_search_chain,
)
from mas.trace import TraceStore

FIXTURES: Final = Path(__file__).parent / "fixtures" / "search"
HTTP_OK: Final = 200
HTTP_FORBIDDEN: Final = 403
HTTP_CHALLENGE: Final = 202
QUERY: Final = "US battery electric vehicle sales 2024"
SHAPED_QUESTION: Final = "How did US electric vehicle sales change in 2024?"
SHAPED_QUERY: Final = "US electric vehicle sales change 2024"
OVER_LONG_PLAN: Final = (
    "How did US electric vehicle sales change in 2024 and what drove the growth in that market?"
)


class _Ctx:
    """The one method :func:`record_search` needs, with the events kept."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def emit(self, kind: str, payload: dict[str, object]) -> None:
        self.events.append({"kind": kind, "payload": payload})


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _transport(
    *,
    html: str,
    lite: str,
    mojeek: str,
    statuses: Mapping[str, int] | None = None,
) -> httpx.MockTransport:
    """A transport that serves one fixture per provider and query."""
    statuses = statuses or {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            name = html
        elif request.url.host == "lite.duckduckgo.com":
            name = lite
        elif request.url.host == "www.mojeek.com":
            name = mojeek
        else:  # pragma: no cover - the chain only names these three
            return httpx.Response(599)
        if name == "http_403":
            return httpx.Response(HTTP_FORBIDDEN, text="403 - Forbidden")
        return httpx.Response(
            statuses.get(name, HTTP_OK), text=_fixture(name), headers={"content-type": "text/html"}
        )

    return httpx.MockTransport(handler)


def _document(outcome: SearchOutcome, **extra: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "state": outcome.state,
        "provider": outcome.provider,
        "count": len(outcome.results),
        "results": [hit.model_dump(mode="json") for hit in outcome.results],
        "urls": [hit.url for hit in outcome.results],
        "titles": [hit.title for hit in outcome.results],
        "rotated": outcome.rotated,
        "status": outcome.status,
        "attempts": [attempt.model_dump(mode="json") for attempt in outcome.attempts],
        "attempt_count": len(outcome.attempts),
        "attempt_providers": [attempt.provider for attempt in outcome.attempts],
        "attempt_states": [attempt.state for attempt in outcome.attempts],
        "reasons": [
            f"{attempt.provider}: {attempt.detail or attempt.state}"
            for attempt in outcome.attempts
        ],
    }
    document.update(extra)
    return document



class _StepClock:
    """A clock the health cases move by hand: a cooldown is the only thing it times."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _health_store(
    workdir: Path, clock: _StepClock, *, cooldown_s: float = 600.0
) -> ProviderHealthStore:
    settings = _settings(workdir)
    return ProviderHealthStore(
        settings.state_dir / HEALTH_FILE, cooldown_s=cooldown_s, clock=clock
    )


def _pass_document(outcome: SearchOutcome) -> dict[str, Any]:
    return {
        "provider": outcome.provider,
        "state": outcome.state,
        "attempt_providers": [attempt.provider for attempt in outcome.attempts],
        "attempt_states": [attempt.state for attempt in outcome.attempts],
        "deferred": [item.provider for item in outcome.deferred],
        "deferral_reasons": [item.reason for item in outcome.deferred],
    }


def _health_file(workdir: Path) -> dict[str, Any]:
    path = _settings(workdir).state_dir / HEALTH_FILE
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def _health_deferred_case(workdir: Path) -> Mapping[str, Any]:
    """A challenge this run moves that provider to the back of the next run's chain."""
    clock = _StepClock()
    store = _health_store(workdir, clock)
    transport = _transport(
        html="duckduckgo_html_challenge.html",
        lite="duckduckgo_lite_results.html",
        mojeek="mojeek_results.html",
    )
    first = run_search_chain(QUERY, transport=transport, health=store)
    clock.now += 60
    second = run_search_chain(QUERY, transport=transport, health=store)
    payload = _health_file(workdir)
    return {
        "first": _pass_document(first),
        "second": _pass_document(second),
        "health_file": payload,
        "health_written": bool(payload),
        "streak": payload.get("providers", {})
        .get("duckduckgo-html", {})
        .get("consecutive_challenges"),
        "tmp_files": sorted(
            path.name for path in (_settings(workdir).state_dir).glob("*.tmp")
        ),
    }


def _health_cooldown_case(workdir: Path) -> Mapping[str, Any]:
    """Once the cooldown expires the provider is back in its own place."""
    clock = _StepClock()
    store = _health_store(workdir, clock, cooldown_s=600.0)
    transport = _transport(
        html="duckduckgo_html_challenge.html",
        lite="duckduckgo_lite_results.html",
        mojeek="mojeek_results.html",
    )
    run_search_chain(QUERY, transport=transport, health=store)
    during, deferred_during = store.order(PROVIDER_CHAIN)
    clock.now += 601
    after, deferred_after = store.order(PROVIDER_CHAIN)
    second = run_search_chain(QUERY, transport=transport, health=store)
    return {
        "during_order": [provider.name for provider in during],
        "during_deferred": [item.provider for item in deferred_during],
        "after_order": [provider.name for provider in after],
        "after_deferred": [item.provider for item in deferred_after],
        "second": _pass_document(second),
    }


def _health_single_healthy_case(workdir: Path) -> Mapping[str, Any]:
    """Two cooling providers do not stop the one healthy provider serving."""
    clock = _StepClock()
    store = _health_store(workdir, clock)
    store.record(
        [
            SearchAttempt(provider="duckduckgo-html", state="challenged"),
            SearchAttempt(provider="duckduckgo-lite", state="challenged"),
        ]
    )
    outcome = run_search_chain(
        QUERY,
        transport=_transport(
            html="duckduckgo_html_results.html",
            lite="duckduckgo_lite_results.html",
            mojeek="mojeek_results.html",
        ),
        health=store,
    )
    return _pass_document(outcome)


def _health_corrupt_case(workdir: Path) -> Mapping[str, Any]:
    """A corrupt file is no memory: the phase-18 order, and the search still runs."""
    path = _settings(workdir).state_dir / HEALTH_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json at all", encoding="utf-8")
    clock = _StepClock()
    store = _health_store(workdir, clock)
    outcome = run_search_chain(
        QUERY,
        transport=_transport(
            html="duckduckgo_html_challenge.html",
            lite="duckduckgo_lite_results.html",
            mojeek="mojeek_results.html",
        ),
        health=store,
    )
    return _pass_document(outcome)


def _health_event_case(workdir: Path) -> Mapping[str, Any]:
    """The run state and the trace say which provider was moved and why."""
    clock = _StepClock()
    store = _health_store(workdir, clock)
    store.record([SearchAttempt(provider="mojeek", state="challenged")])
    outcome = run_search_chain(
        QUERY,
        transport=_transport(
            html="duckduckgo_html_results.html",
            lite="duckduckgo_lite_results.html",
            mojeek="mojeek_results.html",
        ),
        health=store,
    )
    state = RunState.new(QUERY, run_id="run_health_eval")
    ctx = _Ctx()
    record_search(state, ctx, outcome)  # type: ignore[arg-type]
    return {
        "deferred": [item.provider for item in state.search.deferred],
        "passes": [item.passes for item in state.search.deferred],
        "line": state.search.line(),
        "events": [event["kind"] for event in ctx.events],
        "health_payload": next(
            (event["payload"] for event in ctx.events if event["kind"] == "search.health"),
            None,
        ),
    }


def run_search(  # noqa: C901, PLR0911, PLR0912 - one branch per scenario is clearest
    spec: Mapping[str, Any], workdir: Path
) -> Mapping[str, Any]:
    """Run one search eval case and return what was observed."""
    scenario = str(spec.get("scenario", ""))
    if scenario == "duckduckgo_served":
        outcome = run_search_chain(
            QUERY,
            transport=_transport(
                html="duckduckgo_html_results.html",
                lite="duckduckgo_lite_results.html",
                mojeek="mojeek_results.html",
            ),
        )
        return _document(outcome)
    if scenario == "challenge_rotation":
        outcome = run_search_chain(
            QUERY,
            transport=_transport(
                html="duckduckgo_html_challenge.html",
                lite="duckduckgo_lite_challenge.html",
                mojeek="mojeek_results.html",
            ),
        )
        return _document(outcome)
    if scenario == "mojeek_parse":
        hits = parse_mojeek(_fixture("mojeek_results.html"), limit=6)
        return {
            "count": len(hits),
            "hits": [hit.model_dump(mode="json") for hit in hits],
            "all_search_hits": all(isinstance(hit, SearchHit) for hit in hits),
            "all_absolute": all(hit.url.startswith(("http://", "https://")) for hit in hits),
            "all_titled": all(bool(hit.title) for hit in hits),
            "snippets": sum(1 for hit in hits if hit.snippet),
        }
    if scenario == "all_blocked":
        outcome = run_search_chain(
            QUERY,
            transport=_transport(
                html="duckduckgo_html_challenge.html",
                lite="duckduckgo_lite_challenge.html",
                mojeek="mojeek_challenge.html",
            ),
        )
        ctx = _Ctx()
        state = RunState.new(QUERY, run_id="run_search_eval")
        record_search(state, ctx, outcome)  # type: ignore[arg-type]
        return _document(
            outcome,
            search=state.search.model_dump(mode="json"),
            query_state=state.search.queries[0].state,
            events=[event["kind"] for event in ctx.events],
            unavailable_event=next(
                (event["payload"] for event in ctx.events if event["kind"] == "search.unavailable"),
                None,
            ),
        )
    if scenario == "empty_valid":
        outcome = run_search_chain(
            QUERY,
            transport=_transport(
                html="duckduckgo_html_no_results.html",
                lite="duckduckgo_lite_results.html",
                mojeek="mojeek_results.html",
            ),
        )
        return _document(outcome)
    if scenario == "run_state":
        return _run_state_case(workdir)
    if scenario == "no_same_provider_retry":
        outcome = run_search_chain(
            QUERY,
            transport=_transport(
                html="duckduckgo_html_challenge.html",
                lite="duckduckgo_lite_challenge.html",
                mojeek="mojeek_results.html",
            ),
        )
        providers = [attempt.provider for attempt in outcome.attempts]
        return _document(
            outcome,
            providers=providers,
            unique_providers=sorted(set(providers)),
            repeated=len(providers) != len(set(providers)),
        )
    if scenario == "gather_blocked":
        return _gather_blocked_case(workdir)
    if scenario == "plan_failure_shaped":
        return _plan_case(workdir, question=SHAPED_QUESTION, supervisor=_BrokenPlanner())
    if scenario == "plan_budget_shaped":
        return _plan_case(
            workdir,
            question=SHAPED_QUESTION,
            supervisor=_budget_planner(workdir),
        )
    if scenario == "shaped_retry":
        return _shaped_retry_case(workdir)
    if scenario == "health_deferred":
        return _health_deferred_case(workdir)
    if scenario == "health_cooldown":
        return _health_cooldown_case(workdir)
    if scenario == "health_single_healthy":
        return _health_single_healthy_case(workdir)
    if scenario == "health_corrupt":
        return _health_corrupt_case(workdir)
    if scenario == "health_event":
        return _health_event_case(workdir)
    raise ValueError(f"unknown search eval scenario {scenario!r}")


def _settings(
    workdir: Path, *, deadline_s: float = 600.0, provider: str = "stub"
) -> Settings:
    base = load_settings(environ={"MAS_PROVIDER": provider}, env_file=None)
    return base.model_copy(
        update={
            "provider": provider,
            "trace_dir": workdir / "traces",
            "ledger_dir": workdir / "ledger",
            "state_dir": workdir / "state",
            "build_dir": workdir / "builds",
            "budgets": base.budgets.model_copy(update={"run_deadline_s": deadline_s}),
            "breadth": base.breadth.model_copy(update={"enabled": False}),
        }
    )


def _page(url: str) -> FetchResult:
    text = f"# {url}\n\nThe page the scripted web served for {url}.\n"
    body = text.encode("utf-8")
    return FetchResult(
        url=url,
        final_url=url,
        status=HTTP_OK,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=hashlib.sha256(body).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=True,
        warnings=(),
        title="",
    )


def _registry(transport: httpx.BaseTransport) -> Registry:
    def search_tool(query: str, *, max_results: int = 6, timeout_s: float = 10.0) -> SearchOutcome:
        return run_search_chain(
            query, max_results=max_results, timeout_s=timeout_s, transport=transport
        )

    def fetch_tool(
        url: str,
        *,
        max_bytes: int = 5_000_000,
        timeout_s: float = 5.0,
        allow_private: bool = False,
    ) -> FetchResult:
        del max_bytes, timeout_s, allow_private
        return _page(url)

    registry = Registry(permissions=EXTERNAL_PERMISSIONS)
    registry.register(
        Tool(
            name="search",
            fn=search_tool,
            description="The real provider chain over saved pages.",
            input_model=SearchInput,
            effect="external",
            timeout_s=10.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=fetch_tool,
            description="The scripted web the gather node fetches from.",
            input_model=FetchInput,
            effect="external",
            timeout_s=10.0,
        )
    )
    return registry


def _run_state_case(workdir: Path) -> Mapping[str, Any]:
    """Two queries: DuckDuckGo serves the first, Mojeek serves the second."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            query = request.content.decode("utf-8").split("q=")[-1].replace("+", " ")
        else:
            query = request.url.params.get("q", "")
        if "second" in query:
            name = (
                "duckduckgo_html_challenge.html"
                if request.method == "POST" or request.url.host == "lite.duckduckgo.com"
                else "mojeek_results.html"
            )
        else:
            name = (
                "duckduckgo_html_results.html"
                if request.method == "POST"
                else "duckduckgo_lite_results.html"
            )
        return httpx.Response(HTTP_OK, text=_fixture(name))

    settings = _settings(workdir)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest("search eval"))
    state = RunState.new("search eval", run_id=run_id)
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=_registry(httpx.MockTransport(handler)),
        max_sources=12,
    )
    node = GatherNode()
    queries = ["first query battery share", "second query battery share"]
    try:
        node._search(state, ctx, queries)
        error = ""
    except SearchUnavailableError as exc:  # pragma: no cover - not this scenario
        error = str(exc)
    finally:
        store.close()
        trace.close()
    report = state.search
    return {
        "error": error,
        "search": report.model_dump(mode="json"),
        "query_providers": [record.provider for record in report.queries],
        "query_states": [record.state for record in report.queries],
        "query_attempt_counts": [len(record.attempts) for record in report.queries],
        "query_rotations": [record.rotated for record in report.queries],
        "provider_attempts": {item.provider: item.attempts for item in report.providers},
        "provider_served": {item.provider: item.served for item in report.providers},
        "served": report.served,
        "rotations": report.rotations,
        "unavailable": report.unavailable,
    }


def _gather_blocked_case(workdir: Path) -> Mapping[str, Any]:
    """The real gather node, every provider blocked, a budget too short to retry."""
    transport = _transport(
        html="duckduckgo_html_challenge.html",
        lite="duckduckgo_lite_challenge.html",
        mojeek="mojeek_challenge.html",
    )
    settings = _settings(workdir, deadline_s=1.0)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest("blocked search eval"))
    state = RunState.new("blocked search eval", run_id=run_id)
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=_registry(transport),
        max_sources=4,
    )
    error = ""
    try:
        asyncio.run(GatherNode().run(state, ctx))
    except SearchUnavailableError as exc:
        error = str(exc)
    finally:
        store.close()
        trace.close()
    return {
        "error": error,
        "status": state.status,
        "search": state.search.model_dump(mode="json"),
        "query_state": state.search.queries[0].state if state.search.queries else "",
        "blocked_line": state.search.blocked_line(),
        "empty_reason": state.search.empty_reason(),
        "sources": len(state.sources),
    }


class _BrokenPlanner:
    """A supervisor whose one call fails on auth, as a missing key does."""

    def call(self, *args: object, **kwargs: object) -> object:
        raise SupervisorError("classify", attempts=1, last_kind="auth", links_tried=["gateway"])

    def health(self) -> object:
        class _Health:
            calls = 1
            retries = 0

        return _Health()


def _budget_planner(workdir: Path) -> Supervisor:
    settings = _settings(workdir, provider="gateway")
    provider = ScriptedProvider(
        [
            ScriptedStep(
                match="turn a research question",
                payload={"queries": [OVER_LONG_PLAN, "US EV sales 2024"]},
            )
        ]
    )
    return Supervisor(settings, providers={"gateway": provider})


def _plan_case(workdir: Path, *, question: str, supervisor: object) -> Mapping[str, Any]:
    """Run the real plan node with a planner that fails or overruns the budget."""
    settings = _settings(workdir, provider="gateway")
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(question))
    state = RunState.new(question, run_id=run_id)
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=_registry(
            _transport(
                html="duckduckgo_html_results.html",
                lite="duckduckgo_lite_results.html",
                mojeek="mojeek_results.html",
            )
        ),
        supervisor=supervisor,  # type: ignore[arg-type]
    )
    try:
        result = asyncio.run(PlanNode().run(state, ctx))
        label = result.label
    finally:
        events = [event.kind for event in trace.read(run_id)]
        plan_events = [
            event.model_dump(mode="json")["payload"]
            for event in trace.read(run_id)
            if event.kind == "plan.queries"
        ]
        store.close()
        trace.close()
    return {
        "question": question,
        "plan_path": state.plan_path,
        "queries": state.queries,
        "query_count": len(state.queries),
        "label": label,
        "notes": state.notes,
        "events": events,
        "plan_event": plan_events[0] if plan_events else {},
        "budget": {"words": 7, "chars": 70},
    }


def _shaped_retry_case(workdir: Path) -> Mapping[str, Any]:
    """The planned long question is challenged; the shaped query serves it."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            query = request.content.decode("utf-8").split("q=")[-1].replace("+", " ")
        else:
            query = request.url.params.get("q", "")
        blocked = query != SHAPED_QUERY
        if blocked:
            name = "duckduckgo_html_challenge.html"
        elif request.method == "POST":
            name = "duckduckgo_html_results.html"
        elif request.url.host == "lite.duckduckgo.com":
            name = "duckduckgo_lite_results.html"
        else:
            name = "mojeek_results.html"
        text = _fixture(name)
        return httpx.Response(HTTP_CHALLENGE if blocked else HTTP_OK, text=text)

    settings = _settings(workdir, deadline_s=600.0)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(SHAPED_QUESTION))
    state = RunState.new(SHAPED_QUESTION, run_id=run_id)
    state.queries = [SHAPED_QUESTION]
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=_registry(httpx.MockTransport(handler)),
        max_sources=2,
    )
    error = ""
    try:
        asyncio.run(GatherNode().run(state, ctx))
    except SearchUnavailableError as exc:  # pragma: no cover - this case turns the dead end around
        error = str(exc)
    finally:
        events = [event.kind for event in trace.read(run_id)]
        store.close()
        trace.close()
    report = state.search
    return {
        "error": error,
        "plan_path": state.plan_path,
        "queries": [record.query for record in report.queries],
        "query_states": [record.state for record in report.queries],
        "query_providers": [record.provider for record in report.queries],
        "shaped_retry_recorded": [record.shaped_retry for record in report.queries],
        "shaped_retries": report.shaped_retries,
        "events": events,
        "chain_retried": "search.retry" in events,
        "shaped_retry_events": events.count("search.shaped_retry"),
        "sources": len(state.sources),
        "search_line": report.line(),
    }


__all__ = ["run_search"]
