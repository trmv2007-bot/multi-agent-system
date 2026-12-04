"""The claim and verdict records: construction invariants and the guard path."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mas.contracts import digest, new_claim_id, new_source_id
from mas.ledger.models import (
    Claim,
    ClaimRecord,
    Method,
    VerdictVersion,
    finalise_verdict,
)

SNAPSHOT = (
    "Acme Corporation reported revenue of $4.2 billion for the fiscal year 2021, "
    "up 12% from 2020. Acme employs about 18,000 people across Europe."
)
REAL_QUOTE = "revenue of $4.2 billion for the fiscal year 2021"


def _claim(**overrides: object) -> Claim:
    values: dict[str, object] = {
        "claim_id": new_claim_id(),
        "run_id": "run_test",
        "source_id": new_source_id(),
        "source_sha256": digest(SNAPSHOT),
        "text": "Acme reported revenue of $4.2 billion in 2021.",
        "quote": REAL_QUOTE,
        "quote_offset": SNAPSHOT.index(REAL_QUOTE),
        "extracted_by": "model-x",
    }
    values.update(overrides)
    return Claim.model_validate(values)


def _verdict(**overrides: object) -> VerdictVersion:
    values: dict[str, object] = {
        "claim": _claim(),
        "version": 1,
        "snapshot_text": SNAPSHOT,
        "verdict": "supported",
        "reason": "the quantity and date checks pass",
        "validator_model": "model-y",
        "evidence_quote": REAL_QUOTE,
    }
    values.update(overrides)
    return finalise_verdict(**values)  # type: ignore[arg-type]


def test_a_real_quote_produces_a_supported_verdict_at_the_snapshots_offset() -> None:
    claim = _claim()
    verdict = finalise_verdict(
        claim=claim,
        version=1,
        snapshot_text=SNAPSHOT,
        verdict="supported",
        reason="the quantity and date checks pass",
        validator_model="model-y",
        evidence_quote=REAL_QUOTE,
    )
    assert verdict.verdict == "supported"
    assert verdict.method == "model"
    assert verdict.evidence_quote == REAL_QUOTE
    assert verdict.evidence_offset == SNAPSHOT.index(REAL_QUOTE)
    assert verdict.checked_against_sha256 == claim.source_sha256


def test_a_fabricated_quote_becomes_insufficient_evidence_with_a_guard_reason() -> None:
    verdict = _verdict(evidence_quote="Acme revenue tripled in 2021, a record year.")
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.method == "guard:quote_not_found"
    assert verdict.evidence_quote is None
    assert verdict.evidence_offset is None
    assert "not present in the snapshot" in verdict.reason


def test_a_supported_verdict_without_a_quote_is_invalid_output() -> None:
    verdict = _verdict(evidence_quote=None)
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.method == "guard:invalid_output"
    assert "no evidence quote" in verdict.reason


def test_an_unknown_verdict_becomes_insufficient_evidence() -> None:
    verdict = _verdict(verdict="mostly_true")
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.method == "guard:invalid_output"
    assert "mostly_true" in verdict.reason


def test_an_empty_reason_is_invalid_output() -> None:
    verdict = _verdict(reason="   ")
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.method == "guard:invalid_output"
    assert "no reason" in verdict.reason


def test_an_offset_that_does_not_hold_the_quote_is_refused() -> None:
    verdict = _verdict(evidence_offset=0)
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.method == "guard:quote_not_found"
    assert "does not hold the quoted text" in verdict.reason


def test_a_too_short_evidence_quote_is_refused_not_downgraded_quietly() -> None:
    verdict = _verdict(evidence_quote="up 12%")
    assert verdict.method == "guard:quote_not_found"
    assert "too weak" in verdict.reason


def test_an_insufficient_verdict_may_cite_the_passage_that_shows_the_problem() -> None:
    verdict = finalise_verdict(
        claim=_claim(),
        version=1,
        snapshot_text=SNAPSHOT,
        verdict="insufficient_evidence",
        reason="the excerpt does not give cloud revenue",
        validator_model="model-y",
        evidence_quote="Acme employs about 18,000 people across Europe",
    )
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.evidence_quote == "Acme employs about 18,000 people across Europe"
    assert verdict.evidence_offset is not None


def test_a_windowed_snapshot_records_guard_window_even_when_supported() -> None:
    verdict = _verdict(visible=[(0, len(SNAPSHOT))])
    assert verdict.verdict == "supported"
    assert verdict.method == "guard:window"


def test_evidence_outside_the_window_the_validator_saw_is_refused() -> None:
    head_only = SNAPSHOT[:40]
    verdict = _verdict(visible=[(0, len(head_only))])
    assert verdict.verdict == "insufficient_evidence"
    assert verdict.method == "guard:invalid_output"
    assert "outside the window" in verdict.reason


def test_a_quote_visible_only_inside_the_window_is_accepted() -> None:
    start = SNAPSHOT.index("Acme employs")
    quote = "Acme employs about 18,000 people across Europe"
    verdict = _verdict(evidence_quote=quote, visible=[(start, len(SNAPSHOT))])
    assert verdict.verdict == "supported"
    assert verdict.method == "guard:window"
    assert verdict.evidence_offset == start


def test_a_rejecting_guard_cannot_carry_a_verdict_it_did_not_reach() -> None:
    claim = _claim()
    with pytest.raises(ValidationError):
        VerdictVersion(
            claim_id=claim.claim_id,
            version=1,
            verdict="supported",
            reason="because",
            validator_model="model-y",
            evidence_quote=None,
            evidence_offset=None,
            checked_against_sha256=claim.source_sha256,
            method="guard:quote_not_found",
        )


def test_a_supported_record_cannot_exist_without_evidence() -> None:
    claim = _claim()
    with pytest.raises(ValidationError):
        VerdictVersion(
            claim_id=claim.claim_id,
            version=1,
            verdict="supported",
            reason="because",
            validator_model="model-y",
            evidence_quote=None,
            evidence_offset=None,
            checked_against_sha256=claim.source_sha256,
            method="model",
        )


def test_a_quote_and_an_offset_must_appear_together() -> None:
    claim = _claim()
    with pytest.raises(ValidationError):
        VerdictVersion(
            claim_id=claim.claim_id,
            version=1,
            verdict="ambiguous",
            reason="because",
            validator_model="model-y",
            evidence_quote=None,
            evidence_offset=3,
            checked_against_sha256=claim.source_sha256,
            method="model",
        )


def test_a_claim_id_must_be_a_claim_ulid_and_the_hash_a_sha256() -> None:
    with pytest.raises(ValidationError):
        _claim(claim_id="c_123")
    with pytest.raises(ValidationError):
        _claim(source_sha256="not-a-hash")


def test_claim_record_reports_the_latest_version_and_unvalidated_state() -> None:
    claim = _claim()
    empty = ClaimRecord(claim=claim)
    assert empty.latest() is None
    assert empty.is_supported() is False
    assert empty.state == "unvalidated"

    first = finalise_verdict(
        claim=claim,
        version=1,
        snapshot_text=SNAPSHOT,
        verdict="insufficient_evidence",
        reason="the excerpt does not state the growth rate",
        validator_model="model-y",
        evidence_quote=None,
    )
    second = finalise_verdict(
        claim=claim,
        version=2,
        snapshot_text=SNAPSHOT,
        verdict="supported",
        reason="the quantity check passes",
        validator_model="model-y",
        evidence_quote=REAL_QUOTE,
    )
    record = ClaimRecord(claim=claim, versions=(first, second))
    assert record.latest() == second
    assert record.is_supported() is True
    assert record.state == "supported"


def test_every_method_is_one_of_the_four_the_contract_names() -> None:
    methods: set[Method] = {
        _verdict().method,
        _verdict(evidence_quote="nothing like the source").method,
        _verdict(verdict="nonsense").method,
        _verdict(visible=[(0, len(SNAPSHOT))]).method,
    }
    assert methods == {"model", "guard:quote_not_found", "guard:invalid_output", "guard:window"}
