"""The run's search record: per-query providers, attempts, retries and reasons.

The chain's own outcome is tested next to the parsers; these tests are about the
half the run owns — the ``search`` block on the state, the events that explain a
rotation, and the sentence an empty answer uses when the search was blocked
rather than empty.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from mas.agents.writer import write_answer
from mas.contracts import digest
from mas.runtime.engine import RunStore
from mas.runtime.research import EXTERNAL_PERMISSIONS, GatherNode, research_context
from mas.runtime.searching import SearchUnavailableError, record_search
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.tools import Registry, Tool
from mas.tools.search import SearchAttempt, SearchHit, SearchInput, SearchOutcome
from mas.trace import TraceStore


class _Ctx:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, kind: str, payload: dict[str, object]) -> None:
        self.events.append((kind, dict(payload)))


def _blocked(query: str) -> SearchOutcome:
    return SearchOutcome(
        query=query,
        provider="",
        results=(),
        state="search_unavailable",
        rotated=True,
        attempts=(
            SearchAttempt(provider="duckduckgo-html", state="challenged", detail="challenge"),
            SearchAttempt(provider="duckduckgo-lite", state="challenged", detail="challenge"),
            SearchAttempt(provider="mojeek", state="challenged", detail="captcha"),
        ),
    )


def _served(query: str, provider: str, *, previous: tuple[SearchAttempt, ...] = ()) -> SearchOutcome:
    return SearchOutcome(
        query=query,
        provider=provider,
        results=(SearchHit(title="t", url="https://example.test/a", snippet="s"),),
        state="ok",
        rotated=bool(previous),
        attempts=(
            *previous,
            SearchAttempt(provider=provider, state="ok", detail="1 result(s)"),
        ),
    )


def test_the_search_block_records_the_provider_attempts_and_events() -> None:
    state = RunState.new("q", run_id="run_test")
    ctx = _Ctx()
    outcome = _served(
        "q",
        "mojeek",
        previous=(
            SearchAttempt(provider="duckduckgo-html", state="challenged", detail="challenge"),
            SearchAttempt(provider="duckduckgo-lite", state="challenged", detail="challenge"),
        ),
    )
    record_search(state, ctx, outcome)  # type: ignore[arg-type]
    report = state.search
    assert len(report.queries) == 1
    assert report.queries[0].provider == "mojeek"
    assert report.queries[0].state == "ok"
    assert [attempt.provider for attempt in report.queries[0].attempts] == [
        "duckduckgo-html",
        "duckduckgo-lite",
        "mojeek",
    ]
    assert report.served == 1
    assert report.rotations == 1
    assert report.attempts == 3
    counts = {item.provider: item for item in report.providers}
    assert counts["duckduckgo-html"].failures == 1
    assert counts["mojeek"].served == 1
    kinds = [kind for kind, _ in ctx.events]
    assert kinds.count("search.fallback") == 2
    assert kinds.count("search.provider") == 1
    assert "search.unavailable" not in kinds


def test_a_chain_retry_merges_into_one_query_record() -> None:
    state = RunState.new("q", run_id="run_test")
    ctx = _Ctx()
    first = _blocked("q")
    record_search(state, ctx, first)  # type: ignore[arg-type]
    retried = _served(
        "q",
        "mojeek",
        previous=(
            SearchAttempt(provider="duckduckgo-html", state="challenged", detail="challenge"),
            SearchAttempt(provider="duckduckgo-lite", state="challenged", detail="challenge"),
        ),
    )
    record_search(state, ctx, retried, retry=True)  # type: ignore[arg-type]
    report = state.search
    assert len(report.queries) == 1
    assert report.queries[0].state == "ok"
    assert len(report.queries[0].attempts) == 6
    assert report.queries[0].retries == 1
    assert report.retries == 1
    assert report.served == 1
    assert report.unavailable == 0
    counts = {item.provider: item for item in report.providers}
    assert counts["duckduckgo-html"].attempts == 2
    assert counts["mojeek"].attempts == 2


def test_empty_reason_names_the_blocked_providers() -> None:
    state = RunState.new("q", run_id="run_test")
    blocks = [
        SearchAttempt(provider="duckduckgo-html", state="challenged", detail="challenge"),
        SearchAttempt(provider="duckduckgo-lite", state="challenged", detail="challenge"),
        SearchAttempt(provider="mojeek", state="challenged", detail="captcha"),
    ]
    record_search(  # type: ignore[arg-type]
        state,
        _Ctx(),
        SearchOutcome(
            query="q",
            provider="",
            state="search_unavailable",
            rotated=True,
            attempts=tuple(blocks),
        ),
    )
    reason = state.search.empty_reason()
    assert "the search was blocked" in reason
    assert "duckduckgo-html" in reason
    assert "mojeek" in reason
    assert "not a finding that the question has no answer" in reason


def test_empty_reason_for_a_genuine_zero_result_search() -> None:
    state = RunState.new("q", run_id="run_test")
    record_search(  # type: ignore[arg-type]
        state,
        _Ctx(),
        SearchOutcome(
            query="q",
            provider="duckduckgo-html",
            state="no_results",
            attempts=(SearchAttempt(provider="duckduckgo-html", state="no_results"),),
        ),
    )
    reason = state.search.empty_reason()
    assert "returned no results" in reason
    assert "blocked" not in reason
    assert state.search.line() == "1 query, 1 no result(s)"


def test_the_writer_uses_the_run_reason_for_an_empty_answer() -> None:
    answer = write_answer(  # type: ignore[arg-type]
        None, "q", [], [], empty_reason="the search was blocked; this is not a finding"
    )
    assert answer.text == ""
    assert answer.reason == "the search was blocked; this is not a finding"


# ---------------------------------------------------------------------------
# The shaped retry (phase 19)
# ---------------------------------------------------------------------------


def _settings(workdir: Path, *, deadline_s: float = 600.0) -> Settings:
    base = load_settings(environ={"MAS_PROVIDER": "stub"}, env_file=None)
    return base.model_copy(
        update={
            "provider": "stub",
            "trace_dir": workdir / "traces",
            "ledger_dir": workdir / "ledger",
            "state_dir": workdir / "state",
            "build_dir": workdir / "builds",
            "budgets": base.budgets.model_copy(update={"run_deadline_s": deadline_s}),
            "breadth": base.breadth.model_copy(update={"enabled": False}),
        }
    )


def _answer_registry(answer: Callable[[str], SearchOutcome]) -> Registry:
    def do_search(query: str, *, max_results: int = 6, timeout_s: float = 10.0) -> SearchOutcome:
        del max_results, timeout_s
        return answer(query)

    registry = Registry(permissions=EXTERNAL_PERMISSIONS)
    registry.register(
        Tool(
            name="search",
            fn=do_search,
            description="answers from the case's own script",
            input_model=SearchInput,
            effect="external",
            timeout_s=10.0,
        )
    )
    return registry


def _gather(
    tmp_path: Path,
    *,
    question: str,
    queries: list[str],
    answer: Callable[[str], SearchOutcome],
    deadline_s: float = 600.0,
) -> tuple[list[str], RunState, list[str], str]:
    """Run the real gather's search step and return what it did."""
    settings = _settings(tmp_path, deadline_s=deadline_s)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(question))
    state = RunState.new(question, run_id=run_id)
    state.queries = queries
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=_answer_registry(answer),
        max_sources=4,
    )
    error = ""
    urls: list[str] = []
    try:
        urls = GatherNode()._search(state, ctx, queries)
    except SearchUnavailableError as exc:
        error = str(exc)
    finally:
        kinds = [event.kind for event in trace.read(run_id)]
        store.close()
        trace.close()
    return urls, state, kinds, error


