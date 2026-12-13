"""Cross-claim consistency: the signature parser, the detector and the writer guard.

The evals run the same code end to end; these tests pin the small decisions one
at a time, including the pairs that must *not* conflict. A detector that fires
on every pair of numbers is worse than no detector, so the negative cases are
half of this file.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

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
    _MEASURE_WORDS,
    MAX_AMBIGUITY_CALLS,
    MIN_JUDGEMENT_BUDGET_S,
    PairJudgement,
    _canonical_subject,
    candidate_pairs,
    detect_conflicts,
    detect_qualitative,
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
# The subject normaliser: one quantity, two sentences
# ---------------------------------------------------------------------------

SEVEN_ONE: Final = (
    "In 2Q24, BEV sales accounted for 7.1% of the U.S. LDV market, a similar share to 2Q23."
)
"""The 7.1% claim phase 11's run captured from EIA's 2Q24 page."""

SEVEN_FOUR: Final = (
    "Battery electric vehicle shares of the U.S. LDV market grew from 7.4% in 2Q24 "
    "to 8.9% in 3Q24."
)
"""The 7.4% claim, in the shape the live run read into a separate subject.

The plural "shares" is the live shape: it reads into
``battery electric vehicle share of us light duty vehicle`` on the parent commit,
which is the subject phase 11 recorded.
"""

SEVEN_FOUR_FULL: Final = (
    "Battery electric vehicle sales grew from 7.4% of the U.S. LDV market in 2Q24 "
    "to 8.9% in 3Q24."
)
"""The same number with the denominator spelled out after it."""

BEV_SHARE: Final = "battery electric vehicle of us light duty vehicle"


@pytest.mark.parametrize("word", _MEASURE_WORDS)
def test_every_measure_word_leaves_the_subject(word: str) -> None:
    """The table is the vocabulary: every word in it is stripped from the subject."""
    assert (
        _canonical_subject(f"battery electric vehicle {word} of us light duty vehicle")
        == BEV_SHARE
    )


def test_the_live_pair_reads_into_one_subject() -> None:
    seven_one = parse_signature(SEVEN_ONE)
    seven_four = parse_signature(SEVEN_FOUR)
    assert seven_one is not None and seven_four is not None
    assert seven_one.subject == seven_four.subject == BEV_SHARE
    assert seven_one.metric == seven_four.metric == "share"
    assert seven_one.period == seven_four.period == "q2:2024"


def test_a_measure_word_that_names_a_thing_stays() -> None:
    """Dropping the word would leave a bare name, so it is kept."""
    assert _canonical_subject("Cloudflare share") == "cloudflare share"
    assert _canonical_subject("market share") == "market share"
    assert _canonical_subject("share price") == "share price"


def test_a_share_phrase_keeps_what_is_shared() -> None:
    assert _canonical_subject("the share of revenue from cloud") == "revenue from cloud"


def test_the_live_pair_is_one_conflict() -> None:
    record = conflict_for([claim(SEVEN_ONE), claim(SEVEN_FOUR)])
    assert record.subject == BEV_SHARE
    assert {value.display for value in record.values} == {"7.1%", "7.4%"}
    assert record.kind == "cross_measure"


def test_the_full_sentence_pair_is_a_value_mismatch() -> None:
    record = conflict_for([claim(SEVEN_ONE), claim(SEVEN_FOUR_FULL)])
    assert record.subject == BEV_SHARE
    assert record.kind == "value_mismatch"
    assert record.ambiguity is None


@pytest.mark.parametrize("country", ["U.S.", "US", "United States", "U.S.A."])
def test_a_country_surface_does_not_split_a_subject(country: str) -> None:
    """``U.S.``, ``US``, ``U.S.A.`` and ``United States`` name one market."""
    signature = parse_signature(
        f"Battery electric vehicle share of the {country} light-duty vehicle market "
        "was 7.4% in 2Q24."
    )
    assert signature is not None
    assert signature.subject == BEV_SHARE


@pytest.mark.parametrize(
    "surface", ["battery electric vehicle", "battery-electric vehicle", "Battery electric vehicles", "BEVs"]
)
def test_a_numerator_surface_does_not_split_a_subject(surface: str) -> None:
    """Hyphen, plural and abbreviation forms of the numerator are one subject."""
    signature = parse_signature(
        f"{surface} share of the U.S. light-duty vehicle market was 7.4% in 2Q24."
    )
    assert signature is not None
    assert signature.subject == BEV_SHARE


@pytest.mark.parametrize("marker", ["[2]", "\u00b2"])
def test_a_footnote_marker_does_not_split_a_subject(marker: str) -> None:
    signature = parse_signature(
        f"Battery electric vehicle sales accounted for 7.4%{marker} of the U.S. LDV "
        "market in 2Q24."
    )
    assert signature is not None
    assert signature.subject == BEV_SHARE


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


def test_without_conflicts_the_prompt_has_no_conflict_block() -> None:
    system, user = writer_prompt("How did Acme do?", [ACME], [])
    assert "Sources disagree" not in user
    assert "Cross-source disagreements" not in system
    assert user.endswith("It must end with a citation on every factual sentence.")
    # Phase 26 added the period and attachment rules to every write; the
    # conflict rules exist only when there is a disagreement.
    assert "1." in system and "7." in system
    assert "8." not in system
    assert "Each claim line ends with the periods its quote contains" in system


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
    assert "either name both sides (both values, or both statements)" in message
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


# ---------------------------------------------------------------------------
# Qualitative pairs: the resignation case and its negatives
# ---------------------------------------------------------------------------

RESIGNED = "Nvidia chief executive Jensen Huang has resigned from the company."
STAYED = (
    "Jensen Huang remains Nvidia's chief executive and is still in the job, "
    "the company said."
)


def qualitative_pair() -> tuple[Claim, Claim]:
    # The quote is the whole sentence: the guard refuses a quote cut mid-word.
    return claim(RESIGNED, quote=RESIGNED), claim(STAYED, quote=STAYED)


def snapshots_for(*claims: Claim) -> dict[str, str]:
    return {item.claim_id: item.text + "\nMore context follows." for item in claims}


def test_a_resignation_and_a_still_in_the_job_claim_are_a_candidate_pair() -> None:
    first, second = qualitative_pair()
    pairs = candidate_pairs([first, second])
    assert len(pairs) == 1
    assert pairs[0].claim_ids == (first.claim_id, second.claim_id)
    assert pairs[0].score >= 0.6
    assert {"nvidia", "jensen", "huang"} <= set(pairs[0].shared)
    assert pairs[0].period == ""


def test_claims_that_share_only_the_company_are_not_paired() -> None:
    pairs = candidate_pairs(
        [
            claim("Acme hired 400 engineers in 2024."),
            claim("Acme opened an office in Berlin in 2024."),
        ]
    )
    assert pairs == []


def test_the_same_source_is_never_paired_with_itself() -> None:
    source = new_source_id()
    pairs = candidate_pairs(
        [
            claim(RESIGNED, source=source),
            claim(STAYED, source=source),
        ]
    )
    assert pairs == []


def test_a_difference_that_is_only_the_number_is_not_a_qualitative_pair() -> None:
    pairs = candidate_pairs(
        [
            claim("Acme hired 400 engineers in 2024."),
            claim("Acme hired 500 engineers in 2024."),
        ]
    )
    assert pairs == []


def test_a_pair_with_a_period_on_one_side_only_is_not_compared() -> None:
    pairs = candidate_pairs(
        [
            claim("Nvidia chief executive Jensen Huang resigned from the company in 2024."),
            claim("Jensen Huang remains Nvidia's chief executive and is still in the job."),
        ]
    )
    assert pairs == []


def test_overlapping_periods_are_compatible() -> None:
    pairs = candidate_pairs(
        [
            claim("Acme reported revenue of $4.2 billion in 2021."),
            claim("Acme reported revenue of $4.4 billion in 4Q21."),
        ]
    )
    assert len(pairs) == 1


def test_pairs_are_capped_ordered_and_deterministic() -> None:
    cities = ["Berlin", "Munich", "Hamburg", "Cologne", "Stuttgart", "Dresden", "Leipzig", "Bremen"]
    claims = [claim(f"Acme hired engineers in {city}.") for city in cities]
    first = candidate_pairs(claims)
    second = candidate_pairs(claims)
    assert len(first) == 24
    assert first.leftover == 4
    assert [pair.pair_id for pair in first] == [pair.pair_id for pair in second]
    scores = [pair.score for pair in first]
    assert scores == sorted(scores, reverse=True)


def test_a_smaller_cap_counts_the_leftovers() -> None:
    claims = [claim(f"Acme hired engineers in {city}.") for city in ("Berlin", "Munich", "Hamburg", "Bremen")]
    pairs = candidate_pairs(claims, max_pairs=2)
    assert len(pairs) == 2
    assert pairs.leftover == 4


# ---------------------------------------------------------------------------
# Qualitative judgment and its guards
# ---------------------------------------------------------------------------


def contradicting_judge(quote_a: str | None = None, quote_b: str | None = None) -> Any:
    def judge(pairs: Sequence[Any], index: Any) -> list[PairJudgement]:
        del index
        return [
            PairJudgement(
                pair_id=pairs[0].pair_id,
                verdict="contradicts",
                reason="one says he left; the other says he is still in the job",
                quote_a=quote_a if quote_a is not None else pairs[0].claim_a.quote,
                quote_b=quote_b if quote_b is not None else pairs[0].claim_b.quote,
            )
        ]

    return judge


def test_a_contradiction_keeps_both_quotes_at_real_offsets() -> None:
    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=contradicting_judge(),
        snapshots=snapshots_for(first, second),
    )
    assert result.report.status == "judged"
    assert result.report.contradictions == 1
    record = result.conflicts[0]
    assert record.kind == "qualitative_contradiction"
    assert record.judgement is not None
    assert record.judgement.offset_a == first.text.index(RESIGNED)
    assert record.judgement.offset_b == 0
    assert record.claim_ids == [first.claim_id, second.claim_id]
    assert "winner" not in type(record).model_fields


def test_a_fabricated_quote_downgrades_the_verdict() -> None:
    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=contradicting_judge(quote_a="this sentence never appears in the page"),
        snapshots=snapshots_for(first, second),
    )
    verdict = result.report.judgements[0]
    assert verdict.label == "unrelated"
    assert verdict.method == "guard:quote_not_found"
    assert verdict.offset_a is None
    assert result.conflicts == ()


def test_a_quote_that_ends_mid_word_is_not_a_quote() -> None:
    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=contradicting_judge(quote_a=RESIGNED[:25]),
        snapshots=snapshots_for(first, second),
    )
    assert result.report.judgements[0].method == "guard:quote_not_found"


def test_a_missing_snapshot_cannot_support_a_contradiction() -> None:
    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=contradicting_judge(),
        snapshots={first.claim_id: first.text},
    )
    assert result.report.judgements[0].method == "guard:quote_not_found"
    assert result.conflicts == ()


def test_a_failed_judge_is_recorded_and_invents_nothing() -> None:
    def judge(pairs: Sequence[Any], index: Any) -> list[PairJudgement]:
        raise RuntimeError("the provider refused")

    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second], judge=judge, snapshots=snapshots_for(first, second)
    )
    assert result.report.status == "judgement_failed"
    assert "provider refused" in result.report.reason
    assert result.conflicts == ()
    assert result.report.candidates == 1
    assert result.report.judged == 0


def test_below_the_budget_floor_the_judgment_is_skipped_without_a_call() -> None:
    calls = 0

    def judge(pairs: Sequence[Any], index: Any) -> list[PairJudgement]:
        nonlocal calls
        calls += 1
        return []

    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=judge,
        snapshots=snapshots_for(first, second),
        remaining_s=MIN_JUDGEMENT_BUDGET_S - 1,
    )
    assert result.report.status == "skipped: budget"
    assert calls == 0
    assert result.report.candidates == 1


def test_an_unanswered_pair_is_recorded_as_invalid_output() -> None:
    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=lambda pairs, index: [],
        snapshots=snapshots_for(first, second),
    )
    verdict = result.report.judgements[0]
    assert verdict.label == "unrelated"
    assert verdict.method == "guard:invalid_output"
    assert result.conflicts == ()


def test_a_consistent_pair_is_not_a_conflict() -> None:
    first, second = qualitative_pair()

    def judge(pairs: Sequence[Any], index: Any) -> list[PairJudgement]:
        return [
            PairJudgement(
                pair_id=pairs[0].pair_id,
                verdict="consistent",
                reason="the two statements describe different moments",
            )
        ]

    result = detect_qualitative(
        [first, second], judge=judge, snapshots=snapshots_for(first, second)
    )
    assert result.report.status == "judged"
    assert result.report.judgements[0].label == "consistent"
    assert result.conflicts == ()


def test_the_report_round_trips_in_the_run_state() -> None:
    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=contradicting_judge(),
        snapshots=snapshots_for(first, second),
    )
    state = RunState.new("did he resign?", run_id="run_test")
    state.qualitative = result.report
    state.conflicts = list(result.conflicts)
    restored = RunState.model_validate_json(state.model_dump_json())
    assert restored.qualitative == result.report
    assert restored.conflicts == list(result.conflicts)
    assert restored.qualitative is not None
    assert restored.qualitative.contradictions == 1


# ---------------------------------------------------------------------------
# The writer, for a qualitative group
# ---------------------------------------------------------------------------


def qualitative_conflict() -> tuple[ConflictRecord, Claim, Claim]:
    first, second = qualitative_pair()
    result = detect_qualitative(
        [first, second],
        judge=contradicting_judge(),
        snapshots=snapshots_for(first, second),
    )
    return result.conflicts[0], first, second


def test_the_qualitative_section_names_statements_not_values() -> None:
    record, first, second = qualitative_conflict()
    system, user = writer_prompt(
        "Did he resign?", [first, second], [], conflicts=[record]
    )
    assert "Sources disagree about these claims" in user
    assert "two supported statements" in user
    assert "cannot both be true" in user
    assert RESIGNED in user and STAYED in user
    assert "Cross-source disagreements" in system


def test_settle_conflicts_applies_to_a_qualitative_group() -> None:
    record, first, second = qualitative_conflict()
    presented = finalise_answer(
        f"The CEO resigned [{first.claim_id}], a second source says otherwise [{second.claim_id}].",
        [first, second],
    )
    settled, outcomes, partial = settle_conflicts(presented, [first, second], [record])
    assert partial == []
    assert outcomes[0].handling == "presented"
    assert settled.cited_claim_ids == [first.claim_id, second.claim_id]

    one_sided = finalise_answer(f"The CEO resigned [{first.claim_id}].", [first, second])
    settled, outcomes, partial = settle_conflicts(one_sided, [first, second], [record])
    assert partial == [record]
    assert outcomes[0].handling == "violated"
    assert settled.cited_claim_ids == []
