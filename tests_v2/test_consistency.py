"""Cross-claim consistency: the signature parser, the detector and the writer guard.

The evals run the same code end to end; these tests pin the small decisions one
at a time, including the pairs that must *not* conflict. A detector that fires
on every pair of numbers is worse than no detector, so the negative cases are
half of this file.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from mas.agents.writer import (
    Answer,
    ConflictOutcome,
    conflict_retry_message,
    finalise_answer,
    settle_conflicts,
    writer_prompt,
)
from mas.contracts import new_claim_id, new_source_id
from mas.ledger.models import (
    AmbiguityVerdict,
    Claim,
    ConflictRecord,
    ConflictValue,
)
from mas.runtime.consistency import (
    MAX_AMBIGUITY_CALLS,
    detect_conflicts,
    parse_signature,
)
from mas.runtime.state import RunState

SHA = "a" * 64


def claim(text: str, *, source: str | None = None, quote: str | None = None) -> Claim:
    return Claim(
        claim_id=new_claim_id(),
        run_id="run_test",
        source_id=source or new_source_id(),
        source_sha256=SHA,
        text=text,
        quote=quote or text[:40],
        quote_offset=0,
        extracted_by="test",
    )


def conflict_for(claims: Sequence[Claim], **kwargs: Any) -> ConflictRecord:
    records = detect_conflicts(claims, **kwargs)
    assert len(records) == 1, records
    return records[0]


# ---------------------------------------------------------------------------
# The parser
# ---------------------------------------------------------------------------


def test_percentage_share_subject_metric_and_period() -> None:
    signature = parse_signature(
        "In 2Q24, battery electric vehicle sales accounted for 7.1% of the "
        "U.S. light-duty vehicle market."
    )
    assert signature is not None
    assert signature.metric == "share"
    assert signature.unit == "percent"
    assert signature.value == 7.1
    assert signature.period == "q2:2024"
    assert signature.scope == ("market", "sale")


def test_currency_with_a_magnitude_is_scaled() -> None:
    signature = parse_signature("Acme reported revenue of $4.2 billion in 2021.")
    assert signature is not None
    assert (signature.unit, signature.value, signature.scale) == ("currency", 4.2, 10**9)
    assert signature.subject == "acme revenue"
    assert signature.period == "2021"


def test_counts_keep_their_noun() -> None:
    signature = parse_signature("Acme employed 18,000 people in 2021.")
    assert signature is not None
    assert signature.unit == "count"
    assert signature.value == 18_000
    assert signature.metric == "count:people"


@pytest.mark.parametrize(
    "text",
    [
        "The share was 7.1% in Q2 2024.",
        "The share was 7.1% in the second quarter of 2024.",
        "The share was 7.1% in 2Q24.",
        "The share was 7.1% in 2024 Q2.",
    ],
)
def test_quarter_forms_normalise_to_one_period(text: str) -> None:
    signature = parse_signature(text)
    assert signature is not None
    assert signature.period == "q2:2024"


def test_a_bare_quarter_is_not_the_same_as_a_quarter_with_a_year() -> None:
    bare = parse_signature("The share was 7.1% in Q2.")
    dated = parse_signature("The share was 7.1% in Q2 2024.")
    assert bare is not None and dated is not None
    assert bare.period == "q2:?"
    assert dated.period == "q2:2024"


def test_a_fall_is_a_negative_change() -> None:
    signature = parse_signature("Acme's revenue fell 8% in 2021.")
    assert signature is not None
    assert signature.metric == "change"
    assert signature.value == -8


def test_a_year_alone_is_not_a_value() -> None:
    assert parse_signature("Acme was founded in 2010.") is None


def test_bare_number_without_a_unit_has_no_signature() -> None:
    assert parse_signature("The filing put the figure at 7.1 in 2021.") is None


def test_a_pronoun_subject_is_incomplete() -> None:
    assert parse_signature("It was 7.1% in 2021.") is None


def test_no_period_means_no_signature() -> None:
    assert parse_signature("The share of battery electric vehicles was 7.1%.") is None


# ---------------------------------------------------------------------------
# The detector
# ---------------------------------------------------------------------------


def test_equivalent_scales_do_not_conflict() -> None:
    claims = [
        claim("Acme reported revenue of $4.2 billion in 2021."),
        claim("Acme reported revenue of 4,200 million dollars in 2021."),
    ]
    assert detect_conflicts(claims) == []


def test_a_magnitude_difference_beyond_tolerance_conflicts() -> None:
    claims = [
        claim("Acme reported revenue of $4.2 billion in 2021."),
        claim("Acme reported revenue of $4.4 billion in 2021."),
    ]
    record = conflict_for(claims)
    assert record.kind == "value_mismatch"
    assert [value.display for value in record.values] == ["$4.2 billion", "$4.4 billion"]
    assert record.relative_difference == pytest.approx(0.2 / 4.4, rel=1e-3)


def test_different_periods_do_not_conflict() -> None:
    claims = [
        claim("Acme reported revenue of $4.2 billion in 2021."),
        claim("Acme reported revenue of $4.4 billion in 2022."),
    ]
    assert detect_conflicts(claims) == []


def test_different_metrics_do_not_conflict() -> None:
    claims = [
        claim("Acme reported revenue of $4.2 billion in 2021."),
        claim("Acme reported profit of $4.4 billion in 2021."),
    ]
    assert detect_conflicts(claims) == []


def test_different_units_do_not_conflict() -> None:
    claims = [
        claim("Acme reported revenue of $4.2 billion in 2021."),
        claim("Acme's revenue rose 12% in 2021."),
    ]
    assert detect_conflicts(claims) == []


def test_an_incomplete_signature_never_joins_a_group() -> None:
    claims = [
        claim("Battery electric vehicle share of the U.S. light-duty vehicle market was 7.1% in 2Q24."),
        claim("The share of battery electric vehicle sales in the U.S. light-duty vehicle market reached 7.4%."),
    ]
    assert detect_conflicts(claims) == []


def test_the_real_defect_is_caught() -> None:
    claims = [
        claim(
            "In 2Q24, battery electric vehicle sales accounted for 7.1% of the "
            "U.S. light-duty vehicle market."
        ),
        claim(
            "The share of battery electric vehicle sales in the U.S. light-duty vehicle "
            "market grew from 7.4% in the second quarter of 2024 to 8.9% in the third "
            "quarter of 2024."
        ),
    ]
    record = conflict_for(claims)
    assert record.period == "q2:2024"
    assert record.kind == "value_mismatch"
    assert {value.display for value in record.values} == {"7.1%", "7.4%"}
    assert len(record.sources) == 2


def test_scope_difference_calls_the_model_once_and_keeps_the_conflict() -> None:
    calls: list[tuple[int, tuple[str, ...]]] = []

    def label(members: Sequence[Any], index: Any) -> AmbiguityVerdict:
        calls.append((len(members), tuple(sorted({m.subject for m in members}))))
        return AmbiguityVerdict(
            label="same_quantity", reason="the same share measured two ways"
        )

    claims = [
        claim("Battery electric vehicle share of the U.S. light-duty vehicle market was 7.1% in 2Q24."),
        claim("Battery electric vehicle share of U.S. light-duty vehicle sales was 7.4% in 2Q24."),
    ]
    record = conflict_for(claims, label=label)
    assert calls and len(calls) == 1
    assert record.kind == "cross_measure"
    assert record.ambiguity is not None
    assert record.ambiguity.label == "same_quantity"


def test_a_label_of_different_measure_is_not_a_conflict() -> None:
    claims = [
        claim("Battery electric vehicle share of the U.S. light-duty vehicle market was 7.1% in 2Q24."),
        claim("Battery electric vehicle share of U.S. light-duty vehicle sales was 7.4% in 2Q24."),
    ]
    records = detect_conflicts(
        claims,
        label=lambda members, index: AmbiguityVerdict(
            label="different_measure", reason="share of market against share of sales"
        ),
    )
    assert records == []


def test_a_failed_label_degrades_to_same_quantity_with_the_reason() -> None:
    def label(members: Sequence[Any], index: Any) -> AmbiguityVerdict:
        raise RuntimeError("provider said no")

    claims = [
        claim("Battery electric vehicle share of the U.S. light-duty vehicle market was 7.1% in 2Q24."),
        claim("Battery electric vehicle share of U.S. light-duty vehicle sales was 7.4% in 2Q24."),
    ]
    record = conflict_for(claims, label=label)
    assert record.ambiguity is not None
    assert record.ambiguity.label == "same_quantity"
    assert record.ambiguity.method == "fallback"
    assert "provider said no" in record.ambiguity.reason


def test_ambiguity_calls_are_capped() -> None:
    calls = 0

    def label(members: Sequence[Any], index: Any) -> AmbiguityVerdict:
        nonlocal calls
        calls += 1
        return AmbiguityVerdict(label="same_quantity", reason="same thing")

    claims = []
    for index in range(MAX_AMBIGUITY_CALLS + 2):
        year = 2000 + index
        claims.append(
            claim(f"Battery electric vehicle share of the U.S. light-duty vehicle market was 7.1% in {year}.")
        )
        claims.append(
            claim(f"Battery electric vehicle share of U.S. light-duty vehicle sales was 7.4% in {year}.")
        )
    records = detect_conflicts(claims, label=label)
    assert len(records) == MAX_AMBIGUITY_CALLS + 2
    assert calls == MAX_AMBIGUITY_CALLS
    assert records[-1].ambiguity is not None
    assert records[-1].ambiguity.method == "fallback"
    assert "budget" in records[-1].ambiguity.reason


def test_the_record_has_no_winner_field() -> None:
    assert "winner" not in ConflictValue.model_fields
    assert "winner" not in ConflictRecord.model_fields


def test_the_conflict_record_lands_in_the_state_and_round_trips() -> None:
    record = conflict_for(
        [
            claim("Acme reported revenue of $4.2 billion in 2021."),
            claim("Acme reported revenue of $4.4 billion in 2021."),
        ]
    )
    state = RunState.new("how much?", run_id="run_test")
    state.conflicts = [record]
    state.conflicted = True
    state.outcome = "succeeded (conflicted)"
    restored = RunState.model_validate_json(state.model_dump_json())
    assert restored.conflicts == [record]
    assert restored.outcome == "succeeded (conflicted)"


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------

ACME = claim("Acme reported revenue of $4.2 billion in 2021.")
OTHER = claim("Acme reported revenue of $4.4 billion in 2021.")


def acme_conflict() -> ConflictRecord:
    return conflict_for([ACME, OTHER])


def test_without_conflicts_the_prompt_is_unchanged() -> None:
    system, user = writer_prompt("How did Acme do?", [ACME], [])
    assert "Sources disagree" not in user
    assert "Cross-source disagreements" not in system
    assert user.endswith("It must end with a citation on every factual sentence.")
    assert "1." in system and "5." in system
    assert "6." not in system


def test_with_conflicts_the_prompt_names_both_values_and_sources() -> None:
    record = acme_conflict()
    system, user = writer_prompt("How did Acme do?", [ACME, OTHER], [], conflicts=[record])
    assert "Sources disagree about these quantities" in user
    assert "4.2" in user and "4.4" in user
    assert record.values[0].source_id in user
    assert record.values[1].source_id in user
    assert "Cross-source disagreements" in system
    assert "Never average" in system


def test_settle_conflicts_presented() -> None:
    record = acme_conflict()
    answer = finalise_answer(f"Acme reported $4.2 billion [{ACME.claim_id}] and $4.4 billion [{OTHER.claim_id}].", [ACME, OTHER])
    settled, outcomes, partial = settle_conflicts(answer, [ACME, OTHER], [record])
    assert partial == []
    assert outcomes[0].handling == "presented"
    assert settled.cited_claim_ids == [ACME.claim_id, OTHER.claim_id]


def test_settle_conflicts_omitted() -> None:
    record = acme_conflict()
    answer = finalise_answer("The sources disagree about the revenue figure.", [ACME, OTHER])
    settled, outcomes, partial = settle_conflicts(answer, [ACME, OTHER], [record])
    assert partial == []
    assert outcomes[0].handling == "omitted"
    assert settled.text == answer.text


def test_settle_conflicts_strips_a_one_sided_citation() -> None:
    record = acme_conflict()
    answer = finalise_answer(f"Acme reported $4.2 billion [{ACME.claim_id}].", [ACME, OTHER])
    assert answer.cited_claim_ids == [ACME.claim_id]
    settled, outcomes, partial = settle_conflicts(answer, [ACME, OTHER], [record])
    assert partial == [record]
    assert outcomes[0].handling == "violated"
    assert settled.cited_claim_ids == []
    assert f"[{ACME.claim_id}]" not in settled.text


def test_the_retry_message_names_the_group_and_forbids_picking_one() -> None:
    record = acme_conflict()
    message = conflict_retry_message([record])
    assert record.group_id in message
    assert "either name both values and both sources" in message
    assert "Do not average" in message


def test_the_outcome_carries_the_values_and_sources() -> None:
    outcome = ConflictOutcome(
        group_id="g_1",
        kind="value_mismatch",
        claim_ids=[ACME.claim_id, OTHER.claim_id],
        values=["$4.2 billion", "$4.4 billion"],
        source_ids=[ACME.source_id, OTHER.source_id],
        handling="omitted",
    )
    assert outcome.handling == "omitted"


def test_an_answer_with_no_conflict_has_no_outcomes() -> None:
    answer = finalise_answer(f"Acme reported $4.2 billion [{ACME.claim_id}].", [ACME])
    settled, outcomes, partial = settle_conflicts(answer, [ACME], [])
    assert (settled, outcomes, partial) == (answer, [], [])
    assert isinstance(settled, Answer)
