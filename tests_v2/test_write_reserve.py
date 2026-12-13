"""Phase 29: the writer's slice of the run clock, held before extract can spend it.

Round 4's Q1 lost its answer because two 90 s extract retries left the write
2.5 s. These tests pin the three promises: a hold the earlier phases cannot
spend, a release that gives a fast run's whole clock back to the writer, and a
named failure when the hold was overrun instead of a 2.5 s write.

The behavioural tests use only the pre-phase API, so they run against
``b25b1830`` and fail there on the behaviour rather than on an import: the old
build lets the phases before the write spend the whole clock.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mas.contracts import new_claim_id
from mas.evals.runtime import EXTERNAL_PERMISSIONS, fetch_result, open_stores
from mas.ledger.models import Claim, finalise_verdict
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.providers.types import Completion
from mas.runtime.engine import Graph, RunContext, RunFailed
from mas.runtime.research import ConsistencyNode, ExtractNode, FinishNode, WriteNode
from mas.runtime.state import RunState, SourceRef
from mas.settings import load_settings
from mas.supervisor import RunBudget, Supervisor

URL = "https://fixture.test/reservation-page"
QUESTION = "How did Acme grow?"
CLAIM_TEXT = "Acme reported revenue of 4.2 billion dollars in fiscal 2021."
QUOTE = "Acme reported revenue of 4.2 billion dollars in fiscal 2021."
SNAPSHOT = QUOTE + "\nThe annual review covers the fiscal year."
ANSWER = "Acme reported revenue of 4.2 billion dollars in fiscal 2021 {marker}."
MARKER_RE = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")


def _settings(workdir: Path, **environ: str) -> Any:
    return load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": "test-key-not-real",
            "MAS_BREADTH__ENABLED": "false",
            **environ,
        },
    )


class _Clock:
    """A hand-driven clock: a test spends it explicitly."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Provider:
    """The writer answers from the prompt; every other role is unscripted."""

    name = "gateway"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol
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
        prompt = "\n".join(str(message.get("content", "")) for message in messages)
        self.calls.append(
            {"role": role, "prompt": prompt, "timeout_s": timeout_s, "attempt": attempt}
        )
        if role != "write":
            raise AssertionError(f"unscripted role {role!r}")
        match = MARKER_RE.search(prompt)
        assert match is not None, "the writer prompt carried no claim marker"
        return Completion(
            text=ANSWER.format(marker=f"[{match.group(1)}]"),
            model=model,
            prompt_tokens=20,
            completion_tokens=10,
            finish_reason="stop",
        )

    @property
    def write_calls(self) -> int:
        return sum(1 for call in self.calls if call["role"] == "write")


class _SpendingExtract(ExtractNode):
    """The phases before the write spend everything the clock lets them.

    Two 90 s extract retries are what did it in round 4; this node spends the
    same resource in one step, after the product code has taken its hold. It
    reads only ``remaining_s()``, which exists on both sides of phase 29.
    """

    def __init__(self, clock: _Clock, *, overshoot_s: float = 0.0) -> None:
        self.clock = clock
        self.overshoot_s = overshoot_s

    async def run(self, state: RunState, ctx: RunContext) -> Any:
        result = await ExtractNode.run(self, state, ctx)
        self.clock.now += ctx.budget.remaining_s() + self.overshoot_s
        return result


def _seed(
    trace: Any, store: Any, settings: Any, run_id: str, *, supported: bool = True
) -> tuple[Any, Any, RunState]:
    """A claim and its analysed source, written before the graph runs."""
    snapshots = SnapshotStore(settings.ledger_dir)
    ledger = LedgerStore(settings.ledger_dir, run_id, trace=trace, snapshots=snapshots)
    snapshot = snapshots.put(fetch_result(URL, SNAPSHOT))
    claim = Claim(
        claim_id=new_claim_id(),
        run_id=run_id,
        source_id=snapshot.source_id,
        source_sha256=snapshot.sha256,
        text=CLAIM_TEXT,
        quote=QUOTE,
        quote_offset=SNAPSHOT.index(QUOTE),
        extracted_by="test",
    )
    ledger.add_claim(claim, snapshot_text=SNAPSHOT)
    ledger.add_verdict(
        finalise_verdict(
            claim=claim,
            version=1,
            snapshot_text=SNAPSHOT,
            verdict="supported" if supported else "insufficient_evidence",
            reason="The quote states the figure and the period.",
            validator_model="test",
            evidence_quote=QUOTE,
            evidence_offset=claim.quote_offset,
        )
    )
    state = RunState.new(QUESTION, run_id=run_id)
    state.add_claims([claim.claim_id])
    state.sources.append(
        SourceRef(
            source_id=snapshot.source_id,
            url=URL,
            final_url=URL,
            sha256=snapshot.sha256,
            status=200,
            extractor_version="text-v1",
            chars=len(SNAPSHOT),
            analysis="analysed",
            analysis_claims=1,
        )
    )
    return snapshots, ledger, state


