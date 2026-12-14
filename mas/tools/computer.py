"""Computer use: eight tools over one guarded desktop backend.

This is the only place a run can touch the machine it runs on. Everything here
is an ordinary :class:`~mas.tools.registry.Tool` with ``effect="external"``, so
the registry's permission policy refuses all of it unless the run explicitly
allowed computer use. That is deliberate: the policy is the seam, not a second
check bolted onto a click handler.

**Coordinates are normalised.** A model never sees pixels it cannot describe: an
observation returns the capture's size, and every coordinate-bearing tool takes
``x``/``y`` in 0..1 plus the ``capture_width``/``capture_height`` the pair was
computed against. The tool converts to pixels at call time and asks the backend
for the screen size first. If the screen changed between the observation and
the action, the tool returns ``status="refused"`` and does not guess a pixel in
the new space. A wrong click on a person's PC is not recoverable by logging it.

**The desktop libraries are optional and guarded.** ``pyautogui``, ``pywinauto``
and ``pyperclip`` are imported inside :class:`PyAutoGuiBackend`'s methods, never
at module import. If they are missing, the tools return ``status="unsupported"``
with a clear message instead of raising at import or at the first click. The
tests and evals use :class:`FakeBackend`, which records calls and writes a PNG
without importing a desktop library at all; ``MAS_COMPUTER__BACKEND=fake`` (and
every stub-mode run) selects it, so a demo never drives the real mouse.

**A capture is a file under the run's own directory.** ``<capture_dir>/<run_id>/
capture-NNNN.png``, never a path supplied by a model. The API serves those files
by name after checking the trace recorded that name for that run.
"""

from __future__ import annotations

import ctypes
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from mas.contracts import digest
from mas.settings import Settings
from mas.tools.registry import Permissions, Registry, Tool

MAX_WINDOWS: Final = 10
MAX_CONTROLS: Final = 40
CAPTURE_TIMEOUT_S: Final = 30.0
ACTION_TIMEOUT_S: Final = 10.0
MAX_TYPE_CHARS: Final = 2_000
MAX_TARGET_CHARS: Final = 120
OVERLAY_WINDOW_TITLE: Final = "mas computer use"
"""The cursor overlay's own window; it is never part of an observation."""

# GetSystemMetrics indices for the desktop that spans every monitor: left, top,
# width, height. A second monitor is often at a negative left (left of the
# primary) or beyond its right edge, so the origin travels with the size.
SM_XVIRTUALSCREEN: Final = 76
SM_YVIRTUALSCREEN: Final = 77
SM_CXVIRTUALSCREEN: Final = 78
SM_CYVIRTUALSCREEN: Final = 79

ScreenBounds = tuple[int, int, int, int]  # left, top, width, height
"""The pixel rectangle every screen coordinate lives in."""

ToolStatus = Literal["ok", "refused", "unsupported"]


def virtual_screen_bounds(fallback: tuple[int, int] | None = None) -> ScreenBounds:
    """The rectangle of the whole desktop, or the fallback as a single screen.

    ``pyautogui.size()`` (and ``GetSystemMetrics(0/1)``) answer for the primary
    monitor only. A second monitor makes the useful space larger and moves its
    origin, so a coordinate mapping that assumes ``(0, 0)`` can never reach the
    other screen and normalises its controls past 1.0.
    """
    try:
        user32 = ctypes.windll.user32
        left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
        width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
        height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
        if width > 0 and height > 0:
            return (left, top, width, height)
    except Exception:
        pass
    if fallback is None:
        return (0, 0, 0, 0)
    return (0, 0, int(fallback[0]), int(fallback[1]))


def is_overlay_window(title: str) -> bool:
    """Whether a window title is the cursor overlay's own window.

    The overlay is topmost and covers the desktop, so it must never be listed
    as an observation target or chosen as the focused window. Enumerating its
    accessibility tree is also pathological (a layered, always-on-top Tk window
    with no controls), which is what made ``window.list`` time out when the
    overlay was active.

    The title is a small, fragile key: pywinauto exposes no cheaper identity
    that is safe here, and a process-id filter would also hide an in-process
    target a test may be driving. If the overlay's title changes, this filter
    has to change with it.
    """
    return title.strip().casefold() == OVERLAY_WINDOW_TITLE.casefold()


