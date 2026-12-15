"""The explicit runtime: an ordered list of nodes over one persisted state.

There is no graph framework here. A run is a list of :class:`Node` objects; the
engine walks it in order, checks cancellation between nodes, runs one node, then
writes the new state and the node's row in **one SQLite transaction** before the
next node starts. The trace is the event log of what happened; SQLite is the
index that makes "where were we" cheap. Neither is asked to do the other's job.

The three properties this module is built for:

* **A kill loses at most the node in flight.** Every completed node has both its
  events on disk (fsynced by the trace) and its state row committed, so
  :meth:`Graph.resume` can start at the first node with no completed row and does
  not re-run the work before it.
* **Resuming cannot duplicate evidence.** Claim ids are derived from
  ``(source_id, text)``, and the ledger reuses an identical record instead of
  appending it again, so a node that wrote five claims and then died leaves five
  claims after it is re-run, not ten.
* **Cancellation is honest, not instant.** :meth:`RunStore.request_cancel` sets a
  flag another process reads. The engine checks it between nodes, and the run's
  :class:`~mas.supervisor.RunBudget` is told to stop so a retry loop does not
  outlive the request. A node already inside a model call or an HTTP request
  finishes that call: there is no way to interrupt it portably, and pretending
  otherwise would produce a state that says "cancelled" while work continued.

Replay is the fourth: the run's responses were recorded as content-addressed
blobs, so :meth:`Graph.replay` can rebuild the state at the start of a chosen
node and re-execute the rest with
:class:`~mas.providers.recorded.RecordedProvider` instead of calling a model
again, then compare the claims and verdicts it produced with the originals.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from mas.agents.context import AgentContext
from mas.contracts import (
    ClaimVerdictEvent,
    PhaseStartedEvent,
    SourceCapturedEvent,
)
from mas.ledger.cache import SourceCache
from mas.ledger.models import Claim, ClaimRecord
from mas.ledger.snapshots import SnapshotNotFoundError, SnapshotStore
from mas.ledger.store import LedgerStore
from mas.providers.recorded import (
    RecordedProvider,
    RecordedResponse,
    ReplayExhausted,
    recorded_from_trace,
)
from mas.runtime.state import RESUMABLE_STATUSES, TERMINAL_STATUSES, RunState, now_ts
from mas.settings import Settings
from mas.supervisor import RunBudget, Supervisor, SupervisorError, model_account_lines
from mas.tools.registry import Permissions, Registry
from mas.trace import TraceError, TraceLockedError, TraceStore

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the import graph acyclic
    from mas.runtime.inheritance import FollowUp

STATE_FILENAME = "runs.db"
SQLITE_TIMEOUT_S = 5.0


class RunStateError(Exception):
    """The engine was asked to do something the state does not allow."""


class RunNotResumableError(RunStateError):
    """The run is not running, so resuming it would rewrite history."""


class RunNotFoundError(RunStateError):
    """No state row exists for this run id."""

    def __init__(self, run_id: str) -> None:
        super().__init__(f"no runtime state for run {run_id!r} under this store")
        self.run_id = run_id


class RunFailed(Exception):
    """A node raised; the run is failed and nothing after that node ran.

    ``cause`` is the original exception, kept because replay cares which typed
    failure ended a run (``ReplayExhausted`` is not a bug in the run, it is the
    recording being shorter than the replay).
    """

    def __init__(  # noqa: PLR0913 - one field per part of the failure
        self,
        run_id: str,
        node: str,
        message: str,
        *,
        kind: str = "error",
        cause: BaseException | None = None,
        state: RunState | None = None,
    ) -> None:
        super().__init__(f"run {run_id} failed in node {node!r}: {message}")
        self.run_id = run_id
        self.node = node
        self.message = message
        self.kind = kind
        self.cause = cause
        self.state = state


@dataclass(frozen=True)
class NodeResult:
    """What one node returns: the new state and an optional progress label."""

    state: RunState
    label: str = ""


@runtime_checkable
class Node(Protocol):
    """One step of a run. A node does its own work; the engine persists it."""

    name: str

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult: ...


class NodeRow(BaseModel):
    """One executed node, as stored."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    name: str
    seq: int
    status: str
    started_at: str
    finished_at: str | None = None
    error: str | None = None


class RunRow(BaseModel):
    """One row of :meth:`RunStore.list_runs`."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    mode: str
    status: str
    phase: str
    created_at: str
    updated_at: str
    cancel_requested: bool = False
    completed_nodes: int = 0


class SavedRun(BaseModel):
    """A name for one run's answer, and the moment it was given (phase 33).

    This is metadata and nothing else: it is read from its own table, and
    saving never writes to ``runs`` or to the run's ledger. ``saved_at`` is the
    first save, so re-saving changes the name without reordering the list.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    title: str
    saved_at: str


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _ms_since(started_at: str, now: str) -> int:
    return max(0, int((_parse_ts(now) - _parse_ts(started_at)).total_seconds() * 1000))


