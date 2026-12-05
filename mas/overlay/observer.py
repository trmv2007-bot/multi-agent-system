"""The overlay is driven by the trace, not by the agent.

The agent code has no UI in it: it emits ``action.requested`` and
``action.completed`` like any other audited step. This observer tails the run's
own trace file and animates on those events, so the thing a person sees is a
reading of the record rather than a second, parallel story the agent tells.

That also means the overlay works for a run started by another process: the
trace is the interface. Escape calls back into the run's cancel flag, and the
engine's action loop notices before the next action, so at most the in-flight
action completes.

Nothing in this module imports Tk. The driver is a protocol, which is what lets
the mapping (``action.requested`` -> aim, ``action.completed`` -> pulse,
terminal -> stop) be tested with a fake driver and no display.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from typing import Any, Final, Protocol, runtime_checkable

TERMINAL_KINDS: Final[frozenset[str]] = frozenset({"run.finished", "run.failed", "run.cancelled"})
ACTION_REQUESTED: Final = "action.requested"
ACTION_COMPLETED: Final = "action.completed"
POLL_S: Final = 0.04


@runtime_checkable
class CursorDriver(Protocol):
    """What the observer needs from a cursor: aim, complete, hide, stop."""

    def aim(self, text: str, x: float, y: float) -> None: ...

    def complete(self) -> None: ...

    def hide(self) -> None: ...

    def stop(self) -> None: ...


@runtime_checkable
class TraceReader(Protocol):
    """The read half of :class:`mas.trace.TraceStore`, which is all this needs."""

    def read(self, run_id: str, since_seq: int = 0) -> Iterable[Any]: ...


@runtime_checkable
class CancelFlag(Protocol):
    """The store's cross-process cancel switch."""

    def request_cancel(self, run_id: str, *, by: str = "request") -> bool: ...


def action_label(payload: Any) -> str:
    """A person's words for one action: ``Click "Save button"``."""
    action = str(getattr(payload, "action", "") or "action")
    target = str(getattr(payload, "target", "") or "")
    words = {
        "mouse.click": "Click",
        "mouse.move": "Move to",
        "keyboard.type": "Type in",
        "keyboard.key": "Press",
        "scroll": "Scroll",
        "window.focus": "Focus",
        "screen.capture": "Look at",
        "window.list": "Read",
    }
    verb = words.get(action, action)
    return f'{verb} "{target}"' if target else verb


class OverlayObserver:
    """Tails one run's trace and drives one cursor driver."""

    def __init__(  # noqa: PLR0913 - one keyword per collaborator
        self,
        *,
        trace: TraceReader,
        run_id: str,
        driver: CursorDriver,
        store: CancelFlag | None = None,
        poll_s: float = POLL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._trace = trace
        self._run_id = run_id
        self._driver = driver
        self._store = store
        self._poll_s = max(0.005, float(poll_s))
        self._clock = clock
        self._last_seq = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._escaped = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Start the tail thread."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="mas-overlay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Stop the tail thread and close the cursor."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        self._driver.stop()

    def escape(self) -> None:
        """Escape was pressed: hide the cursor and request cancellation once."""
        with self._lock:
            if self._escaped:
                return
            self._escaped = True
        self._driver.hide()
        if self._store is not None:
            self._store.request_cancel(self._run_id, by="escape")

    # -- the loop ----------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self._poll_s)
        self._driver.stop()

    def poll_once(self) -> int:
        """Apply every event written since the last poll. Returns how many."""
        applied = 0
        try:
            events = list(self._trace.read(self._run_id, since_seq=self._last_seq))
        except Exception:  # a trace that is not there yet is not an error
            return 0
        for event in events:
            seq = int(getattr(event, "seq", 0) or 0)
            if seq <= self._last_seq:
                continue
            self._last_seq = seq
            self._apply(event)
            applied += 1
            if self._stop.is_set():
                break
        return applied

    def _apply(self, event: Any) -> None:
        kind = str(getattr(event, "kind", ""))
        payload = getattr(event, "payload", None)
        if kind == ACTION_REQUESTED:
            x = getattr(payload, "x", None)
            y = getattr(payload, "y", None)
            if x is not None and y is not None:
                self._driver.aim(action_label(payload), float(x), float(y))
            else:
                self._driver.aim(action_label(payload), 0.5, 0.5)
        elif kind == ACTION_COMPLETED:
            self._driver.complete()
        elif kind in TERMINAL_KINDS:
            self._stop.set()


def attach_overlay(
    *,
    settings: Any,
    trace: TraceReader,
    run_id: str,
    store: CancelFlag | None = None,
    enabled: bool,
) -> OverlayObserver | None:
    """Build and start the overlay for a run, or construct nothing.

    ``enabled`` is the CLI's ``--cursor``/``--no-cursor`` and ``MAS_CURSOR``;
    when it is false no window, thread or Tk interpreter exists.
    """
    from mas.overlay.geometry import OverlayTiming
    from mas.overlay.window import build_overlay

    if not enabled:
        return None
    holder: list[OverlayObserver] = []
    overlay = build_overlay(
        enabled=True,
        timing=OverlayTiming.from_settings(settings),
        on_escape=lambda: holder[0].escape() if holder else None,
    )
    if overlay is None:  # pragma: no cover - build_overlay only returns None when disabled
        return None
    observer = OverlayObserver(trace=trace, run_id=run_id, driver=overlay, store=store)
    holder.append(observer)
    overlay.start()
    observer.start()
    return observer


__all__ = [
    "CursorDriver",
    "OverlayObserver",
    "TraceReader",
    "action_label",
    "attach_overlay",
]