def normalise_centre(centre: tuple[float, float], bounds: ScreenBounds) -> tuple[float, float]:
    """A pixel centre as 0..1 of the desktop rectangle, keeping its origin."""
    left, top, width, height = bounds
    x = (float(centre[0]) - left) / max(1, width)
    y = (float(centre[1]) - top) / max(1, height)
    return (min(1.0, max(0.0, x)), min(1.0, max(0.0, y)))


def pixels_from_normalised(point: tuple[float, float], bounds: ScreenBounds) -> tuple[int, int]:
    """A normalised point as a pixel on the desktop, including a negative origin."""
    left, top, width, height = bounds
    span_x = max(0, width - 1)
    span_y = max(0, height - 1)
    x = min(span_x, max(0, round(float(point[0]) * span_x)))
    y = min(span_y, max(0, round(float(point[1]) * span_y)))
    return (left + x, top + y)


class _Input(BaseModel):
    """Every tool's payload refuses an unknown field, as the registry requires."""

    model_config = ConfigDict(extra="forbid")


class WindowInfo(BaseModel):
    """One visible top-level window, in absolute screen pixels."""

    title: str
    focused: bool = False
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0


class ControlInfo(BaseModel):
    """One named control of the focused window, with a normalised centre."""

    name: str
    role: str = ""
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)


class ScreenCapture(BaseModel):
    """The result of ``screen.capture``: a file name, its size, and where the cursor is."""

    status: ToolStatus = "ok"
    detail: str = ""
    name: str = ""
    path: str = ""
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0
    bytes: int = 0
    sha256: str = ""
    cursor: tuple[int, int] | None = None
    focused: str = ""


class WindowList(BaseModel):
    """The result of ``window.list``: windows plus the focused window's controls."""

    status: ToolStatus = "ok"
    detail: str = ""
    focused: str = ""
    windows: list[WindowInfo] = Field(default_factory=list)
    controls: list[ControlInfo] = Field(default_factory=list)


class ActionResult(BaseModel):
    """The result of one desktop action.

    ``ok=False`` with ``status="refused"`` means the action did not run and the
    detail names why; ``status="unsupported"`` means this machine has no usable
    desktop backend. A backend that raises is a real tool failure and is
    re-raised through the registry, not folded into this record.
    """

    ok: bool
    action: str
    target: str = ""
    status: ToolStatus = "ok"
    reason: str = ""
    detail: str = ""
    point: tuple[int, int] | None = None
    capture: tuple[int, int] | None = None


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


@runtime_checkable
class ComputerBackend(Protocol):
    """The desktop operations the tools need, and nothing else."""

    name: str

    def available(self) -> bool: ...

    def screen_size(self) -> tuple[int, int]: ...

    def cursor_position(self) -> tuple[int, int] | None: ...

    def capture(self, path: Path) -> tuple[int, int]: ...

    def list_windows(self) -> list[WindowInfo]: ...

    def controls(self, limit: int = MAX_CONTROLS) -> tuple[str, list[ControlInfo]]: ...

    def focus_window(self, title: str) -> bool: ...

    def move(self, x: int, y: int) -> None: ...

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None: ...

    def type_text(self, text: str) -> None: ...

    def press(self, key: str) -> None: ...

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None: ...


