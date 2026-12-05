"""The cursor window: a transparent, click-through, always-on-top canvas.

This module only renders. Geometry and timing live in
:mod:`mas.overlay.geometry`, and the trace observer in
:mod:`mas.overlay.observer` decides *when* to aim; nothing here knows what a
run is. The window is created on a daemon thread inside :meth:`CursorOverlay.start`
and Tk is imported inside that thread, so importing this module works on a
machine with no display (which is every CI runner here).

Two Windows details are load-bearing:

* the root window is transparent by key colour, so the desktop shows through;
* it must be click-through, and ``WS_EX_TRANSPARENT`` has to be written *after*
  the window is mapped. Writing it before the window is on screen stops a
  layered window from compositing at all, which is the bug the old overlay hit:
  the pointer would simply never appear.

Escape is the emergency hatch. It is ignored until the window has armed (shown
at least once), then it hides the overlay and calls ``on_escape`` exactly once,
which asks the run to cancel. The run's own engine then stops between actions.
"""

from __future__ import annotations

import ctypes
import gc
import queue
import threading
import time
from collections.abc import Callable
from typing import Any, Final

from mas.overlay.geometry import (
    OverlayTiming,
    PointerState,
    Sample,
    clamp,
    label_placement,
    rounded_rect,
)

TRANSPARENT_KEY: Final = "#010203"
POINTER_SIZE: Final = 13
FRAME_MS: Final = 33
ESCAPE_KEY: Final = 0x1B
ESCAPE_POLL_FRAMES: Final = 6
VISIBLE_ALPHA: Final = 0.005
RING_PANEL_ALPHA: Final = 0.72
CHIP_HEIGHT: Final = 34

BACKGROUND: Final = "#12151C"
TEXT: Final = "#F2F4F8"
MUTED: Final = "#9AA4B2"
CHIP_EDGE: Final = "#2A3240"
POINTER_COLOR: Final = "#5B8DEF"


