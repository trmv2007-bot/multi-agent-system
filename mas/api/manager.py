"""The one process that serves the API and runs runs on a small worker pool.

Role model: a browser asks for a run, the API answers immediately with a run id,
and a worker thread executes the run in the background. The run writes the same
trace and ledger the CLI writes, so a run started from the API and a run started
from ``python -m mas.runtime.cli`` are indistinguishable afterwards.

Why two workers and a queue of two (phase 39 changed this from one worker):

* Rishi queued two runs and one sat waiting while the other did all the work.
  Two workers is what the dashboard and ``/health`` had been promising;
* a research run is CPU-light but model-heavy, so the limit that matters is the
  gateway and the person's budget. Two runs at once is two model calls in
  flight, which is what the extract phase already does inside one run, and the
  per-run :class:`~mas.supervisor.RunBudget` (deadline, attempts, breaker set)
  is built per run, so one run starving the clock cannot starve the other;
* the shared layer was checked before the second worker was added:
  :class:`~mas.runtime.engine.RunStore` is one SQLite connection per process
  (WAL, ``synchronous=FULL``) with a lock around every statement, so a second
  writer thread queues behind the first instead of interleaving;
  :class:`~mas.trace.TraceStore` holds one OS-locked writer per run, so two
  runs cannot write each other's events; the capture indexes the runs share
  (``sources.jsonl`` and ``cache.jsonl``) are appended under a process-wide
  per-file lock (``mas.jsonl``); and ``provider_health.json`` is written
  atomically with last-writer-wins, which its own docstring already states.

The manager is also the honest place to recover from a killed process. A run
whose SQLite row says ``running`` but whose trace writer lock is not held is not
running: nothing is writing its events, and it will never reach a terminal state
on its own. On startup it is marked ``interrupted`` so ``GET /runs`` does not
lie, and it is then resumable. Resume stays an explicit action - the dashboard
button, ``mas run --resume`` or ``POST /runs/{id}/resume`` - because restarting
a run the person stopped watching would spend budget they did not ask for.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from mas import __version__
from mas.api.errors import (
    ApiError,
    BuildFileNotFoundError,
    BuildFileNotTextError,
    BuildFileTooLargeError,
    BuildPathRefusedError,
    BuildWorkspaceMissingError,
    ChallengeUnavailableError,
    ManagerClosedError,
    QueueFullError,
    RunActiveError,
    RunFinishedError,
    SnapshotDamagedError,
    SnapshotMissingError,
    SourceNotCapturedError,
    UnknownCaptureError,
    UnknownClaimError,
    UnknownRunError,
    UnknownSourceError,
)
from mas.api.sse import event_stream
from mas.contracts import age_words, digest, utc_now
from mas.ledger.cache import parse_ts
from mas.ledger.models import Claim, ClaimRecord
from mas.ledger.snapshots import (
    SnapshotCorruptError,
    SnapshotMeta,
    SnapshotNotFoundError,
    SnapshotStore,
)
from mas.ledger.store import LedgerError, LedgerStore, VerdictFn
from mas.runtime.build import (
    BUILD_MODE,
    BuildPathError,
    build_graph,
    build_workspace,
    resolve_workspace_file,
)
from mas.runtime.computer import (
    COMPUTER_MODE,
    COMPUTER_NOT_ALLOWED_MESSAGE,
    COMPUTER_NOT_RESUMABLE_MESSAGE,
    DECIDE_ROLE,
    computer_graph,
)
from mas.runtime.engine import Graph, RunFailed, RunNotResumableError, RunStore, SavedRun
from mas.runtime.engine import RunNotFoundError as StateNotFoundError
from mas.runtime.export import ExportDocument, ExportError, document_for
from mas.runtime.inheritance import FollowUpError, resolve_follow_up
from mas.runtime.research import DEEP_MODE, DEFAULT_MAX_SOURCES, deep_report, research_graph
from mas.runtime.saved import SavedAnswerError, save_run, unsave_run
from mas.runtime.state import TERMINAL_STATUSES, RunState, SourceRef, now_ts
from mas.settings import COMPUTER_DEFAULT_MAX_ACTIONS, COMPUTER_MAX_ACTIONS_CAP, Settings
from mas.supervisor import HealthReport, Supervisor
from mas.trace import RunNotFoundError as TraceNotFoundError
from mas.trace import TraceError, TraceStore

log = logging.getLogger("mas.api")

VERDICT_STATES: Final[tuple[str, ...]] = (
    "supported",
    "contradicted",
    "insufficient_evidence",
    "ambiguous",
    "unvalidated",
)
"""Every value a claim's *latest* state can take. ``unvalidated`` is not a verdict."""

DEFAULT_MAX_QUEUED: Final[int] = 2
DEFAULT_WORKERS: Final[int] = 2
"""How many runs execute at once. The queue holds waiting runs, not running ones."""

WRITER_RELEASE_S: Final[float] = 1.0
"""How long a resume waits for a run's just-finished writer to let go."""

WRITER_RELEASE_POLL_S: Final[float] = 0.02
TRACE_PAGE_LIMIT: Final[int] = 500
SOURCE_TEXT_PREVIEW_CHARS: Final[int] = 20_000
"""How much snapshot text ``GET /sources/{id}`` returns by default."""

CAPTURE_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.png$")
"""A capture is served only by a plain PNG name, never a path."""

WORKER_JOIN_S: Final[float] = 5.0
BUILD_FILE_MAX_BYTES: Final[int] = 1_000_000
"""The largest file ``GET /files/{path}`` serves as text. A page is far smaller."""

GraphFactory = Callable[..., Graph]
ValidatorFactory = Callable[[Settings, str], VerdictFn]


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class VerdictCounts(BaseModel):
    """Claims by their *latest* verdict, with absence counted explicitly."""

    model_config = ConfigDict(extra="forbid")

    supported: int = Field(default=0, ge=0)
    contradicted: int = Field(default=0, ge=0)
    insufficient_evidence: int = Field(default=0, ge=0)
    ambiguous: int = Field(default=0, ge=0)
    unvalidated: int = Field(default=0, ge=0)


class RunSummary(BaseModel):
    """One row of ``GET /runs``. Phase 5 renders this shape directly."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    question: str
    mode: str
    status: str
    phase: str
    created_at: str
    updated_at: str
    duration_ms: int = Field(ge=0)
    claims_total: int = Field(ge=0)
    verdicts: VerdictCounts
    sources_total: int = Field(ge=0)
    sources_failed: int = Field(ge=0)
    sources_captured: int = Field(default=0, ge=0)
    sources_analysed: int = Field(default=0, ge=0)
    sources_unanalysed: int = Field(default=0, ge=0)
    sources_unused: int = Field(default=0, ge=0)
    """Captures no claim was drawn from; they did not thin the answer (phase 31)."""
    analysis_line: str = ""
    """``3 captured, 2 analysed, 1 unused (deadline)`` (phase 13, phase 31)."""
    partial: bool = False
    """True when a captured source was not analysed; ``outcome`` stays compatible."""
    sources_reused: int = Field(default=0, ge=0)
    """Captured pages this run took from the cache instead of the network (phase 15)."""
    claims_extracted: int = Field(default=0, ge=0)
    """Claims this run extracted fresh (phase 16)."""
    claims_reused: int = Field(default=0, ge=0)
    """Claims this run read from an earlier extraction instead of the model."""
    extractions_retried: int = Field(default=0, ge=0)
    """Long documents whose zero-claim extraction got one stricter retry."""
    fresh: bool = False
    """True when the run bypassed the cache on purpose (``--fresh`` / ``fresh: true``)."""
    error: str | None = None
    conflicts: int = Field(default=0, ge=0)
    qualitative: dict[str, Any] = Field(default_factory=dict)
    """The pair judgment's counts and status; empty before phase 10's first pair."""
    breadth: dict[str, Any] = Field(default_factory=dict)
    """The wider search's counts and one-line summary; empty when it did not run."""
    completeness: dict[str, Any] = Field(default_factory=dict)
    """Sentence classes, corroboration and the answer's conclusion (phase 14)."""
    conclusion: str = ""
    """``resolved`` when every detected disagreement was presented in full, else
    ``unresolved``; empty when the run detected no disagreement."""
    outcome: str = ""
    """``succeeded (conflicted)`` when a run's answer had to present a disagreement."""
    follow_up_of: str = ""
    """The run this one follows up on, empty on every other run (phase 32)."""
    follow_up: dict[str, Any] = Field(default_factory=dict)
    """What the follow-up inherited and refused, with its one-line summary."""
    saved: bool = False
    """True when this answer has been named (phase 33); metadata only."""
    saved_title: str = ""
    """The name the person gave it, empty on a run that was never saved."""
    saved_at: str = ""
    """When it was first named, so a saved list can order by keeping."""
    resumes: int = Field(default=0, ge=0)
    """How many times this run was continued after it stopped (phase 39)."""


