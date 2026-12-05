"""The engine: per-node persistence, resume, cancel, failure and the ledger's reuse."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest

from mas.contracts import derived_claim_id
from mas.evals.runtime import (
    SNAPSHOT_TEXT,
    ScriptedProvider,
    fetch_result,
    fixture_settings,
    scripted_registry,
)
from mas.ledger.models import Claim, ExtractionAudit
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore, LedgerVersionError
from mas.runtime.engine import (
    Graph,
    NodeResult,
    RunContext,
    RunFailed,
    RunNotResumableError,
    RunStateError,
    RunStore,
)
from mas.runtime.research import research_context
from mas.runtime.state import RunState
from mas.settings import Settings
from mas.supervisor import Supervisor
from mas.trace import TraceStore

RUN = "run_01M90RM4WMNRYCF223PDCRZDKG"
SOURCE = "s_01M90RM4WMNRYCF223PDCRZDKG"
QUOTE = "revenue of 4.2 billion dollars for the fiscal year 2021"
OpenStores = Callable[[Settings], tuple[TraceStore, RunStore]]


class _Recorder:
    def __init__(self) -> None:
        self.ran: list[str] = []


class _Node:
    def __init__(self, name: str, recorder: _Recorder, *, fail: bool = False) -> None:
        self.name = name
        self._recorder = recorder
        self._fail = fail

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        self._recorder.ran.append(self.name)
        if self._fail:
            raise RuntimeError(f"{self.name} exploded")
        return NodeResult(state, label=f"{self.name} done")


@pytest.fixture
def stores() -> Iterator[OpenStores]:
    opened: list[tuple[TraceStore, RunStore]] = []

    def build(settings: Settings) -> tuple[TraceStore, RunStore]:
        pair = (TraceStore(settings.trace_dir), RunStore(settings.state_dir))
        opened.append(pair)
        return pair

    yield build
    for trace, store in opened:
        store.close()
        trace.close()


def _context(settings: Settings, stores: OpenStores, *, run_id: str) -> RunContext:
    trace, store = stores(settings)
    supervisor = Supervisor(
        settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
    )
    return research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=scripted_registry(pages={}, results={}),
        supervisor=supervisor,
    )


def _run_graph(
    settings: Settings, stores: OpenStores, nodes: Sequence[object]
) -> tuple[RunState, RunContext]:
    trace, store = stores(settings)
    run_id = trace.start_run("eval", "d" * 64)
    state = RunState.new("fixture", mode="eval", run_id=run_id)
    supervisor = Supervisor(
        settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
    )
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=scripted_registry(pages={}, results={}),
        supervisor=supervisor,
    )
    return asyncio.run(Graph(nodes, ctx).run(state)), ctx  # type: ignore[arg-type]


def test_the_state_and_the_node_row_are_persisted_after_every_node(
    tmp_path: Path, stores: OpenStores
) -> None:
    settings = fixture_settings(tmp_path)
    recorder = _Recorder()
    final, ctx = _run_graph(settings, stores, [_Node("one", recorder), _Node("two", recorder)])
    rows = ctx.store.node_rows(final.run_id)
    assert [row.name for row in rows] == ["one", "two"]
    assert [row.status for row in rows] == ["completed", "completed"]
    assert [row.seq for row in rows] == [1, 2]
    stored = ctx.store.load_state(final.run_id)
    assert stored.status == "succeeded"
    assert stored.completed_nodes == ["one", "two"]
    assert stored.phase == "two"
    kinds = [event.kind for event in ctx.trace.read(final.run_id)]
    assert kinds.count("phase.started") == 2
    assert kinds.count("phase.finished") == 2
    assert kinds[-1] == "run.finished"


def test_resume_starts_at_the_first_incomplete_node(tmp_path: Path, stores: OpenStores) -> None:
    settings = fixture_settings(tmp_path)
    recorder = _Recorder()
    _, ctx = _run_graph(settings, stores, [_Node("one", recorder)])
    run_id = ctx.run_id
    # What a kill between nodes leaves behind: node one committed, node two never
    # started, the run still "running".
    state = ctx.store.load_state(run_id)
    state.completed_nodes = ["one"]
    state.status = "running"
    ctx.store.save_state(state)

    resumed = asyncio.run(
        Graph([_Node("one", recorder), _Node("two", recorder)], ctx).resume(run_id)
    )
    assert resumed.completed_nodes == ["one", "two"]
    assert resumed.status == "succeeded"
    assert recorder.ran.count("one") == 1
    assert recorder.ran.count("two") == 1


def test_resume_refuses_a_terminal_run(tmp_path: Path, stores: OpenStores) -> None:
    settings = fixture_settings(tmp_path)
    recorder = _Recorder()
    final, ctx = _run_graph(settings, stores, [_Node("one", recorder)])
    with pytest.raises(RunNotResumableError):
        asyncio.run(
            Graph([_Node("one", recorder), _Node("two", recorder)], ctx).resume(final.run_id)
        )


def test_a_cancel_between_nodes_stops_the_run(tmp_path: Path, stores: OpenStores) -> None:
    settings = fixture_settings(tmp_path)

    class _Cancel(_Node):
        async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
            self._recorder.ran.append(self.name)
            ctx.store.request_cancel(ctx.run_id, by="test")
            return NodeResult(state)

    recorder = _Recorder()
    final, ctx = _run_graph(
        settings,
        stores,
        [_Node("one", recorder), _Cancel("two", recorder), _Node("three", recorder)],
    )
    assert final.status == "cancelled"
    assert final.cancel_requested is True
    assert recorder.ran == ["one", "two"]
    kinds = [event.kind for event in ctx.trace.read(final.run_id)]
    assert kinds[-1] == "run.cancelled"
    assert "run.finished" not in kinds
    assert final.completed_nodes == ["one", "two"]


def test_a_failing_node_is_persisted_and_ends_the_run(tmp_path: Path, stores: OpenStores) -> None:
    settings = fixture_settings(tmp_path)
    recorder = _Recorder()
    with pytest.raises(RunFailed) as caught:
        _run_graph(settings, stores, [_Node("one", recorder), _Node("two", recorder, fail=True)])
    assert caught.value.node == "two"
    assert recorder.ran == ["one", "two"]


def test_a_cancel_is_not_cleared_by_the_next_state_write(tmp_path: Path) -> None:
    with RunStore(tmp_path / "state") as store:
        state = RunState.new("q", mode="eval", run_id=RUN)
        store.create_run(state)
        assert store.request_cancel(RUN, by="cli") is True
        store.save_state(state)
        assert store.cancel_requested(RUN) is True
        assert store.cancel_by(RUN) == "cli"


def test_the_state_before_a_node_is_the_previous_nodes_output(tmp_path: Path) -> None:
    with RunStore(tmp_path / "state") as store:
        state = RunState.new("q", mode="eval", run_id=RUN)
        store.create_run(state)
        state.phase = "one"
        store.save_node(
            state,
            name="one",
            seq=1,
            status="completed",
            started_at=state.started_at,
            finished_at=state.updated_at,
        )
        state.phase = "two"
        state.completed_nodes = ["one"]
        store.save_node(
            state,
            name="two",
            seq=2,
            status="completed",
            started_at=state.started_at,
            finished_at=state.updated_at,
        )
        assert store.state_before(RUN, "one").phase == "created"
        assert store.state_before(RUN, "two").phase == "one"
        assert store.run_row(RUN).completed_nodes == 2  # type: ignore[union-attr]


def test_the_store_rejects_a_second_run_with_the_same_id(tmp_path: Path) -> None:
    with RunStore(tmp_path / "state") as store:
        state = RunState.new("q", mode="eval", run_id=RUN)
        store.create_run(state)
        with pytest.raises(RunStateError):
            store.create_run(state)


def test_an_identical_claim_is_reused_not_duplicated(tmp_path: Path) -> None:
    snapshots = SnapshotStore(tmp_path / "ledger")
    snapshot = snapshots.put(fetch_result("https://fixture.test/acme", SNAPSHOT_TEXT))
    ledger = LedgerStore(tmp_path / "ledger", RUN, snapshots=snapshots)
    claim = Claim(
        claim_id=derived_claim_id(snapshot.source_id, "Acme reported revenue in 2021."),
        run_id=RUN,
        source_id=snapshot.source_id,
        source_sha256=snapshot.sha256,
        text="Acme reported revenue in 2021.",
        quote=QUOTE,
        quote_offset=SNAPSHOT_TEXT.index(QUOTE),
        extracted_by="test",
    )
    first = ledger.add_claim(claim, snapshot_text=SNAPSHOT_TEXT, reuse=True)
    again = claim.model_copy()  # a resume rebuilds the record with a new created_at
    reused = ledger.add_claim(again, snapshot_text=SNAPSHOT_TEXT, reuse=True)

    assert reused.claim_id == first.claim_id
    assert len(ledger.claims()) == 1
    with pytest.raises(LedgerVersionError):
        ledger.add_claim(again, snapshot_text=SNAPSHOT_TEXT)  # strict callers still conflict


def test_an_extraction_audit_is_not_appended_twice_on_resume(tmp_path: Path) -> None:
    ledger = LedgerStore(tmp_path / "ledger", RUN)
    audit = ExtractionAudit(
        run_id=RUN,
        source_id=SOURCE,
        source_sha256="a" * 64,
        extracted_by="test",
        requested=3,
        kept=2,
        rejected_count=1,
        rejected_by_reason={"quote_not_found": 1},
    )
    ledger.record_extraction(audit)
    ledger.record_extraction(audit.model_copy())
    assert ledger.summary().extraction_runs == 1
    lines = [
        json.loads(line)
        for line in ledger.path.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("record") == "extraction"
    ]
    assert len(lines) == 1


def test_a_state_naming_another_run_is_refused(tmp_path: Path, stores: OpenStores) -> None:
    settings = fixture_settings(tmp_path)
    ctx = _context(settings, stores, run_id="run_other")
    state = RunState.new("q", mode="eval", run_id=RUN)
    ctx.store.create_run(state)
    with pytest.raises(RunStateError):
        asyncio.run(Graph([_Node("one", _Recorder())], ctx).run(state))  # type: ignore[list-item]