class Panel:
    """A small click-through window whose contents fade as one.

    Tk cannot fade a single canvas item but it can fade a whole window, so the
    ring and the action chip each get their own window, positioned once per
    action and only ever changed by alpha afterwards.
    """

    def __init__(self, tk: Any, root: Any) -> None:
        self.window = tk.Toplevel(root)
        self.window.overrideredirect(True)
        self.window.configure(bg=TRANSPARENT_KEY)
        self.window.attributes("-topmost", True)
        try:
            self.window.attributes("-transparentcolor", TRANSPARENT_KEY)
        except tk.TclError:
            pass
        self.window.attributes("-alpha", 0.0)
        self.canvas = tk.Canvas(self.window, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self._shown = False
        self._alpha = 0.0
        self._rect: tuple[int, int, int, int] | None = None
        self._key: Any = None

    def place(self, x: int, y: int, width: int, height: int) -> None:
        """Move and size the window; nothing else changes per frame."""
        if self._rect == (x, y, width, height):
            return
        self._rect = (x, y, width, height)
        self.canvas.configure(width=width, height=height)
        self.window.geometry(f"{width}x{height}+{x}+{y}")

    def paint(self, key: Any, draw: Callable[[Any], None]) -> None:
        """Redraw the contents only when they change; fading is just alpha."""
        if key == self._key:
            return
        self._key = key
        self.canvas.delete("all")
        draw(self.canvas)

    def fade(self, alpha: float) -> bool:
        """Set the window's opacity, hiding it at zero. Returns True when shown."""
        alpha = round(clamp(alpha, 0.0, 1.0), 3)
        if alpha == self._alpha:
            return self._shown
        self._alpha = alpha
        if alpha <= 0.0:
            if self._shown:
                self.window.withdraw()
                self._shown = False
            return False
        self.window.attributes("-alpha", alpha)
        if not self._shown:
            self.window.deiconify()
            self.window.update_idletasks()
            # A layered window stops compositing if WS_EX_TRANSPARENT is
            # written before the window is on screen, so this waits until it is
            # shown. (The old overlay learned this the hard way: the pointer
            # never appeared.)
            _make_click_through(self.window)
            self._shown = True
        return True

    def close(self) -> None:
        """Destroy the window, tolerating a window that is already gone."""
        try:
            self.window.destroy()
        except Exception as error:  # a closing session can lose the window first
            print(f"cursor panel already closed: {error}")


class CursorOverlay:
    """One pointer, one ring, one action chip, on its own daemon thread."""

    def __init__(
        self,
        *,
        timing: OverlayTiming | None = None,
        on_escape: Callable[[], None] | None = None,
    ) -> None:
        self._timing = timing or OverlayTiming()
        self._on_escape = on_escape
        self._events: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pointer = PointerState(self._timing)
        self._root: Any = None
        self._canvas: Any = None
        self._tk: Any = None
        self._ring_panel: Panel | None = None
        self._chip_panel: Panel | None = None
        self._ring_key: Any = None
        self._chip_key: Any = None
        self._screen_w = 0
        self._screen_h = 0
        self._frame = 0
        self._armed = False
        self._escaped = False
        self._hidden = False
        self._label = "Agent"

    # -- the driver surface the observer calls -----------------------------

    def start(self) -> None:
        """Run the window on a daemon thread. A machine with no display gets none."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="mas-cursor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the window to close and wait briefly for it."""
        self._stop.set()
        self._events.put(("stop", {}))
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def aim(self, text: str, x: float, y: float) -> None:
        """Queue a beat. Called from the observer thread, never touches Tk."""
        self._events.put(("aim", {"text": text, "x": x, "y": y}))

    def complete(self) -> None:
        """Queue the action-fired mark, so the ring can hold and fade."""
        self._events.put(("complete", {}))

    def hide(self) -> None:
        """Queue a hide: no ring, no label, no pointer."""
        self._events.put(("hide", {}))

    # -- the window thread --------------------------------------------------

    def _run(self) -> None:
        try:
            self._build()
            if self._root is not None:
                self._root.mainloop()
        except Exception as error:  # pragma: no cover - depends on the desktop session
            # A machine without a usable display simply gets no overlay.
            print(f"cursor overlay unavailable: {error}")
        finally:
            # Release the Tcl interpreter on the thread that created it.
            self._root = None
            self._canvas = None
            self._tk = None
            gc.collect()

    def _build(self) -> None:
        import tkinter as tk

        root = tk.Tk()
        root.title("mas computer use")
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.96)
        try:
            root.attributes("-transparentcolor", TRANSPARENT_KEY)
        except tk.TclError:
            pass

        width = root.winfo_screenwidth()
        height = root.winfo_screenheight()
        root.geometry(f"{width}x{height}+0+0")
        root.configure(bg=TRANSPARENT_KEY)

        canvas = tk.Canvas(
            root,
            width=width,
            height=height,
            bg=TRANSPARENT_KEY,
            highlightthickness=0,
            bd=0,
        )
        canvas.pack(fill="both", expand=True)

        self._root = root
        self._canvas = canvas
        self._tk = tk
        self._screen_w = width
        self._screen_h = height
        root.after(FRAME_MS, self._tick)

    def _drain(self, now: float) -> None:
        while True:
            try:
                kind, event = self._events.get_nowait()
            except queue.Empty:
                return
            if kind == "stop":
                self._stop.set()
                return
            if kind == "aim":
                self._hidden = False  # a new action revives an overlay Escape hid
                self._label = str(event.get("text") or "Agent")
                point = (float(event.get("x", 0.0)), float(event.get("y", 0.0)))
                self._pointer.aim(
                    (
                        point[0] * max(1, self._screen_w - 1),
                        point[1] * max(1, self._screen_h - 1),
                    ),
                    self._label,
                    now,
                    screen=(float(self._screen_w), float(self._screen_h)),
                )
            elif kind == "complete":
                self._pointer.complete(now)
            elif kind == "hide":
                self._hidden = True
                self._pointer.hide()

    def _tick(self) -> None:
        if self._stop.is_set():
            self._close()
            return
        now = time.monotonic() * 1000.0
        self._drain(now)
        self._frame += 1
        if self._frame % ESCAPE_POLL_FRAMES == 0 and self._armed and _escape_pressed():
            self._escape()
        self._draw(now)
        if self._root is not None:
            self._root.after(FRAME_MS, self._tick)

    def _escape(self) -> None:
        """Hide the overlay and request cancellation once it is armed."""
        if self._escaped:
            return
        self._escaped = True
        self._hidden = True
        self._pointer.hide()
        if self._on_escape is not None:
            try:
                self._on_escape()
            except Exception as error:  # a cosmetic hatch must never kill the run
                print(f"cursor overlay could not request cancel: {error}")
        self._stop.set()

    def _draw(self, now: float) -> None:
        canvas = self._canvas
        if canvas is None:
            return
        canvas.delete("all")
        sample = self._pointer.at(now)
        if sample.visible and not self._hidden:
            self._draw_pointer(canvas, sample)
        self._draw_ring(sample)
        self._draw_action_chip(sample)

    def _draw_pointer(self, canvas: Any, sample: Sample) -> None:
        """The arrow that travels; its tip sits exactly on the action point."""
        x, y = sample.point
        size = POINTER_SIZE
        canvas.create_polygon(
            x,
            y,
            x,
            y + size,
            x + size * 0.34,
            y + size * 0.72,
            x + size * 0.55,
            y + size,
            x + size * 0.78,
            y + size * 0.9,
            x + size * 0.6,
            y + size * 0.64,
            x + size,
            y + size * 0.6,
            fill=POINTER_COLOR,
            outline=BACKGROUND,
            width=1,
        )

    def _draw_ring(self, sample: Sample) -> None:
        """A soft rounded outline around the target, never a filled box."""
        if self._hidden or sample.ring is None or sample.ring_alpha <= VISIBLE_ALPHA:
            if self._ring_panel is not None:
                self._ring_panel.fade(0.0)
            return

        panel = self._ring_panel or self._new_panel("ring")
        left, top, right, bottom = (round(value) for value in sample.ring)
        width, height = max(1, right - left), max(1, bottom - top)
        panel.place(left, top, width, height)
        key = (width, height)
        if key != self._ring_key:
            self._ring_key = key
            points = rounded_rect((1.0, 1.0, width - 1.0, height - 1.0), radius=14.0)

            def draw_ring(inner: Any) -> None:
                inner.create_polygon(
                    points, fill="", outline=POINTER_COLOR, width=2, smooth=True
                )

            panel.paint(key, draw_ring)
        if panel.fade(sample.ring_alpha * RING_PANEL_ALPHA):
            self._armed = True

    def _draw_action_chip(self, sample: Sample) -> None:
        """The words beside the ring: what is happening, in a person's terms."""
        if (
            self._hidden
            or sample.ring is None
            or not sample.text
            or sample.label_alpha <= VISIBLE_ALPHA
        ):
            if self._chip_panel is not None:
                self._chip_panel.fade(0.0)
            return

        text = sample.text[:44]
        label = self._label[:22]
        width = int(clamp(max(len(text) * 6.6, len(label) * 5.4) + 24.0, 132.0, 348.0))
        height = CHIP_HEIGHT
        x, y = label_placement(
            sample.ring, (width, height), (float(self._screen_w), float(self._screen_h))
        )

        panel = self._chip_panel or self._new_panel("chip")
        panel.place(int(x), int(y), width, height)
        key = (width, height, text, label)
        if key != self._chip_key:
            self._chip_key = key
            panel.paint(key, lambda canvas: self._paint_chip(canvas, width, height, label, text))
        if panel.fade(sample.label_alpha):
            self._armed = True

    @staticmethod
    def _paint_chip(canvas: Any, width: int, height: int, label: str, text: str) -> None:
        """One rounded chip: who is acting, then what it is doing."""
        canvas.create_polygon(
            rounded_rect((0.0, 0.0, float(width), float(height)), radius=9.0),
            fill=BACKGROUND,
            outline=CHIP_EDGE,
            width=1,
        )
        canvas.create_oval(9, height / 2 - 3, 15, height / 2 + 3, fill=POINTER_COLOR, outline="")
        canvas.create_text(21, 5, text=label, anchor="nw", fill=MUTED, font=("Segoe UI", 8))
        canvas.create_text(21, 17, text=text, anchor="nw", fill=TEXT, font=("Segoe UI", 9, "bold"))

    def _new_panel(self, kind: str) -> Panel:
        panel = Panel(self._tk, self._root)
        if kind == "ring":
            self._ring_panel = panel
        else:
            self._chip_panel = panel
        return panel

    def _close(self) -> None:
        """Tear down every window on the overlay thread."""
        for panel in (self._ring_panel, self._chip_panel):
            if panel is not None:
                panel.close()
        self._ring_panel = None
        self._chip_panel = None
        if self._root is not None:
            try:
                self._root.destroy()
            except Exception as error:  # a session that lost its display first
                print(f"cursor overlay already closed: {error}")
            self._root = None