class RunStore:
    """The SQLite resume index: one connection per process, WAL, no ORM.

    ``runs`` holds the latest state of each run and the state it started from;
    ``nodes`` holds one row per executed node, in execution order, with the state
    that node produced. Three additive pieces go beyond the phase-3 sketch and
    are here for stated reasons: ``runs.initial_state_json`` and
    ``nodes.state_json`` let replay rebuild the state at a chosen node without
    re-executing the prefix, and ``runs.cancel_requested``/``cancel_by`` let one
    process cancel another.
    """

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / STATE_FILENAME
        self._lock = threading.Lock()
        self._db = sqlite3.connect(
            self.path,
            timeout=SQLITE_TIMEOUT_S,
            check_same_thread=False,
            isolation_level=None,
        )
        self._db.execute("PRAGMA journal_mode=WAL")
        # FULL: a committed state row is on disk before the next node starts.
        # That is what makes "a kill loses at most the node in flight" true.
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS runs ("
            " run_id TEXT PRIMARY KEY,"
            " mode TEXT NOT NULL,"
            " status TEXT NOT NULL,"
            " phase TEXT NOT NULL,"
            " created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL,"
            " state_json TEXT NOT NULL,"
            " initial_state_json TEXT NOT NULL,"
            " cancel_requested INTEGER NOT NULL DEFAULT 0,"
            " cancel_by TEXT"
            ")"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS nodes ("
            " run_id TEXT NOT NULL,"
            " name TEXT NOT NULL,"
            " seq INTEGER NOT NULL,"
            " status TEXT NOT NULL,"
            " started_at TEXT NOT NULL,"
            " finished_at TEXT,"
            " error TEXT,"
            " state_json TEXT,"
            " PRIMARY KEY (run_id, seq)"
            ")"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS nodes_run ON nodes (run_id, name)")
        # Phase 33: the saved-answer registry. Its own table, deliberately not a
        # column on ``runs``: saving is metadata about an answer and must never
        # rewrite the run row, and an older build's runs.db gains the table on
        # the next open without a migration step.
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS saved ("
            " run_id TEXT PRIMARY KEY,"
            " title TEXT NOT NULL,"
            " saved_at TEXT NOT NULL"
            ")"
        )
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> RunStore:  # noqa: PYI034 - Self is Python 3.11+
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            self._db.close()

    # -- write path --------------------------------------------------------

    def create_run(self, state: RunState) -> None:
        """Insert a run's first state. The initial state is kept for replay."""
        body = state.model_dump_json()
        with self._lock:
            try:
                self._db.execute(
                    "INSERT INTO runs (run_id, mode, status, phase, created_at, updated_at,"
                    " state_json, initial_state_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        state.run_id,
                        state.mode,
                        state.status,
                        state.phase,
                        state.started_at,
                        state.updated_at,
                        body,
                        body,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise RunStateError(f"run {state.run_id!r} already exists") from exc

    def save_node(  # noqa: PLR0913 - one argument per column written
        self,
        state: RunState,
        *,
        name: str,
        seq: int,
        status: str,
        started_at: str,
        finished_at: str,
        error: str | None = None,
    ) -> None:
        """Insert the node row and update the run row in one transaction."""
        body = state.model_dump_json()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT INTO nodes (run_id, name, seq, status, started_at, finished_at,"
                    " error, state_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (state.run_id, name, seq, status, started_at, finished_at, error, body),
                )
                self._db.execute(
                    "UPDATE runs SET status = ?, phase = ?, updated_at = ?, state_json = ?,"
                    " cancel_requested = MAX(cancel_requested, ?) WHERE run_id = ?",
                    (
                        state.status,
                        state.phase,
                        state.updated_at,
                        body,
                        1 if state.cancel_requested else 0,
                        state.run_id,
                    ),
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def save_state(self, state: RunState) -> None:
        """Update the run row without adding a node (cancel, terminal status)."""
        with self._lock:
            self._db.execute(
                "UPDATE runs SET status = ?, phase = ?, updated_at = ?, state_json = ?,"
                " cancel_requested = MAX(cancel_requested, ?) WHERE run_id = ?",
                (
                    state.status,
                    state.phase,
                    state.updated_at,
                    state.model_dump_json(),
                    1 if state.cancel_requested else 0,
                    state.run_id,
                ),
            )

    def request_cancel(self, run_id: str, *, by: str = "request") -> bool:
        """Set the run's cancel flag. Returns False when the run is unknown."""
        with self._lock:
            cursor = self._db.execute(
                "UPDATE runs SET cancel_requested = 1, cancel_by = ? WHERE run_id = ?",
                (by, run_id),
            )
            return cursor.rowcount > 0

    # -- read path ---------------------------------------------------------

    _RUN_COLUMNS = (
        "SELECT r.run_id, r.mode, r.status, r.phase, r.created_at, r.updated_at,"
        " r.cancel_requested,"
        " (SELECT COUNT(*) FROM nodes n WHERE n.run_id = r.run_id AND n.status = 'completed')"
        " FROM runs r"
    )

    def run_row(self, run_id: str) -> RunRow | None:
        with self._lock:
            row = self._db.execute(f"{self._RUN_COLUMNS} WHERE r.run_id = ?", (run_id,)).fetchone()
        return None if row is None else _run_row(row)

    def load_state(self, run_id: str) -> RunState:
        with self._lock:
            row = self._db.execute(
                "SELECT state_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise RunNotFoundError(run_id)
        return RunState.model_validate_json(row[0])

    def initial_state(self, run_id: str) -> RunState:
        with self._lock:
            row = self._db.execute(
                "SELECT initial_state_json FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            raise RunNotFoundError(run_id)
        return RunState.model_validate_json(row[0])

    def cancel_requested(self, run_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT cancel_requested FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return bool(row[0]) if row is not None else False

    def cancel_by(self, run_id: str) -> str:
        with self._lock:
            row = self._db.execute(
                "SELECT cancel_by FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return str(row[0]) if row is not None and row[0] else "request"

    def node_rows(self, run_id: str) -> list[NodeRow]:
        with self._lock:
            rows = self._db.execute(
                "SELECT run_id, name, seq, status, started_at, finished_at, error"
                " FROM nodes WHERE run_id = ? ORDER BY seq",
                (run_id,),
            ).fetchall()
        return [
            NodeRow(
                run_id=row[0],
                name=row[1],
                seq=row[2],
                status=row[3],
                started_at=row[4],
                finished_at=row[5],
                error=row[6],
            )
            for row in rows
        ]

    def completed_nodes(self, run_id: str) -> list[str]:
        return [row.name for row in self.node_rows(run_id) if row.status == "completed"]

    def max_seq(self, run_id: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT MAX(seq) FROM nodes WHERE run_id = ?", (run_id,)
            ).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else 0

    def state_before(self, run_id: str, node_name: str) -> RunState:
        """The state at the start of ``node_name``: the previous node's output."""
        rows = self.node_rows(run_id)
        target = next((row for row in rows if row.name == node_name), None)
        if target is None:
            raise RunStateError(f"run {run_id!r} has no node named {node_name!r}")
        previous = [row for row in rows if row.seq < target.seq]
        if not previous:
            return self.initial_state(run_id)
        with self._lock:
            row = self._db.execute(
                "SELECT state_json FROM nodes WHERE run_id = ? AND seq = ?",
                (run_id, max(item.seq for item in previous)),
            ).fetchone()
        if row is None or row[0] is None:  # pragma: no cover - defensive
            return self.initial_state(run_id)
        return RunState.model_validate_json(row[0])

    def list_runs(self, limit: int = 50) -> list[RunRow]:
        if limit < 1:
            return []
        with self._lock:
            rows = self._db.execute(
                f"{self._RUN_COLUMNS} ORDER BY r.created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_run_row(row) for row in rows]

    # -- saved answers (phase 33) ------------------------------------------

    def set_saved(self, run_id: str, *, title: str) -> SavedRun:
        """Name a run's answer, or rename it. Nothing about the run is written.

        The row is an upsert keyed by the run id. A re-save keeps the original
        ``saved_at``, so renaming an answer does not move it to the top of a
        list ordered by when it was kept.
        """
        named = title.strip()
        if not named:
            raise RunStateError("a saved answer needs a title")
        with self._lock:
            known = self._db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if known is None:
                raise RunNotFoundError(run_id)
            row = self._db.execute(
                "SELECT saved_at FROM saved WHERE run_id = ?", (run_id,)
            ).fetchone()
            saved_at = str(row[0]) if row is not None else now_ts()
            self._db.execute(
                "INSERT INTO saved (run_id, title, saved_at) VALUES (?, ?, ?)"
                " ON CONFLICT(run_id) DO UPDATE SET title = excluded.title,"
                " saved_at = excluded.saved_at",
                (run_id, named, saved_at),
            )
        return SavedRun(run_id=run_id, title=named, saved_at=saved_at)

    def clear_saved(self, run_id: str) -> bool:
        """Forget a name. Returns False when the run was not saved."""
        with self._lock:
            cursor = self._db.execute("DELETE FROM saved WHERE run_id = ?", (run_id,))
            return cursor.rowcount > 0

    def delete_run(self, run_id: str) -> bool:
        """Remove a run's state row, its node history and its saved name.

        One transaction, so a delete that fails leaves the row readable rather
        than half removed. The trace and ledger are the caller's to remove:
        they live outside this database (phase 37).
        """
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._db.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))
                removed = cursor.rowcount > 0
                self._db.execute("DELETE FROM nodes WHERE run_id = ?", (run_id,))
                self._db.execute("DELETE FROM saved WHERE run_id = ?", (run_id,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return removed

    def saved_row(self, run_id: str) -> SavedRun | None:
        with self._lock:
            row = self._db.execute(
                "SELECT run_id, title, saved_at FROM saved WHERE run_id = ?", (run_id,)
            ).fetchone()
        return None if row is None else _saved_row(row)

    def saved_rows(self) -> list[SavedRun]:
        """Every named answer, newest save first."""
        with self._lock:
            rows = self._db.execute(
                "SELECT run_id, title, saved_at FROM saved ORDER BY saved_at DESC, run_id"
            ).fetchall()
        return [_saved_row(row) for row in rows]

    def saved_map(self) -> dict[str, SavedRun]:
        """Every named answer by run id, for a listing that joins per row."""
        return {saved.run_id: saved for saved in self.saved_rows()}


def _saved_row(row: tuple[object, ...]) -> SavedRun:
    return SavedRun(run_id=str(row[0]), title=str(row[1]), saved_at=str(row[2]))


def _run_row(row: tuple[object, ...]) -> RunRow:
    return RunRow(
        run_id=str(row[0]),
        mode=str(row[1]),
        status=str(row[2]),
        phase=str(row[3]),
        created_at=str(row[4]),
        updated_at=str(row[5]),
        cancel_requested=bool(row[6]),
        completed_nodes=int(str(row[7])),
    )


@dataclass(frozen=True)
class RunContext:
    """Everything a node is allowed to touch, for one run.

    The context is explicit for the same reason
    :class:`~mas.agents.context.AgentContext` is: a node that needs a model, a
    tool, a ledger or the trace receives it, so a test can hand it fakes and a
    node cannot reach past what it was given.
    """

    settings: Settings
    trace: TraceStore
    run_id: str
    store: RunStore
    ledger: LedgerStore
    snapshots: SnapshotStore
    registry: Registry
    permissions: Permissions
    supervisor: Supervisor
    budget: RunBudget
    max_sources: int = 4
    max_claims_per_source: int = 4
    concurrency: int = 2
    clock: Callable[[], float] = time.monotonic
    # Phase 11: the bounded wider search. ``breadth_enabled=False`` is the
    # setting-driven path where the node is not in the graph at all; a context
    # built without a breadth report is the pre-phase run.
    breadth_enabled: bool = True
    breadth_max_seconds: float = 45.0
    breadth_min_remaining_s: float = 30.0
    # Phase 15: the capture index a node may reuse from, or ``None`` when the
    # setting is off. The window and the per-run bypass are not here: the window
    # is settings (``cache.max_age_s``) and the bypass is a fact about the run
    # (``RunState.fresh``), so a resumed run keeps the decision it started with.
    cache: SourceCache | None = None
    # Phase 32: the parent a follow-up stands on. ``None`` on every other run,
    # and the only thing a follow-up may take from another run besides captures.
    follow_up: FollowUp | None = None

    def agent(self) -> AgentContext:
        """The agent context for this run, sharing one budget and one ledger."""
        return AgentContext(
            supervisor=self.supervisor,
            settings=self.settings,
            trace=self.trace,
            run_id=self.run_id,
            ledger=self.ledger,
            budget=self.budget,
        )

    def sync_counters(self, state: RunState) -> None:
        """Copy the supervisor's health counters onto the state."""
        health = self.supervisor.health()
        state.counters.model_calls = health.calls
        state.counters.retries = health.retries
        # A scripted supervisor (a test seam, an eval stub) has no chain
        # records; the absence is "no troubled call", not a missing contract.
        records = getattr(self.supervisor, "call_records", None)
        state.model_calls = records() if callable(records) else []

    def emit(self, kind: str, payload: dict[str, object]) -> None:
        """Append one event for this run; no trace means no event."""
        self.trace.append(self.run_id, kind, payload)

    def for_run(
        self, run_id: str, *, supervisor: Supervisor, concurrency: int | None = None
    ) -> RunContext:
        """A context for ``run_id`` sharing this context's stores and settings.

        Used by replay, which reuses the trace, registry, snapshots and
        permissions but needs its own ledger, supervisor and budget.
        """
        ledger = LedgerStore(
            self.settings.ledger_dir,
            run_id,
            trace=self.trace,
            snapshots=self.snapshots,
        )
        budget = self.settings.budgets.to_budget()
        budget.stop_check = lambda: self.store.cancel_requested(run_id)
        return replace(
            self,
            run_id=run_id,
            ledger=ledger,
            supervisor=supervisor,
            budget=budget,
            concurrency=self.concurrency if concurrency is None else concurrency,
            # A replay must not reach the web: the wider search's queries would
            # be live calls, and a capture cannot be replayed. With the flag
            # off the node is a no-op; a run whose captures the replay starts
            # after already has its evidence in the state it replays from.
            breadth_enabled=False,
        )


@dataclass(frozen=True)
class ReplayReport:
    """The outcome of replaying a recorded run against its own responses."""

    run_id: str
    original_run_id: str
    start_node: str
    status: str
    ok: bool
    claims_total: int
    claims_matched: int
    verdicts_total: int
    verdicts_matched: int
    duration_ms: int = 0
    detail: str | None = None
    mismatches: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "original_run_id": self.original_run_id,
            "ok": self.ok,
            "status": self.status,
            "claims_total": self.claims_total,
            "claims_matched": self.claims_matched,
            "verdicts_total": self.verdicts_total,
            "verdicts_matched": self.verdicts_matched,
            "duration_ms": self.duration_ms,
            "detail": self.detail,
        }


class Graph:
    """An ordered node list and the context its nodes run in."""

    def __init__(self, nodes: Sequence[Node], ctx: RunContext) -> None:
        if not nodes:
            raise RunStateError("a graph needs at least one node")
        names = [node.name for node in nodes]
        if len(set(names)) != len(names):
            raise RunStateError(f"node names must be unique, got {names}")
        self.nodes: tuple[Node, ...] = tuple(nodes)
        self.ctx = ctx

    # -- running -----------------------------------------------------------

    async def run(self, state: RunState, *, nodes: Sequence[Node] | None = None) -> RunState:
        """Run every node not already completed, then the terminal event."""
        if state.status in TERMINAL_STATUSES:
            raise RunStateError(f"run {state.run_id} is already {state.status}")
        if state.run_id != self.ctx.run_id:
            raise RunStateError(
                f"state belongs to {state.run_id!r}, context runs {self.ctx.run_id!r}"
            )
        if self.ctx.store.run_row(state.run_id) is None:
            self.ctx.store.create_run(state)
        try:
            final = await self._run_nodes(state, nodes or self.nodes, self.ctx)
        except RunFailed as exc:
            self._finish(exc.state or state, self.ctx, error=exc)
            raise
        self._finish(final, self.ctx)
        return final

    async def resume(self, run_id: str, *, nodes: Sequence[Node] | None = None) -> RunState:
        """Continue a run from its first node with no completed row (phase 39).

        The run may be ``interrupted`` (a process died), ``failed`` (a node gave
        up, commonly because the provider did), ``queued`` (the API never got to
        it) or ``running`` with no live writer. A finished or cancelled run is
        refused: one has nothing left to do, the other is a decision the person
        made. Completed nodes are never re-run - SQLite is the authority on what
        completed, because a process can die after the node row commits and
        before the next event is written - and the fact that the run was resumed,
        from which node, is written to the state and to the trace.
        """
        if self.ctx.run_id != run_id:
            raise RunStateError(
                f"a resume context must be bound to {run_id!r}, not {self.ctx.run_id!r}"
            )
        state = self.ctx.store.load_state(run_id)
        if state.status not in RESUMABLE_STATUSES:
            raise RunNotResumableError(
                f"run {run_id} is {state.status} and cannot be resumed; only a run "
                "that stopped before finishing (failed, interrupted or queued) can be"
            )
        # Hold the run's writer for this attempt. A resumed run has none, and the
        # nodes that call the model in a pool append from several threads; a
        # writer held elsewhere is refused here, which is the only honest "two
        # writers" case (this store's own writer is reused).
        try:
            self.ctx.trace.hold_run(run_id)
        except TraceLockedError as exc:
            raise RunNotResumableError(
                f"run {run_id} is being written by another process; stop that process "
                "first, then resume"
            ) from exc
        completed = self.ctx.store.completed_nodes(run_id)
        planned = list(nodes or self.nodes)
        from_node = next((node.name for node in planned if node.name not in completed), "")
        # ``resumed_after`` is what the run was when the resume was accepted; a
        # run resumed straight from the CLI was never flipped to ``queued``, so
        # its own status is the answer.
        before = state.resumed_after or state.status
        state.completed_nodes = list(completed)
        state.cancel_requested = self.ctx.store.cancel_requested(run_id)
        state.status = "running"
        state.error = None
        state.resumes += 1
        state.resumed_from = from_node
        state.note(
            f"resumed: continued at {from_node or 'the end'} after the run was {before}; "
            f"{len(completed)} completed node(s) were not run again"
        )
        state.touch()
        self.ctx.store.save_state(state)
        self.ctx.emit(
            "run.resumed",
            {
                "from_node": from_node,
                "status_before": before,
                "attempt": state.resumes,
                "completed": list(completed),
            },
        )
        return await self.run(state, nodes=nodes)

    async def _run_nodes(self, state: RunState, nodes: Sequence[Node], ctx: RunContext) -> RunState:
        seq = ctx.store.max_seq(state.run_id)
        completed = set(state.completed_nodes) | set(ctx.store.completed_nodes(state.run_id))
        total = len(nodes)
        for index, node in enumerate(nodes):
            if state.status in TERMINAL_STATUSES:
                return state
            if node.name in completed:
                continue
            if self._cancel_now(state, ctx):
                return state
            started_at = now_ts()
            started = ctx.clock()
            ctx.emit("phase.started", {"phase": node.name})
            try:
                result = await node.run(state, ctx)
            except Exception as exc:
                seq += 1
                raise self._fail_node(
                    state,
                    ctx,
                    node=node,
                    exc=exc,
                    seq=seq,
                    started_at=started_at,
                    started=started,
                    cancelled=self._cancel_now(state, ctx),
                ) from exc
            if result.state.run_id != state.run_id:
                raise RunStateError(
                    f"node {node.name!r} returned a state for {result.state.run_id!r}"
                )
            state = result.state
            state.phase = node.name
            state.completed_nodes = [*state.completed_nodes, node.name]
            state.touch()
            seq += 1
            ctx.store.save_node(
                state,
                name=node.name,
                seq=seq,
                status="completed",
                started_at=started_at,
                finished_at=state.updated_at,
            )
            ctx.emit(
                "phase.finished",
                {
                    "phase": node.name,
                    "ok": True,
                    "duration_ms": _elapsed_ms(started, ctx.clock),
                },
            )
            ctx.emit(
                "progress",
                {
                    "phase": node.name,
                    "done": index + 1,
                    "total": total,
                    "label": result.label or f"{node.name} done",
                },
            )
            if self._cancel_now(state, ctx):
                return state
            completed.add(node.name)
        if state.status == "running":
            state.status = "succeeded"
            state.touch()
        return state

    def _fail_node(  # noqa: PLR0913 - one argument per part of the record
        self,
        state: RunState,
        ctx: RunContext,
        *,
        node: Node,
        exc: BaseException,
        seq: int,
        started_at: str,
        started: float,
        cancelled: bool,
    ) -> RunFailed:
        """Persist a node that raised, then return the failure to raise.

        A node that died because the person cancelled the run is the cancel,
        not a failure. The supervisor refuses an in-flight call once the flag
        is set, so the node raises; with one worker a cancel usually landed
        between nodes, and with two it lands inside one.

        The cancel is decided *before* the row is written. A run that ends
        cancelled must never be recorded as failed on the way there: every
        reader of ``/runs`` treats a terminal status as final, so a failed row
        that exists for a millisecond is still read as the answer (phase 39,
        ``test_one_build_can_be_cancelled_...`` caught exactly that flicker).
        """
        state.phase = node.name
        state.status = "cancelled" if cancelled else "failed"
        if cancelled:
            state.error = None
        else:
            state.error = f"{node.name}: {exc}"
            state.model_calls = ctx.supervisor.call_records()
            failed_calls = [record for record in state.model_calls if record.outcome == "failed"]
            for line in model_account_lines(failed_calls):
                state.note(f"models: {line}")
        state.touch()
        ctx.store.save_node(
            state,
            name=node.name,
            seq=seq,
            status="failed",
            started_at=started_at,
            finished_at=state.updated_at,
            error=None if cancelled else str(exc),
        )
        ctx.emit(
            "phase.finished",
            {
                "phase": node.name,
                "ok": False,
                "duration_ms": _elapsed_ms(started, ctx.clock),
            },
        )
        return RunFailed(
            state.run_id,
            node.name,
            str(exc),
            kind="cancelled" if cancelled else _failure_kind(exc),
            cause=exc,
            state=state,
        )

    def _cancel_now(self, state: RunState, ctx: RunContext) -> bool:
        """Honour a cancel request that arrived while the process was running."""
        if not (state.cancel_requested or ctx.store.cancel_requested(state.run_id)):
            return False
        state.cancel_requested = True
        state.status = "cancelled"
        state.touch()
        return True

    def _finish(self, state: RunState, ctx: RunContext, *, error: RunFailed | None = None) -> None:
        """Persist the final status, then write exactly one terminal event."""
        if error is not None and state.status != "cancelled":
            state.status = "failed"
        state.touch()
        ctx.store.save_state(state)
        if state.status == "cancelled":
            ctx.emit("run.cancelled", {"by": ctx.store.cancel_by(state.run_id)})
            return
        if state.status == "failed":
            ctx.emit(
                "run.failed",
                {
                    "kind": error.kind if error is not None else "error",
                    "message": state.error or (error.message if error is not None else "failed"),
                    "model_calls": _model_calls_payload(state),
                },
            )
            return
        summary = ctx.trace.summarize(state.run_id)
        ctx.emit(
            "run.finished",
            {
                "status": "degraded" if state.degraded else "ok",
                "duration_ms": _ms_since(state.started_at, now_ts()),
                "cost_usd": summary.cost_usd if summary.responses else None,
                "degraded_causes": [cause.code for cause in state.degraded_causes],
                "model_calls": _model_calls_payload(state),
            },
        )

    # -- replay ------------------------------------------------------------

    async def replay(  # noqa: PLR0915 - one linear replay, kept readable
        self,
        run_id: str,
        *,
        node: str | None = None,
        recorded: Sequence[RecordedResponse] | None = None,
    ) -> ReplayReport:
        """Re-run a recorded run from ``node`` (default: after the last capture).

        ``recorded`` is the recording to use, defaulting to the run's own trace.
        Passing a shorter one is how a test proves :class:`ReplayExhausted`.
        """
        ctx = self.ctx
        original = ctx.store.load_state(run_id)
        names = [item.name for item in self.nodes]
        start = node or self.default_start_node(run_id)
        if start not in names:
            raise RunStateError(f"no node named {start!r}; the graph has {names}")
        base = ctx.store.state_before(run_id, start)
        suffix = self.nodes[names.index(start) :]
        recording = (
            list(recorded) if recorded is not None else recorded_from_trace(ctx.trace, run_id)
        )
        if not recording:
            raise RunStateError(
                f"run {run_id!r} recorded no replayable responses (an older trace has no "
                "response blobs)"
            )
        replay_run_id = ctx.trace.start_run(f"replay:{original.mode}")
        state = base.model_copy(deep=True)
        state.run_id = replay_run_id
        state.mode = f"replay:{original.mode}"
        state.status = "running"
        state.phase = "created"
        state.error = None
        state.answer = None
        state.cancel_requested = False
        state.completed_nodes = []
        state.started_at = now_ts()
        state.touch()
        ctx.store.create_run(state)
        provider = RecordedProvider(recording)
        supervisor = Supervisor(
            ctx.settings,
            providers={"gateway": provider},
            trace=ctx.trace,
            run_id=replay_run_id,
        )
        replay_ctx = ctx.for_run(replay_run_id, supervisor=supervisor)
        ctx.trace.append(
            replay_run_id,
            "replay.started",
            {
                "original_run_id": run_id,
                "start_node": start,
                "responses": len(recording),
            },
        )
        started = ctx.clock()
        failure: RunFailed | None = None
        try:
            self._seed_ledger(run_id, base, start, replay_ctx)
            try:
                state = await self._run_nodes(state, suffix, replay_ctx)
            except RunFailed as exc:
                failure = exc
                state = exc.state or state
            claims_total, claims_matched, verdicts_total, verdicts_matched, mismatches = (
                self._compare(run_id, replay_ctx)
            )
        except Exception as exc:
            # A replay creates its own run before it can fail. Without this, a
            # replay that stops while seeding - a capture the ledger no longer
            # holds - leaves a run marked "running" that nothing will write.
            self._fail_replay(replay_run_id, state, exc)
            raise
        status = (
            "failed" if failure is not None else ("matched" if not mismatches else "mismatched")
        )
        detail = "; ".join(mismatches[:5]) or None
        if failure is not None:
            detail = failure.message if detail is None else f"{failure.message}; {detail}"
        report = ReplayReport(
            run_id=replay_run_id,
            original_run_id=run_id,
            start_node=start,
            status=status,
            ok=status == "matched",
            claims_total=claims_total,
            claims_matched=claims_matched,
            verdicts_total=verdicts_total,
            verdicts_matched=verdicts_matched,
            duration_ms=_elapsed_ms(started, ctx.clock),
            detail=detail,
            mismatches=tuple(mismatches),
        )
        ctx.trace.append(replay_run_id, "replay.finished", report.as_payload())
        self._finish_replay(state, replay_ctx, failure)
        if failure is not None:
            if isinstance(failure.cause, ReplayExhausted):
                raise failure.cause
            raise failure
        if state.status != "succeeded":
            raise RunFailed(
                replay_run_id,
                state.phase,
                state.error or "the replayed run did not succeed",
                state=state,
            )
        return report

    def _finish_replay(self, state: RunState, ctx: RunContext, failure: RunFailed | None) -> None:
        if failure is not None and state.status != "cancelled":
            state.status = "failed"
        state.touch()
        ctx.store.save_state(state)
        if state.status == "failed":
            ctx.emit(
                "run.failed",
                {
                    "kind": failure.kind if failure is not None else "error",
                    "message": state.error or "replay failed",
                    "model_calls": _model_calls_payload(state),
                },
            )
            return
        if state.status == "cancelled":
            ctx.emit("run.cancelled", {"by": ctx.store.cancel_by(state.run_id)})
            return
        summary = ctx.trace.summarize(state.run_id)
        ctx.emit(
            "run.finished",
            {
                "status": "degraded" if state.degraded else "ok",
                "duration_ms": _ms_since(state.started_at, now_ts()),
                "cost_usd": summary.cost_usd if summary.responses else None,
                "degraded_causes": [cause.code for cause in state.degraded_causes],
                "model_calls": _model_calls_payload(state),
            },
        )

    def _fail_replay(self, run_id: str, state: RunState, exc: BaseException) -> None:
        """Give a replay that could not start a terminal state and its reason.

        The replay run already exists when seeding runs. If seeding raises - the
        common case is a capture the ledger no longer holds - the run would stay
        ``running`` for ever, because no worker owns it. It is marked failed and
        a terminal event is written, exactly once.
        """
        state.status = "failed"
        state.error = f"replay: {type(exc).__name__}: {exc}"
        state.touch()
        try:
            self.ctx.store.save_state(state)
        except Exception:  # pragma: no cover - a failure to record a failure
            return
        try:
            if self.ctx.trace.summarize(run_id).status == "running":
                self.ctx.trace.append(
                    run_id,
                    "run.failed",
                    {"kind": "replay", "message": state.error},
                )
        except Exception:  # pragma: no cover - the trace is already unwritable
            pass

    def _seed_ledger(
        self, original_run_id: str, base: RunState, start: str, ctx: RunContext
    ) -> None:
        """Copy the prefix's claims (and, when already done, their verdicts).

        A replay run has its own ledger. The claims the prefix produced are part
        of the state it starts from, so they are restored — with their ids, which
        are content-derived and therefore stable — before the suffix runs.
        Verdicts are restored only when the chosen node is *after* the node that
        produced them; otherwise the replayed validation would append version 2
        to a seeded version 1 and the comparison would compare two different
        things.
        """
        if not base.claims:
            return
        original = LedgerStore(ctx.settings.ledger_dir, original_run_id)
        seed_verdicts = self._seed_verdicts(original_run_id, start)
        for claim_id in base.claims:
            record = original.record(claim_id)
            if record is None:  # pragma: no cover - a state naming a missing claim
                continue
            claim = record.claim.model_copy(update={"run_id": ctx.run_id})
            try:
                text = ctx.snapshots.get(claim.source_sha256)
            except SnapshotNotFoundError as exc:
                raise RunStateError(
                    f"the replay cannot start at {start!r}: claim {claim_id} rests on "
                    f"source {claim.source_id}, whose capture {claim.source_sha256} is "
                    "not in the ledger (pruned or damaged). The evidence is gone, so "
                    "the claim cannot be rebuilt; replay from an earlier node that "
                    "fetches the page again, or keep the capture."
                ) from exc
            ctx.ledger.add_claim(claim, snapshot_text=text, reuse=True)
            if seed_verdicts:
                for version in record.versions:
                    ctx.ledger.add_verdict(version)

    def _seed_verdicts(self, run_id: str, start: str) -> bool:
        names = [item.name for item in self.nodes]
        phase: str | None = None
        last_verdict_phase: str | None = None
        for event in self.ctx.trace.read(run_id):
            if isinstance(event, PhaseStartedEvent):
                phase = event.payload.phase
            elif isinstance(event, ClaimVerdictEvent) and phase in names:
                last_verdict_phase = phase
        if last_verdict_phase is None:
            return False
        return names.index(start) > names.index(last_verdict_phase)

    def _compare(
        self, original_run_id: str, ctx: RunContext
    ) -> tuple[int, int, int, int, list[str]]:
        original = {
            record.claim.claim_id: record
            for record in LedgerStore(ctx.settings.ledger_dir, original_run_id).records()
        }
        replay = {record.claim.claim_id: record for record in ctx.ledger.records()}
        mismatches: list[str] = []
        claims_matched = 0
        for claim_id, expected in original.items():
            actual = replay.get(claim_id)
            if actual is None:
                mismatches.append(f"claim {claim_id} missing from the replay")
                continue
            if _claim_key(actual.claim) != _claim_key(expected.claim):
                mismatches.append(f"claim {claim_id} differs from the original")
                continue
            claims_matched += 1
        for claim_id in replay.keys() - original.keys():
            mismatches.append(f"claim {claim_id} exists only in the replay")
        verdicts_matched = 0
        for claim_id, expected in original.items():
            actual = replay.get(claim_id)
            if actual is None:
                continue
            if _verdict_key(actual) == _verdict_key(expected):
                verdicts_matched += 1
            else:
                mismatches.append(f"verdict for {claim_id} differs from the original")
        return len(original), claims_matched, len(original), verdicts_matched, mismatches

    def default_start_node(self, run_id: str) -> str:
        """The first node after the last one that captured a source.

        A capture cannot be replayed: it is a live fetch that mints a new source
        id. Everything after the last capture can be. A graph that captures
        nothing starts at its first node.
        """
        names = [item.name for item in self.nodes]
        phase: str | None = None
        captures: list[str] = []
        for event in self.ctx.trace.read(run_id):
            if isinstance(event, PhaseStartedEvent):
                phase = event.payload.phase
            elif isinstance(event, SourceCapturedEvent) and phase in names:
                captures.append(phase)
        if not captures:
            return names[0]
        last = max(names.index(name) for name in captures)
        return names[min(last + 1, len(names) - 1)]


def _claim_key(claim: Claim) -> tuple[object, ...]:
    return (
        claim.text,
        claim.quote,
        claim.quote_offset,
        claim.source_id,
        claim.source_sha256,
    )


def _verdict_key(record: ClaimRecord) -> tuple[tuple[object, ...], ...]:
    return tuple(
        (
            version.version,
            version.verdict,
            version.method,
            version.reason,
            version.validator_model,
            version.evidence_quote,
            version.evidence_offset,
        )
        for version in record.versions
    )


def _failure_kind(exc: BaseException) -> str:
    if isinstance(exc, SupervisorError):
        return exc.last_kind
    # A node that knows its own failure taxonomy names it here. Phase 7's
    # ComputerRefused uses this so run.failed.kind says "resolution_changed"
    # rather than the exception class name.
    explicit = getattr(exc, "error_kind", None)
    if isinstance(explicit, str) and explicit:
        return explicit
    if isinstance(exc, ReplayExhausted):
        return "replay_exhausted"
    if isinstance(exc, TraceError):
        return "trace"
    return type(exc).__name__


def _elapsed_ms(started: float, clock: Callable[[], float]) -> int:
    return max(0, int((clock() - started) * 1000))


def _model_calls_payload(state: RunState) -> list[dict[str, Any]]:
    """The state's model account, in the terminal event's wire shape."""
    return [record.model_dump(mode="json") for record in state.model_calls]


def request_cancel(store: RunStore, run_id: str, *, by: str = "cli") -> bool:
    """Ask a run to stop at its next node boundary. Works from any process."""
    return store.request_cancel(run_id, by=by)


__all__ = [
    "STATE_FILENAME",
    "Graph",
    "Node",
    "NodeResult",
    "NodeRow",
    "ReplayReport",
    "RunContext",
    "RunFailed",
    "RunNotFoundError",
    "RunNotResumableError",
    "RunRow",
    "RunStateError",
    "RunStore",
    "SavedRun",
    "request_cancel",
]
