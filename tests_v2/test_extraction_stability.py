"""Extraction stability: reuse with provenance, invalidation and the coverage floor.

The eval suite measures the model's variance live; these tests pin the
deterministic half offline. Every extraction here is the real one — the real
quote guard, a real snapshot store, a real ledger and a real extraction record —
with a scripted supervisor standing in for the model.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from mas.agents.context import AgentContext
from mas.agents.extractor import (
    COVERAGE_MIN_CHARS,
    EXTRACTION_TEMPERATURE,
    extract_claims,
    extraction_key,
    extraction_prompt_hash,
)
from mas.contracts import digest, utc_now
from mas.evals.extraction import FIXTURES, measure
from mas.evals.ledger import ScriptedSupervisor
from mas.ledger.atomic import write_atomic
from mas.ledger.extractions import (
    EXTRACTOR_POLICY,
    SCHEMA_VERSION,
    ExtractionClaim,
    ExtractionError,
    ExtractionRecord,
    ExtractionStore,
    key_digest,
)
from mas.ledger.models import SnapshotText
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.settings import load_settings
from mas.tools.fetch import FetchResult
from mas.trace import TraceStore

QUESTION = "How did Acme's revenue change in 2021?"
TEXT = (
    "Acme Corporation reported revenue of $4.2 billion for the fiscal year 2021, "
    "up 12% from 2020. Acme employs about 18,000 people across Europe."
)
GOOD = {
    "text": "Acme reported revenue of $4.2 billion in 2021.",
    "quote": "revenue of $4.2 billion for the fiscal year 2021",
}
GROW = {"text": "Acme grew sharply in the quarter.", "quote": "Acme grew sharply."}
STORE_TEXT = "Acme grew sharply. The market expanded."
LONG_TEXT = ("Acme Corporation reported revenue of $4.2 billion a year earlier. " * 12)
SHORT_TEXT = "Acme sells things."


def _capture(store: SnapshotStore, text: str) -> SnapshotText:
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
    captured = store.put(result)
    return SnapshotText(source_id=captured.source_id, sha256=captured.sha256, text=text)


@dataclass
class _Rig:
    settings: Any
    trace: TraceStore
    snapshots: SnapshotStore
    source: SnapshotText
    ledger: LedgerStore
    supervisor: ScriptedSupervisor
    ctx: AgentContext
    run_id: str


def _rig(
    tmp_path: Path,
    *,
    text: str = TEXT,
    scripts: Mapping[str, Any] | None = None,
    settings: Any | None = None,
) -> _Rig:
    settings = settings or load_settings(environ={}, env_file=None)
    trace = TraceStore(tmp_path / "traces")
    run_id = trace.start_run("test")
    snapshots = SnapshotStore(tmp_path / "ledger")
    source = _capture(snapshots, text)
    ledger = LedgerStore(tmp_path / "ledger", run_id, trace=trace, snapshots=snapshots)
    supervisor = ScriptedSupervisor(scripts or {}, settings)
    ctx = AgentContext(
        supervisor=supervisor,
        settings=settings,
        trace=trace,
        run_id=run_id,
        ledger=ledger,
    )
    return _Rig(
        settings=settings,
        trace=trace,
        snapshots=snapshots,
        source=source,
        ledger=ledger,
        supervisor=supervisor,
        ctx=ctx,
        run_id=run_id,
    )


# ---------------------------------------------------------------------------
# The deterministic half of the extraction suite
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fixture", tuple(FIXTURES))
def test_the_scripted_model_is_exactly_stable(fixture: str, tmp_path: Path) -> None:
    """The stub provider's expectation is Jaccard 1.0, pinned rather than hoped.

    The live suite records whatever the real model does; this test asserts the
    half that is ours: the pipeline turns one fixed answer into the same claim
    set every time.
    """
    result = measure(fixture, attempts=3, allow_network=False, workdir=tmp_path)
    assert result["jaccard_min"] == 1.0
    assert result["jaccard_mean"] == 1.0
    assert result["stable_counts"] is True
    assert result["counts"] == [3, 3, 3]
    assert set(result["models"]) == {"stub-scripted"}
    assert result["temperature"] == EXTRACTION_TEMPERATURE


def test_the_prompt_hash_does_not_depend_on_the_capture_id(tmp_path: Path) -> None:
    """Two captures of the same text are one extraction, not two."""
    store = SnapshotStore(tmp_path / "ledger")
    first = _capture(store, TEXT)
    second = _capture(store, TEXT)
    assert first.source_id != second.source_id
    assert first.sha256 == second.sha256
    assert extraction_prompt_hash(QUESTION, first) == extraction_prompt_hash(QUESTION, second)
    assert extraction_key(QUESTION, first, model="m") == extraction_key(
        QUESTION, second, model="m"
    )


def test_the_key_moves_when_the_prompt_or_the_model_moves(tmp_path: Path) -> None:
    source = _capture(SnapshotStore(tmp_path / "ledger"), TEXT)
    base = extraction_key(QUESTION, source, model="m")
    assert extraction_key("another question", source, model="m") != base
    assert extraction_key(QUESTION, source, model="other") != base
    assert extraction_key(QUESTION, source, max_claims=3, model="m") != base


# ---------------------------------------------------------------------------
# The store: first write wins, damage is a miss
# ---------------------------------------------------------------------------


def _record(source: SnapshotText, *, model: str = "m", text: str = "Acme grew sharply.") -> ExtractionRecord:
    prompt_hash = extraction_prompt_hash(QUESTION, source)
    return ExtractionRecord(
        key=key_digest(source.sha256, prompt_hash, model),
        sha256=source.sha256,
        prompt_hash=prompt_hash,
        model=model,
        extracted_at="2026-12-01T09:00:00Z",
        requested=2,
        claims=(
            ExtractionClaim(
                text=text,
                quote=text,
                quote_offset=source.text.index(text),
                extracted_by=model,
            ),
        ),
    )


def test_a_record_is_stored_once_and_never_replaced(tmp_path: Path) -> None:
    source = _capture(SnapshotStore(tmp_path / "ledger"), STORE_TEXT)
    store = ExtractionStore(tmp_path / "ledger")
    assert store.save(_record(source, text="Acme grew sharply.")) is True
    assert store.save(_record(source, text="The market expanded.")) is False
    found = store.lookup(sha256=source.sha256, prompt_hash=extraction_prompt_hash(QUESTION, source), model="m")
    assert found is not None
    assert found.claims[0].text == "Acme grew sharply."


def test_a_record_with_no_claims_is_not_stored(tmp_path: Path) -> None:
    source = _capture(SnapshotStore(tmp_path / "ledger"), STORE_TEXT)
    record = _record(source).model_copy(update={"claims": ()})
    with pytest.raises(ExtractionError):
        ExtractionStore(tmp_path / "ledger").save(record)


def test_a_record_whose_key_does_not_match_its_fields_is_refused(tmp_path: Path) -> None:
    source = _capture(SnapshotStore(tmp_path / "ledger"), STORE_TEXT)
    record = _record(source).model_copy(update={"key": "0" * 64})
    with pytest.raises(ExtractionError):
        ExtractionStore(tmp_path / "ledger").save(record)


def test_a_damaged_record_is_a_miss_and_is_replaced(tmp_path: Path) -> None:
    """A record that cannot be read is never a hit; the next extraction repairs it."""
    rig = _rig(
        tmp_path,
        text=STORE_TEXT,
        scripts={"extract": [{"payload": {"claims": [GROW]}}]},
    )
    extract_claims(rig.ctx, QUESTION, rig.source)
    store = ExtractionStore(tmp_path / "ledger")
    prompt_hash = extraction_prompt_hash(QUESTION, rig.source)
    path = store.path_for(key_digest(rig.source.sha256, prompt_hash, "pooled-model"))
    assert path.is_file()
    path.write_text("{not a record", encoding="utf-8")
    assert store.lookup(sha256=rig.source.sha256, prompt_hash=prompt_hash, model="pooled-model") is None

    second = _rig(
        tmp_path,
        text=STORE_TEXT,
        scripts={"extract": [{"payload": {"claims": [GROW]}}]},
    )
    outcome = extract_claims(second.ctx, QUESTION, second.source)
    assert outcome.reused is False
    assert len(second.supervisor.requests) == 1
    assert store.lookup(
        sha256=second.source.sha256, prompt_hash=prompt_hash, model="pooled-model"
    ) is not None


def test_a_record_whose_claim_does_not_quote_the_snapshot_is_a_miss(tmp_path: Path) -> None:
    """A hand-edited record is not reused: every quote is re-proved first."""
    rig = _rig(
        tmp_path,
        text=STORE_TEXT,
        scripts={"extract": [{"payload": {"claims": [GROW]}}]},
    )
    extract_claims(rig.ctx, QUESTION, rig.source)
    store = ExtractionStore(tmp_path / "ledger")
    prompt_hash = extraction_prompt_hash(QUESTION, rig.source)
    path = store.path_for(key_digest(rig.source.sha256, prompt_hash, "pooled-model"))
    record = ExtractionRecord.model_validate_json(path.read_text(encoding="utf-8"))
    edited = record.model_copy(
        update={
            "claims": (
                record.claims[0].model_copy(update={"quote_offset": record.claims[0].quote_offset + 1}),
            )
        }
    )
    write_atomic(path, edited.model_dump_json().encode("utf-8"))

    second = _rig(
        tmp_path,
        text=STORE_TEXT,
        scripts={"extract": [{"payload": {"claims": [GROW]}}]},
    )
    outcome = extract_claims(second.ctx, QUESTION, second.source)
    assert outcome.reused is False
    assert len(second.supervisor.requests) == 1
    repaired = ExtractionRecord.model_validate_json(path.read_text(encoding="utf-8"))
    assert repaired.claims[0].quote_offset == record.claims[0].quote_offset


# ---------------------------------------------------------------------------
# The request itself: temperature and the coverage floor
# ---------------------------------------------------------------------------


def test_extraction_asks_for_temperature_zero(tmp_path: Path) -> None:
    rig = _rig(tmp_path, scripts={"extract": [{"payload": {"claims": [GOOD]}}]})
    extract_claims(rig.ctx, QUESTION, rig.source)
    assert rig.supervisor.requests[0].temperature == 0.0


def test_a_long_zero_claim_extraction_retries_once_with_the_stricter_prompt(
    tmp_path: Path,
) -> None:
    rig = _rig(
        tmp_path,
        text=LONG_TEXT,
        scripts={
            "extract": [
                {"payload": {"claims": []}},
                {"payload": {"claims": []}},
            ]
        },
    )
    assert len(LONG_TEXT) > COVERAGE_MIN_CHARS
    outcome = extract_claims(rig.ctx, QUESTION, rig.source)
    assert outcome.attempts == 2
    assert outcome.retried is True
    assert outcome.kept == 0
    prompts = [" ".join(prompt.split()) for prompt in rig.supervisor.prompts_for("extract")]
    assert len(prompts) == 2
    assert "Return at least one claim if the text states any factual sentence" in prompts[1]
    assert "quote it exactly" in prompts[1]
    assert [audit.attempt for audit in rig.ledger.audits()] == [1, 2]
    assert "extraction.retried" in [event.kind for event in rig.trace.read(rig.run_id)]


def test_a_short_zero_claim_extraction_does_not_retry(tmp_path: Path) -> None:
    rig = _rig(tmp_path, text=SHORT_TEXT, scripts={"extract": [{"payload": {"claims": []}}]})
    assert len(SHORT_TEXT) <= COVERAGE_MIN_CHARS
    outcome = extract_claims(rig.ctx, QUESTION, rig.source)
    assert outcome.attempts == 1
    assert outcome.retried is False
    assert len(rig.supervisor.requests) == 1
    assert "extraction.retried" not in [event.kind for event in rig.trace.read(rig.run_id)]


# ---------------------------------------------------------------------------
# Reuse end to end, at the extractor level
# ---------------------------------------------------------------------------


def test_a_second_extraction_reuses_the_record_with_its_provenance(tmp_path: Path) -> None:
    first = _rig(tmp_path, scripts={"extract": [{"payload": {"claims": [GOOD]}}]})
    fresh = extract_claims(first.ctx, QUESTION, first.source)
    second = _rig(tmp_path, scripts={"extract": [{"payload": {"claims": []}}]})
    reused = extract_claims(second.ctx, QUESTION, second.source)

    assert fresh.reused is False
    assert reused.reused is True
    assert second.supervisor.requests == []
    assert reused.extracted_at == fresh.extracted_at
    assert reused.extracted_by == fresh.extracted_by
    claim = second.ledger.claims()[0]
    assert claim.reused is True
    assert claim.extracted_at == fresh.extracted_at
    assert "claims.reused" in [event.kind for event in second.trace.read(second.run_id)]


def test_reuse_is_a_miss_for_a_different_model(tmp_path: Path) -> None:
    first = _rig(tmp_path, scripts={"extract": [{"payload": {"claims": [GOOD]}}]})
    extract_claims(first.ctx, QUESTION, first.source)

    other = first.settings.model_copy(
        update={
            "roles": {
                **{role: list(links) for role, links in first.settings.roles.items()},
                "extract": [
                    link.model_copy(update={"model": "another-model"})
                    for link in first.settings.role_chain("extract")
                ],
            }
        }
    )
    second = _rig(
        tmp_path,
        scripts={"extract": [{"payload": {"claims": [GOOD]}}]},
        settings=other,
    )
    outcome = extract_claims(second.ctx, QUESTION, second.source)
    assert outcome.reused is False
    assert len(second.supervisor.requests) == 1
    assert outcome.extracted_by == "another-model"


def test_an_earlier_policy_version_is_a_miss(tmp_path: Path) -> None:
    rig = _rig(
        tmp_path,
        text=STORE_TEXT,
        scripts={"extract": [{"payload": {"claims": [GROW]}}]},
    )
    extract_claims(rig.ctx, QUESTION, rig.source)
    store = ExtractionStore(tmp_path / "ledger")
    prompt_hash = extraction_prompt_hash(QUESTION, rig.source)
    path = store.path_for(key_digest(rig.source.sha256, prompt_hash, "pooled-model"))
    record = ExtractionRecord.model_validate_json(path.read_text(encoding="utf-8"))
    old = record.model_copy(
        update={"schema_version": SCHEMA_VERSION - 1, "extractor_version": "mas-extract-v0"}
    )
    write_atomic(path, old.model_dump_json().encode("utf-8"))
    assert (
        store.lookup(sha256=rig.source.sha256, prompt_hash=prompt_hash, model="pooled-model")
        is None
    )
    assert EXTRACTOR_POLICY != "mas-extract-v0"


def test_the_run_summary_counts_reused_and_extracted_separately(tmp_path: Path) -> None:
    first = _rig(tmp_path, scripts={"extract": [{"payload": {"claims": [GOOD]}}]})
    extract_claims(first.ctx, QUESTION, first.source)
    second = _rig(tmp_path, scripts={})
    extract_claims(second.ctx, QUESTION, second.source)
    assert (first.ledger.summary().extraction_runs, second.ledger.summary().extraction_runs) == (1, 1)
    assert second.ledger.audits()[0].reused is True
