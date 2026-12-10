"""The run's search record: per-query providers, attempts, retries and reasons.

The chain's own outcome is tested next to the parsers; these tests are about the
half the run owns — the ``search`` block on the state, the events that explain a
rotation, and the sentence an empty answer uses when the search was blocked
rather than empty.
"""

from __future__ import annotations

from typing import Any

from mas.agents.writer import write_answer
from mas.runtime.searching import record_search
from mas.runtime.state import RunState
from mas.tools.search import SearchAttempt, SearchHit, SearchOutcome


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