def _follow_up_summary(state: RunState) -> dict[str, Any]:
    report = state.follow_up
    if report is None:
        return {}
    return {**report.model_dump(mode="json"), "line": report.line()}


@dataclass(frozen=True)
class Submission:
    """What ``POST /runs`` returns: the id and the run's status right now."""

    run_id: str
    status: str


class QueueState(BaseModel):
    """The queue as ``/health`` publishes it.

    ``depth`` counts runs *waiting* for a worker; ``running`` counts the ones a
    worker has. Phase 39 added the last three fields: before it there was one
    worker, so ``active_run_id`` was the whole story. It is kept for a reader
    that asks for one run, and it is the oldest running run.
    """

    model_config = ConfigDict(extra="forbid")

    depth: int = Field(ge=0)
    max_queued: int = Field(ge=0)
    active_run_id: str | None = None
    workers: int = Field(default=1, ge=1)
    running: int = Field(default=0, ge=0)
    active_run_ids: list[str] = Field(default_factory=list)


class BreakerState(BaseModel):
    """One ``(provider, model)`` link's circuit breaker, safe to publish."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    state: str
    consecutive_failures: int = 0
    opens: int = 0
    skipped_open: int = 0


class SupervisorSnapshot(BaseModel):
    """The last run's supervisor counters. Counters only, never a credential."""

    model_config = ConfigDict(extra="forbid")

    calls: int = 0
    attempts: int = 0
    responses: int = 0
    retries: int = 0
    failures: int = 0
    repairs: int = 0
    skipped_open: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0


class Health(BaseModel):
    """``GET /health``: enough to answer "can this serve a run", and no more.

    Deliberately absent: the gateway key, its masked form, the base URL's
    credentials and any token. ``provider_configured`` is the one bit a caller
    needs and the one bit that is safe; ``provider`` names the route (``gateway``
    or ``stub``) so a page can say why a run is not spending a key.
    """

    model_config = ConfigDict(extra="forbid")

    status: str = "ok"
    version: str = __version__
    provider: str = "gateway"
    provider_configured: bool
    queue: QueueState
    breakers: list[BreakerState] = Field(default_factory=list)
    supervisor: SupervisorSnapshot = Field(default_factory=SupervisorSnapshot)


# ---------------------------------------------------------------------------
# The manager
# ---------------------------------------------------------------------------


def _ms_between(start: str, end: str) -> int:
    try:
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        second = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, int((second - first).total_seconds() * 1000))


def _extracted_ago(claim: Claim) -> str:
    """How long before now the claim's extraction ran, in words (phase 16)."""
    parsed = parse_ts(claim.extracted_at)
    if parsed is None:
        return ""
    return age_words((utc_now() - parsed).total_seconds())


def _breadth_summary(state: RunState) -> dict[str, Any]:
    report = state.breadth
    if report is None:
        return {}
    return {**report.model_dump(mode="json"), "line": report.line()}


def _completeness_summary(state: RunState) -> dict[str, Any]:
    """What the answer's sentences and figures amount to, in one block.

    Empty before phase 14 wrote a report, so an older run's summary is unchanged
    rather than carrying zeros that look like a measurement.
    """
    report = state.completeness
    if report is None:
        return {}
    return {
        "conclusion": report.conclusion or "",
        "cited": report.cited,
        "uncited": report.uncited,
        "conflict_sentences": report.conflict_sentences,
        "sentences": report.sentences,
        "single_source": list(report.single_source),
        "corroborated": list(report.corroborated),
        "conflicted": list(report.conflicted),
        "unresolved": [group.model_dump(mode="json") for group in report.unresolved],
        "period_flags": [flag.model_dump(mode="json") for flag in report.period_flags],
        "period_repairs": [record.model_dump(mode="json") for record in report.period_repairs],
        "period_repair_attempted": report.period_repair_attempted,
        "quantity_flags": [flag.model_dump(mode="json") for flag in report.quantity_flags],
        "appended": list(report.appended),
        "line": report.line,
    }


def _qualitative_summary(state: RunState) -> dict[str, Any]:
    report = state.qualitative
    if report is None:
        return {}
    return {
        "status": report.status,
        "candidates": report.candidates,
        "judged": report.judged,
        "leftovers": report.leftovers,
        "contradictions": report.contradictions,
    }


