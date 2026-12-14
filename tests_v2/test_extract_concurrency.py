"""Phase 34: independent extraction calls are issued before any of them finishes.

The lever is the extract phase. A run reads up to four captured pages, and each
page's extraction is its own question-and-document pair: the prompt, the quote
guard and the claim id depend on that one capture. This test pins the ordering
the change buys — with two pending sources, the second call enters the model
before the first call returns — and the bookkeeping that must not change: both
sources are marked analysed, in source order, with their own claims.

The assertion is an ordering, not a wall clock: a serial loop can be fast on a
fast provider, and a concurrent one slow on a slow provider. ``max_in_flight``
is 1 whenever the calls are issued one after the other no matter how long each
takes, and 2 whenever the two calls are really in flight together.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mas.evals.runtime import EXTERNAL_PERMISSIONS, fetch_result
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.runtime.engine import RunContext
from mas.runtime.research import ExtractNode
from mas.runtime.state import RunState, SourceRef
from mas.settings import load_settings
from mas.supervisor import HealthReport, SupervisorResult
from mas.trace import TraceStore

QUESTION = "How did revenue compare in fiscal 2024?"
TEXT_A = "Alphabet Inc. reported revenue of $350 billion in fiscal 2024."
TEXT_B = "Meta Platforms reported revenue of $164 billion in fiscal 2024."
QUOTE_A = "revenue of $350 billion in fiscal 2024"
QUOTE_B = "revenue of $164 billion in fiscal 2024"
CLAIM_A = {"text": "Alphabet reported $350 billion of revenue in fiscal 2024.", "quote": QUOTE_A}
CLAIM_B = {"text": "Meta reported $164 billion of revenue in fiscal 2024.", "quote": QUOTE_B}

WAIT_S = 0.5
"""How long a call waits for a sibling before it accepts the loop is serial."""


class _OverlapSupervisor:
    """A model that only answers once it has seen a sibling call enter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.in_flight = 0
        self.max_in_flight = 0
        self.calls = 0
        self._sibling = threading.Event()

    def call(  # noqa: PLR0913 - mirrors the supervisor's call surface
        self,
        role: str,
        messages: Any,
        *,
        schema: Any = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: Any = None,
    ) -> SupervisorResult:
        with self._lock:
            self.in_flight += 1
            self.calls += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            if self.in_flight >= 2:
                self._sibling.set()
        self._sibling.wait(WAIT_S)
        with self._lock:
            self.in_flight -= 1
        prompt = "\n".join(str(message.get("content", "")) for message in messages)
        claim = CLAIM_A if TEXT_A in prompt else CLAIM_B
        return SupervisorResult(
            role=role,
            text=json.dumps({"claims": [claim]}),
            provider="fixture",
            model="fixture",
            attempts=1,
            outcome="ok",
            latency_ms=0,
        )

    def health(self) -> HealthReport:
        return HealthReport(calls=self.calls, attempts=self.calls, responses=self.calls)


def _settings(workdir: Path) -> Any:
    return load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": "test-key-not-real",
            "MAS_BREADTH__ENABLED": "false",
        },
    )


def _run(
    tmp_path: Path,
) -> tuple[RunState, list[SourceRef], _OverlapSupervisor, LedgerStore, list[Any]]:
    settings = _settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    run_id = trace.start_run("research", "d" * 64)
    snapshots = SnapshotStore(settings.ledger_dir)
    ledger = LedgerStore(settings.ledger_dir, run_id, trace=trace, snapshots=snapshots)
    sources: list[SourceRef] = []
    for url, text in (
        ("https://fixture.test/a", TEXT_A),
        ("https://fixture.test/b", TEXT_B),
    ):
        snapshot = snapshots.put(fetch_result(url, text))
        sources.append(
            SourceRef(
                source_id=snapshot.source_id,
                url=url,
                final_url=url,
                sha256=snapshot.sha256,
                status=200,
                extractor_version="text-v1",
                chars=len(text),
                analysis="pending",
            )
        )
    state = RunState.new(QUESTION, run_id=run_id)
    for source in sources:
        state.add_source(source)
    supervisor = _OverlapSupervisor()
    ctx = RunContext(
        settings=settings,
        trace=trace,
        run_id=run_id,
        store=SimpleNamespace(),
        ledger=ledger,
        snapshots=snapshots,
        registry=SimpleNamespace(),
        permissions=EXTERNAL_PERMISSIONS,
        supervisor=supervisor,
        budget=settings.budgets.to_budget(),
        max_sources=4,
        max_claims_per_source=4,
        concurrency=2,
    )
    asyncio.run(ExtractNode().run(state, ctx))
    events = list(trace.read(run_id))
    trace.close()
    return state, sources, supervisor, ledger, events


def test_extraction_calls_are_issued_before_either_finishes(tmp_path: Path) -> None:
    state, sources, supervisor, ledger, _ = _run(tmp_path)

    assert supervisor.max_in_flight == 2, (
        "the second extraction entered the model only after the first returned; "
        f"max in flight was {supervisor.max_in_flight}"
    )
    assert [source.analysis for source in sources] == ["analysed", "analysed"]
    assert [source.analysis_claims for source in sources] == [1, 1]
    assert {claim.text for claim in ledger.claims()} == {CLAIM_A["text"], CLAIM_B["text"]}
    by_id = {claim.claim_id: claim.text for claim in ledger.claims()}
    assert [by_id[claim_id] for claim_id in state.claims] == [CLAIM_A["text"], CLAIM_B["text"]]


def test_the_source_records_keep_their_order_in_the_trace(tmp_path: Path) -> None:
    _, sources, _, _, events = _run(tmp_path)
    analysed = [event.payload.source_id for event in events if event.kind == "source.analysed"]
    assert analysed == [source.source_id for source in sources]
