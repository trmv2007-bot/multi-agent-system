"""The cursor overlay: pure geometry, a trace-driven observer, and one Tk window.

Importing this package constructs nothing. :func:`attach_overlay` builds a
window only when the run explicitly enabled the cursor, and the window itself
is created lazily on its own daemon thread.
"""

from mas.overlay.geometry import (
    OverlayTiming,
    PointerState,
    Sample,
    clamp,
    clamp_point,
    ease_out,
    label_placement,
    lerp,
    ramp,
    ring_around,
    ring_bounds,
    rounded_rect,
)
from mas.overlay.observer import CursorDriver, OverlayObserver, attach_overlay
from mas.overlay.window import CursorOverlay, build_overlay

__all__ = [
    "CursorDriver",
    "CursorOverlay",
    "OverlayObserver",
    "OverlayTiming",
    "PointerState",
    "Sample",
    "attach_overlay",
    "build_overlay",
    "clamp",
    "clamp_point",
    "ease_out",
    "label_placement",
    "lerp",
    "ramp",
    "ring_around",
    "ring_bounds",
    "rounded_rect",
]