def build_overlay(
    *,
    enabled: bool,
    timing: OverlayTiming | None = None,
    on_escape: Callable[[], None] | None = None,
) -> CursorOverlay | None:
    """The overlay, or ``None`` when it is disabled.

    A disabled overlay constructs nothing at all: no window, no thread, no Tk
    interpreter. That is a unit-testable property and the reason ``--no-cursor``
    is cheap.
    """
    if not enabled:
        return None
    return CursorOverlay(timing=timing, on_escape=on_escape)


def _make_click_through(window: Any) -> None:
    """Let every click pass through the overlay, and never take focus."""
    try:
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        extended = ctypes.windll.user32.GetWindowLongW(hwnd, -20)
        # WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        flags = extended | 0x80000 | 0x20 | 0x08000000 | 0x80
        ctypes.windll.user32.SetWindowLongW(hwnd, -20, flags)
    except Exception as error:
        print(f"cursor overlay is not click-through: {error}")


def _escape_pressed() -> bool:
    """Whether Escape is down: the hatch that hides the overlay and cancels."""
    try:
        return bool(ctypes.windll.user32.GetAsyncKeyState(ESCAPE_KEY) & 0x8000)
    except Exception:
        return False


__all__ = [
    "CursorOverlay",
    "FRAME_MS",
    "Panel",
    "build_overlay",
]
