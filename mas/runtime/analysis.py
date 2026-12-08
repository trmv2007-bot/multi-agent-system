"""The per-source analysis record: analysed with a count, or unanalysed with a reason.

A captured page is a promise the run made to itself. Phase 12 broke it: the
breadth pass captured EIA 63904, the extract call hit the pass ceiling, and the
run's state kept only an ``extract_error`` string on a source nobody was
required to look at. The summary read as complete.

Every path that reads a captured source now passes through one of two
functions. :func:`mark_analysed` writes the claim count and emits
``source.analysed``; :func:`mark_unanalysed` writes the short reason, keeps the
exception text and emits ``source.unanalysed``. Both write the source on the run
state and the event on the trace, because the state is what the API and the CLI
read and the trace is what survives a process that dies mid-node.

The trace is also how a resumed run knows which pages an earlier attempt already
read: :func:`analysed_in_trace` reads the ``source.analysed`` events back. The
state row is only committed between nodes, so a kill inside extract leaves the
state saying every source is pending while the trace already holds the analyses
that finished. Re-reading those pages would spend the budget twice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from mas.runtime.engine import RunContext
    from mas.runtime.state import RunState, SourceRef
    from mas.trace import TraceStore


def mark_analysed(
    state: RunState,
    ctx: RunContext,
    source: SourceRef,
    *,
    claims: int,
    seconds: float = 0.0,
) -> None:
    """Record that one captured source has been read, and how much it said."""
    source.analysis = "analysed"
    source.analysis_claims = max(0, claims)
    source.analysis_reason = ""
    source.analysis_error = ""
    ctx.emit(
        "source.analysed",
        {
            "source_id": source.source_id,
            "url": source.url,
            "claims": max(0, claims),
            "seconds": round(max(0.0, seconds), 3),
        },
    )


def mark_unanalysed(
    state: RunState,
    ctx: RunContext,
    source: SourceRef,
    *,
    reason: str,
    detail: str = "",
) -> None:
    """Record that one captured source will not be read in this run, and why."""
    source.analysis = "unanalysed"
    source.analysis_claims = 0
    source.analysis_reason = reason or "error"
    source.analysis_error = detail
    ctx.emit(
        "source.unanalysed",
        {
            "source_id": source.source_id,
            "url": source.url,
            "reason": source.analysis_reason,
            "detail": detail,
        },
    )


def analysed_in_trace(trace: TraceStore, run_id: str) -> dict[str, int]:
    """Each source an earlier attempt of this run already analysed, and its count.

    The last ``source.analysed`` event for a source wins, so a trace that also
    holds an older failure reads the analysis that actually finished. An event
    written by a later attempt for a source that was later marked unanalysed is
    not possible: a source is marked exactly once per attempt, and the latest
    word is the one the state shows.
    """
    found: dict[str, int] = {}
    for event in trace.read(run_id):
        if event.kind != "source.analysed":
            continue
        payload = event.payload
        source_id = str(getattr(payload, "source_id", "") or "")
        if not source_id:
            continue
        found[source_id] = int(getattr(payload, "claims", 0) or 0)
    return found


__all__ = ["analysed_in_trace", "mark_analysed", "mark_unanalysed"]
