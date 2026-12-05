"""The ``computer`` eval suite: ten acceptance properties, offline, fake desktop.

Every case runs the real runtime - the engine, trace, registry, permissions,
the computer node and the API - with :class:`~mas.tools.computer.FakeBackend`
instead of a mouse. Nothing here imports pyautogui, and the one case that asks
whether that stayed true runs in a fresh interpreter so an import elsewhere
cannot hide the answer.

Scenarios return one JSON object; ``mas/evals/cases/computer.json`` asserts on
its fields. Coordinates are rounded to integers so a check can use ``equals``
instead of an approximate comparison the harness does not have.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

from fastapi.testclient import TestClient

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.overlay import OverlayTiming, PointerState, build_overlay, ring_around
from mas.providers.types import Completion
from mas.runtime.computer import computer_graph
from mas.runtime.engine import RunFailed, RunStore
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.tools.computer import FakeBackend, computer_registry
from mas.tools.registry import DefaultPermissions, ToolDeniedError
from mas.trace import TraceStore

SCENARIOS: dict[str, Callable[[Mapping[str, Any], Path], Mapping[str, Any]]] = {}
SCREENS: Final[tuple[tuple[int, int], ...]] = ((1920, 1080), (1280, 720), (800, 600))


def scenario(
    name: str,
) -> Callable[[Callable[..., Mapping[str, Any]]], Callable[..., Mapping[str, Any]]]:
    def register(fn: Callable[..., Mapping[str, Any]]) -> Callable[..., Mapping[str, Any]]:
        SCENARIOS[name] = fn
        return fn

    return register


def eval_settings(workdir: Path) -> Settings:
    return load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_COMPUTER__CAPTURE_DIR": str(workdir / "captures"),
            "MAS_COMPUTER__SETTLE_MS": "0",
            "MAS_BUDGETS__RUN_DEADLINE_S": "60",
        },
    )


@contextmanager
def open_stores(settings: Settings) -> Iterator[tuple[TraceStore, RunStore]]:
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        yield trace, store
    finally:
        store.close()
        trace.close()


class _DecisionProvider:
    name = "stub"

    def __init__(self, decisions: list[dict[str, Any]]) -> None:
        self.decisions = decisions
        self.calls = 0

    def complete(  # noqa: PLR0913 - mirrors the provider protocol
        self,
        messages: Any,
        *,
        model: str,
        response_schema: Any = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        role: str | None = None,
        attempt: int | None = None,
    ) -> Completion:
        index = min(self.calls, len(self.decisions) - 1)
        self.calls += 1
        return Completion(
            text=json.dumps(self.decisions[index]),
            model=model,
            prompt_tokens=10,
            completion_tokens=10,
            finish_reason="stop",
        )


def _run(
    settings: Settings,
    *,
    max_actions: int = 6,
    backend: FakeBackend | None = None,
    decide: list[dict[str, Any]] | None = None,
    cancel_after_click: bool = False,
) -> tuple[RunState | None, str, FakeBackend, list[Any], BaseException | None]:
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    backend = backend or FakeBackend()
    failure: BaseException | None = None
    final: RunState | None = None
    try:
        run_id = trace.start_run("computer", "digest", allow_computer=True)
        state = RunState.new("Save the draft and open the report", mode="computer", run_id=run_id)
        state.allow_computer = True
        state.computer_max_actions = max_actions
        if cancel_after_click:
            original = backend.click

            def click(x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
                original(x, y, button=button, clicks=clicks)
                store.request_cancel(run_id, by="escape")

            backend.click = click  # type: ignore[method-assign]
        supervisor = None
        if decide is not None:
            supervisor = Supervisor(
                settings,
                providers={"stub": _DecisionProvider(decide)},
                trace=trace,
                run_id=run_id,
            )
        graph = computer_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            supervisor=supervisor,
            allow_computer=True,
            max_actions=max_actions,
            backend=backend,
        )
        try:
            final = asyncio.run(graph.run(state))
        except RunFailed as exc:
            failure = exc
            final = exc.state
        events = list(trace.read(run_id))
    finally:
        store.close()
        trace.close()
    return final, run_id, backend, events, failure


def run_computer_eval(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """The eval harness entry point for one computer case."""
    name = str(spec.get("scenario", ""))
    handler = SCENARIOS.get(name)
    if handler is None:
        raise KeyError(f"unknown computer scenario {name!r}")
    return handler(spec, workdir)


# ---------------------------------------------------------------------------
# 1. The permission gate
# ---------------------------------------------------------------------------


@scenario("permission_denied")
def permission_denied(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    backend = FakeBackend()
    registry = computer_registry(
        capture_dir=settings.computer.capture_dir,
        run_id="run_eval",
        backend=backend,
        permissions=DefaultPermissions(),
    )
    trace = TraceStore(settings.trace_dir)
    denied = False
    kind = ""
    try:
        run_id = trace.start_run("computer", "digest", allow_computer=True)
        try:
            registry.call(
                "mouse.click",
                {"x": 0.5, "y": 0.5, "capture_width": 1280, "capture_height": 720},
                trace=trace,
                run_id=run_id,
            )
        except ToolDeniedError as exc:
            denied = True
            kind = exc.kind
        events = [event.kind for event in trace.read(run_id)]
    finally:
        trace.close()
    return {
        "denied": denied,
        "denied_kind": kind,
        "events": events,
        "action_events": [event for event in events if event.startswith("action.")],
        "backend_calls": len(backend.calls),
    }


# ---------------------------------------------------------------------------
# 2. The action audit
# ---------------------------------------------------------------------------


@scenario("action_pairs")
def action_pairs(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    final, _run_id, backend, events, failure = _run(settings, max_actions=6)
    pairs: list[list[Any]] = []
    outcomes: list[str] = []
    current: dict[int, dict[str, Any]] = {}
    for event in events:
        if event.kind == "action.requested":
            current[int(event.payload.index)] = {
                "index": int(event.payload.index),
                "action": event.payload.action,
                "requested": event.seq,
                "completed": 0,
            }
        elif event.kind == "action.completed":
            row = current.get(int(event.payload.index))
            if row is not None:
                row["completed"] = event.seq
                outcomes.append(event.payload.outcome)
    for index in sorted(current):
        row = current[index]
        pairs.append([row["index"], row["action"], row["requested"] < row["completed"]])
    finish = [event for event in events if event.kind == "computer.finish"]
    return {
        "status": final.status if final is not None else "failed",
        "failure": type(failure).__name__ if failure is not None else None,
        "pairs": pairs,
        "outcomes": outcomes,
        "actions": final.computer_actions if final is not None else 0,
        "stop_reason": final.computer_stop_reason if final is not None else "",
        "requested": sum(1 for event in events if event.kind == "action.requested"),
        "completed": sum(1 for event in events if event.kind == "action.completed"),
        "captures": sum(1 for event in events if event.kind == "computer.capture"),
        "finish_reason": finish[-1].payload.reason if finish else "",
        "clicks": sum(1 for call in backend.calls if call[0] == "click"),
    }


# ---------------------------------------------------------------------------
# 3. The budget
# ---------------------------------------------------------------------------


@scenario("budget")
def budget(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    final, _run_id, backend, events, failure = _run(settings, max_actions=2)
    finish = [event for event in events if event.kind == "computer.finish"]
    return {
        "status": final.status if final is not None else "failed",
        "failure": type(failure).__name__ if failure is not None else None,
        "actions": final.computer_actions if final is not None else 0,
        "stop_reason": final.computer_stop_reason if final is not None else "",
        "degraded": bool(final.degraded) if final is not None else False,
        "requested": sum(1 for event in events if event.kind == "action.requested"),
        "completed": sum(1 for event in events if event.kind == "action.completed"),
        "finish_reason": finish[-1].payload.reason if finish else "",
        "finish_budget": finish[-1].payload.budget if finish else 0,
        "clicks": sum(1 for call in backend.calls if call[0] == "click"),
        "notes": list(final.notes) if final is not None else [],
    }


# ---------------------------------------------------------------------------
# 4. A target the model did not describe
# ---------------------------------------------------------------------------


@scenario("unknown_target")
def unknown_target(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    decision = {
        "done": False,
        "summary": "delete everything",
        "elements": [{"name": "Save button", "x": 0.82, "y": 0.12}],
        "actions": [{"action": "click", "target": "Delete everything"}],
    }
    settings = eval_settings(workdir)
    _final, _run_id, backend, events, failure = _run(settings, decide=[decision])
    decisions = [event for event in events if event.kind == "computer.decision"]
    return {
        "failed": failure is not None,
        "failed_kind": getattr(failure, "kind", "") if failure is not None else "",
        "decision_ok": decisions[-1].payload.ok if decisions else True,
        "reason": decisions[-1].payload.reason if decisions else "",
        "requested": sum(1 for event in events if event.kind == "action.requested"),
        "backend_calls": len(backend.calls),
        "clicks": sum(1 for call in backend.calls if call[0] == "click"),
    }


# ---------------------------------------------------------------------------
# 5. A resolution change between observe and act
# ---------------------------------------------------------------------------


@scenario("resolution_changed")
def resolution_changed(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    class Resizing(FakeBackend):
        def capture(self, path: Path) -> tuple[int, int]:
            size = super().capture(path)
            self.width, self.height = 1600, 900
            return size

    settings = eval_settings(workdir)
    _final, _run_id, backend, events, failure = _run(settings, backend=Resizing())
    completed = [event for event in events if event.kind == "action.completed"]
    return {
        "failed": failure is not None,
        "failed_kind": getattr(failure, "kind", "") if failure is not None else "",
        "outcome": completed[0].payload.outcome if completed else "",
        "error": completed[0].payload.error if completed else "",
        "clicks": sum(1 for call in backend.calls if call[0] == "click"),
        "requested": sum(1 for event in events if event.kind == "action.requested"),
        "completed": len(completed),
    }


# ---------------------------------------------------------------------------
# 6. Escape
# ---------------------------------------------------------------------------


@scenario("escape_cancels")
def escape_cancels(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    final, _run_id, backend, events, failure = _run(
        settings, max_actions=6, cancel_after_click=True
    )
    terminal = events[-1] if events else None
    return {
        "status": final.status if final is not None else "failed",
        "failure": type(failure).__name__ if failure is not None else None,
        "cancel_requested": bool(final.cancel_requested) if final is not None else False,
        "stop_reason": final.computer_stop_reason if final is not None else "",
        "terminal": terminal.kind if terminal is not None else "",
        "cancelled_by": terminal.payload.by
        if terminal is not None and terminal.kind == "run.cancelled"
        else "",
        "requested": sum(1 for event in events if event.kind == "action.requested"),
        "decisions": sum(1 for event in events if event.kind == "computer.decision"),
        "clicks": sum(1 for call in backend.calls if call[0] == "click"),
    }


# ---------------------------------------------------------------------------
# 7. The overlay's geometry, at three screen sizes
# ---------------------------------------------------------------------------


@scenario("overlay_geometry")
def overlay_geometry(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    screens: list[dict[str, Any]] = []
    for width, height in SCREENS:
        screen = (float(width), float(height))
        state = PointerState(OverlayTiming(glide_ms=200.0))
        state.aim((0.0, 0.0), "Start", -1_000.0)
        state.aim((float(width), float(height)), "Click", 0.0, glide_ms=200.0)
        mid = state.at(100.0).point
        end = state.at(200.0).point
        far = PointerState(timing=OverlayTiming(glide_ms=0.0))
        far.aim((width * 3.0, -height), "Click", 0.0, screen=screen)
        clamped = far.at(0.0).point
        ring = ring_around((-100.0, -100.0), screen)
        screens.append(
            {
                "screen": [width, height],
                "mid": [round(mid[0]), round(mid[1])],
                "end": [round(end[0]), round(end[1])],
                "clamped": [round(clamped[0]), round(clamped[1])],
                "ring_inside": ring[0] >= 0.0
                and ring[1] >= 0.0
                and ring[2] <= width
                and ring[3] <= height,
                "arrive_ms": state.arrives_at(),
            }
        )
    return {"screens": screens, "glide_ms": 200}


# ---------------------------------------------------------------------------
# 8. A disabled overlay constructs nothing
# ---------------------------------------------------------------------------


@scenario("overlay_disabled")
def overlay_disabled(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    from mas.overlay import window

    constructed: list[int] = []

    class Sentinel:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            constructed.append(1)
            raise AssertionError("a disabled overlay must not construct a window")

    original = window.CursorOverlay
    setattr(window, "CursorOverlay", Sentinel)
    threads_before = threading.active_count()
    try:
        overlay = build_overlay(enabled=False)
        disabled_is_none = overlay is None
    finally:
        setattr(window, "CursorOverlay", original)
    threads_after = threading.active_count()
    return {
        "is_none": disabled_is_none,
        "constructed": bool(constructed),
        "threads_added": threads_after - threads_before,
    }


# ---------------------------------------------------------------------------
# 9. The fake backend never imports a desktop library
# ---------------------------------------------------------------------------


@scenario("fake_backend_isolated")
def fake_backend_isolated(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    code = (
        "import json, sys, tempfile\n"
        "from pathlib import Path\n"
        "from mas.tools.computer import FakeBackend, ComputerSession\n"
        "backend = FakeBackend()\n"
        "session = ComputerSession(backend=backend, capture_dir=Path(tempfile.mkdtemp()))\n"
        "capture = session.capture()\n"
        "print(json.dumps({'status': capture.status, 'pyautogui': 'pyautogui' in sys.modules,"
        " 'pywinauto': 'pywinauto' in sys.modules, 'pyperclip': 'pyperclip' in sys.modules}))\n"
    )
    root = Path(__file__).resolve().parents[2]
    finished = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if finished.returncode != 0:
        return {
            "status": "failed",
            "pyautogui": True,
            "pywinauto": True,
            "pyperclip": True,
            "stderr": finished.stderr[-500:],
        }
    payload = json.loads(finished.stdout.strip().splitlines()[-1])
    return {str(key): value for key, value in payload.items()}


# ---------------------------------------------------------------------------
# 10. Voice returns 501 when the extra is absent
# ---------------------------------------------------------------------------


@scenario("voice_501")
def voice_501(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    import mas.voice

    settings = eval_settings(workdir)
    original = mas.voice._import

    def missing(name: str) -> Any:
        raise ImportError(f"{name} is not installed")

    mas.voice._import = missing  # type: ignore[assignment]
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    try:
        with TestClient(app) as client:
            audio = client.post(
                "/voice/transcribe",
                files={"audio": ("speech.webm", b"fake audio", "audio/webm")},
            )
            speak = client.post("/voice/speak", json={"text": "hello"})
            health = client.get("/health")
            transcribe_error = audio.json().get("error", {})
            speak_error = speak.json().get("error", {})
    finally:
        mas.voice._import = original  # type: ignore[assignment]
        app.state.manager.close()
    return {
        "transcribe_status": audio.status_code,
        "transcribe_kind": transcribe_error.get("kind", ""),
        "transcribe_message": transcribe_error.get("message", ""),
        "speak_status": speak.status_code,
        "speak_kind": speak_error.get("kind", ""),
        "health_status": health.status_code,
    }


__all__ = ["SCENARIOS", "run_computer_eval"]
