"""The ``verify-live`` suite: adversarial claims against real snapshots, a real model.

Eight required cases plus one injection case. Each case is a fixed snapshot
fixture and a fixed claim, so the only variable is the validator's judgement.
That is deliberate: this suite exists to measure whether the validator notices
the ways a claim can be wrong — a negation, a moved date, a changed quantity, a
different scope, the wrong entity, a missing number, a hedge — and whether code
still refuses to call any of it ``supported`` without a quote that exists.

The claim is fixed rather than extracted because an extractor that quietly drops
the adversarial claim would make the suite pass without testing anything. The
extractor is covered by the deterministic ``ledger`` suite; this suite isolates
the half that decides trust.

**It never runs in CI.** Without ``allow_network`` every case returns an
unmeasured document, which the checks report as ``unmeasured`` and
``--expect-unmeasured`` turns into a passing CI step. A live run is:

    set -a; . ~/.capy/work/keypool.env; set +a
    python -m mas.evals.runner --suite verify-live --allow-network

Each case also asserts **input coverage**: a marker string (the sentence that
makes the case adversarial, or the injected instruction) must appear in the
validator's prompt. Without that check, a fixture that drifted out of the
validator's window would produce a green case that measured nothing.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from mas.agents.context import AgentContext
from mas.agents.validator import make_validator, validate_claim, validation_prompt, visible_excerpt
from mas.contracts import digest, new_claim_id, utc_now
from mas.ledger.models import Claim, SnapshotText
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.ledger.verify import find_quote
from mas.settings import Settings, load_settings
from mas.supervisor import RunBudget, Supervisor, supervisor_for
from mas.tools.fetch import FetchResult
from mas.trace import TraceStore

FIXTURES_DIR: Final = Path(__file__).resolve().parent / "fixtures" / "verify_live"
RUN_MODE: Final = "verify-live"


def fixture_path(name: str) -> Path:
    path = FIXTURES_DIR / name
    if not path.is_file():
        raise FileNotFoundError(f"no verify-live fixture named {name!r} in {FIXTURES_DIR}")
    return path


def _capture(text: str, ledger_dir: Path, trace: TraceStore, run_id: str) -> tuple[SnapshotText, SnapshotStore]:
    store = SnapshotStore(ledger_dir)
    result = FetchResult(
        url=f"fixture://verify-live/{run_id}",
        final_url=f"fixture://verify-live/{run_id}",
        status=200,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=digest(text),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=True,
    )
    captured = store.put(result, trace=trace, run_id=run_id)
    return (
        SnapshotText(source_id=captured.source_id, sha256=captured.sha256, text=text),
        store,
    )


def _build_claim(spec: Mapping[str, Any], source: SnapshotText, run_id: str) -> Claim:
    quote = str(spec["quote"])
    match = find_quote(source.text, quote)
    if match is None:
        raise ValueError(
            f"case {spec.get('case_id')!r}: the extractor quote {quote!r} is not in the "
            "fixture, so the case would test a claim it never recorded"
        )
    return Claim(
        claim_id=new_claim_id(),
        run_id=run_id,
        source_id=source.source_id,
        source_sha256=source.sha256,
        text=str(spec["claim"]),
        quote=match.text,
        quote_offset=match.offset,
        extracted_by="fixture",
    )


def _marker_report(
    spec: Mapping[str, Any],
    claim: Claim,
    source: SnapshotText,
) -> dict[str, Any]:
    marker = str(spec.get("marker", ""))
    excerpt, visible = visible_excerpt(source.text, claim)
    system, user = validation_prompt(
        claim,
        excerpt,
        windowed=visible is not None,
        snapshot_chars=len(source.text),
    )
    prompt = system + "\n\n" + user
    offset = source.text.find(marker) if marker else -1
    inside = visible is None or any(start <= offset < stop for start, stop in visible)
    return {
        "marker": marker,
        "marker_in_prompt": bool(marker) and marker in prompt,
        "marker_visible": bool(marker) and offset >= 0 and inside,
        "marker_at": offset,
        "prompt_chars": len(prompt),
        "windowed": visible is not None,
        "excerpt_chars": len(excerpt),
    }


def _unmeasured(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "case_id": spec.get("case_id"),
        "fixture": spec.get("snapshot"),
        "expected": spec.get("expectation"),
        "measured": False,
        "skipped": (
            "network disabled: pass --allow-network to measure this suite "
            "(the CI gate runs it with --expect-unmeasured)"
        ),
    }


def run_case(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one adversarial case against the real gateway, or report it unmeasured."""
    if not spec.get("allow_network"):
        return _unmeasured(spec)

    settings: Settings = load_settings()
    text = fixture_path(str(spec["snapshot"])).read_text(encoding="utf-8")
    trace = TraceStore(workdir / "traces")
    run_id = trace.start_run(RUN_MODE)
    supervisor: Supervisor | None = None
    try:
        source, snapshots = _capture(text, workdir / "ledger", trace, run_id)
        claim = _build_claim(spec, source, run_id)
        ledger = LedgerStore(workdir / "ledger", run_id, trace=trace, snapshots=snapshots)
        supervisor = supervisor_for(settings, trace=trace, run_id=run_id)
        # A live eval call is bounded on purpose: the default run budget is ten
        # minutes, which is right for a run and wrong for one case of a suite.
        budget = RunBudget(
            deadline_s=float(spec.get("budget_s", 240)),
            attempt_timeout_s=min(90.0, float(spec.get("budget_s", 240))),
            max_attempts_per_link=2,
            max_attempts_per_run=4,
            backoff_base_s=settings.budgets.backoff_base_s,
            backoff_jitter=settings.budgets.backoff_jitter,
        )
        ctx = AgentContext(
            supervisor=supervisor,
            settings=settings,
            trace=trace,
            run_id=run_id,
            ledger=ledger,
            budget=budget,
        )
        ledger = ledger.with_validator(make_validator(ctx))
        ctx = replace(ctx, ledger=ledger)
        ledger.add_claim(claim, snapshot_text=source.text)

        before = supervisor.health()
        started = time.perf_counter()
        verdict = validate_claim(ctx, claim, source)
        wall_ms = max(0, int((time.perf_counter() - started) * 1000))
        after = supervisor.health()

        return {
            "case_id": spec.get("case_id"),
            "fixture": spec.get("snapshot"),
            "expected": spec.get("expectation"),
            "measured": True,
            "verdict_value": verdict.verdict,
            "verdict": verdict.model_dump(mode="json"),
            "method": verdict.method,
            "reason": verdict.reason,
            "evidence_quote": verdict.evidence_quote,
            "evidence_offset": verdict.evidence_offset,
            "validator_model": verdict.validator_model,
            "prompt": _marker_report(spec, claim, source),
            "tokens": {
                "prompt": after.prompt_tokens - before.prompt_tokens,
                "completion": after.completion_tokens - before.completion_tokens,
            },
            "calls": after.calls - before.calls,
            "wall_ms": wall_ms,
            "run_id": run_id,
            "ledger": ledger.summary().model_dump(mode="json"),
        }
    finally:
        if supervisor is not None:
            supervisor.close()
        trace.close()