def _json(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


def _count_verdicts(records: list[ClaimRecord]) -> VerdictCounts:
    tally: dict[str, int] = {state: 0 for state in VERDICT_STATES}
    for record in records:
        state = record.state
        if state in tally:
            tally[state] += 1
    return VerdictCounts(**tally)


class _Job:
    """One queued run: the id its trace/state row already have, and its knobs."""

    __slots__ = (
        "allow_computer",
        "check_command",
        "fresh",
        "max_actions",
        "max_sources",
        "mode",
        "resume",
        "run_id",
    )

    def __init__(  # noqa: PLR0913 - one keyword per knob
        self,
        run_id: str,
        max_sources: int,
        *,
        mode: str = "research",
        check_command: str | None = None,
        allow_computer: bool = False,
        max_actions: int = COMPUTER_DEFAULT_MAX_ACTIONS,
        fresh: bool = False,
        resume: bool = False,
    ) -> None:
        self.run_id = run_id
        self.max_sources = max_sources
        self.mode = mode
        self.check_command = check_command
        self.allow_computer = allow_computer
        self.max_actions = max_actions
        self.fresh = fresh
        self.resume = resume


class RunManager:
    """A bounded queue, a worker pool, and the stores the API reads.

    Threading contract:

    * ``start()`` opens the stores and the workers; the stores are closed only
      after every worker has stopped, so a request never sees a closed
      connection.
    * every write is a short locked transaction inside :class:`RunStore`; a
      worker never holds the connection while a node runs or a model call is in
      flight, so a request can always read.
    * each run has its own budget, supervisor, ledger and trace writer, so two
      runs in flight cannot spend each other's clock or write each other's rows.
    * ``close()`` is safe to call twice and safe to call while a run is active:
      the workers are daemons, and if one does not stop within a few seconds the
      stores are left open rather than yanked from under it.
    """

    def __init__(  # noqa: PLR0913 - one keyword per seam a test can replace
        self,
        settings: Settings,
        *,
        graph_factory: GraphFactory | None = None,
        build_factory: GraphFactory | None = None,
        validator_factory: ValidatorFactory | None = None,
        max_queued: int = DEFAULT_MAX_QUEUED,
        workers: int = DEFAULT_WORKERS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_queued < 0:
            raise ValueError("max_queued must not be negative")
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self.settings = settings
        self.max_queued = max_queued
        self.workers = workers
        self._graph_factory = graph_factory
        self._build_factory = build_factory
        self._validator_factory = validator_factory
        self._clock = clock
        self._queue: queue.Queue[_Job | None] = queue.Queue()
        self._lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._depth = 0
        self._active: dict[int, str] = {}
        self._worker_threads: list[threading.Thread] = []
        self._trace: TraceStore | None = None
        self._store: RunStore | None = None
        self._started = False
        self._closed = False
        self._health: HealthReport | None = None
        # A challenge appends a version computed from what is on disk. Two
        # concurrent challenges would both read version N and both write N+1, so
        # they are serialised for the whole process. A run's ledger has one
        # writer during the run; this is the same rule after the run.
        self._challenge_lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Open the stores, retire stale runs, and start the workers."""
        with self._lifecycle:
            if self._started:
                return
            if self._closed:
                raise ManagerClosedError()
            trace = TraceStore(self.settings.trace_dir)
            try:
                store = RunStore(self.settings.state_dir)
            except BaseException:
                trace.close()
                raise
            self._trace = trace
            self._store = store
            try:
                self._interrupt_stale_runs()
            except Exception:  # pragma: no cover - a corrupt store must not stop the API
                log.exception("could not scan for interrupted runs")
            self._worker_threads = [
                threading.Thread(
                    target=self._work,
                    args=(index,),
                    name=f"mas-api-worker-{index + 1}",
                    daemon=True,
                )
                for index in range(self.workers)
            ]
            for worker in self._worker_threads:
                worker.start()
            self._started = True
            log.info(
                "mas-api started: trace=%s state=%s workers=%d max_queued=%d",
                self.settings.trace_dir,
                self.settings.state_dir,
                self.workers,
                self.max_queued,
            )

    def close(self) -> None:
        """Stop the workers and close the stores if they stopped in time."""
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
        for _ in self._worker_threads:
            self._queue.put(None)
        for worker in self._worker_threads:
            worker.join(timeout=WORKER_JOIN_S)
            if worker.is_alive():
                log.warning(
                    "mas-api worker %s did not stop within %.1fs; leaving its stores open",
                    worker.name,
                    WORKER_JOIN_S,
                )
                return
        trace, store = self._trace, self._store
        self._trace = None
        self._store = None
        if trace is not None:
            with suppress(Exception):
                trace.close()
        if store is not None:
            with suppress(Exception):
                store.close()

    # -- properties --------------------------------------------------------

    @property
    def trace(self) -> TraceStore:
        trace = self._trace
        if trace is None:
            raise ManagerClosedError()
        return trace

    @property
    def store(self) -> RunStore:
        store = self._store
        if store is None:
            raise ManagerClosedError()
        return store

    @property
    def queue_depth(self) -> int:
        with self._lock:
            return self._depth

    @property
    def active_run_ids(self) -> list[str]:
        """Every run a worker is executing right now, oldest start first."""
        with self._lock:
            return [self._active[index] for index in sorted(self._active)]

    @property
    def active_run_id(self) -> str | None:
        """The oldest running run, or ``None``.

        Kept for a reader that asks about one run (a test polling for its own,
        a person reading ``/health``). With two workers the list is the honest
        answer, and ``/health`` publishes both.
        """
        with self._lock:
            return self._active[min(self._active)] if self._active else None

    @property
    def running_count(self) -> int:
        with self._lock:
            return len(self._active)

    # -- submit / cancel ---------------------------------------------------

    def submit(  # noqa: PLR0913 - one keyword per knob
        self,
        question: str,
        *,
        mode: str = "research",
        brief: str | None = None,
        max_sources: int = DEFAULT_MAX_SOURCES,
        check_command: str | None = None,
        allow_computer: bool = False,
        max_actions: int = COMPUTER_DEFAULT_MAX_ACTIONS,
        fresh: bool = False,
        follow_up_of: str = "",
    ) -> Submission:
        """Create the run now, queue it, and answer without waiting for it.

        The state row exists before this returns, so the run is visible in
        ``GET /runs`` with status ``queued`` even when the worker is busy. A full
        queue is refused with 429 rather than silently accepting work this
        process cannot start.

        ``question`` is the run's question for research and its brief for a
        build; ``brief`` is the explicit build spelling the API accepts. The
        stored ``question`` is the brief either way, so the rail and the tab
        show what the person asked for.
        """
        text = (brief if mode == BUILD_MODE and brief else question).strip()
        parent_id = self._follow_up_parent(follow_up_of, mode=mode, fresh=fresh)
        if mode == COMPUTER_MODE and not allow_computer:
            raise ApiError(
                COMPUTER_NOT_ALLOWED_MESSAGE,
                kind="computer_not_allowed",
                status_code=403,
            )
        trace = self.trace
        store = self.store
        self._reserve_queue_slot()
        run_id = ""
        try:
            run_id = trace.start_run(mode, digest(text), allow_computer=bool(allow_computer))
            state = RunState.new(text, mode=mode, run_id=run_id)
            state.status = "queued"
            # The bypass is a property of the run, written before the worker can
            # see it: a queued run that is resumed or restarted still refuses the
            # cache, because the state says so and no argument can be lost.
            state.fresh = bool(fresh) and mode == "research"
            # The source cap travels with the state for the same reason: a resume
            # continues the run that was started, not one with a different size.
            state.max_sources = max(1, max_sources)
            state.follow_up_of = parent_id
            if mode == BUILD_MODE:
                state.build_check_command = check_command or None
            if mode == COMPUTER_MODE:
                state.allow_computer = True
                state.computer_max_actions = max(1, min(int(max_actions), COMPUTER_MAX_ACTIONS_CAP))
            state.touch()
            store.create_run(state)
        except BaseException:
            self._release_queue_slot()
            self._abandon_submit(trace, run_id)
            raise
        self._queue.put(
            _Job(
                run_id,
                max(1, max_sources),
                mode=mode,
                check_command=check_command,
                allow_computer=allow_computer,
                max_actions=max(1, min(int(max_actions), COMPUTER_MAX_ACTIONS_CAP)),
                fresh=bool(fresh),
            )
        )
        return Submission(run_id=run_id, status="queued")

    def _follow_up_parent(self, parent_id: str, *, mode: str, fresh: bool) -> str:
        """The validated parent a follow-up stands on, or ``""`` for a normal run.

        The refusals are one sentence each and end at the API as a 422 with a
        stable kind: a missing parent, a parent of another mode, a parent still
        writing, or a follow-up that also asked to bypass the cache.
        """
        parent = (parent_id or "").strip()
        if not parent:
            return ""
        if mode != "research":
            raise ApiError(
                "follow_up_of applies to a research run: it is the run whose captured "
                "evidence the new question stands on",
                kind="invalid_request",
                status_code=422,
            )
        if fresh:
            raise ApiError(
                "a follow-up cannot bypass the cache: follow_up_of reuses its parent's "
                "captures only while the cache policy allows it, so fresh cannot be set",
                kind="invalid_request",
                status_code=422,
            )
        try:
            resolve_follow_up(self.store.load_state, parent)
        except FollowUpError as exc:
            raise ApiError(str(exc), kind="invalid_request", status_code=422) from exc
        return parent

    def _abandon_submit(self, trace: TraceStore, run_id: str) -> None:
        """Close a trace whose run never got a state row, with a terminal event."""
        if not run_id:
            return
        with suppress(Exception):
            trace.append(
                run_id, "run.failed", {"kind": "submit_failed", "message": "submit failed"}
            )
        with suppress(Exception):
            trace.close_run(run_id)

    def cancel(self, run_id: str) -> str:
        """Request cancellation; returns the run's status at the time of asking.

        The flag is read by the engine between nodes and by the run's
        ``RunBudget`` before a retry, so a run inside a model call finishes that
        call and then stops. The response says "cancel requested", not
        "cancelled": the terminal ``run.cancelled`` event is written by the
        worker, and the stream carries it.

        Only a run that is *already* terminal before the request is a 409. A
        run that reaches ``cancelled`` between the status check and the flag
        write is still a success: this request is what asked it to stop, and
        answering 409 would tell a client its cancel did nothing.
        """
        state = self.state(run_id)
        if state.status in TERMINAL_STATUSES:
            raise RunFinishedError(run_id, state.status)
        self.store.request_cancel(run_id)
        return state.status

    def resume(self, run_id: str) -> Submission:
        """Queue a run to continue from its first unfinished node (phase 39).

        The run keeps its id, its captures, its ledger and its trace: what it
        already did is not done twice, and the engine starts at the first node
        with no completed row. Refusals are one sentence each:

        * ``queued``/``running`` - it is already in flight, and two writers of
          one run is exactly what the trace lock forbids (409 ``run_active``);
        * ``succeeded``/``cancelled`` - there is nothing to continue, or the
          person stopped it on purpose (409 ``run_not_resumable``);
        * a computer run - the desktop it saw is gone, so resuming would repeat
          actions against a different screen (409 ``run_not_resumable``);
        * a live writer in another process (a CLI resume already running).

        The state is flipped to ``queued`` before this returns, so the person
        sees the run waiting rather than the stale terminal state, and the
        worker's ``Graph.resume`` writes ``run.resumed`` when it starts.
        """
        state = self.state(run_id)
        if state.status in {"queued", "running"}:
            raise ApiError(
                f"run {run_id} is {state.status} and cannot be resumed; wait for it to "
                "finish, or stop it first",
                kind="run_active",
                status_code=409,
            )
        if state.status not in {"failed", "interrupted"}:
            raise ApiError(
                f"run {run_id} is {state.status} and cannot be resumed; only a run that "
                "stopped before finishing (failed or interrupted) can be resumed",
                kind="run_not_resumable",
                status_code=409,
            )
        if state.mode == COMPUTER_MODE:
            raise ApiError(
                COMPUTER_NOT_RESUMABLE_MESSAGE, kind="run_not_resumable", status_code=409
            )
        trace = self.trace
        # A worker that has just written the terminal event releases its writer a
        # moment later, and the person can click Resume in that moment. Wait for
        # the release briefly rather than telling them to click again; a run a
        # *live process* is really working on keeps its writer, and the loop then
        # refuses with the sentence that says so.
        deadline = time.monotonic() + WRITER_RELEASE_S
        try:
            while trace.run_is_live(run_id):
                if time.monotonic() >= deadline:
                    raise ApiError(
                        f"run {run_id} is being written by a live process and cannot be "
                        "resumed; stop that process or wait for it to finish",
                        kind="run_active",
                        status_code=409,
                    )
                time.sleep(WRITER_RELEASE_POLL_S)
        except TraceError as exc:
            raise UnknownRunError(run_id) from exc
        max_sources = self._resume_cap(state)
        self._reserve_queue_slot()
        try:
            state.resumed_after = state.status
            state.status = "queued"
            state.error = None
            state.touch()
            self.store.save_state(state)
        except BaseException:
            self._release_queue_slot()
            raise
        self._queue.put(
            _Job(
                run_id,
                max_sources,
                mode=state.mode,
                check_command=state.build_check_command,
                resume=True,
            )
        )
        return Submission(run_id=run_id, status="queued")

    def _resume_cap(self, state: RunState) -> int:
        """The source cap a resumed run continues with: its own.

        A submitted run records the cap it was created with (``max_sources``);
        a run written before that field existed has 0, and a deep run's cap is
        the one on its own deep report. Falling back to the research default
        would cut a hundred-source deep run down to four pages mid-flight.
        """
        if state.max_sources:
            return max(1, state.max_sources)
        if state.mode == DEEP_MODE:
            return max(1, deep_report(state).cap or self.settings.deep.default_sources)
        return DEFAULT_MAX_SOURCES

    def _reserve_queue_slot(self) -> None:
        """Take one waiting slot, or refuse with 429. The one admission rule."""
        with self._lock:
            if self._closed:
                raise ManagerClosedError()
            if self._depth >= self.max_queued:
                raise QueueFullError(self._depth, self.max_queued)
            self._depth += 1

    def _release_queue_slot(self) -> None:
        with self._lock:
            self._depth = max(0, self._depth - 1)

    # -- the workers -------------------------------------------------------

    def _work(self, index: int) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                return
            with self._lock:
                self._depth = max(0, self._depth - 1)
                self._active[index] = job.run_id
            try:
                self._run_job(job)
            except Exception:  # pragma: no cover - a worker must never die
                log.exception("mas-api worker caught an unexpected error")
            finally:
                with self._lock:
                    self._active.pop(index, None)

    def _run_job(self, job: _Job) -> None:
        run_id = job.run_id
        graph: Graph | None = None
        try:
            state = self.store.load_state(run_id)
            if self.store.cancel_requested(run_id):
                self._cancel_before_start(run_id, state)
                return
            if job.resume:
                job.check_command = job.check_command or state.build_check_command
                graph = self._build_graph(job)
                try:
                    asyncio.run(graph.resume(run_id))
                except RunNotResumableError as exc:
                    self._leave_resumable(run_id, str(exc))
                return
            if state.status in TERMINAL_STATUSES:
                return
            state.status = "running"
            state.touch()
            self.store.save_state(state)
            graph = self._build_graph(job)
            asyncio.run(graph.run(state))
        except RunFailed as exc:
            # The engine already persisted the final state and wrote its terminal
            # event. A run the person cancelled reaches here too: the cancel is
            # carried as the failure kind, and calling it a failure in the log
            # would be the same wrong answer the state row used to give.
            if exc.kind == "cancelled":
                log.info("run %s was cancelled", run_id)
            else:
                log.warning("run %s failed", run_id)
        except Exception as exc:
            self._record_failure(run_id, exc)
        finally:
            self._remember_health(graph)
            with suppress(Exception):
                self.trace.close_run(run_id)

    def _leave_resumable(self, run_id: str, reason: str) -> None:
        """Put a refused resume back to ``interrupted`` instead of failing it.

        The only way here is a race: another process took the run's writer
        between the API's check and the worker's start. Nothing is writing the
        run, nothing failed, so the honest state is the one it had - it stopped
        before finishing and can be resumed again.
        """
        log.warning("resume of %s was refused: %s", run_id, reason)
        with suppress(Exception):
            state = self.store.load_state(run_id)
            if state.status == "queued":
                state.status = "interrupted"
                state.note(reason)
                state.touch()
                self.store.save_state(state)

    def _build_graph(self, job: _Job) -> Graph:
        if job.mode == COMPUTER_MODE:
            return computer_graph(
                self.settings,
                trace=self.trace,
                store=self.store,
                run_id=job.run_id,
                allow_computer=job.allow_computer,
                max_actions=job.max_actions,
            )
        if job.mode == BUILD_MODE:
            factory = self._build_factory or build_graph
            return factory(
                self.settings,
                trace=self.trace,
                store=self.store,
                run_id=job.run_id,
                check_command=job.check_command,
            )
        if self._graph_factory is not None:
            return self._graph_factory(
                self.settings,
                trace=self.trace,
                store=self.store,
                run_id=job.run_id,
                max_sources=job.max_sources,
            )
        return research_graph(
            self.settings,
            trace=self.trace,
            store=self.store,
            run_id=job.run_id,
            max_sources=job.max_sources,
        )

    def _cancel_before_start(self, run_id: str, state: RunState) -> None:
        """Honour a cancel that arrived while the job was queued."""
        state.cancel_requested = True
        state.status = "cancelled"
        state.touch()
        self.store.save_state(state)
        by = self.store.cancel_by(run_id) or "api"
        self.trace.append(run_id, "run.cancelled", {"by": by})

    def _record_failure(self, run_id: str, exc: BaseException) -> None:
        """Record a failure the engine did not, and never take the worker down."""
        kind = type(exc).__name__
        message = self._redact(str(exc))
        log.error("run %s stopped with %s", run_id, kind, exc_info=exc)
        try:
            state = self.store.load_state(run_id)
            if state.status in TERMINAL_STATUSES:
                return
            state.status = "failed"
            state.error = f"{kind}: {message}"
            state.touch()
            self.store.save_state(state)
            if self._has_terminal_event(run_id):
                return
            self.trace.append(run_id, "run.failed", {"kind": kind, "message": message})
        except Exception:  # pragma: no cover - a failure to record a failure
            log.exception("could not record the failure of run %s", run_id)

    def _redact(self, text: str) -> str:
        """Strip the gateway key from an error message before it is stored.

        An exception should never carry a credential, and this is the cheap wall
        that makes "the key is in no response body or trace event" true even if
        a provider someday puts a request header into a message.
        """
        secret = self.settings.gateway.api_key.get_secret_value()
        if secret and secret in text:
            return text.replace(secret, "[redacted]")
        return text

    def _has_terminal_event(self, run_id: str) -> bool:
        try:
            return self.trace.summarize(run_id).status != "running"
        except TraceError:
            return False

    def _remember_health(self, graph: Graph | None) -> None:
        if graph is None:
            return
        supervisor = getattr(getattr(graph, "ctx", None), "supervisor", None)
        health = getattr(supervisor, "health", None)
        if not callable(health):
            return
        try:
            report = health()
        except Exception:  # pragma: no cover - health is a diagnostic, not a dependency
            return
        if isinstance(report, HealthReport):
            self._health = report

    # -- startup recovery --------------------------------------------------

    def _interrupt_stale_runs(self) -> None:
        """Mark runs no live process is writing as ``interrupted``.

        The signal is the trace writer lock, not the clock: a long run is still
        live while a killed one is not, and a timestamp heuristic cannot tell
        them apart. A run started by the CLI on the same machine is left alone
        while the CLI holds the lock.
        """
        interrupted: list[str] = []
        for row in self.store.list_runs(limit=10_000):
            if row.status not in {"running", "queued"}:
                continue
            try:
                live = self.trace.run_is_live(row.run_id)
            except TraceError:
                live = False
            if live:
                continue
            try:
                state = self.store.load_state(row.run_id)
            except StateNotFoundError:  # pragma: no cover - list_runs came from the same rows
                continue
            state.status = "interrupted"
            state.note(
                "interrupted: no live trace writer held this run when mas-api started, "
                "so it cannot reach a terminal state on its own. It is resumable: the "
                "Resume button, POST /runs/{id}/resume, or mas run --resume"
            )
            state.touch()
            self.store.save_state(state)
            interrupted.append(row.run_id)
        if interrupted:
            log.warning("marked %d stale run(s) interrupted: %s", len(interrupted), interrupted)

    # -- read path: runs ---------------------------------------------------

    def state(self, run_id: str) -> RunState:
        try:
            return self.store.load_state(run_id)
        except StateNotFoundError as exc:
            raise UnknownRunError(run_id) from exc

    def summary(self, state: RunState, *, saved: SavedRun | None = None) -> RunSummary:
        """One row about a run. Pure: every lookup it needs is passed in.

        The saved name is an argument rather than a store read inside, so a
        caller that holds a state and no running manager (a test, a report) can
        still ask for a summary, and a listing can fetch the saved rows once
        instead of once per run.
        """
        records = self._ledger_records(state.run_id)
        counts = _count_verdicts(records)
        end = state.updated_at if state.status in TERMINAL_STATUSES else now_ts()
        return RunSummary(
            run_id=state.run_id,
            question=state.question,
            mode=state.mode,
            status=state.status,
            phase=state.phase,
            created_at=state.started_at,
            updated_at=state.updated_at,
            duration_ms=_ms_between(state.started_at, end),
            claims_total=len(records),
            verdicts=counts,
            sources_total=len(state.sources),
            sources_failed=state.counters.sources_failed,
            sources_captured=state.analysis_counts()[0],
            sources_analysed=state.counters.sources_analysed,
            sources_unanalysed=state.counters.sources_unanalysed,
            sources_unused=state.counters.sources_unused,
            analysis_line=state.analysis_line(),
            partial=state.partial,
            sources_reused=sum(1 for source in state.sources if source.ok and source.reused),
            claims_extracted=state.counters.claims_extracted,
            claims_reused=state.counters.claims_reused,
            extractions_retried=state.counters.extractions_retried,
            fresh=state.fresh,
            error=state.error,
            conflicts=len(state.conflicts),
            qualitative=_qualitative_summary(state),
            breadth=_breadth_summary(state),
            completeness=_completeness_summary(state),
            conclusion=state.conclusion,
            outcome=state.outcome or state.status,
            follow_up_of=state.follow_up_of,
            follow_up=_follow_up_summary(state),
            saved=saved is not None,
            saved_title=saved.title if saved is not None else "",
            saved_at=saved.saved_at if saved is not None else "",
            resumes=state.resumes,
        )

    def list_runs(self, limit: int = 50) -> list[RunSummary]:
        summaries: list[RunSummary] = []
        saved = self.store.saved_map()
        for row in self.store.list_runs(limit):
            try:
                summaries.append(
                    self.summary(self.store.load_state(row.run_id), saved=saved.get(row.run_id))
                )
            except StateNotFoundError:  # pragma: no cover - a row without a state
                continue
        return summaries

    # -- saved answers (phase 33) ------------------------------------------

    def save(self, run_id: str, title: str = "") -> dict[str, Any]:
        """Name one finished answer. The run and its ledger are not written."""
        if self.store.run_row(run_id) is None:
            raise UnknownRunError(run_id)
        try:
            saved = save_run(self.store, run_id, title=title)
        except SavedAnswerError as exc:
            raise ApiError(str(exc), kind="invalid_request", status_code=422) from exc
        return {
            "run_id": saved.run_id,
            "saved": True,
            "title": saved.title,
            "saved_at": saved.saved_at,
        }

    def unsave(self, run_id: str) -> dict[str, Any]:
        """Forget a name; the answer and its evidence stay where they are."""
        if self.store.run_row(run_id) is None:
            raise UnknownRunError(run_id)
        cleared = unsave_run(self.store, run_id)
        return {"run_id": run_id, "saved": False, "cleared": cleared}

    def saved(self) -> dict[str, Any]:
        """Every saved answer, newest save first, as the same row ``GET /runs`` serves."""
        summaries: list[RunSummary] = []
        for named in self.store.saved_rows():
            try:
                state = self.store.load_state(named.run_id)
            except StateNotFoundError:  # pragma: no cover - a row without a state
                continue
            summaries.append(self.summary(state, saved=named))
        return {"saved": [_json(summary) for summary in summaries], "count": len(summaries)}

    def delete(self, run_id: str) -> dict[str, Any]:
        """Remove one run's own records: state row, trace, ledger and saved name.

        Refused while the run is live or another process holds its writer: the
        trace and the SQLite row are the same run's two records, and deleting
        them under a running worker would make the next event a torn write.
        Shared captures are left alone on purpose; ``mas cache prune`` is the
        only thing that deletes a captured object (phase 37).
        """
        state = self.state(run_id)
        if state.status not in TERMINAL_STATUSES:
            raise ApiError(
                f"run {run_id} is {state.status}: it can be deleted once it has stopped",
                kind="run_active",
                status_code=409,
            )
        try:
            live = self.trace.run_is_live(run_id)
        except TraceNotFoundError:
            live = False
        if live or self.active_run_id == run_id:
            raise ApiError(
                f"run {run_id} is still being written: wait for it to stop, then delete it",
                kind="run_active",
                status_code=409,
            )
        saved = self.store.saved_row(run_id) is not None
        lines = self._ledger(run_id).delete()
        events = self.trace.delete_run(run_id)
        if not self.store.delete_run(run_id):
            raise UnknownRunError(run_id)
        log.info("deleted run %s: %d trace events, %d ledger lines", run_id, events, lines)
        return {
            "run_id": run_id,
            "deleted": True,
            "trace_events": events,
            "ledger_lines": lines,
            "saved": saved,
            "captures_kept": self._captures_kept(run_id),
        }

    def _captures_kept(self, run_id: str) -> int:
        """Count the PNGs this run left on disk; deleting a run does not delete them."""
        directory = self.settings.computer.capture_dir / run_id
        if not directory.is_dir():
            return 0
        return sum(1 for path in directory.iterdir() if path.suffix.lower() == ".png")

    def export_document(self, run_id: str) -> ExportDocument:
        """One answer as one self-contained HTML file (phase 33)."""
        if self.store.run_row(run_id) is None:
            raise UnknownRunError(run_id)
        try:
            return document_for(self.store, self._ledger(run_id), run_id)
        except ExportError as exc:
            raise ApiError(str(exc), kind="invalid_request", status_code=422) from exc

    def sources(self, run_id: str) -> dict[str, Any]:
        """Every source the run tried, with its capture and analysis state.

        Phase 13's read path for "what did this run actually read": a captured
        page carries ``analysis`` (``analysed`` or ``unanalysed``) with its claim
        count or the reason it was not read, and a failed fetch carries its
        error and ``analysis: "not_captured"``. The counts are the same ones the
        summary line uses, so a page can never be missing from one and present
        in the other.
        """
        state = self.state(run_id)
        captured, analysed, unanalysed = state.analysis_counts()
        items: list[dict[str, Any]] = []
        for ref in state.sources:
            items.append(
                {
                    "source_id": ref.source_id,
                    "url": ref.url,
                    "final_url": ref.final_url,
                    "title": ref.title,
                    "sha256": ref.sha256,
                    "status": ref.status,
                    "chars": ref.chars,
                    "extractor_version": ref.extractor_version,
                    "error": ref.error,
                    "captured": ref.ok,
                    "analysis": self._analysis_of(ref),
                    "analysis_claims": ref.analysis_claims if ref.ok else 0,
                    "analysis_reason": ref.analysis_reason if ref.ok else "",
                    "analysis_error": ref.analysis_error if ref.ok else "",
                    "unused": ref.unused if ref.ok else False,
                    "reused": ref.reused,
                    "age_s": ref.age_s,
                    "captured_ago": ref.captured_ago,
                    "fetched_at": ref.fetched_at,
                }
            )
        return {
            "run_id": run_id,
            "sources": items,
            "count": len(items),
            "captured": captured,
            "analysed": analysed,
            "unanalysed": unanalysed,
            "unused": state.counters.sources_unused,
            "line": state.analysis_line(),
            "partial": state.partial,
        }

    @staticmethod
    def _analysis_of(ref: SourceRef) -> str:
        return ref.analysis if ref.ok else "not_captured"

    def detail(self, run_id: str) -> dict[str, Any]:
        """The full ``RunState`` plus the summary block, for phase 5's detail page."""
        state = self.state(run_id)
        return {
            "run_id": state.run_id,
            "state": state.model_dump(mode="json"),
            "summary": _json(self.summary(state, saved=self.store.saved_row(run_id))),
            "conflicts": self.conflicts(run_id)["conflicts"],
            "completeness": _completeness_summary(state),
        }

    def conflicts(self, run_id: str) -> dict[str, Any]:
        """Every disagreement group the run detected, with its sources joined in.

        A record keeps both sides and their claims; the source URL is added here
        so the evidence panel can show the two pages side by side without one
        request per claim.
        """
        state = self.state(run_id)
        sources = {item.source_id: item for item in state.sources}
        records: list[dict[str, Any]] = []
        for record in state.conflicts:
            payload = _json(record)
            payload["claim_ids"] = record.claim_ids
            payload["sources"] = record.sources
            for value in payload.get("values", []):
                source = sources.get(str(value.get("source_id", "")))
                value["source_url"] = (source.final_url or source.url) if source else ""
                value["source_title"] = source.title if source else ""
            records.append(payload)
        return {
            "run_id": run_id,
            "conflicts": records,
            "count": len(records),
            "outcome": state.outcome or state.status,
        }

    def health(self) -> Health:
        report = self._health
        breakers: list[BreakerState] = []
        snapshot = SupervisorSnapshot()
        if report is not None:
            breakers = [
                BreakerState(
                    provider=link.provider,
                    model=link.model,
                    state=link.state,
                    consecutive_failures=link.consecutive_failures,
                    opens=link.opens,
                    skipped_open=link.skipped_open,
                )
                for link in report.links
            ]
            snapshot = SupervisorSnapshot(
                calls=report.calls,
                attempts=report.attempts,
                responses=report.responses,
                retries=report.retries,
                failures=report.failures,
                repairs=report.repairs,
                skipped_open=report.skipped_open,
                prompt_tokens=report.prompt_tokens,
                completion_tokens=report.completion_tokens,
                cost_usd=report.cost_usd,
            )
        stub = self.settings.provider == "stub"
        return Health(
            provider=self.settings.provider,
            provider_configured=(
                stub or bool(self.settings.gateway.api_key.get_secret_value().strip())
            ),
            queue=QueueState(
                depth=self.queue_depth,
                max_queued=self.max_queued,
                active_run_id=self.active_run_id,
                workers=self.workers,
                running=self.running_count,
                active_run_ids=self.active_run_ids,
            ),
            breakers=breakers,
            supervisor=snapshot,
        )

    # -- read path: trace and the SSE stream -------------------------------

    def trace_page(
        self, run_id: str, *, since_seq: int = 0, limit: int = TRACE_PAGE_LIMIT
    ) -> dict[str, Any]:
        """One page of events after ``since_seq``, capped at ``limit``."""
        self.state(run_id)
        capped = max(1, min(limit, TRACE_PAGE_LIMIT))
        page: list[dict[str, Any]] = []
        has_more = False
        try:
            for event in self.trace.read(run_id, since_seq=since_seq):
                if len(page) >= capped:
                    has_more = True
                    break
                page.append(json.loads(event.to_json_line()))
            last_seq = self.trace.last_seq(run_id)
        except TraceNotFoundError as exc:
            raise UnknownRunError(run_id) from exc
        except TraceError as exc:
            raise ApiError(str(exc), kind="invalid_request") from exc
        return {
            "run_id": run_id,
            "events": page,
            "count": len(page),
            "has_more": has_more,
            "next_since_seq": page[-1]["seq"] if has_more and page else None,
            "last_seq": last_seq,
        }

    def events(
        self,
        run_id: str,
        *,
        last_event_id: int | None,
        heartbeat_s: float = 15.0,
        poll_s: float = 0.2,
        terminal_grace_s: float = 2.0,
    ) -> AsyncIterator[str]:
        """The SSE frame iterator for a run. ``last_event_id`` replays inclusively."""
        self.state(run_id)
        try:
            self.trace.last_seq(run_id)  # proves the trace directory exists
        except TraceNotFoundError as exc:
            raise UnknownRunError(run_id) from exc
        except TraceError as exc:
            raise ApiError(str(exc), kind="invalid_request") from exc
        start = 0 if last_event_id is None else max(0, last_event_id - 1)
        return event_stream(
            self.trace,
            run_id,
            start_seq=start,
            status_of=self._status_of,
            is_terminal_status=lambda status: status in TERMINAL_STATUSES,
            poll_s=poll_s,
            heartbeat_s=heartbeat_s,
            terminal_grace_s=terminal_grace_s,
            clock=self._clock,
        )

    def _status_of(self, run_id: str) -> str | None:
        try:
            return self.store.load_state(run_id).status
        except StateNotFoundError:
            return None

    # -- read path: claims, verdicts, evidence -----------------------------

    # -- read path: computer runs ------------------------------------------

    def actions(self, run_id: str) -> dict[str, Any]:
        """The action audit: requested/completed pairs, captures, model and budget.

        Pairs are keyed by the action's 1-based ``index`` across the whole run,
        so a requested event with no completed one (a kill or a cancel between
        the two writes) is visible as ``status: "requested"`` rather than
        disappearing. The budget comes from ``computer.finish`` when the run
        reached it, else from the state the run was created with. ``models``
        names every model that answered a decide call, with its call count: the
        report must say what actually took the actions, not what was configured.
        """
        state = self.state(run_id)
        rows: dict[int, dict[str, Any]] = {}
        captures: list[dict[str, Any]] = []
        models: dict[tuple[str, str], dict[str, Any]] = {}
        finish: dict[str, Any] | None = None
        try:
            events = list(self.trace.read(run_id))
        except TraceNotFoundError as exc:
            raise UnknownRunError(run_id) from exc
        for event in events:
            payload = event.typed_payload()
            if payload is None:
                continue
            if event.kind == "action.requested":
                index = int(getattr(payload, "index", 0))
                rows[index] = {
                    "index": index,
                    "action": str(getattr(payload, "action", "")),
                    "target": str(getattr(payload, "target", "") or ""),
                    "x": getattr(payload, "x", None),
                    "y": getattr(payload, "y", None),
                    "capture_width": getattr(payload, "capture_width", None),
                    "capture_height": getattr(payload, "capture_height", None),
                    "status": "requested",
                    "ok": None,
                    "outcome": None,
                    "error": None,
                    "duration_ms": None,
                    "requested_seq": event.seq,
                    "completed_seq": None,
                }
            elif event.kind == "action.completed":
                index = int(getattr(payload, "index", 0))
                row = rows.get(index)
                if row is None:  # a completed event with no requested one is damage
                    row = {
                        "index": index,
                        "action": str(getattr(payload, "action", "")),
                        "target": str(getattr(payload, "target", "") or ""),
                        "x": None,
                        "y": None,
                        "capture_width": None,
                        "capture_height": None,
                        "requested_seq": None,
                    }
                    rows[index] = row
                row.update(
                    status="completed",
                    ok=bool(getattr(payload, "ok", False)),
                    outcome=str(getattr(payload, "outcome", "")),
                    error=getattr(payload, "error", None),
                    duration_ms=getattr(payload, "duration_ms", 0),
                    completed_seq=event.seq,
                )
            elif event.kind == "computer.capture":
                name = str(getattr(payload, "name", ""))
                captures.append(
                    {
                        "name": name,
                        "left": int(getattr(payload, "left", 0)),
                        "top": int(getattr(payload, "top", 0)),
                        "width": int(getattr(payload, "width", 0)),
                        "height": int(getattr(payload, "height", 0)),
                        "bytes": int(getattr(payload, "bytes", 0)),
                        "sha256": str(getattr(payload, "sha256", "")),
                        "url": f"/runs/{run_id}/captures/{name}",
                    }
                )
            elif (
                event.kind == "model.response" and str(getattr(payload, "role", "")) == DECIDE_ROLE
            ):
                provider = str(getattr(payload, "provider", ""))
                model = str(getattr(payload, "model", ""))
                entry = models.setdefault(
                    (provider, model),
                    {"role": DECIDE_ROLE, "provider": provider, "model": model, "calls": 0},
                )
                entry["calls"] += 1
            elif event.kind == "computer.finish":
                finish = {
                    "reason": str(getattr(payload, "reason", "")),
                    "actions": int(getattr(payload, "actions", 0)),
                    "budget": int(getattr(payload, "budget", 0)),
                    "done": bool(getattr(payload, "done", False)),
                    "detail": str(getattr(payload, "detail", "") or ""),
                }
        budget = finish["budget"] if finish is not None else state.computer_max_actions
        used = sum(1 for row in rows.values() if row.get("outcome") == "ok")
        return {
            "run_id": run_id,
            "mode": state.mode,
            "allowed": state.allow_computer,
            "actions": [rows[index] for index in sorted(rows)],
            "budget": {"max": budget, "used": used, "remaining": max(0, budget - used)},
            "models": list(models.values()),
            "captures": captures,
            "stop_reason": state.computer_stop_reason
            or (finish["reason"] if finish is not None else ""),
            "done": state.computer_done,
            "finish": finish,
        }

    def capture(self, run_id: str, name: str) -> Path:
        """One capture PNG, after the trace proves it belongs to this run."""
        state = self.state(run_id)
        if state.mode != COMPUTER_MODE:
            raise ApiError("this run took no captures", kind="not_found", status_code=404)
        if not CAPTURE_NAME_RE.fullmatch(name) or ".." in name:
            raise ApiError(
                "a capture name is a plain PNG file name",
                kind="invalid_request",
                status_code=400,
            )
        if not self._capture_recorded(run_id, name):
            raise UnknownCaptureError(run_id, name)
        directory = (self.settings.computer.capture_dir / run_id).resolve()
        path = (directory / name).resolve()
        if directory not in path.parents or not path.is_file():
            raise UnknownCaptureError(run_id, name)
        return path

    def _capture_recorded(self, run_id: str, name: str) -> bool:
        try:
            for event in self.trace.read(run_id):
                if event.kind != "computer.capture":
                    continue
                payload = event.typed_payload()
                if payload is not None and str(getattr(payload, "name", "")) == name:
                    return True
        except TraceNotFoundError:
            return False
        return False

    def _ledger(self, run_id: str) -> LedgerStore:
        # The snapshot store is wired even for read-only paths: a challenge
        # re-reads the snapshot before it appends, and a ledger without one
        # refuses to challenge rather than guessing.
        return LedgerStore(self.settings.ledger_dir, run_id, snapshots=self._snapshots())

    def _ledger_records(self, run_id: str) -> list[ClaimRecord]:
        try:
            return self._ledger(run_id).records()
        except LedgerError:
            return []

    def _source_ref(self, state: RunState, source_id: str) -> SourceRef:
        ref = state.source(source_id)
        if ref is None:
            raise UnknownSourceError(source_id)
        return ref

    def _answer_span(self, state: RunState, claim_id: str) -> dict[str, Any] | None:
        answer = state.answer
        if answer is None or not answer.text:
            return None
        marker = f"[{claim_id}]"
        start = answer.text.find(marker)
        if start < 0:
            return None
        return {"start": start, "end": start + len(marker), "marker": marker}

    @staticmethod
    def _corroboration_of(state: RunState, claim_id: str) -> str | None:
        """The claim's corroboration value, or ``None`` when it has no figure."""
        if state.completeness is None:
            return None
        return state.completeness.corroboration.get(claim_id)

    @staticmethod
    def _breadth_of(state: RunState, claim_id: str) -> dict[str, Any] | None:
        """What the wider search found for this claim, when it was a target."""
        report = state.breadth
        if report is None:
            return None
        for item in report.target_outcomes:
            if item.claim_id == claim_id:
                return _json(item)
        return None

    def claims(self, run_id: str) -> dict[str, Any]:
        """Every claim with its latest verdict, source id and position in the answer."""
        state = self.state(run_id)
        records = self._ledger_records(run_id)
        sources = {item.source_id: item for item in state.sources}
        cited = set(state.answer.cited_claim_ids) if state.answer is not None else set()
        items: list[dict[str, Any]] = []
        for record in records:
            claim = record.claim
            source = sources.get(claim.source_id)
            latest = record.latest()
            items.append(
                {
                    "claim_id": claim.claim_id,
                    "text": claim.text,
                    "state": record.state,
                    "source_id": claim.source_id,
                    "source_url": source.url if source is not None else "",
                    "source_sha256": claim.source_sha256,
                    "quote": claim.quote,
                    "quote_offset": claim.quote_offset,
                    "extracted_by": claim.extracted_by,
                    "created_at": claim.created_at,
                    "latest_verdict": None if latest is None else _json(latest),
                    "verdict_count": len(record.versions),
                    "challenged": len(record.versions) > 1,
                    "cited_in_answer": claim.claim_id in cited,
                    "answer_span": self._answer_span(state, claim.claim_id),
                    "corroboration": self._corroboration_of(state, claim.claim_id),
                    "breadth": self._breadth_of(state, claim.claim_id),
                }
            )
        counts = _count_verdicts(records)
        return {
            "run_id": run_id,
            "claims": items,
            "count": len(items),
            "verdicts": _json(counts),
        }

    def claim(self, run_id: str, claim_id: str) -> dict[str, Any]:
        """One claim, every verdict version, and the evidence it was judged against."""
        state = self.state(run_id)
        record = self._ledger(run_id).record(claim_id)
        if record is None:
            raise UnknownClaimError(claim_id)
        claim = record.claim
        source = state.source(claim.source_id)
        meta = self._read_meta(claim.source_sha256)
        latest = record.latest()
        cited = set(state.answer.cited_claim_ids) if state.answer is not None else set()
        evidence: dict[str, Any] = {
            "quote": claim.quote,
            "offset": claim.quote_offset,
            "source_id": claim.source_id,
            "sha256": claim.source_sha256,
            # The capture this claim rests on, not the run that cited it: a
            # reused page's claim is as old as its capture, and the panel says so.
            "captured_at": (
                meta.fetched_at
                if meta is not None
                else (source.fetched_at if source is not None else "")
            ),
            "reused": source.reused if source is not None else False,
            "age_s": source.age_s if source is not None else None,
            "captured_ago": source.captured_ago if source is not None else "",
            # Phase 16: when and by what the claims were extracted. For a reused
            # extraction this is the earlier run's moment and model, and
            # ``claim_reused`` says so, so the panel never presents an old claim
            # as one this run paid for.
            "extracted_at": claim.extracted_at or claim.created_at,
            "extracted_by": claim.extracted_by,
            "extracted_ago": _extracted_ago(claim),
            "claim_reused": claim.reused,
        }
        if meta is not None:
            evidence["href"] = meta.final_url or meta.url
        return {
            "run_id": run_id,
            "claim": {
                **_json(claim),
                "state": record.state,
                "cited_in_answer": claim.claim_id in cited,
                "answer_span": self._answer_span(state, claim.claim_id),
                "corroboration": self._corroboration_of(state, claim.claim_id),
                "breadth": self._breadth_of(state, claim.claim_id),
            },
            "verdicts": [_json(version) for version in record.versions],
            "latest_verdict": None if latest is None else _json(latest),
            "evidence": evidence,
            "source": self._source_metadata(claim.source_id, source, meta),
        }

    def challenge(self, run_id: str, claim_id: str) -> dict[str, Any]:
        """Re-validate a claim against its stored snapshot and append a version.

        The challenge never edits an earlier verdict: the ledger's
        :meth:`~mas.ledger.store.LedgerStore.challenge` computes the next version
        from what is on disk and appends. The run's trace is deliberately not
        written to: the run is terminal, and no event may follow a terminal one.
        The ledger is the evidence record and is append-only, so the new version
        is still durable and still readable by the stream's replay-free endpoint.
        """
        state = self.state(run_id)
        if state.status not in TERMINAL_STATUSES:
            raise RunActiveError(run_id, state.status)
        with self._challenge_lock:
            ledger = self._ledger(run_id)
            record = ledger.record(claim_id)
            if record is None:
                raise UnknownClaimError(claim_id)
            try:
                validator = self._validator(run_id)
            except Exception as exc:
                raise ChallengeUnavailableError(
                    f"no validator could be built for a challenge: {type(exc).__name__}"
                ) from exc
            try:
                version = ledger.with_validator(validator).challenge(record.claim)
            except LedgerError as exc:
                raise ApiError(
                    f"the challenge could not be recorded: {exc}",
                    kind="challenge_failed",
                    status_code=409,
                ) from exc
            return {
                "run_id": run_id,
                "claim_id": claim_id,
                "verdict": _json(version),
                "versions": len(record.versions) + 1,
            }

    def _validator(self, run_id: str) -> VerdictFn:
        if self._validator_factory is not None:
            return self._validator_factory(self.settings, run_id)
        from mas.agents.context import AgentContext
        from mas.agents.validator import make_validator

        supervisor = Supervisor(self.settings, trace=None, run_id=run_id)
        context = AgentContext(
            supervisor=supervisor,
            settings=self.settings,
            trace=None,
            run_id=run_id,
            ledger=None,
            budget=self.settings.budgets.to_budget(),
        )
        return make_validator(context)

    # -- read path: source snapshots ---------------------------------------

    def _snapshots(self) -> SnapshotStore:
        return SnapshotStore(self.settings.ledger_dir)

    def _read_meta(self, sha256: str) -> SnapshotMeta | None:
        if not sha256:
            return None
        try:
            return self._snapshots().read_meta(sha256)
        except (SnapshotNotFoundError, SnapshotCorruptError):
            return None

    def _source_metadata(
        self, source_id: str, ref: SourceRef | None, meta: SnapshotMeta | None
    ) -> dict[str, Any]:
        return {
            "source_id": source_id,
            "title": (meta.title if meta is not None else (ref.title if ref is not None else "")),
            "url": meta.url if meta is not None else (ref.url if ref is not None else ""),
            "final_url": (
                meta.final_url if meta is not None else (ref.final_url if ref is not None else "")
            ),
            "sha256": ref.sha256 if ref is not None else "",
            "fetch_status": ref.status if ref is not None else 0,
            "fetch_error": ref.error if ref is not None else None,
            "extractor_version": (
                meta.extractor_version
                if meta is not None
                else (ref.extractor_version if ref is not None else "")
            ),
            "chars": ref.chars if ref is not None else 0,
            "fetched_at": (
                meta.fetched_at if meta is not None else (ref.fetched_at if ref is not None else "")
            ),
            "content_type": meta.content_type if meta is not None else "",
            "extractor_ok": meta.extractor_ok if meta is not None else None,
            "warnings": list(meta.warnings) if meta is not None else [],
            # Phase 15: a page the run did not fetch says so, and says when it
            # was captured. The panel prints "captured 2 days ago", never "now".
            "reused": ref.reused if ref is not None else False,
            "age_s": ref.age_s if ref is not None else None,
            "captured_ago": ref.captured_ago if ref is not None else "",
        }

    def source(self, run_id: str, source_id: str, *, full: bool = False) -> dict[str, Any]:
        """Snapshot metadata and the stored text, truncated unless ``full``."""
        state = self.state(run_id)
        ref = self._source_ref(state, source_id)
        sha256 = ref.sha256
        if not sha256:
            raise SourceNotCapturedError(source_id, ref.error)
        snapshots = self._snapshots()
        try:
            text = snapshots.get(sha256)
        except SnapshotNotFoundError as exc:
            raise SnapshotMissingError(sha256) from exc
        except SnapshotCorruptError as exc:
            raise SnapshotDamagedError(sha256, exc.detail) from exc
        meta = self._read_meta(sha256)
        total = len(text)
        limit = total if full else min(total, SOURCE_TEXT_PREVIEW_CHARS)
        return {
            "run_id": run_id,
            "source": self._source_metadata(source_id, ref, meta),
            "text": text[:limit],
            "text_chars": limit,
            "total_chars": total,
            "truncated": limit < total,
        }

    # -- read path: build workspaces ---------------------------------------

    def _build_workspace(self, run_id: str) -> Path:
        state = self.state(run_id)
        if state.mode != BUILD_MODE:
            raise BuildWorkspaceMissingError(run_id)
        workspace = build_workspace(self.settings, run_id)
        if not workspace.is_dir():
            raise BuildWorkspaceMissingError(run_id)
        return workspace

    def files(self, run_id: str) -> dict[str, Any]:
        """Every generated file in the run's workspace, relative and sorted.

        A live build that has not planned yet has no workspace, and that is an
        empty list rather than a 404: the tab asks this question the moment it
        opens, before the first node can create the directory.
        """
        state = self.state(run_id)
        if state.mode != BUILD_MODE:
            raise BuildWorkspaceMissingError(run_id)
        workspace = build_workspace(self.settings, run_id)
        if not workspace.is_dir():
            return {"run_id": run_id, "files": [], "count": 0, "page": None}
        entries: list[dict[str, Any]] = []
        for path in sorted(workspace.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(workspace)
            if any(part.startswith(".") for part in relative.parts):
                continue
            entries.append({"path": relative.as_posix(), "bytes": path.stat().st_size})
        page = "page.html" if (workspace / "page.html").is_file() else None
        return {
            "run_id": run_id,
            "files": entries,
            "count": len(entries),
            "page": page,
        }

    def file(self, run_id: str, path: str) -> dict[str, Any]:
        """One UTF-8 text file, size-capped, with traversal refused."""
        workspace = self._build_workspace(run_id)
        try:
            resolved = resolve_workspace_file(workspace, path)
        except BuildPathError as exc:
            raise BuildPathRefusedError(path) from exc
        if not resolved.is_file():
            raise BuildFileNotFoundError(path)
        size = resolved.stat().st_size
        if size > BUILD_FILE_MAX_BYTES:
            raise BuildFileTooLargeError(path, size, BUILD_FILE_MAX_BYTES)
        raw = resolved.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BuildFileNotTextError(path) from exc
        return {
            "run_id": run_id,
            "path": resolved.relative_to(workspace).as_posix(),
            "text": text,
            "bytes": len(raw),
            "truncated": False,
        }

    def artifact_page(self, run_id: str) -> Path:
        """The built page on disk, for the sandboxed preview and the download."""
        workspace = self._build_workspace(run_id)
        try:
            page = resolve_workspace_file(workspace, "page.html")
        except BuildPathError as exc:  # pragma: no cover - page.html is a constant
            raise BuildPathRefusedError("page.html") from exc
        if not page.is_file():
            raise BuildFileNotFoundError("page.html")
        return page


__all__ = [
    "DEFAULT_MAX_QUEUED",
    "DEFAULT_WORKERS",
    "SOURCE_TEXT_PREVIEW_CHARS",
    "TRACE_PAGE_LIMIT",
    "BreakerState",
    "GraphFactory",
    "Health",
    "QueueState",
    "RunManager",
    "RunSummary",
    "Submission",
    "SupervisorSnapshot",
    "ValidatorFactory",
    "VerdictCounts",
]
