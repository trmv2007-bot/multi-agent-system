"""Phase 29: a failed period repair is the repair's failure, not the writer's.

Round 4's Q1 retry produced an answer, then its one period repair timed out. The
run's model account said ``write: ... — no link answered`` because the repair
shared ``WRITE_ROLE``. These tests pin both directions: a repair failure on a
successful run names the repair, and a genuinely failed write still says the
write role had no link left.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from mas.agents.writer import finalise_answer
from mas.contracts import derived_claim_id, new_claim_id, new_source_id
from mas.evals.runtime import EXTERNAL_PERMISSIONS, fetch_result, open_stores
from mas.ledger.models import Claim, finalise_verdict
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.providers.types import Completion, ProviderError
from mas.runtime.cli import status_line
from mas.runtime.engine import Graph, RunContext, RunFailed
from mas.runtime.fidelity import enforce_numeric_fidelity, make_numeric_repairer
from mas.runtime.research import FinishNode, WriteNode
from mas.runtime.state import RunState, SourceRef
from mas.settings import load_settings
from mas.supervisor import REPAIR_ROLE, RunBudget, Supervisor, model_account_lines

URL = "https://fixture.test/fomc-statement"
QUESTION = "What was the federal funds target range set at the December 2024 meeting?"
CLAIM_TEXT = (
    "The Committee set the target range at 4-1/4 to 4-1/2 percent at its "
    "December 2024 meeting."
)
QUOTE = (
    "The Committee decided to lower the target range for the federal funds rate "
    "to 4-1/4 to 4-1/2 percent."
)
SNAPSHOT = QUOTE + "\nThe statement was released after the meeting."
ANSWER = (
    "The Committee set the target range at 4-1/4 to 4-1/2 percent at its "
    "December 2024 meeting. {marker}"
)
MARKER_RE = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")
REPAIR_PROMPT = "You correct sentences"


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
            "MAS_BUDGETS__RUN_DEADLINE_S": "120",
            "MAS_BUDGETS__ATTEMPT_TIMEOUT_S": "5",
            "MAS_BUDGETS__MAX_ATTEMPTS_PER_LINK": "1",
            "MAS_BUDGETS__BACKOFF_BASE_S": "0",
        },
    )


class _Provider:
    """The writer answers; the period repair link always times out."""

    name = "gateway"

    def __init__(self, *, fail_write: bool = False) -> None:
        self.fail_write = fail_write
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
        self.calls.append({"role": role, "prompt": prompt, "model": model})
        if REPAIR_PROMPT in prompt:
            raise ProviderError("timeout", "the repair link did not answer")
        if role != "write" or self.fail_write:
            raise ProviderError("timeout", "the write link did not answer")
        match = MARKER_RE.search(prompt)
        assert match is not None, "the writer prompt carried no claim marker"
        return Completion(
            text=ANSWER.format(marker=f"[{match.group(1)}]"),
            model=model,
            prompt_tokens=20,
            completion_tokens=10,
            finish_reason="stop",
        )


def _run(workdir: Path, *, fail_write: bool = False) -> tuple[RunState, _Provider]:
    settings = _settings(workdir)
    provider = _Provider(fail_write=fail_write)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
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
                verdict="supported",
                reason="The quote states the range and the decision.",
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
            budget=RunBudget(
                deadline_s=120.0,
                attempt_timeout_s=5.0,
                max_attempts_per_link=1,
                backoff_base_s=0.0,
                backoff_jitter=0.0,
            ),
            breadth_enabled=False,
        )
        try:
            final = asyncio.run(Graph([WriteNode(), FinishNode()], ctx).run(state))
        except RunFailed as exc:
            final = exc.state or state
    return final, provider


def test_a_failed_period_repair_is_the_repairs_failure_not_the_writers(
    tmp_path: Path,
) -> None:
    final, provider = _run(tmp_path)
    assert final.status == "succeeded"
    assert final.answer is not None and "December 2024" in final.answer.text
    assert final.completeness is not None
    assert final.completeness.period_repair_attempted is True
    assert any("period repair did not settle it" in note for note in final.notes)

    roles = {(record.role, record.outcome) for record in final.model_calls}
    assert ("repair", "failed") in roles
    assert ("write", "failed") not in roles, "the answer call served; only the repair failed"

    lines = model_account_lines(final.model_calls)
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith("repair: "), line
    assert line.endswith("no link answered"), line
    assert "gateway:pooled-deepseek failed 1 attempt(s) (timeout)" in line
    assert "gateway:pooled-model failed 1 attempt(s) (timeout)" in line
    assert "no link left for write" not in status_line(final)
    assert status_line(final) == "succeeded"
    # The repair really was called on the repair role, not the write one.
    assert any(call["role"] == "repair" for call in provider.calls)


def test_a_genuinely_failed_write_still_says_no_link_left_for_write(
    tmp_path: Path,
) -> None:
    final, _provider = _run(tmp_path, fail_write=True)
    assert final.status == "failed"
    assert status_line(final) == "failed (no link left for write)"
    lines = model_account_lines(final.model_calls)
    assert lines
    assert lines[0].startswith("write: "), lines[0]
    assert lines[0].endswith("no link answered")
    assert "role 'write' exhausted" in (final.error or "")


NUMERIC_CLAIM = "Emissions contributed a warming of 1.0°C to 2.0°C."
NUMERIC_BAD = "Emissions contributed a warming of 0.2°C to 2.0°C."


class _RecordingSupervisor:
    """One reply, and the role the repairer asked for."""

    def __init__(self, reply: dict[str, Any]) -> None:
        self.reply = reply
        self.role: str | None = None

    def call(  # noqa: PLR0913 - mirrors the supervisor's call surface
        self,
        role: str,
        messages: Any,
        *,
        schema: Any = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: Any = None,
    ) -> Any:
        del messages, max_tokens, temperature, budget
        self.role = role
        parsed = schema.model_validate(self.reply) if schema is not None else None
        return SimpleNamespace(text=json.dumps(self.reply), parsed=parsed, model="test")


def test_the_numeric_repair_also_runs_on_the_repair_role() -> None:
    source_id = new_source_id()
    claim = Claim(
        claim_id=derived_claim_id(source_id, NUMERIC_CLAIM),
        run_id="run_test",
        source_id=source_id,
        source_sha256="a" * 64,
        text=NUMERIC_CLAIM,
        quote=NUMERIC_CLAIM,
        quote_offset=0,
        extracted_by="test",
    )
    answer = finalise_answer(f"{NUMERIC_BAD} [{claim.claim_id}]", [claim])
    supervisor = _RecordingSupervisor(
        {"sentences": [{"index": 1, "text": f"{NUMERIC_CLAIM} [{claim.claim_id}]"}]}
    )
    ctx = SimpleNamespace(supervisor=supervisor, budget=None)
    repair = make_numeric_repairer(ctx, [claim])  # type: ignore[arg-type]
    _final, report = enforce_numeric_fidelity(answer, [claim], repair=repair)
    assert report.repairs, "the violation was not repaired; the test is not exercising the call"
    assert supervisor.role == REPAIR_ROLE