class PyAutoGuiBackend:
    """The real desktop, through optional libraries imported lazily.

    Nothing in this class is imported at module load. ``available()`` is the
    only probe a tool makes before an action, so a machine without pyautogui
    answers ``unsupported`` rather than raising ImportError from a click.
    """

    name = "pyautogui"

    def available(self) -> bool:
        try:
            import pyautogui  # noqa: F401
            from PIL import ImageGrab  # noqa: F401

            return True
        except Exception:
            return False

    def screen_size(self) -> tuple[int, int]:
        import pyautogui

        size = pyautogui.size()
        return int(size.width), int(size.height)

    def screen_bounds(self) -> ScreenBounds:
        """The whole desktop, including monitors left of or beyond the primary."""
        return virtual_screen_bounds(self.screen_size())

    def cursor_position(self) -> tuple[int, int] | None:
        try:
            import pyautogui

            position = pyautogui.position()
            return int(position.x), int(position.y)
        except Exception:
            return None

    def capture(self, path: Path) -> tuple[int, int]:
        from PIL import ImageGrab

        # pyautogui.screenshot() captures the primary monitor only. The image
        # has to cover the same rectangle the coordinates are normalised into,
        # or a click on the second screen is a click on the first one's edge.
        image = ImageGrab.grab(all_screens=True)
        image.save(path)
        width, height = image.size
        return int(width), int(height)

    def _desktop(self) -> Any:
        from pywinauto import Desktop

        return Desktop(backend="uia")

    def list_windows(self) -> list[WindowInfo]:
        rows: list[WindowInfo] = []
        try:
            for window in self._desktop().windows():
                try:
                    title = window.window_text().strip()
                    rect = window.rectangle()
                    focused = bool(window.is_active())
                except Exception:
                    continue
                if not title or is_overlay_window(title) or rect is None:
                    continue
                rows.append(
                    WindowInfo(
                        title=title,
                        focused=focused,
                        left=int(rect.left),
                        top=int(rect.top),
                        right=int(rect.right),
                        bottom=int(rect.bottom),
                    )
                )
        except Exception:
            return []
        rows.sort(key=lambda row: not row.focused)
        return rows[:MAX_WINDOWS]

    def controls(  # noqa: C901 - one guarded walk of an accessibility tree
        self, limit: int = MAX_CONTROLS
    ) -> tuple[str, list[ControlInfo]]:
        try:
            windows = self._desktop().windows()
        except Exception:
            return "", []
        focused = None
        for candidate in windows:
            try:
                label = candidate.window_text()
                if not label.strip() or is_overlay_window(label):
                    continue
                if candidate.is_active():
                    focused = candidate
                    break
            except Exception:
                continue
        if focused is None:
            return "", []

        bounds = self.screen_bounds()
        rows: list[ControlInfo] = []
        try:
            title = focused.window_text().strip()
            for child in focused.descendants()[: limit * 3]:
                try:
                    name = child.window_text().strip()
                    rect = child.rectangle()
                    role = str(child.element_info.control_type)
                except Exception:
                    continue
                if not name:
                    continue
                x, y = normalise_centre(
                    ((rect.left + rect.right) / 2.0, (rect.top + rect.bottom) / 2.0),
                    bounds,
                )
                rows.append(
                    ControlInfo(
                        name=name[:80],
                        role=role[:40],
                        x=x,
                        y=y,
                    )
                )
                if len(rows) >= limit:
                    break
        except Exception:
            return "", rows
        return title, rows

    def focus_window(self, title: str) -> bool:
        needle = title.strip().lower()
        try:
            for window in self._desktop().windows():
                try:
                    title = window.window_text().strip()
                    if not needle or is_overlay_window(title):
                        continue
                    if needle in title.lower():
                        window.set_focus()
                        return True
                except Exception:
                    continue
        except Exception:
            return False
        return False

    def move(self, x: int, y: int) -> None:
        import pyautogui

        pyautogui.moveTo(x, y, duration=0.15)

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        import pyautogui

        pyautogui.click(x=x, y=y, button=button, clicks=max(1, min(int(clicks), 2)))

    def type_text(self, text: str) -> None:
        import pyautogui

        try:
            import pyperclip

            pyperclip.copy(text)
            pyautogui.hotkey("ctrl", "v")
        except Exception:
            pyautogui.typewrite(text, interval=0.02)

    def press(self, key: str) -> None:
        import pyautogui

        parts = [part.strip().lower() for part in key.replace("+", " ").split() if part.strip()]
        if not parts:
            raise ValueError("no key given")
        if len(parts) == 1:
            pyautogui.press(parts[0])
        else:
            pyautogui.hotkey(*parts)

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None:
        import pyautogui

        if x is not None and y is not None:
            pyautogui.moveTo(x, y, duration=0.1)
        pyautogui.scroll(int(amount))


