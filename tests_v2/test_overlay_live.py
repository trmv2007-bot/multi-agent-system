"""The one overlay property a pure test cannot see: the root is click-through.

The overlay is a full-screen topmost window. Its key colour makes it invisible,
but invisible is not the same as non-interactive: if the layered root is not
``WS_EX_TRANSPARENT`` it can swallow the click it is drawing beside. It also must
not keep the foreground.

This opens a real window on an interactive Windows session, so it is **opt-in**:
a plain ``pytest`` run never flashes a full-screen window on a working desktop.
Run it deliberately with::

    MAS_LIVE_DESKTOP=1 python -m pytest tests_v2/test_overlay_live.py -q

It is skipped on other platforms and whenever the variable is not exactly ``1``.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time

import pytest

pytestmark = [
    pytest.mark.live_desktop,
    pytest.mark.skipif(
        sys.platform != "win32",
        reason="the layered-window styles are a Windows property",
    ),
    pytest.mark.skipif(
        os.environ.get("MAS_LIVE_DESKTOP") != "1",
        reason="set MAS_LIVE_DESKTOP=1 to open a real full-screen overlay",
    ),
]

WS_EX_TRANSPARENT = 0x20
WS_EX_LAYERED = 0x80000


def test_the_overlay_root_is_click_through_after_it_maps() -> None:
    tk = pytest.importorskip("tkinter")
    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.destroy()
    except Exception as error:  # pragma: no cover - depends on the session
        pytest.skip(f"no interactive desktop session: {error}")

    from mas.overlay.window import CursorOverlay, _toplevel_hwnd

    overlay = CursorOverlay()
    try:
        overlay.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            root = overlay._root
            if root is not None and root.winfo_ismapped() and overlay._root_through:
                break
            time.sleep(0.03)
        assert overlay._root is not None, "the overlay never created its window"
        assert overlay._root_through, "the overlay root never armed click-through"
        extended = ctypes.windll.user32.GetWindowLongW(_toplevel_hwnd(overlay._root), -20)
        assert extended & WS_EX_LAYERED, hex(extended)
        assert extended & WS_EX_TRANSPARENT, hex(extended)
        # The full-screen root must not keep the foreground: the next
        # observation would read it instead of the app being driven. Tk
        # activates the root as it is created, so the overlay puts the previous
        # window back within a frame or two.
        title = ctypes.create_unicode_buffer(256)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            active = ctypes.windll.user32.GetForegroundWindow()
            ctypes.windll.user32.GetWindowTextW(active, title, 256)
            if title.value != "mas computer use":
                break
            time.sleep(0.05)
        assert title.value != "mas computer use", "the overlay kept the foreground"
    finally:
        overlay.stop()
