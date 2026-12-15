"""Crash-safe append-only trace storage.

A run's trace is one JSONL file at ``<base>/runs/<run_id>/events.jsonl`` and a
derived SQLite index at ``<base>/index.db``. The file is the truth; the index
can always be rebuilt from it.

The write path is built for a Windows box whose process can be killed between
any two instructions:

* one event per line, written with a single ``write`` call, then flushed and
  fsynced, so a returned :meth:`TraceStore.append` means the event is on disk;
* the index row is written after the line is durable, so the index can lag the
  file but never lead it;
* a writer holds an OS-level byte lock on the run's ``writer.lock`` for its
  whole life, so a second writer is refused instead of interleaving, and a
  killed process releases the lock with its file handles;
* opening a writer repairs a torn final line by truncating back to the last
  complete event before appending. Without that repair the next append would
  glue itself onto the fragment and become unreadable too.

The read path never raises on garbage at the tail. It returns every complete
event before the damage and stops; :meth:`TraceStore.last_seq` reports the last
good seq so a writer can continue without a gap.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Final

from pydantic import BaseModel, Field

from mas.contracts import (
    EMPTY_DIGEST,
    ContractError,
    ModelFailureEvent,
    ModelRequestEvent,
    ModelResponseEvent,
    ModelRetryEvent,
    RunCancelledEvent,
    RunEvent,
    RunFailedEvent,
    RunFinishedEvent,
    build_event,
    new_run_id,
    parse_event,
)
from mas.jsonl import write_line

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

EVENTS_FILENAME: Final = "events.jsonl"
LOCK_FILENAME: Final = "writer.lock"
INDEX_FILENAME: Final = "index.db"

_RUN_ID_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


class TraceError(Exception):
    """Base class for trace store failures."""


class RunNotFoundError(TraceError):
    """No trace directory exists for this run id."""

    def __init__(self, run_id: str) -> None:
        super().__init__(f"no trace for run {run_id!r} under this store")
        self.run_id = run_id


class TraceLockedError(TraceError):
    """Another live writer already holds this run's lock."""


class TraceIndexError(TraceError):
    """The event is durable but the SQLite index could not record it."""


class RunInfo(BaseModel):
    """One row of :meth:`TraceStore.list_runs`."""

    run_id: str
    started_ts: datetime | None = None
    updated_ts: datetime | None = None
    events: int = 0
    status: str = "running"


class RunSummary(BaseModel):
    """The counters :meth:`TraceStore.summarize` derives from a trace."""

    run_id: str
    events: int = 0
    status: str = "running"
    started_ts: datetime | None = None
    updated_ts: datetime | None = None
    wall_ms: int = 0
    reported_duration_ms: int | None = None
    attempts: int = 0
    responses: int = 0
    retries_by_kind: dict[str, int] = Field(default_factory=dict)
    failures_by_kind: dict[str, int] = Field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    reported_cost_usd: float | None = None
    seq_gaps: int = 0


def _status_of(event: RunEvent) -> str | None:
    if isinstance(event, RunFinishedEvent):
        return event.payload.status
    if isinstance(event, RunFailedEvent):
        return "failed"
    if isinstance(event, RunCancelledEvent):
        return "cancelled"
    return None


def _clear_bad_lines(path: Path) -> int:
    """Truncate ``path`` back to its last complete event. Returns last seq.

    A line that does not parse ends the good prefix: with one writer and one
    fsynced event per append, damage can only be at the tail, so everything
    from the first bad line on is an unfinished write.
    """
    if not path.exists() or path.stat().st_size == 0:
        return 0
    good_end = 0
    last_seq = 0
    with path.open("rb") as handle:
        for raw in handle:
            line = raw.strip()
            if not line:
                break
            try:
                event = parse_event(line)
            except (ContractError, ValueError):
                break
            good_end += len(raw)
            last_seq = event.seq
    needs_newline = False
    if good_end:
        with path.open("rb") as handle:
            handle.seek(good_end - 1)
            needs_newline = handle.read(1) != b"\n"
    if good_end < path.stat().st_size or needs_newline:
        with path.open("r+b") as handle:
            handle.truncate(good_end)
            if needs_newline:
                handle.seek(good_end)
                handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
    return last_seq