class FakeBackend:
    """A desktop that exists only in this process.

    It records every call, answers a fixed screen with a fixed window and three
    controls, and writes a recognisable PNG. It never imports pyautogui,
    pywinauto or pyperclip; that is a testable property, not a promise.
    """

    name = "fake"

    def __init__(
        self,
        *,
        width: int = 1280,
        height: int = 720,
        bounds: ScreenBounds | None = None,
        windows: list[WindowInfo] | None = None,
        controls: list[ControlInfo] | None = None,
    ) -> None:
        self.width = width
        self.height = height
        self.bounds = bounds
        self.windows = windows or [
            WindowInfo(
                title="Fixture Editor",
                focused=True,
                left=80,
                top=90,
                right=width - 80,
                bottom=height - 60,
            ),
            WindowInfo(title="Notes", focused=False, left=20, top=20, right=320, bottom=200),
        ]
        self._controls = controls or [
            ControlInfo(name="Save button", role="Button", x=0.82, y=0.12),
            ControlInfo(name="Search field", role="Edit", x=0.35, y=0.08),
            ControlInfo(name="Close", role="Button", x=0.95, y=0.04),
        ]
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.resized_to: tuple[int, int] | None = None
        self.cursor = (width // 2, height // 2)

    def available(self) -> bool:
        return True

    def screen_size(self) -> tuple[int, int]:
        return self.width, self.height

    def screen_bounds(self) -> ScreenBounds:
        return self.bounds or (0, 0, self.width, self.height)

    def cursor_position(self) -> tuple[int, int] | None:
        return self.cursor

    def capture(self, path: Path) -> tuple[int, int]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_desktop_png(self.width, self.height))
        self.calls.append(("capture", (str(path),), {}))
        return self.width, self.height

    def list_windows(self) -> list[WindowInfo]:
        self.calls.append(("list_windows", (), {}))
        return list(self.windows)

    def controls(self, limit: int = MAX_CONTROLS) -> tuple[str, list[ControlInfo]]:
        self.calls.append(("controls", (), {}))
        return "Fixture Editor", list(self._controls)[:limit]

    def focus_window(self, title: str) -> bool:
        self.calls.append(("focus_window", (title,), {}))
        for window in self.windows:
            if title.strip().lower() in window.title.lower():
                for item in self.windows:
                    item.focused = item.title == window.title
                return True
        return False

    def move(self, x: int, y: int) -> None:
        self.cursor = (x, y)
        self.calls.append(("move", (x, y), {}))

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
        self.cursor = (x, y)
        self.calls.append(("click", (x, y), {"button": button, "clicks": clicks}))

    def type_text(self, text: str) -> None:
        self.calls.append(("type_text", (text,), {}))

    def press(self, key: str) -> None:
        self.calls.append(("press", (key,), {}))

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None:
        self.calls.append(("scroll", (amount, x, y), {}))


def resolve_backend(settings: Settings, backend: ComputerBackend | None = None) -> ComputerBackend:
    """The backend a run uses: the override, the fake one, or the real desktop.

    Stub mode always gets the fake backend. A demo or an eval that happens to
    run with ``MAS_PROVIDER=stub`` must not move the person's mouse; selecting
    the real desktop has to be an explicit production choice.
    """
    if backend is not None:
        return backend
    if settings.provider == "stub" or settings.computer.backend == "fake":
        return FakeBackend()
    return PyAutoGuiBackend()


# ---------------------------------------------------------------------------
# The session: bound to one run and one capture directory
# ---------------------------------------------------------------------------


