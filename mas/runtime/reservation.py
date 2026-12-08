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
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from mas.ledger.snapshots import SnapshotError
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
    "AnalysisReservation",
    "analysis_failure_reason",
    "analysis_reservation",
    "pending_sources",
    "per_source_reserve_s",
    "source_analysis_budget_s",
]
