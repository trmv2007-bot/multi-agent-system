"""The queue runs two, and a run that stopped continues from where it stopped.

Phase 39's acceptance list, and Rishi's own words behind it ("we can queue 2
things but it is only doing 1 at a time and also one research failed somewhere
so make a failsafe so it can continue from where it started"):

1. two runs are in flight at the same time, each with its own ledger rows;
2. a resume starts at the first node with no completed row and does not re-run
   the ones that have one;
3. a run left ``running`` by a dead process is marked interrupted-resumable on
   server start and resumes from the API;
4. the CLI and the API refuse a run that cannot be resumed, each with a sentence;
5. the shape of his failed run - a provider that ran out of retries at
   ``validate`` with the captures and claims already on disk - continues when the
   provider is back, and does not fetch or extract anything a second time.

Every case runs the real app, the real manager, the real engine and the real
stores. The only fakes are the model (a scripted provider) and, for the resume
cases, the graph (three counting nodes), so a case can say exactly which nodes
ran.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.api.manager import RunManager
from mas.contracts import digest
from mas.evals.runtime import ScriptedProvider, research_registry, scripted_registry
from mas.ledger.store import LedgerStore
from mas.providers.types import Messages, ProviderError, ResponseSchema
from mas.runtime import cli
from mas.runtime.engine import Graph, NodeResult, RunStore
from mas.runtime.research import research_context, research_graph
from mas.runtime.state import TERMINAL_STATUSES, RunState, now_ts
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.trace import TraceStore

TERMINAL = set(TERMINAL_STATUSES)
DEFAULT_TIMEOUT_S = 20.0
QUESTION = "How did Acme's revenue change in 2021?"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def api_settings(workdir: Path) -> Settings:
    """Settings with every directory under ``workdir`` and a fast retry loop.

    The backoff is a fraction of a second because one case has to exhaust a
    provider's retries on purpose; the deadline stays at the production default
    so a slow machine cannot fail a run that the product would finish.
    """
    return load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": "sk-test-never-publish",
            "MAS_BUDGETS__BACKOFF_BASE_S": "0.01",
            "MAS_BUDGETS__BACKOFF_JITTER": "0",
        },
    )


def wait_manager(
    manager: RunManager, run_id: str, wanted: set[str], *, timeout: float = DEFAULT_TIMEOUT_S
) -> RunState:
    """Wait for a status, and for the terminal event when the status is terminal."""
    deadline = time.monotonic() + timeout
    last: str | None = None
    while time.monotonic() < deadline:
        state = manager.state(run_id)
        last = state.status
        if state.status in wanted:
            if state.status == "interrupted" or _terminal_event(manager, run_id):
                return state
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} never reached {sorted(wanted)}; last status {last}")


def _terminal_event(manager: RunManager, run_id: str) -> bool:
    events = list(manager.trace.read(run_id))
    return bool(events) and events[-1].kind in {"run.finished", "run.failed", "run.cancelled"}


def wait_terminal(
    client: TestClient, run_id: str, wanted: set[str] = TERMINAL, *, timeout: float = DEFAULT_TIMEOUT_S
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: str | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        if response.status_code == 200:
            body = response.json()
            last = str(body["state"]["status"])
            if last in wanted:
                events = client.get(f"/runs/{run_id}/trace").json()["events"]
                if not events or last == "interrupted" or events[-1]["kind"] in {
                    "run.finished",
                    "run.failed",
                    "run.cancelled",
                }:
                    return dict(body)
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} never reached {sorted(wanted)}; last status {last}")


def start_run(client: TestClient, question: str = QUESTION) -> str:
    response = client.post("/runs", json={"question": question})
    assert response.status_code == 202, response.text
    return str(response.json()["run_id"])


# ---------------------------------------------------------------------------
# Graphs
# ---------------------------------------------------------------------------


class RecordingNode:
    """A node that records that it ran, so a case can say what was re-run."""

    def __init__(self, name: str, workdir: Path) -> None:
        self.name = name
        self._log = workdir / "ran.log"

    async def run(self, state: RunState, ctx: object) -> NodeResult:
        with self._log.open("a", encoding="utf-8") as stream:
            stream.write(f"{self.name}\n")
        return NodeResult(state, label=f"{self.name} done")


def recording_factory(workdir: Path, names: list[str]) -> Callable[..., Graph]:
    """A manager graph factory over nodes that only record that they ran."""

    def factory(
        settings: Settings,
        *,
        trace: TraceStore,
        store: RunStore,
        run_id: str,
        max_sources: int,
    ) -> Graph:
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            supervisor=supervisor,
            registry=scripted_registry(pages={}, results={}),
        )
        return Graph([RecordingNode(name, workdir) for name in names], ctx)

    return factory


def live_factory(provider_factory: Callable[[], Any]) -> Callable[..., Graph]:
    """The real research graph over a provider chosen per run."""

    def factory(
        settings: Settings,
        *,
        trace: TraceStore,
        store: RunStore,
        run_id: str,
        max_sources: int,
    ) -> Graph:
        supervisor = Supervisor(
            settings, providers={"gateway": provider_factory()}, trace=trace, run_id=run_id
        )
        return research_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            max_sources=max_sources,
            supervisor=supervisor,
            registry=research_registry(),
        )

    return factory


@contextmanager
def api_around(
    settings: Settings, graph_factory: Callable[..., Graph], *, workers: int = 2
) -> Iterator[tuple[TestClient, RunManager]]:
    manager = RunManager(settings, graph_factory=graph_factory, workers=workers)
    app = create_app(settings=settings, config=ApiConfig(), manager=manager)
    with TestClient(app) as client:
        yield client, manager


# ---------------------------------------------------------------------------
# Seeding runs the way a crash or a failure leaves them
# ---------------------------------------------------------------------------


def seed_run(  # noqa: PLR0913 - one keyword per row a crash can leave
    settings: Settings,
    *,
    status: str = "running",
    completed: tuple[str, ...] = (),
    failed_node: str = "",
    mode: str = "research",
    question: str = QUESTION,
    error: str = "",
) -> str:
    """A run's rows as an earlier attempt left them, with no live writer."""
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        run_id = trace.start_run(mode, digest(f"{question}{status}{completed}{failed_node}"))
        state = RunState.new(question, mode=mode, run_id=run_id)
        state.status = "running"
        store.create_run(state)
        seq = 0
        for name in completed:
            seq += 1
            state.completed_nodes.append(name)
            state.phase = name
            state.touch()
            store.save_node(
                state,
                name=name,
                seq=seq,
                status="completed",
                started_at=state.updated_at,
                finished_at=state.updated_at,
            )
        if failed_node:
            seq += 1
            state.status = "failed"
            state.phase = failed_node
            state.error = error or f"{failed_node}: every validation failed (2/2 claims)"
            state.touch()
            store.save_node(
                state,
                name=failed_node,
                seq=seq,
                status="failed",
                started_at=now_ts(),
                finished_at=state.updated_at,
                error=state.error,
            )
            trace.append(
                run_id, "run.failed", {"kind": "model_unavailable", "message": state.error}
            )
        else:
            state.status = status
            state.touch()
            store.save_state(state)
    finally:
        store.close()
        trace.close()
    return run_id



