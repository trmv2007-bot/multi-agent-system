"""Record one search chain's outcome in the run state and the trace.

The gather and breadth nodes both search, and a person reading either run needs
the same three facts: which provider served the query, what each provider it
fell through said, and whether a chain retry happened. This module is the one
place those facts are written, so the two nodes cannot drift into different
event shapes.

The state is the durable record; the events are the ordered one. Both are
written from the same :class:`~mas.tools.search.SearchOutcome`, and a retry is
the same query by construction: it appends attempts to the existing record
instead of inventing a second query.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from mas.runtime.state import SearchQueryRecord
from mas.tools.search import SearchOutcome

if TYPE_CHECKING:  # pragma: no cover - typing only, the run context is concrete
    from mas.runtime.engine import RunContext
    from mas.runtime.state import RunState

SEARCH_RETRY_BACKOFF_S: Final = 1.0
"""The whole-chain retry waits this long before trying the providers again."""


class SearchUnavailableError(RuntimeError):
    """Every provider refused or failed for every query.

    The engine reads ``error_kind`` for ``run.failed.kind``, so the dashboard
    can say "the search was blocked" rather than showing a bare class name.
    """

    error_kind = "search_unavailable"


def record_search(
    state: RunState,
    ctx: RunContext,
    outcome: SearchOutcome,
    *,
    retry: bool = False,
    shaped_retry: bool = False,
) -> SearchQueryRecord:
    """Fold ``outcome`` into ``state.search`` and emit its events."""
    record = state.search.record(outcome, retry=retry, shaped_retry=shaped_retry)
    for previous, current in zip(outcome.attempts, outcome.attempts[1:]):
        if previous.provider == current.provider:
            continue
        ctx.emit(
            "search.fallback",
            {
                "query": outcome.query,
                "from_provider": previous.provider,
                "to_provider": current.provider,
                "reason": previous.state,
                "detail": previous.detail,
            },
        )
    ctx.emit(
        "search.provider",
        {
            "query": outcome.query,
            "provider": outcome.provider,
            "state": outcome.state,
            "results": len(outcome.results),
            "rotated": outcome.rotated,
            "attempts": [attempt.model_dump(mode="json") for attempt in outcome.attempts],
        },
    )
    if outcome.state == "search_unavailable":
        ctx.emit(
            "search.unavailable",
            {
                "query": outcome.query,
                "providers": [attempt.provider for attempt in outcome.attempts],
                "reasons": [
                    f"{attempt.provider}: {attempt.detail or attempt.state}"
                    for attempt in outcome.attempts
                ],
            },
        )
    if outcome.deferred:
        ctx.emit(
            "search.health",
            {
                "query": outcome.query,
                "deferred": [item.provider for item in outcome.deferred],
                "reasons": [item.reason for item in outcome.deferred],
                "tried": [attempt.provider for attempt in outcome.attempts],
            },
        )
    if shaped_retry:
        ctx.emit(
            "search.shaped_retry.result",
            {
                "query": outcome.query,
                "provider": outcome.provider,
                "state": outcome.state,
                "results": len(outcome.results),
            },
        )
    return record


def record_shaped_substitution(
    ctx: RunContext, *, query: str, shaped_query: str, reason: str
) -> None:
    """Say that a claim-built plan's shaped form is what the chain receives.

    The same ``search.shaped_retry`` event phase 19's gather node emits, with
    the same fields, so one reader rule covers both: ``query`` is the text the
    plan asked for, ``shaped_query`` is what the chain was given, and
    ``reasons`` says why they differ. Breadth never sends the over-budget form,
    so the attempt lists are empty and the reason is the budget, not a provider:
    a blocked query and a query that would have been blocked are different
    facts, and both are recorded in the same place.
    """
    ctx.emit(
        "search.shaped_retry",
        {
            "query": query,
            "shaped_query": shaped_query,
            "backoff_s": 0.0,
            "providers": [],
            "reasons": [reason],
        },
    )


def record_search_shaped_retry(
    ctx: RunContext, outcome: SearchOutcome, *, shaped_query: str, backoff_s: float
) -> None:
    """Say that the blocked planned query is being retried in its shaped form.

    The event names both queries, because the point of the retry is the shape
    change: a reader has to see that the run did not send the same sentence a
    second time and call it a retry.
    """
    ctx.emit(
        "search.shaped_retry",
        {
            "query": outcome.query,
            "shaped_query": shaped_query,
            "backoff_s": backoff_s,
            "providers": [attempt.provider for attempt in outcome.attempts],
            "reasons": [
                f"{attempt.provider}: {attempt.detail or attempt.state}"
                for attempt in outcome.attempts
            ],
        },
    )


def record_search_retry(ctx: RunContext, outcome: SearchOutcome, *, backoff_s: float) -> None:
    """Say that the whole chain is being tried once more, and why."""
    ctx.emit(
        "search.retry",
        {
            "query": outcome.query,
            "backoff_s": backoff_s,
            "providers": [attempt.provider for attempt in outcome.attempts],
            "reasons": [
                f"{attempt.provider}: {attempt.detail or attempt.state}"
                for attempt in outcome.attempts
            ],
        },
    )


__all__ = [
    "SEARCH_RETRY_BACKOFF_S",
    "SearchUnavailableError",
    "record_search",
    "record_search_retry",
    "record_search_shaped_retry",
    "record_shaped_substitution",
]
