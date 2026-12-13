"""The analysis reservation: a captured page keeps its share of the run.

Phase 12's informative live run captured EIA 63904 during breadth and then the
extract call hit the pass ceiling. The page was in the snapshot store, no claim
was written, and the run's summary looked complete — a captured page nobody
analyses is worse than a page never fetched, because the run cannot be told
apart from one that read it. This module is the one rule that prevents it,
shared by gather and breadth::

    share    = min(configured_floor, run_deadline / max_sources)
    required = (pending + incoming) * share

``pending`` counts the captured sources whose analysis has not finished; the
page a fetch is about to add is ``incoming`` (0 or 1). A fetch starts only when
``remaining_s > required``: every page already captured keeps its share, and the
page about to be captured keeps its own before any bytes are asked for. The
share is a *whole page's* cost, fetch included.

The floor is one attempt's worth of time. The configured default is 90 s, the
run's per-attempt timeout: the live phase-12 extract spent exactly 90 s on a
timed-out attempt before its 45 s retry, so a smaller floor would not have
protected the page. It is capped at an equal share of the run's own deadline
(``run_deadline / max_sources``) so a deliberately short run is not made
unusable: a 60 s run that planned four pages reserves 15 s per page and fetches
the three it can still read, instead of fetching nothing. The attempt timeout
still clamps each individual call to what is left.

The breadth pass's own 45 s ceiling is not a second clock beside this one. The
pass may spend ``min(breadth_max_seconds, remaining - pending * share)`` on
retrieval, and a page it captures is analysed on its own ``share`` rather than
on the ceiling. A pass that cannot give a new page one whole share does not
fetch it at all.

Nothing here changes the run's outcome string. A run with an unanalysed source
is still a succeeded run; ``RunState.partial`` and the source's own record say
so, and the summary line reports it.

**Phase 29 adds the writer's slice.** The page share protects a capture from the
pages after it; the writer needs the same protection from every phase before it,
because the one failure that leaves no answer at all is the write. The slice is
``min(configured_floor, run_deadline / 3, what_is_left / 2)``, taken by the
first pre-write phase that runs: 180 s by default, which is the answer call and
one repair attempt at the run's per-attempt timeout. A short run is scaled down
instead of over-promising, and the writer is not asked to work inside 2.5 s.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from mas.ledger.snapshots import SnapshotError
from mas.runtime.state import WriteReservation
from mas.supervisor import RunBudget, SupervisorError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from mas.runtime.engine import RunContext
    from mas.runtime.state import RunState, SourceRef

REASON_DEADLINE: Final = "deadline"
"""The budget the analysis was given ran out before it could finish."""

MIN_SHARE_S: Final = 1.0
"""A floor for the floor: no share is ever zero, so one call always has a budget."""

_REASON_WINDOW_S: Final = 1.0
"""How close to the deadline a timeout is called a deadline rather than a timeout."""


@dataclass(frozen=True)
class AnalysisReservation:
    """What the run has already promised to the pages it captured."""

    per_source_s: float
    pending: int = 0
    incoming: int = 0

    @property
    def sources(self) -> int:
        """Every source the reservation covers, captured and about to be."""
        return self.pending + self.incoming

    @property
    def required_s(self) -> float:
        """What must be left before the contemplated fetch may start."""
        return self.sources * self.per_source_s

    def fits(self, remaining_s: float) -> bool:
        """True when the remaining budget covers every share it must cover."""
        return remaining_s > self.required_s

    def describe(self, remaining_s: float) -> str:
        """The arithmetic in one clause, for a note or a trace line."""
        return (
            f"{self.pending}+{self.incoming} source(s) x {self.per_source_s:.0f}s "
            f"= {self.required_s:.0f}s reserved, {remaining_s:.0f}s left"
        )


def pending_sources(state: RunState) -> list[SourceRef]:
    """Captured sources whose analysis has not finished.

    A source that failed to fetch is not here: there is nothing to analyse. A
    source already recorded unanalysed is not here either: its share can no
    longer be spent on it in this run, and pretending otherwise would reserve
    the budget twice.
    """
    return [source for source in state.sources if source.ok and source.analysis == "pending"]


def per_source_reserve_s(ctx: RunContext) -> float:
    """The floor one source's analysis is guaranteed in this run.

    The configured floor (one attempt, by default) capped at an equal share of
    the run's deadline over the pages it planned to read. The cap is what keeps
    a short run useful without letting it over-fetch.
    """
    planned = max(1, ctx.max_sources)
    equal_share = ctx.budget.deadline_s / planned
    return max(MIN_SHARE_S, min(ctx.settings.analysis.reserve_per_source_s, equal_share))


def analysis_reservation(
    ctx: RunContext, state: RunState, *, incoming: int = 0
) -> AnalysisReservation:
    """The reservation for the run as it stands, plus ``incoming`` new pages."""
    return AnalysisReservation(
        per_source_s=per_source_reserve_s(ctx),
        pending=len(pending_sources(state)),
        incoming=incoming,
    )


def source_analysis_budget_s(ctx: RunContext) -> float:
    """The wall clock one captured page's analysis may use, on its own share.

    The pass ceiling does not apply: the page's reservation does. The run's
    remaining budget is still an outer bound and is the only thing that can
    make this smaller than the reserved share.
    """
    return max(0.0, min(ctx.budget.remaining_s(), per_source_reserve_s(ctx)))


WRITE_RESERVE_MAX_SHARE: Final = 3.0
"""The writer's slice is never more than a third of the run's own deadline."""

WRITE_RESERVE_DIVISOR: Final = 2.0
"""Nor more than half of what is left when the hold is taken."""


class WriteReservationMissed(RuntimeError):
    """The writer started with less than the run held for it, so it never wrote.

    This is the named failure phase 29 adds for round 4's Q1 shape: the write
    node begins with 2.5 s because a call overran, and instead of a 2.5 s attempt
    the run says the reservation could not be met. ``error_kind`` is what the
    engine writes as ``run.failed.kind``.
    """

    error_kind: Final = "write_reservation_unmet"

    def __init__(self, *, reserved_s: float, remaining_s: float) -> None:
        super().__init__(
            "the write reservation could not be met: "
            f"{remaining_s:.1f}s left of the {reserved_s:.1f}s the run held for the writer"
        )
        self.reserved_s = reserved_s
        self.remaining_s = remaining_s


def write_reserve_s(ctx: RunContext) -> float:
    """The slice the writer is guaranteed when it starts, in seconds.

    The configured floor is one answer attempt plus one repair attempt at the
    per-attempt timeout: 180 s at the defaults, and round 4's Q1 answer took
    82 s before its repair was left 2.5 s. Two caps keep a short run usable: a
    third of the run's deadline, and half of what is left when the hold is
    taken, so the phases before the write always keep a workable share.
    """
    return max(
        0.0,
        min(
            ctx.settings.budgets.write_reserve_s,
            ctx.budget.deadline_s / WRITE_RESERVE_MAX_SHARE,
            ctx.budget.gross_remaining_s() / WRITE_RESERVE_DIVISOR,
        ),
    )


def hold_write_reserve(ctx: RunContext, state: RunState) -> float:
    """Take the writer's slice out of the clock the earlier phases may spend.

    Idempotent: the first pre-write node that runs takes the hold, and a later
    one on a resumed run leaves it as it is. The state carries the record the
    report reads; with nothing to hold, no record is written.
    """
    if ctx.budget.held_s > 0:
        return ctx.budget.held_s
    held = ctx.budget.hold(write_reserve_s(ctx))
    if held <= 0:
        return 0.0
    state.write_reservation = WriteReservation(
        reserved_s=held,
        deadline_s=ctx.budget.deadline_s,
        earlier_budget_s=max(0.0, ctx.budget.deadline_s - held),
        taken_at_s=ctx.budget.elapsed_s(),
    )
    return held


def release_write_reserve(ctx: RunContext, state: RunState, *, required: bool = True) -> float:
    """Release the slice to the writer, or fail before any write call is made.

    A run that reaches the write with less than the slice it held has been
    overrun by a call that outlived its own timeout. Writing inside what is left
    is what round 4 did with 2.5 s; the named failure is the honest alternative.
    ``required`` is false when the writer will make no model call (no supported
    claim): there is no attempt to protect, so the slice is released and the
    run keeps the empty answer it would have produced anyway.
    """
    held = ctx.budget.held_s
    gross = ctx.budget.gross_remaining_s()
    record = state.write_reservation
    if required and held > 0 and gross < held:
        if record is not None:
            record.met = False
            record.remaining_s = gross
        raise WriteReservationMissed(reserved_s=held, remaining_s=gross)
    released = ctx.budget.release_hold()
    if record is not None:
        record.released_s = released
        record.released_at_s = ctx.budget.elapsed_s()
        record.remaining_s = gross
    return released


def analysis_failure_reason(exc: BaseException, budget: RunBudget | None) -> str:
    """The short word a person reads for why a source was not analysed.

    ``deadline`` is a supervisor timeout that ran out of the budget it was
    given; ``timeout`` is one link timing out while the run still had room; the
    other supervisor kinds are used as they are. A failed snapshot read or
    ledger write is named by what failed, never as a model problem. ``budget``
    is the budget the failed call ran under, which inside a breadth pass is the
    page's own share rather than the run's.
    """
    if isinstance(exc, SupervisorError):
        if budget is not None and budget.remaining_s() <= _REASON_WINDOW_S:
            return REASON_DEADLINE
        if exc.last_kind == "timeout":
            return "timeout"
        return exc.last_kind or "provider"
    if isinstance(exc, (OSError, SnapshotError)):
        return "snapshot"
    return "error"


__all__ = [
    "MIN_SHARE_S",
    "REASON_DEADLINE",
    "WRITE_RESERVE_DIVISOR",
    "WRITE_RESERVE_MAX_SHARE",
    "AnalysisReservation",
    "WriteReservationMissed",
    "analysis_failure_reason",
    "analysis_reservation",
    "hold_write_reserve",
    "pending_sources",
    "per_source_reserve_s",
    "release_write_reserve",
    "source_analysis_budget_s",
    "write_reserve_s",
]
