"""The cursor overlay without a window: geometry, timing, the observer, and off.

The overlay is a renderer. Its decisions - where the pointer is, how big the
ring is, whether the label fits, how long the glide takes, whether Escape has
armed, whether a disabled overlay exists at all - are pure functions and a
trace-driven observer, and that is what this file tests. No Tk window is opened,
which is also true on every CI runner.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from mas.overlay import (
    OverlayTiming,
    PointerState,
    attach_overlay,
    build_overlay,
    clamp_point,
    ease_out,
    label_placement,
    lerp,
    ring_around,
    ring_bounds,
)
from mas.overlay.observer import OverlayObserver, action_label
from mas.settings import load_settings

SCREENS = [(1920.0, 1080.0), (1280.0, 720.0), (800.0, 600.0)]


def test_ease_out_moves_quickly_then_settles() -> None:
    assert ease_out(0.0) == 0.0
    assert ease_out(0.5) == pytest.approx(0.875)
    assert ease_out(1.0) == 1.0
    assert ease_out(-3.0) == 0.0
    assert ease_out(7.0) == 1.0
    assert lerp((0.0, 0.0), (100.0, 200.0), 0.5) == (87.5, 175.0)


def test_the_glide_is_a_ease_out_curve_over_the_settings_duration() -> None:
    state = PointerState(OverlayTiming(glide_ms=200.0))
    state.aim((0.0, 0.0), "Start", -1_000.0)  # the first beat snaps in place
    state.aim((900.0, 400.0), "Click", 0.0, glide_ms=200.0)
    assert state.arrives_at() == 200.0
    assert state.at(100.0).point == pytest.approx((787.5, 350.0))
    assert state.at(200.0).point == pytest.approx((900.0, 400.0))
    # The first action appears on its target rather than swooshing in.
    first = PointerState()
    first.aim((500.0, 300.0), "Click", 0.0)
    assert first.arrives_at() == 0.0
    assert first.at(0.0).point == (500.0, 300.0)


@pytest.mark.parametrize("screen", SCREENS)
def test_targets_and_rings_are_clamped_to_three_screen_sizes(screen: tuple[float, float]) -> None:
    width, height = screen
    far = PointerState()
    far.aim((width * 2, height * 2), "Click", 0.0, screen=screen)
    x, y = far.at(0.0).point
    assert 0.0 <= x <= width - 1 and 0.0 <= y <= height - 1
    assert (x, y) == (width - 1, height - 1)

    near = PointerState()
    near.aim((-500.0, -500.0), "Click", 10.0, screen=screen)
    x, y = near.at(10.0).point
    assert (x, y) == (1.0, 1.0)

    ring = ring_around((width * 2, height * 2), screen)
    assert 0.0 <= ring[0] <= ring[2] <= width
    assert 0.0 <= ring[1] <= ring[3] <= height

    label = label_placement(
        (width - 40.0, height - 30.0, width - 2.0, height - 2.0),
        (300.0, 34.0),
        screen,
    )
    assert 10.0 <= label[0] <= width - 300.0 - 10.0
    assert 10.0 <= label[1] <= height - 34.0 - 10.0


def test_clamp_point_keeps_one_pixel_inside() -> None:
    assert clamp_point((-10.0, 10_000.0), (800.0, 600.0)) == (1.0, 599.0)
    assert clamp_point((400.0, 300.0), (800.0, 600.0)) == (400.0, 300.0)


def test_ring_bounds_orders_and_minimum_sizes_a_rectangle() -> None:
    ring = ring_bounds((100.0, 100.0, 20.0, 40.0), (800.0, 600.0), padding=9.0)
    assert ring[0] < ring[2] and ring[1] < ring[3]
    assert ring[2] - ring[0] >= 22.0
    assert ring[3] - ring[1] >= 22.0


def test_the_ring_pulses_on_arrival_and_fades_after_the_action() -> None:
    state = PointerState(OverlayTiming(glide_ms=100.0))
    state.aim((0.0, 0.0), "Start", -1_000.0)
    state.aim((300.0, 200.0), "Click", 0.0, glide_ms=100.0)
    assert state.ring_alpha(50.0) == 0.0  # in flight
    peak = state.ring_alpha(100.0 + 130.0)
    assert peak == pytest.approx(0.9)
    assert state.ring_alpha(100.0 + 500.0) == pytest.approx(0.5)
    assert state.label_alpha(100.0 + 50.0) > 0.0
    state.complete(600.0)
    assert state.ring_alpha(600.0 + 220.0 + 1.0) < 0.5
    assert state.at(0.0).visible is True


def test_the_durations_come_from_the_settings() -> None:
    settings = load_settings(
        env_file=None,
        environ={"MAS_COMPUTER__GLIDE_MS": "350", "MAS_COMPUTER__SETTLE_MS": "120"},
    )
    timing = OverlayTiming.from_settings(settings)
    assert timing.glide_ms == 350.0
    assert timing.settle_ms == 120.0
    state = PointerState(timing)
    state.aim((500.0, 500.0), "Click", 0.0)
    assert state.at(0.0).point == (500.0, 500.0)  # the first beat snaps
    state.aim((900.0, 500.0), "Click", 2_000.0)
    assert state.arrives_at() == 2_350.0


def test_a_disabled_overlay_constructs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from mas.overlay import window

    class Never:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("a disabled overlay must not construct a window")

    monkeypatch.setattr(window, "CursorOverlay", Never)
    assert build_overlay(enabled=False) is None
    settings = load_settings(env_file=None, environ={"MAS_PROVIDER": "stub"})
    assert (
        attach_overlay(
            settings=settings,
            trace=SimpleNamespace(read=lambda *a, **k: []),
            run_id="run_test",
            store=None,
            enabled=False,
        )
        is None
    )


class FakeDriver:
    def __init__(self) -> None:
        self.aims: list[tuple[str, float, float]] = []
        self.completed = 0
        self.hides = 0
        self.stopped = 0

    def aim(self, text: str, x: float, y: float) -> None:
        self.aims.append((text, x, y))

    def complete(self) -> None:
        self.completed += 1

    def hide(self) -> None:
        self.hides += 1

    def stop(self) -> None:
        self.stopped += 1


class FakeTrace:
    def __init__(self, events: list[Any]) -> None:
        self.events = events

    def read(self, run_id: str, since_seq: int = 0) -> list[Any]:
        return [event for event in self.events if event.seq > since_seq]


class FakeStore:
    def __init__(self) -> None:
        self.cancels: list[tuple[str, str]] = []

    def request_cancel(self, run_id: str, *, by: str = "request") -> bool:
        self.cancels.append((run_id, by))
        return True


def _event(seq: int, kind: str, **payload: Any) -> Any:
    return SimpleNamespace(seq=seq, kind=kind, payload=SimpleNamespace(**payload))


def test_the_observer_animates_from_the_trace_not_the_agent() -> None:
    driver = FakeDriver()
    trace = FakeTrace(
        [
            _event(1, "run.started", mode="computer"),
            _event(
                2, "action.requested", action="mouse.click", target="Save button", x=0.5, y=0.25
            ),
            _event(3, "action.completed", action="mouse.click", target="Save button", ok=True),
        ]
    )
    observer = OverlayObserver(trace=trace, run_id="run_1", driver=driver)
    assert observer.poll_once() == 3
    assert driver.aims == [('Click "Save button"', 0.5, 0.25)]
    assert driver.completed == 1
    # A second poll applies nothing: the same seq is never replayed.
    assert observer.poll_once() == 0
    assert driver.aims == [('Click "Save button"', 0.5, 0.25)]


def test_the_observer_stops_on_the_terminal_event() -> None:
    driver = FakeDriver()
    trace = FakeTrace(
        [
            _event(1, "action.requested", action="keyboard.key", target="", x=None, y=None),
            _event(2, "run.finished", status="ok"),
        ]
    )
    observer = OverlayObserver(trace=trace, run_id="run_1", driver=driver)
    observer.poll_once()
    assert driver.aims and driver.aims[0][0] == "Press"
    assert observer._stop.is_set()


def test_escape_requests_cancel_once_and_hides() -> None:
    driver = FakeDriver()
    store = FakeStore()
    observer = OverlayObserver(trace=FakeTrace([]), run_id="run_1", driver=driver, store=store)
    observer.escape()
    observer.escape()
    assert driver.hides == 1
    assert store.cancels == [("run_1", "escape")]


def test_action_label_names_the_action_in_words() -> None:
    assert action_label(SimpleNamespace(action="mouse.click", target="Save button")) == (
        'Click "Save button"'
    )
    assert action_label(SimpleNamespace(action="keyboard.key", target="")) == "Press"
    assert action_label(SimpleNamespace(action="scroll", target="the page")) == 'Scroll "the page"'


def test_a_two_screen_layout_maps_into_one_virtual_canvas() -> None:
    """A fake layout proves the mapping without a second monitor attached."""
    from mas.overlay.geometry import local_point
    from mas.overlay.window import virtual_screen_bounds

    left_of_primary = {76: -1920, 77: 0, 78: 3840, 79: 1080}
    rect = virtual_screen_bounds((1920, 1080), left_of_primary.__getitem__)
    assert rect == (-1920, 0, 3840, 1080)
    local = local_point((0.25, 0.5), (3840.0, 1080.0))
    assert local == pytest.approx((959.75, 539.5))
    # The canvas point plus the desktop origin is where the control really is:
    # 960 px into the screen that sits left of the primary.
    assert (rect[0] + local[0], rect[1] + local[1]) == pytest.approx((-960.25, 539.5))

    right_of_primary = {76: 0, 77: 0, 78: 3840, 79: 1080}
    assert virtual_screen_bounds((1920, 1080), right_of_primary.__getitem__) == (
        0,
        0,
        3840,
        1080,
    )
    right = local_point((0.75, 0.5), (3840.0, 1080.0))
    assert right == pytest.approx((2879.25, 539.5))
    assert right[0] > 1920  # the second screen, past the primary's edge

    # One screen, or metrics that report nothing usable, keeps the old answer.
    assert virtual_screen_bounds((1920, 1080), lambda index: 0) == (0, 0, 1920, 1080)

    def unusable(index: int) -> int:
        raise OSError("no display metrics")

    assert virtual_screen_bounds((1280, 720), unusable) == (0, 0, 1280, 720)