@dataclass
class ComputerSession:
    """One run's desktop: the backend, its PNG directory and a capture counter."""

    backend: ComputerBackend
    capture_dir: Path
    run_id: str = ""
    _captures: int = field(default=0, init=False)
    _capture_bounds: ScreenBounds | None = field(default=None, init=False)

    @property
    def directory(self) -> Path:
        return self.capture_dir / self.run_id if self.run_id else self.capture_dir

    def bounds(self) -> ScreenBounds:
        """The rectangle every coordinate on this desktop lives in.

        A backend that knows about several monitors answers with the virtual
        desktop. One that does not gets the old single-screen answer, so a
        custom backend keeps working unchanged.
        """
        getter = getattr(self.backend, "screen_bounds", None)
        if callable(getter):
            try:
                left, top, width, height = getter()
                if int(width) > 0 and int(height) > 0:
                    return (int(left), int(top), int(width), int(height))
            except Exception:
                pass
        width, height = self.backend.screen_size()
        return (0, 0, int(width), int(height))

    def _next_name(self) -> str:
        self._captures += 1
        return f"capture-{self._captures:04d}.png"

    def capture(self) -> ScreenCapture:
        if not self.backend.available():
            return ScreenCapture(
                status="unsupported",
                detail="no desktop backend is available (pyautogui is not installed)",
            )
        directory = self.directory
        directory.mkdir(parents=True, exist_ok=True)
        name = self._next_name()
        path = directory / name
        bounds = self.bounds()
        width, height = self.backend.capture(path)
        if (int(width), int(height)) == (bounds[2], bounds[3]):
            self._capture_bounds = bounds
        else:
            # The image is its own coordinate space; a backend that captures
            # less than it reports is not given an origin it did not cover.
            self._capture_bounds = (0, 0, int(width), int(height))
        data = path.read_bytes()
        focused = next((row.title for row in self.backend.list_windows() if row.focused), "")
        return ScreenCapture(
            name=name,
            path=str(path),
            left=self._capture_bounds[0],
            top=self._capture_bounds[1],
            width=int(width),
            height=int(height),
            bytes=len(data),
            sha256=digest(data),
            cursor=self.backend.cursor_position(),
            focused=focused,
        )

    def windows(self) -> WindowList:
        if not self.backend.available():
            return WindowList(
                status="unsupported",
                detail="no desktop backend is available (pywinauto is not installed)",
            )
        focused, controls = self.backend.controls()
        return WindowList(
            focused=focused,
            windows=self.backend.list_windows()[:MAX_WINDOWS],
            controls=controls[:MAX_CONTROLS],
        )

    def focus(self, title: str) -> ActionResult:
        if not self.backend.available():
            return ActionResult(
                ok=False,
                action="window.focus",
                target=title,
                status="unsupported",
                reason="unsupported",
                detail="no desktop backend is available",
            )
        focused = self.backend.focus_window(title)
        return ActionResult(
            ok=focused,
            action="window.focus",
            target=title,
            status="ok" if focused else "refused",
            reason="" if focused else "no_window",
            detail="" if focused else f"no window matching {title!r}",
        )

    def _pixels(  # noqa: PLR0913 - one keyword per part of the point
        self,
        action: str,
        *,
        x: float,
        y: float,
        capture_width: int,
        capture_height: int,
        target: str,
    ) -> tuple[tuple[int, int], tuple[int, int]] | ActionResult:
        """Convert a normalised point, or refuse when the screen changed.

        The capture is normalised into the whole desktop, so its origin is part
        of the mapping: on a layout with a screen left of the primary, 0.25 is
        not 25% of the primary, it is 25% of the virtual desktop from its left
        edge. ``screen_size()`` alone cannot say that, which is why the backend
        is asked for bounds and the capture records the bounds it covered.
        """
        if not self.backend.available():
            return ActionResult(
                ok=False,
                action=action,
                target=target,
                status="unsupported",
                reason="unsupported",
                detail="no desktop backend is available (pyautogui is not installed)",
            )
        screen = self.bounds()
        capture = (int(capture_width), int(capture_height))
        known = self._capture_bounds
        if known is not None and known != screen:
            return ActionResult(
                ok=False,
                action=action,
                target=target,
                status="refused",
                reason="resolution_changed",
                detail=(
                    f"resolution changed: the capture was {known[2]}x{known[3]} at "
                    f"({known[0]},{known[1]}) but the screen is now {screen[2]}x{screen[3]} "
                    f"at ({screen[0]},{screen[1]}); observe again instead of clicking "
                    "a guessed point"
                ),
                capture=capture,
            )
        space = known if known is not None else screen
        if (space[2], space[3]) != capture:
            return ActionResult(
                ok=False,
                action=action,
                target=target,
                status="refused",
                reason="resolution_changed",
                detail=(
                    f"resolution changed: the capture is {capture[0]}x{capture[1]} "
                    f"but the screen is now {space[2]}x{space[3]}; "
                    "observe again instead of clicking a guessed point"
                ),
                capture=capture,
            )
        point = pixels_from_normalised((x, y), space)
        return point, capture

    def point_action(  # noqa: PLR0913 - one keyword per part of an action
        self,
        action: str,
        *,
        x: float,
        y: float,
        capture_width: int,
        capture_height: int,
        target: str,
        run: Any,
    ) -> ActionResult:
        resolved = self._pixels(
            action,
            x=x,
            y=y,
            capture_width=capture_width,
            capture_height=capture_height,
            target=target,
        )
        if isinstance(resolved, ActionResult):
            return resolved
        point, capture = resolved
        run(point[0], point[1])
        return ActionResult(
            ok=True,
            action=action,
            target=target,
            point=point,
            capture=capture,
        )

    def click(  # noqa: PLR0913 - one keyword per part of an action
        self,
        *,
        x: float,
        y: float,
        capture_width: int,
        capture_height: int,
        target: str = "",
        button: str = "left",
        clicks: int = 1,
    ) -> ActionResult:
        return self.point_action(
            "mouse.click",
            x=x,
            y=y,
            capture_width=capture_width,
            capture_height=capture_height,
            target=target,
            run=lambda px, py: self.backend.click(px, py, button=button, clicks=clicks),
        )

    def move(
        self,
        *,
        x: float,
        y: float,
        capture_width: int,
        capture_height: int,
        target: str = "",
    ) -> ActionResult:
        return self.point_action(
            "mouse.move",
            x=x,
            y=y,
            capture_width=capture_width,
            capture_height=capture_height,
            target=target,
            run=self.backend.move,
        )

    def scroll(  # noqa: PLR0913 - one keyword per part of an action
        self,
        *,
        amount: int,
        x: float,
        y: float,
        capture_width: int,
        capture_height: int,
        target: str = "",
    ) -> ActionResult:
        return self.point_action(
            "scroll",
            x=x,
            y=y,
            capture_width=capture_width,
            capture_height=capture_height,
            target=target,
            run=lambda px, py: self.backend.scroll(amount, px, py),
        )

    def type_text(self, text: str, target: str = "") -> ActionResult:
        if not self.backend.available():
            return ActionResult(
                ok=False,
                action="keyboard.type",
                target=target,
                status="unsupported",
                reason="unsupported",
                detail="no desktop backend is available",
            )
        self.backend.type_text(text)
        return ActionResult(ok=True, action="keyboard.type", target=target)

    def key(self, key: str, target: str = "") -> ActionResult:
        if not self.backend.available():
            return ActionResult(
                ok=False,
                action="keyboard.key",
                target=target,
                status="unsupported",
                reason="unsupported",
                detail="no desktop backend is available",
            )
        self.backend.press(key)
        return ActionResult(ok=True, action="keyboard.key", target=target)


