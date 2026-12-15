"""Computer tools: the permission gate, coordinates, refusals and the fake desktop.

Every test here uses :class:`~mas.tools.computer.FakeBackend`. Nothing in this
file imports pyautogui, and the one test that proves it spawns a fresh
interpreter so a library another module imported cannot hide the answer.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from mas.runtime.computer import (
    ComputerAction,
    ComputerDecision,
    ComputerDecisionRefused,
    ComputerElement,
    Observation,
    validate_decision,
)
from mas.tools.computer import (
    ComputerSession,
    FakeBackend,
    ScreenCapture,
    WindowList,
    computer_registry,
)
from mas.tools.registry import DefaultPermissions, ToolDeniedError
from mas.trace import TraceStore

ALLOWED = DefaultPermissions(allowed_effects=frozenset({"read", "external"}))


def _registry(backend: FakeBackend, capture_dir: Path, *, permissions=None):
    return computer_registry(
        capture_dir=capture_dir,
        run_id="run_test",
        backend=backend,
        permissions=permissions,
    )


def test_a_computer_tool_is_denied_by_default_and_touches_nothing(tmp_path: Path) -> None:
    backend = FakeBackend()
    registry = _registry(backend, tmp_path)
    store = TraceStore(tmp_path / "traces")
    try:
        run_id = store.start_run("computer", "digest", allow_computer=True)
        with pytest.raises(ToolDeniedError):
            registry.call(
                "mouse.click",
                {"x": 0.5, "y": 0.5, "capture_width": 1280, "capture_height": 720},
                trace=store,
                run_id=run_id,
            )
        kinds = [event.kind for event in store.read(run_id)]
    finally:
        store.close()
    assert kinds == ["run.started"]
    assert backend.calls == []


def test_clicking_converts_a_normalised_point_to_pixels(tmp_path: Path) -> None:
    backend = FakeBackend()
    registry = _registry(backend, tmp_path, permissions=ALLOWED)
    result = registry.call(
        "mouse.click",
        {"x": 0.5, "y": 0.25, "capture_width": 1280, "capture_height": 720, "target": "Save"},
    )
    assert result.ok is True
    assert result.point == (640, 180)
    assert backend.calls == [("click", (640, 180), {"button": "left", "clicks": 1})]


def test_a_resolution_change_is_refused_not_clamped(tmp_path: Path) -> None:
    backend = FakeBackend(width=1280, height=720)
    registry = _registry(backend, tmp_path, permissions=ALLOWED)
    result = registry.call(
        "mouse.click",
        {"x": 0.5, "y": 0.5, "capture_width": 1920, "capture_height": 1080},
    )
    assert result.ok is False
    assert result.status == "refused"
    assert "resolution changed" in result.detail
    assert backend.calls == []

    backend.width, backend.height = 1600, 900
    after = registry.call(
        "mouse.click",
        {"x": 0.5, "y": 0.5, "capture_width": 1280, "capture_height": 720},
    )
    assert after.status == "refused"
    assert "1600x900" in after.detail
    assert backend.calls == []


def test_a_missing_backend_reports_unsupported_instead_of_raising(tmp_path: Path) -> None:
    backend = FakeBackend()
    backend.available = lambda: False  # type: ignore[method-assign]
    registry = _registry(backend, tmp_path, permissions=ALLOWED)
    result = registry.call(
        "mouse.click",
        {"x": 0.1, "y": 0.1, "capture_width": 1280, "capture_height": 720},
    )
    assert result.ok is False
    assert result.status == "unsupported"
    assert "pyautogui" in result.detail
    capture = registry.call("screen.capture", {})
    assert isinstance(capture, ScreenCapture)
    assert capture.status == "unsupported"
    assert capture.name == ""


def test_a_capture_writes_a_png_under_the_run(tmp_path: Path) -> None:
    backend = FakeBackend()
    session = ComputerSession(backend=backend, capture_dir=tmp_path / "captures", run_id="run_1")
    capture = session.capture()
    assert capture.status == "ok"
    assert capture.name == "capture-0001.png"
    path = Path(capture.path)
    assert path.parent == tmp_path / "captures" / "run_1"
    assert path.read_bytes().startswith(b"\x89PNG")
    assert capture.width == 1280 and capture.height == 720
    assert capture.sha256
    assert capture.focused == "Fixture Editor"


def test_window_list_returns_controls_with_normalised_centres(tmp_path: Path) -> None:
    registry = _registry(FakeBackend(), tmp_path, permissions=ALLOWED)
    windows = registry.call("window.list", {})
    assert isinstance(windows, WindowList)
    assert windows.status == "ok"
    assert [row.title for row in windows.windows] == ["Fixture Editor", "Notes"]
    assert [control.name for control in windows.controls] == [
        "Save button",
        "Search field",
        "Close",
    ]
    assert all(0.0 <= control.x <= 1.0 and 0.0 <= control.y <= 1.0 for control in windows.controls)


def test_every_computer_tool_is_external(tmp_path: Path) -> None:
    registry = _registry(FakeBackend(), tmp_path)
    assert registry.names() == (
        "screen.capture",
        "window.list",
        "window.focus",
        "mouse.move",
        "mouse.click",
        "keyboard.type",
        "keyboard.key",
        "scroll",
    )
    assert {registry.get(name).effect for name in registry.names()} == {"external"}


def _observation(tmp_path: Path) -> Observation:
    backend = FakeBackend()
    session = ComputerSession(backend=backend, capture_dir=tmp_path, run_id="run_test")
    return Observation(number=1, capture=session.capture(), windows=session.windows())


def _click(target: str, elements: list[ComputerElement]) -> ComputerDecision:
    return ComputerDecision(
        elements=elements,
        actions=[ComputerAction(action="click", target=target)],
    )


def test_a_click_on_an_undescribed_target_is_refused(tmp_path: Path) -> None:
    observation = _observation(tmp_path)
    decision = _click("Delete everything", [ComputerElement(name="Save button", x=0.82, y=0.12)])
    with pytest.raises(ComputerDecisionRefused) as caught:
        validate_decision(decision, observation)
    assert caught.value.reason == "unknown_target"


def test_a_described_element_not_in_the_observation_is_refused(tmp_path: Path) -> None:
    observation = _observation(tmp_path)
    decision = _click("Save button", [ComputerElement(name="Save button", x=0.82, y=0.12)])
    assert len(validate_decision(decision, observation)) == 1
    invented = _click("Pay now", [ComputerElement(name="Pay now", x=0.5, y=0.5)])
    with pytest.raises(ComputerDecisionRefused) as caught:
        validate_decision(invented, observation)
    assert caught.value.reason == "unknown_element"


def test_done_and_actions_together_are_refused(tmp_path: Path) -> None:
    observation = _observation(tmp_path)
    decision = ComputerDecision(
        done=True,
        elements=[ComputerElement(name="Save button", x=0.82, y=0.12)],
        actions=[ComputerAction(action="click", target="Save button")],
    )
    with pytest.raises(ComputerDecisionRefused) as caught:
        validate_decision(decision, observation)
    assert caught.value.reason == "done_with_actions"


def test_the_decision_action_list_is_refused_not_truncated(tmp_path: Path) -> None:
    """Six actions used to run as three without saying anything; now none runs."""
    observation = _observation(tmp_path)
    decision = ComputerDecision(
        elements=[ComputerElement(name="Save button", x=0.82, y=0.12)],
        actions=[ComputerAction(action="click", target="Save button") for _ in range(6)],
    )
    with pytest.raises(ComputerDecisionRefused) as caught:
        validate_decision(decision, observation)
    assert caught.value.reason == "too_many_actions"


def test_a_type_action_needs_its_text(tmp_path: Path) -> None:
    observation = _observation(tmp_path)
    decision = ComputerDecision(actions=[ComputerAction(action="type", target="Search field")])
    with pytest.raises(ComputerDecisionRefused) as caught:
        validate_decision(decision, observation)
    assert caught.value.reason == "missing_text"


def test_fake_backend_never_imports_a_desktop_library() -> None:
    code = (
        "import json, sys, tempfile\n"
        "from pathlib import Path\n"
        "from mas.tools.computer import FakeBackend, ComputerSession\n"
        "backend = FakeBackend()\n"
        "session = ComputerSession(backend=backend, capture_dir=Path(tempfile.mkdtemp()))\n"
        "capture = session.capture()\n"
        "print(json.dumps({'ok': capture.status, 'pyautogui': 'pyautogui' in sys.modules,"
        " 'pywinauto': 'pywinauto' in sys.modules, 'pyperclip': 'pyperclip' in sys.modules}))\n"
    )
    root = Path(__file__).resolve().parents[1]
    finished = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    payload = json.loads(finished.stdout.strip().splitlines()[-1])
    assert payload == {"ok": "ok", "pyautogui": False, "pywinauto": False, "pyperclip": False}


# ---------------------------------------------------------------------------
# Multi-monitor: the mapping owns the desktop's origin, not just its size
# ---------------------------------------------------------------------------


def test_a_normalised_point_maps_through_the_virtual_desktops_origin() -> None:
    from mas.tools.computer import normalise_centre, pixels_from_normalised

    bounds = (-1920, 0, 3840, 1080)
    assert pixels_from_normalised((0.0, 0.0), bounds) == (-1920, 0)
    assert pixels_from_normalised((0.25, 0.5), bounds) == (-960, 540)
    assert pixels_from_normalised((1.0, 1.0), bounds) == (1919, 1079)
    assert normalise_centre((-960, 540), bounds) == pytest.approx((0.25, 0.5))
    # A point beyond the capture is clamped inside it, not wrapped.
    assert pixels_from_normalised((1.4, -0.2), bounds) == (1919, 0)


def test_a_click_reaches_the_screen_left_of_the_primary(tmp_path: Path) -> None:
    backend = FakeBackend(
        width=3840,
        height=1080,
        bounds=(-1920, 0, 3840, 1080),
    )
    session = ComputerSession(backend=backend, capture_dir=tmp_path, run_id="run_screens")
    capture = session.capture()
    assert (capture.left, capture.top) == (-1920, 0)
    assert (capture.width, capture.height) == (3840, 1080)
    result = session.click(
        x=0.25,
        y=0.5,
        capture_width=3840,
        capture_height=1080,
        target="Save button",
    )
    assert result.ok is True
    assert result.point == (-960, 540)
    assert backend.calls[-1] == (
        "click",
        (-960, 540),
        {"button": "left", "clicks": 1},
    )


def test_a_new_monitor_on_the_right_is_a_resolution_change_even_when_the_primary_is_same(
    tmp_path: Path,
) -> None:
    backend = FakeBackend(width=1920, height=1080, bounds=(0, 0, 1920, 1080))
    session = ComputerSession(backend=backend, capture_dir=tmp_path, run_id="run_screens")
    session.capture()
    # The second monitor widens the desktop without changing the primary's
    # size. A size-only check would accept a click whose 0.5 now means a point
    # 960 px further right than the observation's.
    backend.bounds = (0, 0, 3840, 1080)
    result = session.click(
        x=0.5,
        y=0.5,
        capture_width=1920,
        capture_height=1080,
        target="Save button",
    )
    assert result.ok is False
    assert result.status == "refused"
    assert result.reason == "resolution_changed"
    assert "3840x1080" in result.detail
    assert [call[0] for call in backend.calls] == ["capture", "list_windows"]


# ---------------------------------------------------------------------------
# The permission gate says one sentence, whatever the action
# ---------------------------------------------------------------------------

DESKTOP_ACTIONS = [
    ("screen.capture", {}),
    ("window.list", {}),
    ("window.focus", {"title": "Fixture Editor"}),
    ("mouse.move", {"x": 0.5, "y": 0.5, "capture_width": 1280, "capture_height": 720}),
    ("mouse.click", {"x": 0.5, "y": 0.5, "capture_width": 1280, "capture_height": 720}),
    ("keyboard.type", {"text": "Save"}),
    ("keyboard.key", {"key": "enter"}),
    ("scroll", {"x": 0.5, "y": 0.5, "capture_width": 1280, "capture_height": 720}),
]


@pytest.mark.parametrize(("name", "payload"), DESKTOP_ACTIONS)
def test_every_desktop_action_is_refused_with_the_one_permission_sentence(
    tmp_path: Path,
    name: str,
    payload: dict[str, object],
) -> None:
    from mas.runtime.computer import COMPUTER_NOT_ALLOWED_MESSAGE, ComputerPermissions

    backend = FakeBackend()
    registry = computer_registry(
        capture_dir=tmp_path,
        run_id="run_test",
        backend=backend,
        permissions=ComputerPermissions(allow_computer=False),
    )
    with pytest.raises(ToolDeniedError) as caught:
        registry.call(name, payload)
    assert str(caught.value) == COMPUTER_NOT_ALLOWED_MESSAGE
    assert caught.value.kind == "denied"
    assert backend.calls == []


def test_the_one_sentence_is_what_the_runtime_and_the_api_error_carry() -> None:
    from mas.api.errors import ComputerNotAllowedError
    from mas.runtime.computer import COMPUTER_NOT_ALLOWED_MESSAGE, ComputerNotAllowed

    assert str(ComputerNotAllowed()) == COMPUTER_NOT_ALLOWED_MESSAGE
    assert str(ComputerNotAllowedError()) == COMPUTER_NOT_ALLOWED_MESSAGE
    assert "allow_computer" in COMPUTER_NOT_ALLOWED_MESSAGE
