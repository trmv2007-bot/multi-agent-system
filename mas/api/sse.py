"""Server-Sent Events over a run's trace, with inclusive replay.

The framing here is fixed by ``docs/CONTRACTS.md`` §6, and the two ways a naive
implementation goes wrong are both handled explicitly:

* **Replay is inclusive.** A client reconnects with ``Last-Event-ID: 42`` and
  must receive event 42 again, then everything after it. ``TraceStore.read`` is
  exclusive, so the generator is given ``42 - 1``. At-least-once delivery is
  deliberate: a duplicate is recoverable, a gap is not.
* **The stream ends with the run, not with the connection.** After the terminal
  event (``run.finished``, ``run.failed`` or ``run.cancelled``) the generator
  returns. A run that was killed has no terminal event; its stream closes after
  a short grace period instead of hanging forever or inventing an end frame.
  No event may follow a terminal event, so the stream never appends one.

The stream reads the trace file and never touches the run's worker: closing the
browser tab closes this generator, and the run continues on its own thread.

A terminal event is not always the run's end (phase 39): resuming a failed run
appends more events to the same trace, so the stream consults the run's state
before closing on one. The state is the authority on "this run can produce no
more events"; the event is only how the stream learns it should look.

Heartbeats are SSE comments (``: keepalive``), not events: they carry no ``id:``
and must not be counted as one.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable

from mas.contracts import RunEvent
from mas.trace import TraceError, TraceStore

TERMINAL_KINDS: frozenset[str] = frozenset({"run.finished", "run.failed", "run.cancelled"})
"""The three events that end a run, and therefore a stream."""

KEEPALIVE: str = ": keepalive\n\n"
"""A comment frame: no id, no event, ignored by every EventSource client."""


def parse_last_event_id(raw: str | None) -> int | None:
    """The client's resume point, or ``None`` when it sent no header.

    Returns the *event id* (a ``seq``), not a read offset. The caller subtracts
    one, because replay is inclusive and ``read`` is exclusive. A header that is
    not a non-negative integer is a client bug, and is refused rather than
    silently treated as "start over" — starting over would look like a gap to a
    client that is deduplicating by ``seq``.
    """
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        raise ValueError("Last-Event-ID is empty")
    try:
        seq = int(value)
    except ValueError as exc:
        raise ValueError(f"Last-Event-ID must be a decimal integer, got {raw!r}") from exc
    if seq < 0:
        raise ValueError(f"Last-Event-ID must not be negative, got {seq}")
    return seq


def event_name(event: RunEvent) -> str:
    """The ``event:`` value for one event, made safe for a single header line.

    ``kind`` comes from the trace, and a trace can be written by another process.
    A newline in a value would let that process frame an extra SSE event, so the
    name is flattened. Known kinds are literals and are unaffected.
    """
    return event.kind.replace("\r", " ").replace("\n", " ").strip() or "event"


def format_frame(event: RunEvent) -> str:
    """One complete SSE frame for one trace event, with its ``seq`` as ``id:``."""
    return f"id: {event.seq}\nevent: {event_name(event)}\ndata: {event.to_json_line()}\n\n"


def is_terminal(event: RunEvent) -> bool:
    return event.kind in TERMINAL_KINDS


async def event_stream(  # noqa: C901, PLR0913 - one argument per streaming knob
    trace: TraceStore,
    run_id: str,
    *,
    start_seq: int = 0,
    status_of: Callable[[str], str | None],
    is_terminal_status: Callable[[str], bool],
    poll_s: float = 0.2,
    heartbeat_s: float = 15.0,
    terminal_grace_s: float = 2.0,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[str]:
    """Yield SSE frames for a run, replaying from ``start_seq`` (exclusive).

    ``start_seq`` is the last event the client already has: pass
    ``last_event_id - 1`` for an inclusive replay, or ``0`` to start at the first
    event. ``status_of`` returns the run's state status (``None`` when the run is
    unknown) and is the authority on "this run can produce no more events".

    The loop reads the file rather than subscribing to the writer, because a run
    may have been started by the CLI in another process. The trace is the one
    record both processes share.
    """
    since = max(0, start_seq)
    last_sent = clock()
    terminal_seen_at: float | None = None
    while True:
        try:
            events = list(trace.read(run_id, since_seq=since))
        except TraceError:
            # The run directory disappeared mid-stream (a person deleted it).
            # There is nothing honest left to send, and headers are already out.
            return
        if events:
            for event in events:
                yield format_frame(event)
            since = events[-1].seq
            last_sent = clock()
            terminal_seen_at = None
            if is_terminal(events[-1]):
                # Phase 39: a terminal event ends the stream only when the run
                # itself is over. A resumed run's trace holds the run.failed that
                # stopped it, and its state says the run is running again; closing
                # here would tell a browser the resumed run is still dead.
                status = status_of(run_id)
                if status is not None and not is_terminal_status(status):
                    continue
                return
            continue

        status = status_of(run_id)
        if status is None or is_terminal_status(status):
            # The state is terminal (or gone) but no terminal event has been read
            # yet. That happens (a) for a killed run, which will never write one,
            # (b) for the few microseconds between the engine saving the terminal
            # state and writing the event, and (c) when the run row was deleted
            # mid-stream. Wait a short grace period so (b) is delivered, then
            # close rather than hang.
            if terminal_seen_at is None:
                terminal_seen_at = clock()
            elif clock() - terminal_seen_at >= terminal_grace_s:
                return
        else:
            terminal_seen_at = None

        if clock() - last_sent >= heartbeat_s:
            yield KEEPALIVE
            last_sent = clock()
        await asyncio.sleep(poll_s)


__all__ = [
    "KEEPALIVE",
    "TERMINAL_KINDS",
    "event_name",
    "event_stream",
    "format_frame",
    "is_terminal",
    "parse_last_event_id",
]