# ---------------------------------------------------------------------------
# Tool payloads
# ---------------------------------------------------------------------------


class EmptyInput(_Input):
    """``screen.capture`` and ``window.list`` take no arguments."""


class WindowFocusInput(_Input):
    title: str = Field(min_length=1, max_length=200)


class PointInput(_Input):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    capture_width: int = Field(ge=1)
    capture_height: int = Field(ge=1)
    target: str = Field(default="", max_length=MAX_TARGET_CHARS)


class ClickInput(PointInput):
    button: Literal["left", "right"] = "left"
    clicks: int = Field(default=1, ge=1, le=2)


class ScrollInput(PointInput):
    amount: int = Field(default=3, ge=-10, le=10)


class TypeInput(_Input):
    text: str = Field(min_length=1, max_length=MAX_TYPE_CHARS)
    target: str = Field(default="", max_length=MAX_TARGET_CHARS)


class KeyInput(_Input):
    key: str = Field(min_length=1, max_length=40)
    target: str = Field(default="", max_length=MAX_TARGET_CHARS)


# ---------------------------------------------------------------------------
# The registry a computer run uses
# ---------------------------------------------------------------------------


def computer_registry(
    *,
    capture_dir: str | Path,
    run_id: str,
    backend: ComputerBackend,
    permissions: Permissions | None = None,
) -> Registry:
    """A registry with the eight desktop tools, all ``external``.

    The tools close over one :class:`ComputerSession`, so every call writes into
    this run's capture directory and nowhere else. ``external`` is what makes
    the default policy refuse all of them.
    """
    session = ComputerSession(backend=backend, capture_dir=Path(capture_dir), run_id=run_id)
    registry = Registry(permissions=permissions)
    registry.register(
        Tool(
            name="screen.capture",
            fn=session.capture,
            description="Capture the screen to a PNG and report its size and the cursor position.",
            input_model=EmptyInput,
            effect="external",
            timeout_s=CAPTURE_TIMEOUT_S,
        )
    )
    registry.register(
        Tool(
            name="window.list",
            fn=session.windows,
            description="List visible windows and the focused window's named controls.",
            input_model=EmptyInput,
            effect="external",
            timeout_s=ACTION_TIMEOUT_S,
        )
    )
    registry.register(
        Tool(
            name="window.focus",
            fn=session.focus,
            description="Focus the first visible window whose title contains the given words.",
            input_model=WindowFocusInput,
            effect="external",
            timeout_s=ACTION_TIMEOUT_S,
        )
    )
    registry.register(
        Tool(
            name="mouse.move",
            fn=session.move,
            description=(
                "Move the pointer to a normalised (0..1) point from a capture of the given size."
            ),
            input_model=PointInput,
            effect="external",
            timeout_s=ACTION_TIMEOUT_S,
        )
    )
    registry.register(
        Tool(
            name="mouse.click",
            fn=session.click,
            description=(
                "Click a normalised (0..1) point from a capture of the given size. "
                "A resolution change is refused, never clamped."
            ),
            input_model=ClickInput,
            effect="external",
            timeout_s=ACTION_TIMEOUT_S,
        )
    )
    registry.register(
        Tool(
            name="keyboard.type",
            fn=session.type_text,
            description="Type text into the focused field.",
            input_model=TypeInput,
            effect="external",
            timeout_s=ACTION_TIMEOUT_S,
        )
    )
    registry.register(
        Tool(
            name="keyboard.key",
            fn=session.key,
            description='Press a key or chord, e.g. "enter" or "ctrl+s".',
            input_model=KeyInput,
            effect="external",
            timeout_s=ACTION_TIMEOUT_S,
        )
    )
    registry.register(
        Tool(
            name="scroll",
            fn=session.scroll,
            description="Scroll the wheel at a normalised (0..1) point; positive scrolls up.",
            input_model=ScrollInput,
            effect="external",
            timeout_s=ACTION_TIMEOUT_S,
        )
    )
    return registry