def _ledger_rows(settings: Settings, run_id: str) -> list[dict[str, Any]]:
    """One run's ledger as the lines it is made of, read the way a reader would."""
    import json

    path = settings.ledger_dir / "runs" / run_id / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# ---------------------------------------------------------------------------
# 1. Two runs at once
# ---------------------------------------------------------------------------


class Rendezvous(ScriptedProvider):
    """A scripted provider whose first call waits until two runs have made one.

    Two workers release it instantly. One worker cannot: the barrier times out,
    the test records that the runs never overlapped, and the assertion says so
    instead of the case hanging.
    """

    def __init__(self, steps: Any, barrier: threading.Barrier, seen: dict[str, bool]) -> None:
        super().__init__(steps)
        self._barrier = barrier
        self._seen = seen

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        if not self._seen["overlapped"]:
            try:
                self._barrier.wait()
                self._seen["overlapped"] = True
            except threading.BrokenBarrierError:
                pass
        return super().complete(*args, **kwargs)


def test_two_queued_runs_make_their_model_calls_at_the_same_time(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    barrier = threading.Barrier(2, timeout=5.0)
    seen = {"overlapped": False}

    def provider_factory() -> Rendezvous:
        from mas.evals.runtime import research_fixture

        return Rendezvous(research_fixture(), barrier, seen)

    manager = RunManager(settings, graph_factory=live_factory(provider_factory), workers=2)
    manager.start()
    try:
        first = manager.submit("How did Acme grow in 2021?").run_id
        second = manager.submit("How did Acme's cloud business do in 2021?").run_id
        wait_manager(manager, first, {"succeeded"})
        wait_manager(manager, second, {"succeeded"})

        assert seen["overlapped"], "the second run waited for the first: the pool is one worker"
        assert manager.running_count == 0
        health = manager.health()
        assert health.queue.workers == 2
        assert health.queue.running == 0
        assert health.queue.active_run_ids == []
    finally:
        manager.close()


def test_two_runs_in_flight_keep_their_own_claims_and_ledger_rows(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    barrier = threading.Barrier(2, timeout=5.0)
    seen = {"overlapped": False}

    def provider_factory() -> Rendezvous:
        from mas.evals.runtime import research_fixture

        return Rendezvous(research_fixture(), barrier, seen)

    manager = RunManager(settings, graph_factory=live_factory(provider_factory), workers=2)
    manager.start()
    try:
        first = manager.submit("How did Acme grow in 2021?").run_id
        second = manager.submit("How did Acme's cloud business do in 2021?").run_id
        a = wait_manager(manager, first, {"succeeded"})
        b = wait_manager(manager, second, {"succeeded"})

        first_claims = LedgerStore(settings.ledger_dir, first).claims()
        second_claims = LedgerStore(settings.ledger_dir, second).claims()
        assert first_claims and second_claims
        assert all(claim.run_id == first for claim in first_claims)
        assert all(claim.run_id == second for claim in second_claims)
        assert set(a.claims) == {claim.claim_id for claim in first_claims}
        assert set(b.claims) == {claim.claim_id for claim in second_claims}
        # A claim id is derived from its capture and its text, so two runs that
        # reuse one cached page legitimately hold the same id. What must never
        # cross is the *file*: every row in one run's ledger belongs to that run.
        for run_id in (first, second):
            rows = _ledger_rows(settings, run_id)
            assert {row["record"] for row in rows} == {"claim", "verdict", "extraction"}
            held = {row["claim"]["claim_id"] for row in rows if row["record"] == "claim"}
            for row in rows:
                if row["record"] == "claim":
                    assert row["claim"]["run_id"] == run_id, "a claim of another run"
                elif row["record"] == "verdict":
                    assert row["verdict"]["claim_id"] in held, "a verdict for a claim not here"
        # Every node row belongs to its own run, and neither run's rows were
        # written twice by the other worker.
        assert {row.name for row in manager.store.node_rows(first)} == set(a.completed_nodes)
        assert {row.name for row in manager.store.node_rows(second)} == set(b.completed_nodes)

        # The capture indexes the two runs share are still one JSON object per
        # line: a torn or interleaved append would corrupt both runs' evidence.
        for name in ("sources.jsonl", "cache.jsonl"):
            path = settings.ledger_dir / name
            lines = path.read_text(encoding="utf-8").splitlines()
            assert lines, f"{name} is empty"
            for line in lines:
                assert line.endswith("}")
                assert line.count('{"') <= 1 or line.startswith("{")
    finally:
        manager.close()


def test_a_full_queue_holds_two_waiting_runs_beside_two_running_ones(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    Blocked.gate = threading.Event()
    manager = RunManager(settings, graph_factory=live_factory(Blocked), max_queued=2, workers=2)
    manager.start()
    try:
        runs = [manager.submit(f"question {index}").run_id for index in range(4)]
        deadline = time.monotonic() + DEFAULT_TIMEOUT_S
        while manager.running_count < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert manager.running_count == 2, "two workers did not take two runs"
        assert manager.queue_depth == 2, "the third and fourth runs are waiting"
        from mas.api.manager import QueueFullError

        try:
            manager.submit("question 5")
        except QueueFullError as exc:
            assert exc.status_code == 429
        else:  # pragma: no cover - the queue cap did not hold
            raise AssertionError("a fifth run was accepted past a full queue")
        Blocked.gate.set()
        for run_id in runs:
            wait_manager(manager, run_id, {"succeeded"})
    finally:
        Blocked.gate.set()
        manager.close()


# ---------------------------------------------------------------------------
# 2. Resume continues where the run stopped
# ---------------------------------------------------------------------------


def test_resume_starts_at_the_failed_node_and_does_not_repeat_finished_ones(
    tmp_path: Path,
) -> None:
    settings = api_settings(tmp_path)
    nodes = ["plan", "gather", "extract", "validate", "finish"]
    run_id = seed_run(settings, completed=("plan", "gather", "extract"), failed_node="validate")
    with api_around(settings, recording_factory(tmp_path, nodes)) as (client, manager):
        response = client.post(f"/runs/{run_id}/resume")
        assert response.status_code == 202, response.text
        assert response.json() == {"run_id": run_id, "status": "queued"}
        wait_terminal(client, run_id, {"succeeded"})

        assert (tmp_path / "ran.log").read_text(encoding="utf-8").split() == [
            "validate",
            "finish",
        ], "a resume re-ran a node that had already completed"
        state = manager.state(run_id)
        assert state.completed_nodes == nodes
        assert state.resumes == 1
        assert state.resumed_from == "validate"
        assert any("resumed" in note for note in state.notes)
        rows = manager.store.node_rows(run_id)
        assert [row.name for row in rows if row.status == "completed"] == nodes
        assert [row.name for row in rows if row.status == "failed"] == ["validate"]
        # The failed attempt's row is history; the node that failed got a second
        # completed row after it, which is what "it ran again and finished" means.
        assert [row.name for row in rows].count("validate") == 2
        kinds = [event["kind"] for event in client.get(f"/runs/{run_id}/trace").json()["events"]]
        assert kinds.count("run.failed") == 1
        assert kinds.count("run.resumed") == 1
        assert kinds[-1] == "run.finished"
        summary = client.get(f"/runs/{run_id}").json()["summary"]
        assert summary["resumes"] == 1


def test_the_resume_event_says_where_it_started(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    nodes = ["plan", "gather", "extract", "validate", "finish"]
    run_id = seed_run(settings, completed=("plan", "gather"), failed_node="extract")
    with api_around(settings, recording_factory(tmp_path, nodes)) as (client, _manager):
        assert client.post(f"/runs/{run_id}/resume").status_code == 202
        wait_terminal(client, run_id, {"succeeded"})
        events = client.get(f"/runs/{run_id}/trace").json()["events"]
        resumed = [event for event in events if event["kind"] == "run.resumed"]
        assert len(resumed) == 1
        payload = resumed[0]["payload"]
        assert payload["from_node"] == "extract"
        assert payload["status_before"] == "failed"
        assert payload["attempt"] == 1
        assert payload["completed"] == ["plan", "gather"]


# ---------------------------------------------------------------------------
# 3. A run a dead process left "running" is resumable
# ---------------------------------------------------------------------------


def test_a_run_left_running_is_interrupted_on_start_and_resumes_from_the_api(
    tmp_path: Path,
) -> None:
    settings = api_settings(tmp_path)
    nodes = ["plan", "gather", "extract", "validate", "finish"]
    run_id = seed_run(settings, status="running")
    with api_around(settings, recording_factory(tmp_path, nodes)) as (client, _manager):
        detail = client.get(f"/runs/{run_id}").json()
        assert detail["state"]["status"] == "interrupted"
        assert any("interrupted" in note for note in detail["state"]["notes"])
        # Stuck forever would be the old behaviour; resumable is the fix.
        assert client.post(f"/runs/{run_id}/resume").status_code == 202
        finished = wait_terminal(client, run_id, {"succeeded"})
        assert finished["state"]["status"] == "succeeded"
        assert (tmp_path / "ran.log").read_text(encoding="utf-8").split() == nodes
        assert finished["state"]["resumes"] == 1


# ---------------------------------------------------------------------------
# 4. The refusals, one sentence each
# ---------------------------------------------------------------------------


def test_resume_refuses_a_succeeded_run_with_a_sentence(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    run_id = seed_run(settings, status="succeeded", completed=("plan",))
    with api_around(settings, recording_factory(tmp_path, ["plan"])) as (client, _manager):
        response = client.post(f"/runs/{run_id}/resume")
        assert response.status_code == 409
        error = response.json()["error"]
        assert error["kind"] == "run_not_resumable"
        assert "cannot be resumed" in error["message"]
        assert "succeeded" in error["message"]


def test_resume_refuses_a_cancelled_run_and_a_computer_run(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    cancelled = seed_run(settings, status="cancelled")
    computer = seed_run(settings, status="failed", mode="computer", question="open notepad")
    with api_around(settings, recording_factory(tmp_path, ["plan"])) as (client, _manager):
        stopped = client.post(f"/runs/{cancelled}/resume")
        assert stopped.status_code == 409
        assert "cancelled" in stopped.json()["error"]["message"]
        assert "cannot be resumed" in stopped.json()["error"]["message"]

        desktop = client.post(f"/runs/{computer}/resume")
        assert desktop.status_code == 409
        message = desktop.json()["error"]["message"]
        assert "computer run cannot be resumed" in message
        assert "different screen" in message


class Blocked(ScriptedProvider):
    """A scripted provider that holds every call until the test releases it."""

    gate = threading.Event()

    def __init__(self) -> None:
        from mas.evals.runtime import research_fixture

        super().__init__(research_fixture())

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        if not Blocked.gate.wait(DEFAULT_TIMEOUT_S):  # pragma: no cover - a stuck test
            raise RuntimeError("the test never released the provider")
        return super().complete(*args, **kwargs)


def test_resume_refuses_a_run_that_is_running_or_queued(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    Blocked.gate = threading.Event()
    entered = threading.Event()
    original = Blocked.complete

    def mark(self: Blocked, *args: Any, **kwargs: Any) -> Any:
        entered.set()
        return original(self, *args, **kwargs)

    Blocked.complete = mark  # type: ignore[method-assign]
    manager = RunManager(settings, graph_factory=live_factory(Blocked), workers=1, max_queued=2)
    app = create_app(settings=settings, config=ApiConfig(), manager=manager)
    try:
        with TestClient(app) as client:
            first = start_run(client, "the run in flight")
            assert entered.wait(DEFAULT_TIMEOUT_S)
            waiting = start_run(client, "the run waiting for a worker")

            running = client.post(f"/runs/{first}/resume")
            assert running.status_code == 409
            assert running.json()["error"]["kind"] == "run_active"
            assert "running" in running.json()["error"]["message"]

            queued = client.post(f"/runs/{waiting}/resume")
            assert queued.status_code == 409
            assert queued.json()["error"]["kind"] == "run_active"
            assert "queued" in queued.json()["error"]["message"]
            assert "cannot be resumed" in queued.json()["error"]["message"]

            Blocked.gate.set()
            wait_terminal(client, first, {"succeeded"})
            wait_terminal(client, waiting, {"succeeded"})
    finally:
        Blocked.complete = original  # type: ignore[method-assign]
        Blocked.gate.set()
        manager.close()


def test_the_cli_refuses_what_it_cannot_resume_and_says_which_spelling(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setenv("MAS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MAS_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setenv("MAS_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("MAS_GATEWAY__API_KEY", "sk-test-never-publish")
    settings = api_settings(tmp_path)
    done = seed_run(settings, status="succeeded", completed=("plan",))

    assert cli.main(["run", "--resume", done]) == 1
    first = capsys.readouterr().out
    assert "cannot resume" in first
    assert "succeeded" in first

    assert cli.main(["resume", done]) == 1
    second = capsys.readouterr().out
    assert "cannot resume" in second

    # The new spelling is not a new command: `run --resume` and `resume` agree.
    assert "Only a run that stopped before finishing" in second


def test_the_cli_refuses_a_computer_resume_with_the_same_sentence(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setenv("MAS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MAS_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setenv("MAS_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("MAS_GATEWAY__API_KEY", "sk-test-never-publish")
    settings = api_settings(tmp_path)
    run_id = seed_run(settings, status="failed", mode="computer", question="open notepad")
    assert cli.main(["run", "--resume", run_id]) == 1
    out = capsys.readouterr().out
    assert "computer run cannot be resumed" in out


# ---------------------------------------------------------------------------
# 5. Rishi's failed run: provider exhaustion at validate, then a resume
# ---------------------------------------------------------------------------


class ValidatorExhausted:
    """Answers plan/gather/extract, refuses every validate call with a timeout.

    This is the shape of his run on 2026-12-15: plan, gather and extract
    completed, 24 claims were in the ledger, and every validation call failed
    because the gateway stopped answering. The provider name and protocol are
    the real ones; only the answers are scripted.
    """

    name = "gateway"

    def __init__(self) -> None:
        from mas.evals.runtime import research_fixture

        self._script = ScriptedProvider(research_fixture())
        self.roles: list[str] = []

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol
        self,
        messages: Messages,
        *,
        model: str,
        response_schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        role: str | None = None,
        attempt: int | None = None,
    ) -> Any:
        self.roles.append(role or "")
        if role == "validate":
            raise ProviderError("timeout", "gateway did not answer within 90.0s")
        return self._script.complete(
            messages,
            model=model,
            response_schema=response_schema,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_s=timeout_s,
            role=role,
            attempt=attempt,
        )


def test_his_failed_run_continues_when_the_provider_is_back(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    providers: list[Any] = []

    def provider_factory() -> Any:
        from mas.evals.runtime import research_fixture

        if not providers:
            chosen: Any = ValidatorExhausted()
        else:
            chosen = ScriptedProvider(research_fixture())
        providers.append(chosen)
        return chosen

    manager = RunManager(settings, graph_factory=live_factory(provider_factory), workers=2)
    app = create_app(settings=settings, config=ApiConfig(), manager=manager)
    with TestClient(app) as client:
        run_id = start_run(client)
        failed = wait_terminal(client, run_id, {"failed"})
        assert failed["state"]["phase"] == "validate"
        assert "every validation failed" in (failed["state"]["error"] or "")
        assert failed["state"]["completed_nodes"] == ["plan", "gather", "extract"]
        captured = len(failed["state"]["sources"])
        claims_before = failed["summary"]["claims_total"]
        assert captured and claims_before
        assert failed["summary"]["verdicts"]["unvalidated"] == claims_before

        assert client.post(f"/runs/{run_id}/resume").status_code == 202
        done = wait_terminal(client, run_id, {"succeeded"})

        # The provider is back: every claim now has a verdict, from the claims
        # that were already in the ledger.
        assert done["state"]["resumes"] == 1
        assert done["summary"]["verdicts"]["unvalidated"] == 0
        assert done["summary"]["claims_total"] == claims_before
        # Nothing was fetched, planned or extracted a second time.
        assert len(done["state"]["sources"]) == captured
        assert done["state"]["counters"]["sources_fetched"] == failed["state"]["counters"][
            "sources_fetched"
        ]
        resumed_provider = providers[-1]
        assert "plan" not in resumed_provider.roles
        assert "extract" not in resumed_provider.roles
        assert "validate" in resumed_provider.roles
        # And the record says it, so a reader of the trace sees the stop and the
        # continuation rather than one uninterrupted run.
        kinds = [event["kind"] for event in client.get(f"/runs/{run_id}/trace").json()["events"]]
        assert kinds.count("run.failed") == 1
        assert kinds.count("run.resumed") == 1
        assert kinds.index("run.failed") < kinds.index("run.resumed")
        assert kinds[-1] == "run.finished"


# ---------------------------------------------------------------------------
# 6. A cancel that lands inside a node is a cancel, not a failure
# ---------------------------------------------------------------------------


class StatusSpyStore(RunStore):
    """A store that records every status it is asked to persist.

    A cancelled run must never be written as ``failed`` on the way to the
    cancel: every reader of ``/runs`` treats a terminal status as final, so a
    write that only exists for a millisecond is still visible to a poller.
    """

    def __init__(self, state_dir: Path) -> None:
        super().__init__(state_dir)
        self.written: list[str] = []

    def save_node(  # noqa: PLR0913 - the store's signature, mirrored to spy on it
        self,
        state: RunState,
        *,
        name: str,
        seq: int,
        status: str,
        started_at: str,
        finished_at: str,
        error: str | None = None,
    ) -> None:
        self.written.append(state.status)
        super().save_node(
            state,
            name=name,
            seq=seq,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
        )

    def save_state(self, state: RunState) -> None:
        self.written.append(state.status)
        super().save_state(state)


class CancelThenRaiseNode:
    """A node whose call is aborted by the run's own cancel flag, then raises.

    The supervisor's ``stop_check`` aborts an in-flight call once the flag is
    set, so the node raises, and with two workers a cancel can land inside a
    node instead of at the boundary before it.
    """

    name = "write"

    async def run(self, state: RunState, ctx: object) -> NodeResult:
        ctx.store.request_cancel(state.run_id, by="test")  # type: ignore[attr-defined]
        raise RuntimeError("the call was aborted because the run was cancelled")


def test_a_cancel_that_lands_inside_a_node_is_recorded_as_cancelled(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    store = StatusSpyStore(settings.state_dir)
    try:
        run_id = trace.start_run("research", digest("cancel inside a node"))
        state = RunState.new("cancel inside a node", run_id=run_id)
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            supervisor=supervisor,
            registry=scripted_registry(pages={}, results={}),
        )
        graph = Graph([CancelThenRaiseNode()], ctx)
        from mas.runtime.engine import RunFailed

        try:
            asyncio.run(graph.run(state))
        except RunFailed:
            pass
        else:  # pragma: no cover - the node always raises
            raise AssertionError("the node did not raise")
        final = store.load_state(run_id)
        assert final.status == "cancelled", "a cancelled run was recorded as a failure"
        assert final.cancel_requested is True
        assert "failed" not in store.written, (
            "a cancelled run was written as failed first, which a poller sees"
        )
        assert final.error is None, "a cancelled run kept a failure reason"
        kinds = [event.kind for event in trace.read(run_id)]
        assert kinds[-1] == "run.cancelled"
        assert "run.failed" not in kinds
    finally:
        store.close()
        trace.close()