def _run(
    workdir: Path, *, overshoot_s: float = 0.0, supported: bool = True
) -> tuple[RunState, _Provider]:
    """A 12 s run: the hold is 4 s, the phases before the write spend the rest."""
    settings = _settings(
        workdir,
        MAS_BUDGETS__RUN_DEADLINE_S="12",
        MAS_BUDGETS__ATTEMPT_TIMEOUT_S="5",
        MAS_BUDGETS__BACKOFF_BASE_S="0",
    )
    clock = _Clock()
    budget = RunBudget(
        deadline_s=12.0,
        attempt_timeout_s=5.0,
        max_attempts_per_link=3,
        max_attempts_per_run=24,
        backoff_base_s=0.0,
        backoff_jitter=0.0,
        clock=clock,
    )
    provider = _Provider()
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        snapshots, ledger, state = _seed(
            trace, store, settings, run_id, supported=supported
        )
        ctx = RunContext(
            settings=settings,
            trace=trace,
            run_id=run_id,
            store=store,
            ledger=ledger,
            snapshots=snapshots,
            registry=None,  # type: ignore[arg-type]
            permissions=EXTERNAL_PERMISSIONS,
            supervisor=Supervisor(
                settings, providers={"gateway": provider}, trace=trace, run_id=run_id
            ),
            budget=budget,
            max_sources=2,
            max_claims_per_source=4,
            clock=clock,
            breadth_enabled=False,
        )
        nodes = [
            _SpendingExtract(clock, overshoot_s=overshoot_s),
            ConsistencyNode(),
            WriteNode(),
            FinishNode(),
        ]
        try:
            final = asyncio.run(Graph(nodes, ctx).run(state))
        except RunFailed as exc:
            final = exc.state or state
    return final, provider


def test_extraction_that_spends_the_clock_still_reaches_the_writer(tmp_path: Path) -> None:
    final, provider = _run(tmp_path)
    assert final.status == "succeeded", final.error
    assert final.answer is not None and final.answer.text
    assert provider.write_calls == 1
    write = next(call for call in provider.calls if call["role"] == "write")
    # The writer's attempt got the held 4 s, not the zero the clock had left.
    assert write["timeout_s"] == pytest.approx(4.0, abs=1e-3)
    assert final.write_reservation is not None
    assert final.write_reservation.reserved_s == pytest.approx(4.0, abs=1e-3)
    assert final.write_reservation.released_s == pytest.approx(4.0, abs=1e-3)
    assert final.write_reservation.met is True


def test_an_overrun_fails_before_writing_with_a_named_reason(tmp_path: Path) -> None:
    final, provider = _run(tmp_path, overshoot_s=1.0)
    assert final.status == "failed"
    assert final.phase == "write"
    assert final.error is not None
    assert "the write reservation could not be met" in final.error
    assert "3.0s left of the 4.0s" in final.error
    assert provider.write_calls == 0, "the writer was asked to write inside an overrun"
    assert final.write_reservation is not None
    assert final.write_reservation.met is False
    assert "only 3.0s was left at the write" in final.write_reservation.line()


def test_a_run_with_no_supported_claim_finishes_without_a_write_call(
    tmp_path: Path,
) -> None:
    """The hold protects a model call; with no supported claim there is none."""
    final, provider = _run(tmp_path, supported=False)
    assert final.status == "succeeded", final.error
    assert final.answer is not None and final.answer.text == ""
    assert provider.write_calls == 0
    assert final.write_reservation is not None
    assert final.write_reservation.met is True


def test_a_hold_is_taken_out_of_the_clock_until_it_is_released() -> None:
    budget = RunBudget(deadline_s=100.0, attempt_timeout_s=10.0)
    assert budget.hold(30.0) == pytest.approx(30.0)
    assert budget.remaining_s() == pytest.approx(70.0, abs=1e-3)
    assert budget.gross_remaining_s() == pytest.approx(100.0, abs=1e-3)
    assert budget.expired() is False
    assert budget.release_hold() == pytest.approx(30.0)
    assert budget.remaining_s() == pytest.approx(budget.gross_remaining_s())


def test_the_slice_is_two_attempts_capped_by_the_run(tmp_path: Path) -> None:
    from mas.runtime.reservation import write_reserve_s

    settings = _settings(tmp_path, MAS_BUDGETS__RUN_DEADLINE_S="600")
    budget = RunBudget(deadline_s=600.0, attempt_timeout_s=90.0)
    ctx = SimpleNamespace(budget=budget, settings=settings)
    assert write_reserve_s(ctx) == pytest.approx(180.0)
    # A third of the run's own deadline caps a shorter run at 40 s.
    short = _settings(tmp_path, MAS_BUDGETS__RUN_DEADLINE_S="120")
    short_budget = RunBudget(deadline_s=120.0, attempt_timeout_s=90.0)
    assert write_reserve_s(SimpleNamespace(budget=short_budget, settings=short)) == pytest.approx(
        40.0
    )
    # Half of what is left caps a run whose clock is nearly spent.
    budget.started_at = budget.clock() - 570.0
    assert write_reserve_s(ctx) == pytest.approx(15.0)


def test_a_fast_run_gets_the_whole_clock_back_at_the_write(tmp_path: Path) -> None:
    from mas.runtime.reservation import hold_write_reserve, release_write_reserve

    settings = _settings(tmp_path, MAS_BUDGETS__RUN_DEADLINE_S="600")
    budget = RunBudget(deadline_s=600.0, attempt_timeout_s=90.0)
    ctx = SimpleNamespace(budget=budget, settings=settings)
    state = RunState.new(QUESTION, run_id="run_test")
    held = hold_write_reserve(ctx, state)  # type: ignore[arg-type]
    assert held == pytest.approx(180.0)
    budget.started_at -= 10.0  # the phases before the write spent ten seconds
    assert budget.remaining_s() == pytest.approx(410.0, abs=1e-3)
    release_write_reserve(ctx, state)  # type: ignore[arg-type]
    assert budget.remaining_s() == pytest.approx(590.0, abs=1e-3)
    assert state.write_reservation is not None
    assert state.write_reservation.reserved_s == pytest.approx(180.0)
    assert state.write_reservation.remaining_s == pytest.approx(590.0)
    assert "180s held for the writer" in state.write_reservation.line()