class _RunLock:
    """An OS-level exclusive lock on a run's lock file.

    The lock belongs to the open file handle, so the operating system releases
    it when the process dies; a crashed run never leaves a stale lock that has
    to be cleared by hand.
    """

    def __init__(self, run_dir: Path, run_id: str) -> None:
        self._path = run_dir / LOCK_FILENAME
        self._run_id = run_id
        self._handle: IO[bytes] | None = None

    def acquire(self) -> None:
        handle = self._path.open("a+b")
        try:
            if sys.platform == "win32":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise TraceLockedError(
                f"run {self._run_id!r} already has a live writer; one writer per run is allowed"
            ) from exc
        self._handle = handle

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        with suppress(OSError):
            if sys.platform == "win32":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


class _RunWriter:
    """The single writer for one run, holding both the lock and the file handle."""

    def __init__(self, run_dir: Path, run_id: str, on_event: Callable[[RunEvent], None]) -> None:
        self.run_id = run_id
        self.events_path = run_dir / EVENTS_FILENAME
        self._lock = _RunLock(run_dir, run_id)
        self._mutex = threading.Lock()
        self._on_event = on_event
        self._handle: IO[bytes] | None = None
        self._seq = 0
        self._lock.acquire()
        try:
            self._seq = _clear_bad_lines(self.events_path)
            self._handle = self.events_path.open("ab")
        except BaseException:
            self._lock.release()
            raise

    def append(self, kind: str, payload: Mapping[str, Any] | None) -> RunEvent:
        with self._mutex:
            handle = self._handle
            if handle is None:
                raise TraceError(f"writer for {self.run_id!r} is closed")
            event = build_event(run_id=self.run_id, seq=self._seq + 1, kind=kind, payload=payload)
            line = event.to_json_line().encode("utf-8") + b"\n"
            write_line(handle, line)
            self._seq = event.seq
        self._on_event(event)
        return event

    def close(self) -> None:
        with self._mutex:
            handle = self._handle
            self._handle = None
            if handle is not None:
                with suppress(OSError):
                    handle.flush()
                    os.fsync(handle.fileno())
                handle.close()
        self._lock.release()


