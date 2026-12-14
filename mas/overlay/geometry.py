"""Pure geometry and timing for the cursor overlay.

Nothing here imports Tk, touches a screen or reads a clock: every time value is
passed in. That is what makes the glide, the pulse, the label and the clamp
testable without a display, and what keeps the window module a renderer.

The beat for one action is: the pointer glides to the target, the ring pulses
once as it arrives, the action fires, the ring fades, and the label goes a
couple of seconds later.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

from mas.settings import Settings

Point = tuple[float, float]
Bounds = tuple[float, float, float, float]  # left, top, right, bottom in pixels
Screen = tuple[float, float]

# How strong each part gets: readable, never opaque.
RING_PEAK: Final = 0.9
RING_REST: Final = 0.5
LABEL_ALPHA: Final = 0.95

# Geometry.
RING_PADDING: Final = 9.0
MIN_RING: Final = 22.0
LABEL_GAP: Final = 12.0
LABEL_MARGIN: Final = 10.0


def clamp(value: float, low: float, high: float) -> float:
    """Keep a value inside a range, tolerating a reversed pair."""
    if high < low:
        low, high = high, low
    return max(low, min(high, value))


def ease_out(t: float) -> float:
    """Cubic ease-out over 0..1: a quick start and a soft landing."""
    return 1.0 - (1.0 - clamp(t, 0.0, 1.0)) ** 3


def ramp(elapsed: float, start: float, length: float) -> float:
    """0 before a window, then 0 to 1 across it, then 1."""
    if length <= 0.0:
        return 1.0 if elapsed >= start else 0.0
    return clamp((elapsed - start) / length, 0.0, 1.0)


def lerp(start: Point, end: Point, t: float) -> Point:
    """A point part-way from start to end on an ease-out curve."""
    eased = ease_out(t)
    return (
        start[0] + (end[0] - start[0]) * eased,
        start[1] + (end[1] - start[1]) * eased,
    )


def local_point(point: Point, screen: Screen) -> Point:
    """A normalised point as a canvas point on a screen of this size.

    On a multi-monitor layout the canvas covers the virtual desktop, so its
    size is the union of the monitors and the point is local to that canvas;
    the window's own origin is added when the canvas is put on the desktop.
    """
    return (
        point[0] * max(1.0, screen[0] - 1),
        point[1] * max(1.0, screen[1] - 1),
    )


def clamp_point(point: Point, screen: Screen, margin: float = 1.0) -> Point:
    """Keep a target inside the screen, one pixel from the edge."""
    return (
        clamp(point[0], margin, max(margin, screen[0] - margin)),
        clamp(point[1], margin, max(margin, screen[1] - margin)),
    )


def clamp_bounds(bounds: Bounds, screen: Screen) -> Bounds:
    """Shrink and slide a rectangle so it lies entirely on the screen."""
    left, top, right, bottom = bounds
    width = min(right - left, max(1.0, screen[0]))
    height = min(bottom - top, max(1.0, screen[1]))
    left = clamp(left, 0.0, max(0.0, screen[0] - width))
    top = clamp(top, 0.0, max(0.0, screen[1] - height))
    return (left, top, left + width, top + height)


def ring_bounds(
    bounds: Bounds,
    screen: Screen | None = None,
    padding: float = RING_PADDING,
) -> Bounds:
    """The ring for a rectangle: padded, ordered, never smaller than MIN_RING."""
    left, top, right, bottom = bounds
    if right < left:
        left, right = right, left
    if bottom < top:
        top, bottom = bottom, top
    left, top, right, bottom = left - padding, top - padding, right + padding, bottom + padding
    mid_x, mid_y = (left + right) / 2.0, (top + bottom) / 2.0
    if right - left < MIN_RING:
        left, right = mid_x - MIN_RING / 2.0, mid_x + MIN_RING / 2.0
    if bottom - top < MIN_RING:
        top, bottom = mid_y - MIN_RING / 2.0, mid_y + MIN_RING / 2.0
    ring = (left, top, right, bottom)
    return clamp_bounds(ring, screen) if screen is not None else ring


def ring_around(
    point: Point,
    screen: Screen | None = None,
    padding: float = RING_PADDING,
) -> Bounds:
    """The ring for a bare coordinate: a padded box centred on the point."""
    return ring_bounds((point[0], point[1], point[0], point[1]), screen, padding)


def centre(bounds: Bounds) -> Point:
    """The middle of a rectangle."""
    return ((bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0)


def label_placement(
    ring: Bounds,
    size: tuple[float, float],
    screen: Screen,
    gap: float = LABEL_GAP,
    margin: float = LABEL_MARGIN,
) -> Point:
    """Top-left corner for the action chip: beside the ring, always on screen."""
    width, height = size
    x = ring[2] + gap
    if x + width > screen[0] - margin:
        x = ring[0] - gap - width
    x = clamp(x, margin, max(margin, screen[0] - width - margin))
    y = ring[3] + gap
    if y + height > screen[1] - margin:
        y = ring[1] - gap - height
    y = clamp(y, margin, max(margin, screen[1] - height - margin))
    return (x, y)


def rounded_rect(bounds: Bounds, radius: float = 12.0, steps: int = 4) -> list[float]:
    """Canvas polygon coordinates (flat x, y pairs) for a rounded rectangle."""
    left, top, right, bottom = bounds
    radius = max(0.0, min(radius, (right - left) / 2.0, (bottom - top) / 2.0))
    coords: list[float] = []
    corners = (
        (right - radius, top + radius, -90.0),
        (right - radius, bottom - radius, 0.0),
        (left + radius, bottom - radius, 90.0),
        (left + radius, top + radius, 180.0),
    )
    for corner_x, corner_y, start in corners:
        for step in range(steps + 1):
            angle = math.radians(start + 90.0 * step / steps)
            coords.extend(
                (corner_x + radius * math.cos(angle), corner_y + radius * math.sin(angle))
            )
    return coords


@dataclass(frozen=True)
class OverlayTiming:
    """Every duration the overlay uses, in milliseconds, from one settings object.

    ``glide_ms`` is how long the pointer takes to reach a target and
    ``settle_ms`` is how long the graph waits after ``action.requested`` before
    it fires the action, so the pointer is on the target when the click lands.
    """

    glide_ms: float = 200.0
    settle_ms: float = 80.0
    ring_fade_ms: float = 130.0
    ring_pulse_ms: float = 260.0
    ring_hold_ms: float = 220.0
    ring_fade_out_ms: float = 280.0
    label_fade_ms: float = 90.0
    label_hold_ms: float = 2_000.0
    label_fade_out_ms: float = 220.0
    idle_hide_ms: float = 6_000.0

    @classmethod
    def from_settings(cls, settings: Settings) -> OverlayTiming:
        """The two durations a person can tune, plus the fixed animation timings."""
        return cls(
            glide_ms=float(settings.computer.glide_ms),
            settle_ms=float(settings.computer.settle_ms),
        )


@dataclass(slots=True)
class Sample:
    """What one pointer looks like at one instant."""

    point: Point
    ring: Bounds | None = None
    ring_alpha: float = 0.0
    text: str = ""
    label_alpha: float = 0.0
    visible: bool = False

    @property
    def active(self) -> bool:
        """Whether anything at all should be on screen."""
        return self.visible and (self.ring_alpha > 0.0 or self.label_alpha > 0.0)


class PointerState:
    """Where the pointer is, what it aims at, and what the eye should see.

    Times are milliseconds from any monotonic clock; the caller stamps them, so
    a test can drive a whole beat without sleeping. Coordinates are pixels; the
    screen size is passed to :meth:`aim` so the same state object can be reused
    at three resolutions in a test.
    """

    def __init__(
        self, timing: OverlayTiming | None = None, *, x: float = 0.0, y: float = 0.0
    ) -> None:
        self.timing = timing or OverlayTiming()
        self._here: Point = (x, y)
        self._from: Point = (x, y)
        self._target: Point | None = None
        self._ring: Bounds | None = None
        self._text = ""
        self._aimed = 0.0
        self._glide = self.timing.glide_ms
        self._done: float | None = None
        self._seen = 0.0
        self._visible = False
        self._placed = False

    # -- the beat ----------------------------------------------------------

    def aim(  # noqa: PLR0913 - one keyword per part of the beat
        self,
        point: Point | None,
        text: str,
        now: float,
        *,
        bounds: Bounds | None = None,
        screen: Screen | None = None,
        glide_ms: float | None = None,
    ) -> None:
        """Start a beat: travel to ``point``, ring ``bounds``, and name the action.

        The first action of a session appears on its target rather than
        swooshing in from the corner. With no point and no ring there is
        nothing to travel to; the label still shows, so an action with no known
        target still reads.
        """
        first = not self._placed
        target = clamp_point(point, screen) if point is not None and screen is not None else point
        if first and target is not None:
            self._here = target
        self._from = self._here
        self._target = target
        if bounds is not None:
            self._ring = ring_bounds(bounds, screen)
        elif target is not None:
            self._ring = ring_around(target, screen)
        else:
            self._ring = None
        if target is None and self._ring is not None:
            self._target = centre(self._ring)
        self._text = text
        self._aimed = now
        glide = self.timing.glide_ms if glide_ms is None else glide_ms
        self._glide = 0.0 if first else max(0.0, glide)
        self._placed = True
        self._done = None
        self._seen = now
        self._visible = True

    def complete(self, now: float) -> None:
        """The action fired: the ring holds briefly, then fades."""
        if self._visible:
            self._done = now
            self._seen = now

    def hide(self) -> None:
        """Drop everything: no ring, no label, no pointer."""
        self._visible = False
        self._ring = None
        self._text = ""
        self._target = None

    # -- what to draw ------------------------------------------------------

    def at(self, now: float) -> Sample:
        """The pointer at this instant."""
        point = self._position(now)
        if not self._visible or self.stale(now):
            return Sample(point)
        return Sample(
            point, self._ring, self.ring_alpha(now), self._text, self.label_alpha(now), True
        )

    def arrives_at(self) -> float:
        """When the cursor reaches its target."""
        return self._aimed + self._glide

    def stale(self, now: float) -> bool:
        """True once nothing has happened for long enough to drop the pointer."""
        return now - self._seen > self.timing.idle_hide_ms

    def ring_alpha(self, now: float) -> float:
        """Invisible in flight, one pulse on arrival, then a fade after the action."""
        arrive = self.arrives_at()
        if not self._visible or self._ring is None or now < arrive:
            return 0.0
        settled = arrive + self.timing.ring_fade_ms + self.timing.ring_pulse_ms
        if self._done is None:
            return self._pulse(now - arrive) if now < settled else RING_REST
        hold_until = max(settled, self._done + self.timing.ring_hold_ms)
        if now < hold_until:
            return self._pulse(now - arrive)
        return RING_REST * (1.0 - ramp(now - hold_until, 0.0, self.timing.ring_fade_out_ms))

    def label_alpha(self, now: float) -> float:
        """The action chip fades in on arrival and leaves after a quiet spell."""
        arrive = self.arrives_at()
        if not self._visible or not self._text or now < arrive:
            return 0.0
        shown = LABEL_ALPHA * ramp(now - arrive, 0.0, self.timing.label_fade_ms)
        end = max(arrive, self._seen) + self.timing.label_hold_ms
        if now <= end:
            return shown
        return shown * (1.0 - ramp(now - end, 0.0, self.timing.label_fade_out_ms))

    # -- internals ---------------------------------------------------------

    def _position(self, now: float) -> Point:
        """Where the cursor tip is now, easing toward the target."""
        if self._target is not None and self._glide > 0.0:
            self._here = lerp(self._from, self._target, ramp(now - self._aimed, 0.0, self._glide))
        elif self._target is not None:
            self._here = self._target
        return self._here

    def _pulse(self, since_arrival: float) -> float:
        """Fade in to the peak, then settle to the resting alpha: one pulse."""
        if since_arrival < self.timing.ring_fade_ms:
            return RING_PEAK * ramp(since_arrival, 0.0, self.timing.ring_fade_ms)
        return RING_PEAK - (RING_PEAK - RING_REST) * ramp(
            since_arrival - self.timing.ring_fade_ms, 0.0, self.timing.ring_pulse_ms
        )


__all__ = [
    "LABEL_ALPHA",
    "MIN_RING",
    "RING_PEAK",
    "RING_REST",
    "OverlayTiming",
    "PointerState",
    "Sample",
    "centre",
    "clamp",
    "clamp_bounds",
    "clamp_point",
    "ease_out",
    "label_placement",
    "lerp",
    "ramp",
    "ring_around",
    "ring_bounds",
    "rounded_rect",
]
