"""The computer graph: the audit, the budget, refusals and cancellation.

The desktop is a :class:`~mas.tools.computer.FakeBackend` and the model is
scripted; the engine, trace, registry, permissions and node are the real ones.
No test here touches the real mouse, and the one that asks whether a resolution
change is refused changes the fake screen, not the person's.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from mas.providers.types import Completion
from mas.runtime.computer import ComputerNotAllowed, computer_graph, run_computer
from mas.runtime.engine import RunFailed, RunStore
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.tools.computer import FakeBackend
from mas.trace import TraceStore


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


@dataclass
class _DecisionProvider:
    """A provider that returns one scripted decision per call, in order."""

    name = "stub"
    decisions: list[dict[str, Any]]
    calls: int = field(default=0, init=False)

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


def run_with(
    settings: Settings,
    *,
    task: str = "Save the draft",
    max_actions: int = 6,
    backend: FakeBackend | None = None,
    decide: list[dict[str, Any]] | None = None,
) -> tuple[RunState, str, FakeBackend]:
    """Run the graph with the stub model (or a scripted decider) over a fake desktop."""
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    backend = backend or FakeBackend()
    try:
        run_id = trace.start_run("computer", "digest", allow_computer=True)
        state = RunState.new(task, mode="computer", run_id=run_id)
        state.allow_computer = True
        state.computer_max_actions = max_actions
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
        final = asyncio.run(graph.run(state))
        return final, run_id, backend
    finally:
        store.close()
        trace.close()


def events(settings: Settings, run_id: str) -> list[Any]:
    trace = TraceStore(settings.trace_dir)
    try:
        return list(trace.read(run_id))
    finally:
        trace.close()


def test_actions_are_recorded_as_ordered_requested_completed_pairs(tmp_path: Path) -> None:
    settings = eval_settings(tmp_path)
    final, run_id, backend = run_with(settings, max_actions=6)
    trace_events = events(settings, run_id)
    trace_kinds = [event.kind for event in trace_events]
    assert trace_kinds.count("action.requested") == 4
    assert trace_kinds.count("action.completed") == 4
    assert trace_kinds.count("computer.capture") == 3
    assert trace_kinds.count("computer.decision") == 3
    assert trace_kinds[-1] == "run.finished"
    assert "computer.finish" in trace_kinds
    assert final.status == "succeeded"
    assert final.computer_stop_reason == "done"
    assert final.computer_actions == 4
    assert [call[0] for call in backend.calls].count("click") == 2
    assert final.computer_capture == "capture-0003.png"

    actions: list[tuple[int, str]] = []
    for event in trace_events:
        if event.kind in {"action.requested", "action.completed"}:
            actions.append((int(event.payload.index), event.kind))
    assert actions == [
        (1, "action.requested"),
        (1, "action.completed"),
        (2, "action.requested"),
        (2, "action.completed"),
        (3, "action.requested"),
        (3, "action.completed"),
        (4, "action.requested"),
        (4, "action.completed"),
    ]


def test_the_budget_stops_the_run_at_the_limit_with_a_reason(tmp_path: Path) -> None:
    settings = eval_settings(tmp_path)
    final, run_id, backend = run_with(settings, max_actions=2)
    trace_events = events(settings, run_id)
    trace_kinds = [event.kind for event in trace_events]
    assert final.status == "succeeded"
    assert final.degraded is True
    assert final.computer_actions == 2
    assert final.computer_stop_reason == "budget"
    assert trace_kinds.count("action.requested") == 2
    assert trace_kinds.count("action.completed") == 2
    assert [call[0] for call in backend.calls].count("click") == 2
    finish = [event for event in trace_events if event.kind == "computer.finish"][-1]
    assert finish.payload.reason == "budget"
    assert finish.payload.budget == 2
    assert any("budget" in note for note in final.notes)


def test_a_resolution_change_is_refused_and_fails_the_run(tmp_path: Path) -> None:
    class Resizing(FakeBackend):
        def capture(self, path: Path) -> tuple[int, int]:
            size = super().capture(path)
            self.width, self.height = 1600, 900
            return size

    settings = eval_settings(tmp_path)
    backend = Resizing()
    with pytest.raises(RunFailed) as caught:
        run_with(settings, backend=backend)
    assert caught.value.kind == "resolution_changed"
    assert [call for call in backend.calls if call[0] in {"click", "move", "scroll"}] == []
    run_id = caught.value.state.run_id
    trace_events = events(settings, run_id)
    assert [event.kind for event in trace_events].count("action.requested") == 1
    completed = [event for event in trace_events if event.kind == "action.completed"]
    assert len(completed) == 1
    assert completed[0].payload.outcome == "refused"
    assert "resolution changed" in completed[0].payload.error


def test_a_click_on_an_undescribed_target_is_refused_before_any_action(tmp_path: Path) -> None:
    decision = {
        "done": False,
        "summary": "delete everything",
        "elements": [{"name": "Save button", "x": 0.82, "y": 0.12}],
        "actions": [{"action": "click", "target": "Delete everything"}],
    }
    settings = eval_settings(tmp_path)
    with pytest.raises(RunFailed) as caught:
        run_with(settings, decide=[decision])
    assert caught.value.kind == "invalid_decision"
    trace_events = events(settings, caught.value.state.run_id)
    trace_kinds = [event.kind for event in trace_events]
    assert "action.requested" not in trace_kinds
    decision_events = [event for event in trace_events if event.kind == "computer.decision"]
    assert decision_events[-1].payload.ok is False
    assert decision_events[-1].payload.reason == "unknown_target"


def test_escape_sets_the_cancel_flag_and_no_further_action_follows(tmp_path: Path) -> None:
    settings = eval_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        run_id = trace.start_run("computer", "digest", allow_computer=True)
        state = RunState.new("Save the draft", mode="computer", run_id=run_id)
        state.allow_computer = True
        state.computer_max_actions = 6

        class Cancelling(FakeBackend):
            def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> None:
                super().click(x, y, button=button, clicks=clicks)
                store.request_cancel(run_id, by="escape")

        backend = Cancelling()
        graph = computer_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            allow_computer=True,
            max_actions=6,
            backend=backend,
        )
        final = asyncio.run(graph.run(state))
        trace_events = list(trace.read(run_id))
    finally:
        store.close()
        trace.close()
    trace_kinds = [event.kind for event in trace_events]
    assert final.status == "cancelled"
    assert final.cancel_requested is True
    assert trace_kinds.count("action.requested") == 1
    assert trace_kinds.count("computer.decision") == 1
    assert final.computer_stop_reason == "cancelled"
    assert trace_events[-1].kind == "run.cancelled"
    assert trace_events[-1].payload.by == "escape"


def test_run_computer_refuses_without_the_flag(tmp_path: Path) -> None:
    settings = eval_settings(tmp_path)
    with open_stores(settings) as (trace, store):
        with pytest.raises(ComputerNotAllowed):
            asyncio.run(
                run_computer(
                    "do something",
                    settings=settings,
                    trace=trace,
                    store=store,
                    allow_computer=False,
                )
            )
        assert store.list_runs() == []


def test_a_click_round_trips_through_a_two_screen_capture(tmp_path: Path) -> None:
    """The capture carries the virtual desktop's origin, not just its size.

    A reader replaying this run has to be able to turn the action's normalised
    point back into the pixel on the screen left of the primary. The event's
    left/top plus width/height is the whole mapping.
    """
    settings = eval_settings(tmp_path)
    backend = FakeBackend(width=3840, height=1080, bounds=(-1920, 0, 3840, 1080))
    decisions = [
        {
            "done": False,
            "summary": "click Save on the second screen",
            "elements": [{"name": "Save button", "x": 0.25, "y": 0.5}],
            "actions": [{"action": "click", "target": "Save button"}],
        },
        {"done": True, "summary": "done", "elements": [], "actions": []},
    ]
    final, run_id, backend = run_with(settings, max_actions=2, backend=backend, decide=decisions)
    trace_events = events(settings, run_id)
    capture = next(event for event in trace_events if event.kind == "computer.capture")
    requested = next(event for event in trace_events if event.kind == "action.requested")
    record = capture.payload
    assert (record.left, record.top) == (-1920, 0)
    assert (record.width, record.height) == (3840, 1080)
    pixel = (
        record.left + round(requested.payload.x * (record.width - 1)),
        record.top + round(requested.payload.y * (record.height - 1)),
    )
    assert pixel == (-960, 540)
    assert ("click", (-960, 540), {"button": "left", "clicks": 1}) in backend.calls, (
        "the click must land on the screen the capture's origin describes"
    )
    assert final.computer_actions == 1