class TraceStore:
    """A base directory holding every run's trace and one shared index."""

    def __init__(self, base_dir: str | Path) -> None:
        self.base = Path(base_dir)
        self.runs_dir = self.base / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._db: sqlite3.Connection = sqlite3.connect(
            self.base / INDEX_FILENAME, check_same_thread=False, isolation_level=None
        )
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS events ("
            " run_id TEXT NOT NULL,"
            " seq INTEGER NOT NULL,"
            " ts TEXT NOT NULL,"
            " kind TEXT NOT NULL,"
            " PRIMARY KEY (run_id, seq)"
            ")"
        )
        self._db.execute("CREATE INDEX IF NOT EXISTS events_kind ON events (kind)")
        self._db_lock = threading.Lock()
        self._writers: dict[str, _RunWriter] = {}
        self._writers_lock = threading.Lock()
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> TraceStore:  # noqa: PYI034 - Self is Python 3.11+
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with self._writers_lock:
            writers = list(self._writers.values())
            self._writers.clear()
        for writer in writers:
            writer.close()
        with self._db_lock:
            self._db.close()

    # -- write path --------------------------------------------------------

    def start_run(
        self,
        mode: str,
        input_digest: str | None = None,
        **extra: Any,
    ) -> str:
        """Create a run, hold its writer lock and append ``run.started``.

        ``extra`` adds fields to the first event's payload; the contract decides
        which ones exist (phase 7 adds ``allow_computer``). A typo fails here,
        before a run exists, because the writer validates the payload.
        """
        if self._closed:
            raise TraceError("store is closed")
        run_id = new_run_id()
        run_dir = self._safe_run_dir(run_id)
        run_dir.mkdir(parents=True, exist_ok=False)
        writer = _RunWriter(run_dir, run_id, self._index_event)
        try:
            payload: dict[str, Any] = {
                "mode": mode,
                "input_digest": input_digest or EMPTY_DIGEST,
            }
            payload.update(extra)
            writer.append("run.started", payload)
        except BaseException:
            writer.close()
            with suppress(OSError):
                (run_dir / EVENTS_FILENAME).unlink()
            with suppress(OSError):
                run_dir.rmdir()
            raise
        with self._writers_lock:
            self._writers[run_id] = writer
        return run_id

    def append(self, run_id: str, kind: str, payload: Mapping[str, Any] | None = None) -> RunEvent:
        """Append one validated event and fsync it. Returns the written event."""
        if self._closed:
            raise TraceError("store is closed")
        self._run_dir(run_id)
        writer, temporary = self._writer_for(run_id)
        try:
            return writer.append(kind, payload)
        finally:
            if temporary:
                writer.close()

    def hold_run(self, run_id: str) -> None:
        """Take this run's writer for the rest of this process's work on it.

        ``start_run`` holds a run's writer from the first event; a resumed run
        has no such writer, and without one every append built its own and
        released it again. That left a window in which two threads of one process
        - the validate and extract nodes run their calls in a pool - both tried
        to take the run's OS lock, and the second was refused by its own process
        as if a stranger held it. A resume with two claims to check hit it. The
        held writer serialises the appends and the window is gone.

        Idempotent: a run already held by this store is left as it is. The
        caller releases it with ``close_run``.
        """
        with self._writers_lock:
            if run_id in self._writers:
                return
            self._writers[run_id] = _RunWriter(
                self._run_dir(run_id), run_id, self._index_event
            )

    def close_run(self, run_id: str) -> None:
        """Release this process's writer for a run so another process can take it."""
        with self._writers_lock:
            writer = self._writers.pop(run_id, None)
        if writer is not None:
            writer.close()

    def run_is_live(self, run_id: str) -> bool:
        """True when some process holds this run's writer lock.

        The lock is the only honest "is this run still being written" signal on
        this machine: a killed process releases it with its file handles, while
        a slow run keeps holding it for as long as its worker lives. The API uses
        this at startup to mark a dead run ``interrupted`` without touching a run
        the CLI is still writing.

        Probing takes the lock for an instant and releases it. A second writer
        cannot slip in between: a live writer still owns the lock, so the probe
        is refused and reports ``True``.
        """
        with self._writers_lock:
            if run_id in self._writers:
                return True
        probe = _RunLock(self._run_dir(run_id), run_id)
        try:
            probe.acquire()
        except TraceLockedError:
            return True
        probe.release()
        return False

    def _writer_for(self, run_id: str) -> tuple[_RunWriter, bool]:
        with self._writers_lock:
            held = self._writers.get(run_id)
        if held is not None:
            return held, False
        return _RunWriter(self._run_dir(run_id), run_id, self._index_event), True

    def _index_event(self, event: RunEvent) -> None:
        with self._db_lock:
            try:
                self._db.execute(
                    "INSERT OR REPLACE INTO events (run_id, seq, ts, kind) VALUES (?, ?, ?, ?)",
                    (event.run_id, event.seq, event.ts_iso(), event.kind),
                )
            except sqlite3.Error as exc:
                raise TraceIndexError(
                    f"event {event.seq} of {event.run_id!r} is durable in "
                    f"{EVENTS_FILENAME} but the index write failed; "
                    f"call rebuild_index() to repair it"
                ) from exc

    def rebuild_index(self, run_id: str | None = None) -> int:
        """Rebuild index rows from the trace files. Returns events indexed."""
        indexed = 0
        with self._db_lock:
            if run_id is None:
                self._db.execute("DELETE FROM events")
                targets = [path.name for path in self._run_dirs()]
            else:
                self._run_dir(run_id)
                self._db.execute("DELETE FROM events WHERE run_id = ?", (run_id,))
                targets = [run_id]
            for target in targets:
                for event in self.read(target):
                    self._db.execute(
                        "INSERT OR REPLACE INTO events (run_id, seq, ts, kind) VALUES (?, ?, ?, ?)",
                        (event.run_id, event.seq, event.ts_iso(), event.kind),
                    )
                    indexed += 1
        return indexed

    # -- read path ---------------------------------------------------------

    def delete_run(self, run_id: str) -> int:
        """Remove one run's trace directory and index rows.

        Returns the number of index rows removed. A missing trace is not an
        error: the state row may exist while the trace was already lost, and
        the product's delete then still gets to finish the job (phase 37).
        The writer lock is checked first: deleting a directory another process
        is appending to would turn a live run into a torn one.
        """
        if self._closed:
            raise TraceError("store is closed")
        if not _RUN_ID_RE.fullmatch(run_id):
            raise TraceError(f"invalid run id: {run_id!r}")
        with self._writers_lock:
            if run_id in self._writers:
                raise TraceError(f"run {run_id!r} is still being written by this process")
        run_dir = self.runs_dir / run_id
        with self._db_lock:
            row = self._db.execute(
                "SELECT COUNT(*) FROM events WHERE run_id = ?", (run_id,)
            ).fetchone()
            removed = int(row[0]) if row is not None else 0
            self._db.execute("DELETE FROM events WHERE run_id = ?", (run_id,))
        if run_dir.is_dir():
            shutil.rmtree(run_dir)
        return removed

    def read(self, run_id: str, since_seq: int = 0) -> Iterator[RunEvent]:
        """Yield every complete event with ``seq > since_seq``.

        A torn or corrupt tail ends the iteration quietly; earlier events are
        still returned. A missing run raises :class:`RunNotFoundError`.
        """
        path = self._run_dir(run_id) / EVENTS_FILENAME
        if not path.exists():
            raise RunNotFoundError(run_id)
        return self._iter_events(path, since_seq)

    @staticmethod
    def _iter_events(path: Path, since_seq: int) -> Iterator[RunEvent]:
        with path.open("rb") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    return
                try:
                    event = parse_event(line)
                except (ContractError, ValueError):
                    return
                if event.seq > since_seq:
                    yield event

    def last_seq(self, run_id: str) -> int:
        """The last good seq in the trace, or 0 when the file has none."""
        path = self._run_dir(run_id) / EVENTS_FILENAME
        if not path.exists():
            return 0
        last = 0
        with path.open("rb") as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    break
                try:
                    event = parse_event(line)
                except (ContractError, ValueError):
                    break
                last = event.seq
        return last

    def list_runs(self, limit: int = 50) -> list[RunInfo]:
        """Newest-first run listings, at most ``limit`` of them."""
        if limit < 1:
            return []
        candidates = []
        for run_dir in self._run_dirs():
            events_path = run_dir / EVENTS_FILENAME
            candidates.append((events_path.stat().st_mtime, run_dir, events_path))
        candidates.sort(key=lambda item: item[0], reverse=True)
        infos: list[RunInfo] = []
        for _, run_dir, events_path in candidates[:limit]:
            events = list(self._iter_events(events_path, 0))
            info = RunInfo(run_id=run_dir.name, events=len(events))
            if events:
                info.started_ts = events[0].ts
                info.updated_ts = events[-1].ts
                info.status = _status_of(events[-1]) or "running"
            infos.append(info)
        return infos

    def summarize(self, run_id: str) -> RunSummary:
        """Count attempts, retries, failures, tokens, cost and wall time."""
        events = list(self.read(run_id))
        summary = RunSummary(run_id=run_id, events=len(events))
        if not events:
            return summary
        summary.started_ts = events[0].ts
        summary.updated_ts = events[-1].ts
        summary.wall_ms = max(0, int((events[-1].ts - events[0].ts).total_seconds() * 1000))
        expected = 1
        cost = 0.0
        for event in events:
            if event.seq != expected:
                summary.seq_gaps += 1
            expected = event.seq + 1
            if isinstance(event, ModelRequestEvent):
                summary.attempts += 1
            elif isinstance(event, ModelResponseEvent):
                payload = event.payload
                summary.responses += 1
                summary.prompt_tokens += payload.prompt_tokens
                summary.completion_tokens += payload.completion_tokens
                cost += payload.cost_usd or 0.0
            elif isinstance(event, ModelRetryEvent):
                kind = event.payload.kind
                summary.retries_by_kind[kind] = summary.retries_by_kind.get(kind, 0) + 1
            elif isinstance(event, ModelFailureEvent):
                kind = event.payload.kind
                summary.failures_by_kind[kind] = summary.failures_by_kind.get(kind, 0) + 1
            elif isinstance(event, RunFinishedEvent):
                summary.reported_duration_ms = event.payload.duration_ms
                summary.reported_cost_usd = event.payload.cost_usd
            terminal = _status_of(event)
            if terminal is not None:
                summary.status = terminal
        summary.total_tokens = summary.prompt_tokens + summary.completion_tokens
        summary.cost_usd = round(cost, 6)
        return summary

    # -- paths -------------------------------------------------------------

    def _safe_run_dir(self, run_id: str) -> Path:
        if not _RUN_ID_RE.fullmatch(run_id):
            raise TraceError(f"invalid run id: {run_id!r}")
        return self.runs_dir / run_id

    def _run_dir(self, run_id: str) -> Path:
        path = self._safe_run_dir(run_id)
        if not path.is_dir():
            raise RunNotFoundError(run_id)
        return path

    def _run_dirs(self) -> Iterator[Path]:
        for path in self.runs_dir.iterdir():
            if path.is_dir() and (path / EVENTS_FILENAME).exists():
                yield path