def test_a_blocked_plan_is_retried_once_in_its_shaped_form(tmp_path: Path) -> None:
    question = "How did US electric vehicle sales change in 2024?"
    shaped = "US electric vehicle sales change 2024"

    def answer(query: str) -> SearchOutcome:
        if query == question:
            return _blocked(query)
        if query == shaped:
            return _served(query, "duckduckgo-html")
        raise AssertionError(f"unexpected query {query!r}")

    urls, state, kinds, error = _gather(
        tmp_path, question=question, queries=[question], answer=answer
    )
    assert error == ""
    assert urls
    assert [record.query for record in state.search.queries] == [question, shaped]
    assert state.search.queries[0].state == "search_unavailable"
    assert state.search.queries[1].state == "ok"
    assert state.search.queries[1].shaped_retry is True
    assert state.search.shaped_retries == 1
    assert "search.shaped_retry" in kinds
    assert "search.shaped_retry.result" in kinds
    assert "search.retry" not in kinds
    assert "1 shaped retry" in state.search.line()
    assert any("shaped retry" in note for note in state.notes)


def test_the_shaped_retry_happens_at_most_once_per_run(tmp_path: Path) -> None:
    question = "How did US electric vehicle sales change in 2024?"
    shaped = "US electric vehicle sales change 2024"

    def answer(query: str) -> SearchOutcome:
        del query
        return _blocked(shaped)

    urls, state, kinds, error = _gather(
        tmp_path,
        question=question,
        queries=[question, "US EV sales 2024"],
        answer=answer,
    )
    assert urls == []
    assert "every search was unavailable" in error
    assert state.search.shaped_retries == 1
    assert kinds.count("search.shaped_retry") == 1
    assert state.search.retries == 1


def test_the_shaped_query_itself_gets_no_shaped_retry(tmp_path: Path) -> None:
    question = "How did US electric vehicle sales change in 2024?"
    shaped = "US electric vehicle sales change 2024"

    def answer(query: str) -> SearchOutcome:
        del query
        return _blocked(shaped)

    urls, state, kinds, error = _gather(
        tmp_path, question=question, queries=[shaped], answer=answer
    )
    assert urls == []
    assert "every search was unavailable" in error
    assert state.search.shaped_retries == 0
    assert "search.shaped_retry" not in kinds
    assert state.search.retries == 1


def test_a_short_budget_spends_no_shaped_retry(tmp_path: Path) -> None:
    question = "How did US electric vehicle sales change in 2024?"

    def answer(query: str) -> SearchOutcome:
        return _blocked(query)

    urls, state, kinds, error = _gather(
        tmp_path, question=question, queries=[question], answer=answer, deadline_s=1.0
    )
    assert urls == []
    assert "every search was unavailable" in error
    assert state.search.shaped_retries == 0
    assert "search.shaped_retry" not in kinds