# ---------------------------------------------------------------------------
# PNG encoding
# ---------------------------------------------------------------------------


def _png(width: int, height: int, rows: list[bytes]) -> bytes:
    """Encode RGB rows as a PNG without an image library."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


def _band(row: bytearray, left: int, right: int, colour: tuple[int, int, int]) -> None:
    if right <= left:
        return
    row[left * 3 : right * 3] = bytes(colour) * (right - left)


def _desktop_png(width: int, height: int) -> bytes:
    """A small, recognisable fake desktop: a taskbar and one window with fields."""
    background = (18, 21, 28)
    taskbar = (34, 40, 52)
    window = (242, 244, 248)
    edge = (42, 50, 64)
    accent = (91, 141, 239)
    ink = (60, 66, 78)

    rows: list[bytes] = []
    for y in range(height):
        row = bytearray(bytes(background) * width)
        _band(row, 0, width, taskbar if y < max(24, height // 16) else background)
        if height // 8 <= y < height - height // 12:
            left, right = width // 16, width - width // 16
            _band(row, left, right, window)
        if height // 8 == y:
            _band(row, width // 16, width - width // 16, edge)
        # Two "buttons" and three "text lines" inside the window.
        if height // 6 <= y < height // 6 + max(8, height // 22):
            _band(row, width // 8, width // 3, accent)
        if height // 6 <= y < height // 6 + max(8, height // 22):
            _band(row, width - width // 3, width - width // 8, ink)
        for index in range(3):
            top = height // 3 + index * max(12, height // 14)
            if top <= y < top + max(4, height // 90):
                _band(row, width // 8, width - width // 8, ink)
        rows.append(bytes(row))
    return _png(width, height, rows)


__all__ = [
    "CAPTURE_TIMEOUT_S",
    "MAX_CONTROLS",
    "MAX_WINDOWS",
    "ActionResult",
    "ClickInput",
    "ComputerBackend",
    "ComputerSession",
    "ControlInfo",
    "EmptyInput",
    "FakeBackend",
    "KeyInput",
    "PointInput",
    "PyAutoGuiBackend",
    "ScreenBounds",
    "ScreenCapture",
    "ScrollInput",
    "TypeInput",
    "WindowFocusInput",
    "WindowInfo",
    "WindowList",
    "computer_registry",
    "is_overlay_window",
    "normalise_centre",
    "pixels_from_normalised",
    "resolve_backend",
    "virtual_screen_bounds",
]
