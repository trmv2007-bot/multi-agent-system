"""The run ledger: append-only, fsynced, versioned, and honest when it cannot check."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mas.contracts import digest, new_claim_id, new_source_id, utc_now
from mas.ledger.models import (
    Claim,
    ExtractionAudit,
    SnapshotText,
    VerdictVersion,
    finalise_verdict,
)
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import (
    ClaimRejectedError,
    LedgerError,
    LedgerSnapshotError,
    LedgerStore,
    LedgerVersionError,
    read_run_ledger,
)
from mas.tools.fetch import FetchResult

SNAPSHOT = (
    "Acme Corporation reported revenue of $4.2 billion for the fiscal year 2021, "
    "up 12% from 2020. Acme employs about 18,000 people across Europe."
)
REAL_QUOTE = "revenue of $4.2 billion for the fiscal year 2021"
RUN = "run_test"


def _capture(tmp_path: Path, text: str = SNAPSHOT) -> tuple[SnapshotStore, SnapshotText]:
    store = SnapshotStore(tmp_path / "ledger")
    result = FetchResult(
        url="https://fixture.test/doc",
        final_url="https://fixture.test/doc",
        status=200,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=digest(text),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=True,
    )
    snapshot = store.put(result)
    return store, SnapshotText(
        source_id=snapshot.source_id, sha256=snapshot.sha256, text=text
    )


def _claim(source: SnapshotText, **overrides: object) -> Claim:
    values: dict[str, object] = {
        "claim_id": new_claim_id(),
        "run_id": RUN,
        "source_id": source.source_id,
        "source_sha256": source.sha256,
        "text": "Acme reported revenue of $4.2 billion in 2021.",
        "quote": REAL_QUOTE,
        "quote_offset": SNAPSHOT.index(REAL_QUOTE),
        "extracted_by": "model-x",
    }
    values.update(overrides)
    return Claim.model_validate(values)


def _verdict(claim: Claim, version: int, verdict: str = "supported") -> VerdictVersion:
    return finalise_verdict(
        claim=claim,
        version=version,
        snapshot_text=SNAPSHOT,
        verdict=verdict,
        reason="the quantity check passes" if verdict == "supported" else "no growth rate",
        validator_model="model-y",
        evidence_quote=REAL_QUOTE if verdict == "supported" else None,
    )


def _validator(claim: Claim, text: str) -> VerdictVersion:
    assert text == SNAPSHOT
    return _verdict(claim, version=1)


def _store(tmp_path: Path, **kwargs: object) -> LedgerStore:
    return LedgerStore(tmp_path / "ledger", RUN, **kwargs)  # type: ignore[arg-type]


def _lines(store: LedgerStore) -> list[dict[str, object]]:
    return [json.loads(line) for line in store.path.read_text(encoding="utf-8").splitlines()]


def test_claims_and_verdicts_round_trip_through_the_file(tmp_path: Path) -> None:
    snapshots, source = _capture(tmp_path)
    store = _store(tmp_path, snapshots=snapshots, validator=_validator)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    verdict = store.add_verdict(_verdict(claim, 1))

    reopened = read_run_ledger(tmp_path / "ledger", RUN)
    assert [item.claim_id for item in reopened.claims()] == [claim.claim_id]
    assert reopened.verdicts(claim.claim_id) == [verdict]
    assert reopened.latest(claim.claim_id) == verdict
    assert [item.claim_id for item in reopened.supported_claims()] == [claim.claim_id]
    summary = reopened.summary()
    assert summary.claims == 1
    assert summary.verdicts == 1
    assert summary.by_verdict["supported"] == 1
    assert summary.unvalidated == 0


def test_a_fresh_summary_is_zero_filled_not_empty(tmp_path: Path) -> None:
    summary = _store(tmp_path).summary()
    assert summary.claims == 0
    assert summary.by_verdict == {
        "supported": 0,
        "contradicted": 0,
        "insufficient_evidence": 0,
        "ambiguous": 0,
    }
    assert summary.guards == {
        "guard:quote_not_found": 0,
        "guard:invalid_output": 0,
        "guard:window": 0,
    }
    assert summary.rejected_extraction == 0


def test_an_unvalidated_claim_is_reported_as_unvalidated(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    assert store.latest(claim.claim_id) is None
    assert store.record(claim.claim_id) is not None
    assert store.record(claim.claim_id).state == "unvalidated"  # type: ignore[union-attr]
    assert store.summary().unvalidated == 1


def test_versions_must_be_sequential(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    with pytest.raises(LedgerVersionError):
        store.add_verdict(_verdict(claim, 2))
    store.add_verdict(_verdict(claim, 1))
    with pytest.raises(LedgerVersionError):
        store.add_verdict(_verdict(claim, 1))
    store.add_verdict(_verdict(claim, 2))


def test_a_claim_cannot_be_added_twice_or_from_another_run(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    with pytest.raises(LedgerVersionError):
        store.add_claim(claim, snapshot_text=SNAPSHOT)
    with pytest.raises(LedgerVersionError):
        store.add_claim(_claim(source, run_id="run_other"), snapshot_text=SNAPSHOT)


def test_a_verdict_cannot_precede_its_claim_or_change_its_source(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    orphan = _claim(source)
    with pytest.raises(LedgerVersionError):
        store.add_verdict(_verdict(orphan, 1))
    claim = store.add_claim(orphan, snapshot_text=SNAPSHOT)
    with pytest.raises(LedgerVersionError):
        store.add_verdict(_verdict(claim, 1).model_copy(update={"checked_against_sha256": digest("x")}))


def test_a_claim_with_a_fabricated_quote_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    with pytest.raises(ClaimRejectedError):
        store.add_claim(
            _claim(source, quote="Acme revenue tripled in 2021"), snapshot_text=SNAPSHOT
        )
    with pytest.raises(ClaimRejectedError):
        store.add_claim(_claim(source, quote_offset=0), snapshot_text=SNAPSHOT)
    assert not store.path.exists()


def test_a_challenge_appends_version_two_and_leaves_version_one_alone(tmp_path: Path) -> None:
    snapshots, source = _capture(tmp_path)
    store = _store(tmp_path, snapshots=snapshots, validator=_validator)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    first = store.add_verdict(_verdict(claim, 1, verdict="insufficient_evidence"))
    first_line = [
        line
        for line in store.path.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("record") == "verdict"
    ][0]

    second = store.challenge(claim)

    assert second.version == 2
    assert second.verdict == "supported"
    lines = store.path.read_text(encoding="utf-8").splitlines()
    preserved = [
        line
        for line in lines
        if json.loads(line).get("record") == "verdict"
        and json.loads(line)["verdict"]["version"] == 1
    ]
    assert preserved == [first_line]
    assert [entry.version for entry in store.verdicts(claim.claim_id)] == [1, 2]
    assert store.latest(claim.claim_id).verdict == "supported"  # type: ignore[union-attr]
    assert first.verdict == "insufficient_evidence"
    assert store.summary().challenged == 1


def test_a_challenge_without_a_snapshot_is_a_typed_error_not_a_verdict(tmp_path: Path) -> None:
    snapshots, source = _capture(tmp_path)
    store = _store(tmp_path, snapshots=snapshots, validator=_validator)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    store.add_verdict(_verdict(claim, 1))
    lines_before = len(_lines(store))
    snapshots.text_path(source.sha256).unlink()

    with pytest.raises(LedgerSnapshotError) as caught:
        store.challenge(claim)
    assert caught.value.cause_kind == "missing"
    assert len(_lines(store)) == lines_before


def test_a_challenge_on_a_corrupt_snapshot_is_a_typed_error(tmp_path: Path) -> None:
    snapshots, source = _capture(tmp_path)
    store = _store(tmp_path, snapshots=snapshots, validator=_validator)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    store.add_verdict(_verdict(claim, 1))
    snapshots.text_path(source.sha256).write_bytes(b"not the text the address names")

    with pytest.raises(LedgerSnapshotError) as caught:
        store.challenge(claim)
    assert caught.value.cause_kind == "corrupt"


def test_a_challenge_needs_a_validator_and_a_snapshot_store(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    with pytest.raises(LedgerError):
        store.challenge(claim)


def test_a_torn_tail_is_repaired_before_the_next_append(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write('{"record": "claim", "claim": {"clai')

    reader = read_run_ledger(tmp_path / "ledger", RUN)
    assert len(reader.claims()) == 1

    second = reader.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    lines = store.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert all(json.loads(line).get("record") == "claim" for line in lines)
    assert [claim.claim_id for claim in reader.claims()] == [
        reader.claims()[0].claim_id,
        second.claim_id,
    ]
    reopened = read_run_ledger(tmp_path / "ledger", RUN)
    assert [claim.claim_id for claim in reopened.claims()] == [
        claim_id for claim_id in (reader.claims()[0].claim_id, second.claim_id)
    ]


def test_one_ledger_serves_many_runs_without_mixing_them(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    first = _store(tmp_path)
    first.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    other = LedgerStore(tmp_path / "ledger", "run_other")
    assert other.claims() == []
    assert other.summary().claims == 0


def test_an_extraction_audit_is_counted_in_the_summary(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    store.record_extraction(
        ExtractionAudit(
            run_id=RUN,
            source_id=source.source_id,
            source_sha256=source.sha256,
            extracted_by="model-x",
            requested=4,
            kept=1,
            rejected_count=3,
            rejected_by_reason={"quote_not_found": 2, "quote_too_short": 1},
            rejected_texts=["a fabricated claim"],
        )
    )
    summary = store.summary()
    assert summary.extraction_runs == 1
    assert summary.extracted == 1
    assert summary.rejected_extraction == 3
    assert summary.rejected_by_reason == {"quote_not_found": 2, "quote_too_short": 1}


def test_each_line_is_one_json_object_with_a_record_kind(tmp_path: Path) -> None:
    _, source = _capture(tmp_path)
    store = _store(tmp_path)
    claim = store.add_claim(_claim(source), snapshot_text=SNAPSHOT)
    store.add_verdict(_verdict(claim, 1))
    assert [line["record"] for line in _lines(store)] == ["claim", "verdict"]
    raw = store.path.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert '"method":"model"' in raw or '"method": "model"' in raw
