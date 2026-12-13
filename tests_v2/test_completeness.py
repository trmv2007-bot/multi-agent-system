"""Answer completeness: sentence classes, corroboration, conclusions, the line.

The evals prove the same properties end to end; these tests pin the pure
functions, so a failure says which rule broke instead of which run changed.
"""

from __future__ import annotations

from mas.agents.writer import SentenceRecord, finalise_answer
from mas.contracts import derived_claim_id
from mas.ledger.models import Claim, ConflictRecord, ConflictValue
from mas.runtime.breadth import BreadthTarget, select_breadth_targets, target_outcomes
from mas.runtime.completeness import (
    assess_corroboration,
    complete_answer,
    conclusion_of,
    find_period_flags,
    find_quantity_flags,
    period_line,
    quantity_line,
    single_source_line,
    unresolved_groups,
    unresolved_line,
)
from mas.runtime.periods import clause_spans, period_tokens

SOURCE_A = "s_01M90RM4WMNRYCF223PDCRZDGA"
SOURCE_B = "s_01M90RM4WMNRYCF223PDCRZDGB"

SHARE_A = (
    "Battery electric vehicle sales accounted for 7.1% of the U.S. light-duty vehicle "
    "market in 2Q24."
)
SHARE_B = (
    "The share of battery electric vehicle sales in the U.S. light-duty vehicle market "
    "was 7.4% in 2Q24."
)


def _claim(text: str, source_id: str = SOURCE_A, claim_id: str | None = None) -> Claim:
    return Claim(
        claim_id=claim_id or derived_claim_id(source_id, text),
        run_id="run_01M90RM4WMNRYCF223PDCRZDKG",
        source_id=source_id,
        source_sha256="a" * 64,
        text=text,
        quote=text,
        quote_offset=0,
        extracted_by="test",
    )


def _conflict(first: Claim, second: Claim) -> ConflictRecord:
    return ConflictRecord(
        group_id="g_test",
        kind="value_mismatch",
        subject="battery electric vehicle of us light duty vehicle",
        subject_label="battery electric vehicle sales of the U.S. light-duty vehicle market",
        metric="share",
        period="q2:2024",
        period_label="2Q24",
        unit="percent",
        values=[
            ConflictValue(
                claim_id=first.claim_id,
                source_id=first.source_id,
                value=7.1,
                display="7.1%",
                text=first.text,
            ),
            ConflictValue(
                claim_id=second.claim_id,
                source_id=second.source_id,
                value=7.4,
                display="7.4%",
                text=second.text,
            ),
        ],
        relative_difference=0.0405,
    )


def test_every_sentence_carries_its_class_index_and_hash() -> None:
    claim = _claim("Acme grew 12% in 2021.")
    answer = finalise_answer(
        f"Acme grew 12% in 2021. [{claim.claim_id}] The figure is annual. It is provisional.",
        [claim],
    )
    assert [item.sentence_class for item in answer.sentences] == [
        "cited",
        "uncited",
        "uncited",
    ]
    assert [item.index for item in answer.sentences] == [1, 2, 3]
    assert answer.uncited_sentences == 2
    for sentence in answer.sentences:
        assert isinstance(sentence, SentenceRecord)
        assert len(sentence.text_sha256) == 64
    assert answer.sentences[0].markers == [claim.claim_id]
    assert answer.sentences[1].markers == []
    assert answer.sentences[0].text_sha256 != answer.sentences[1].text_sha256


def test_the_hash_ignores_the_marker_so_the_same_words_keep_their_identity() -> None:
    claim = _claim("Acme grew 12% in 2021.")
    first = finalise_answer(f"Acme grew 12% in 2021. [{claim.claim_id}]", [claim])
    second = finalise_answer(f"Acme grew 12% in 2021. [{claim.claim_id}]", [claim])
    assert first.sentences[0].text_sha256 == second.sentences[0].text_sha256


def test_a_sentence_citing_a_conflict_claim_is_classified_conflict() -> None:
    first = _claim("Acme grew 12% in 2021.")
    second = _claim("Acme grew 9% in 2021.", SOURCE_B)
    draft = f"Acme grew 12% in 2021. [{first.claim_id}] Acme grew 9% in 2021. [{second.claim_id}]"
    answer = finalise_answer(
        draft,
        [first, second],
        conflict_claims={first.claim_id, second.claim_id},
    )
    assert [item.sentence_class for item in answer.sentences] == ["conflict", "conflict"]
    assert answer.sentences[0].markers == [first.claim_id]
    assert answer.sentences[1].markers == [second.claim_id]


def test_an_abbreviation_does_not_split_a_sentence() -> None:
    claim = _claim("Acme grew 12% in 2021.")
    answer = finalise_answer(
        "The share of the U.S. light-duty market was 7.1% in 2Q24. "
        f"Acme grew 12% in 2021. [{claim.claim_id}]",
        [claim],
    )
    assert [item.sentence_class for item in answer.sentences] == ["uncited", "cited"]


def test_a_cited_sentence_with_an_abbreviation_stays_one_cited_sentence() -> None:
    claim = _claim("Acme grew 12% in 2021.")
    answer = finalise_answer(f"Acme's U.S. revenue grew 12% in 2021. [{claim.claim_id}]", [claim])
    assert len(answer.sentences) == 1
    assert answer.sentences[0].sentence_class == "cited"
    assert answer.uncited_sentences == 0


def test_corroboration_is_decided_from_the_supported_set_not_from_effort() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_A, SOURCE_B)
    assessed = assess_corroboration([first, second])
    assert assessed[first.claim_id] == "corroborated"
    assert assessed[second.claim_id] == "corroborated"

    alone = assess_corroboration([first])
    assert alone[first.claim_id] == "single_source"


def test_a_conflict_is_not_corroboration() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    assessed = assess_corroboration([first, second], [_conflict(first, second)])
    assert assessed == {first.claim_id: "conflict", second.claim_id: "conflict"}


def test_two_claims_from_one_source_do_not_corroborate_each_other() -> None:
    first = _claim(SHARE_A)
    second = _claim(SHARE_A, SOURCE_A, claim_id="c_01M90RM4WMNRYCF223PDCRZDGZ")
    assessed = assess_corroboration([first, second])
    assert set(assessed.values()) == {"single_source"}


def test_a_claim_with_no_figure_is_not_assessed() -> None:
    prose = _claim("Acme's cloud business grew faster than hardware.")
    assert assess_corroboration([prose]) == {}


def test_a_single_source_figure_gets_one_line_and_only_one() -> None:
    claim = _claim(SHARE_A)
    answer = finalise_answer(f"{SHARE_A} [{claim.claim_id}]", [claim])
    completed, report = complete_answer(answer, [claim])
    assert report.single_source == [claim.claim_id]
    assert report.appended == ["One figure in this answer comes from a single source."]
    assert completed.text.endswith("One figure in this answer comes from a single source.")
    assert completed.word_count == answer.word_count
    assert completed.appended == report.appended

    twice, second_report = complete_answer(completed, [claim])
    assert second_report.appended == []
    assert twice.text == completed.text
    assert twice.text.count("comes from a single source") == 1


def test_the_line_counts_the_cited_figures_not_every_claim() -> None:
    first = _claim(SHARE_A)
    second = _claim("Acme employed 18,000 people in 2024.")
    answer = finalise_answer(
        f"{SHARE_A} [{first.claim_id}] Acme said it employed 18,000 people in 2024. "
        f"[{second.claim_id}]",
        [first, second],
    )
    completed, report = complete_answer(answer, [first, second])
    assert len(report.single_source) == 2
    assert report.appended == ["Two figures in this answer come from a single source each."]
    assert completed.text.endswith(report.appended[0])


def test_a_corroborated_answer_is_byte_identical() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_A, SOURCE_B)
    draft = f"{SHARE_A} [{first.claim_id}][{second.claim_id}]"
    answer = finalise_answer(draft, [first, second])
    completed, report = complete_answer(answer, [first, second])
    assert completed.text == answer.text
    assert report.appended == []
    assert report.single_source == []
    assert report.conclusion is None


def test_both_sides_presented_is_resolved_and_adds_nothing() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    conflict = _conflict(first, second)
    draft = (
        f"Battery electric vehicle sales accounted for 7.1% of the U.S. light-duty vehicle "
        f"market in 2Q24. [{first.claim_id}] A second source put the same share at 7.4% for "
        f"2Q24. [{second.claim_id}]"
    )
    answer = finalise_answer(
        draft, [first, second], conflict_claims={first.claim_id, second.claim_id}
    )
    completed, report = complete_answer(answer, [first, second], [conflict])
    assert report.conclusion == "resolved"
    assert report.unresolved == []
    assert report.appended == []
    assert completed.text == answer.text


def test_one_side_named_leaves_the_group_unresolved_and_says_so() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    conflict = _conflict(first, second)
    answer = finalise_answer(f"{SHARE_A} [{first.claim_id}]", [first, second])
    completed, report = complete_answer(answer, [first, second], [conflict])
    assert report.conclusion == "unresolved"
    assert [group.group_id for group in report.unresolved] == ["g_test"]
    assert report.unresolved[0].claim_ids == [first.claim_id, second.claim_id]
    assert report.unresolved[0].sides == ["7.1%", "7.4%"]
    assert len(report.appended) == 1
    assert "One disagreement is left unresolved" in report.appended[0]
    assert "7.1% vs 7.4%" in report.appended[0]
    assert "neither side is picked as correct" in report.appended[0]
    assert completed.text.endswith(report.appended[0])


def test_an_omitted_group_is_unresolved_too() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    conflict = _conflict(first, second)
    answer = finalise_answer("The sources disagree about the share.", [first, second])
    _, report = complete_answer(answer, [first, second], [conflict])
    assert report.conclusion == "unresolved"
    assert len(report.appended) == 1


def test_an_empty_answer_is_recorded_but_never_given_a_line() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    conflict = _conflict(first, second)
    answer = finalise_answer("", [first, second])
    completed, report = complete_answer(answer, [first, second], [conflict])
    assert completed.text == ""
    assert report.appended == []
    assert report.conclusion == "unresolved"


def test_both_lines_append_in_order_without_touching_the_count() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    conflict = _conflict(first, second)
    third = _claim("Acme employed 18,000 people in 2024.")
    draft = (
        f"{SHARE_A} [{first.claim_id}] Acme said it employed 18,000 people in 2024. "
        f"[{third.claim_id}]"
    )
    answer = finalise_answer(
        draft,
        [first, second, third],
        conflict_claims={first.claim_id, second.claim_id},
    )
    completed, report = complete_answer(answer, [first, second, third], [conflict])
    assert len(report.appended) == 2
    # The conflicted pair is not "single source" — it disagrees — so only the
    # standalone figure is counted, and the pair is named by the second line.
    assert report.single_source == [third.claim_id]
    assert report.appended[0].startswith("One figure in this answer")
    assert report.appended[1].startswith("One disagreement is left unresolved")
    assert completed.word_count == answer.word_count
    assert completed.text.count(report.appended[1]) == 1


def test_the_word_cap_applies_before_the_line_is_appended() -> None:
    claim = _claim(SHARE_A)
    draft = f"{SHARE_A} [{claim.claim_id}]"
    while len(draft.split()) < 40:
        draft += " So."
    answer = finalise_answer(draft, [claim], max_words=40)
    assert answer.word_count == 40
    completed, report = complete_answer(answer, [claim])
    assert len(report.appended) == 1
    assert completed.word_count == 40
    assert len(completed.text.split()) > 40


def test_conclusion_is_absent_when_no_disagreement_was_detected() -> None:
    assert conclusion_of([], []) is None
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    conflict = _conflict(first, second)
    assert conclusion_of([], [conflict]) == "resolved"


def test_the_lines_read_correctly_for_one_and_many() -> None:
    assert single_source_line(1) == "One figure in this answer comes from a single source."
    assert single_source_line(2) == "Two figures in this answer come from a single source each."
    assert single_source_line(12) == "12 figures in this answer come from a single source each."
    assert unresolved_line([]) == ""
    first, second = _claim(SHARE_A), _claim(SHARE_B, SOURCE_B)
    groups = unresolved_groups([_conflict(first, second)], [])
    line = unresolved_line(groups)
    assert line.startswith("One disagreement is left unresolved:")
    assert "battery electric vehicle sales" in line


def test_breadth_records_per_claim_corroboration() -> None:
    first, second = _claim(SHARE_A), _claim(SHARE_A, SOURCE_B)
    selection = select_breadth_targets([first])
    assert [target.claim.claim_id for target in selection.targets] == [first.claim_id]
    outcomes = target_outcomes(selection.targets, [first, second], searched=True)
    assert outcomes[0].outcome == "corroborated"
    assert outcomes[0].corroborating == [second.claim_id]
    assert outcomes[0].sources == 2

    nothing = target_outcomes(selection.targets, [first], searched=True)
    assert nothing[0].outcome == "no_new_sources"

    unreached = target_outcomes(selection.targets, [first], searched=False)
    assert unreached[0].outcome == "not_reached"


def test_breadth_reports_not_reached_when_the_pass_never_searched() -> None:
    claim = _claim(SHARE_A)
    target = BreadthTarget(claim=claim, signature=None, reason="strong_single_source")
    assert target_outcomes([target], [claim], searched=False)[0].outcome == "not_reached"


def _claim_with_quote(text: str, quote: str, source_id: str = SOURCE_A) -> Claim:
    return Claim(
        claim_id=derived_claim_id(source_id, text),
        run_id="run_01M90RM4WMNRYCF223PDCRZDKG",
        source_id=source_id,
        source_sha256="a" * 64,
        text=text,
        quote=quote,
        quote_offset=0,
        extracted_by="test",
    )


def test_period_tokens_normalise_the_forms_the_sources_use() -> None:
    assert period_tokens("December 2024") == {"2024-12"}
    assert period_tokens("December 9, 2026") == {"2026-12-09"}
    assert period_tokens("9 December 2026") == {"2026-12-09"}
    assert period_tokens("2026-12-09") == {"2026-12-09"}
    assert period_tokens("Q1 2024") == {"2024-Q1"}
    assert period_tokens("1Q24") == {"2024-Q1"}
    assert period_tokens("the second quarter of 2024") == {"2024-Q2"}
    assert period_tokens("the fourth quarter of fiscal 2024") == {"2024-Q4"}
    assert period_tokens("4 to 4-1/4 percent") == set()


def test_a_clause_split_keeps_a_marker_with_the_clause_it_supports() -> None:
    text = (
        "Japan's nominal GDP in 2024 was $4.03 trillion [c_a] and reached a "
        "record high of 597 trillion yen [c_b]."
    )
    clauses = [text[start:end] for start, end in clause_spans(text)]
    assert len(clauses) == 2
    assert "[c_a]" in clauses[0]
    assert "[c_b]" in clauses[1]


def test_a_dated_sentence_does_not_date_an_undated_claim() -> None:
    first = _claim_with_quote(
        "Japan's nominal GDP in 2024 was $4.03 trillion.",
        "2024\n\n$4.03T\n\n-4.4%",
    )
    second = _claim_with_quote(
        "Japan's nominal GDP increased to a record high level of 597 trillion yen.",
        """Nominal GDP increased to a record high level of 597 trillion yen
(P1, Fig 1).""",
        SOURCE_B,
    )
    answer = finalise_answer(
        f"Japan's nominal GDP in 2024 was $4.03 trillion [{first.claim_id}] and "
        f"reached a record high of 597 trillion yen [{second.claim_id}].",
        [first, second],
    )
    flags = find_period_flags(answer, [first, second])
    assert len(flags) == 1
    assert flags[0].claim_id == second.claim_id
    assert flags[0].kind == "sentence_period_unclaimed"
    assert flags[0].periods == ["2024"]

    completed, report = complete_answer(answer, [first, second])
    assert report.period_flags == flags
    assert report.appended == [
        "One figure in this answer comes from a single source.",
        "One cited claim carries a period that its quote does not contain.",
    ]
    assert completed.text.endswith(report.appended[-1])
    twice, second_report = complete_answer(completed, [first, second])
    assert second_report.appended == []
    assert twice.text == completed.text


def test_a_claim_period_absent_from_its_quote_is_flagged() -> None:
    first = _claim_with_quote(
        "The Federal Open Market Committee decided to lower the target range for the "
        "federal funds rate by 1/4 percentage point to 4-1/4 to 4-1/2 percent at its "
        "December 2024 meeting.",
        "the Committee decided to lower the target range for the federal funds rate by "
        "1/4 percentage point to 4-1/4 to 4-1/2 percent.",
    )
    second = _claim_with_quote(
        "The Federal Open Market Committee directed the Open Market Desk to maintain "
        "the federal funds rate in a target range of 4-1/4 to 4-1/2 percent effective "
        "December 19, 2024.",
        "Undertake open market operations as necessary to maintain the federal funds "
        "rate in a target range of 4-1/4 to 4-1/2 percent.",
        SOURCE_B,
    )
    answer = finalise_answer(
        "The Federal Open Market Committee set the federal funds target range at "
        "4-1/4 to 4-1/2 percent at its December 2024 meeting. "
        f"[{first.claim_id}][{second.claim_id}]",
        [first, second],
    )
    flags = find_period_flags(answer, [first, second])
    # The directive is the implementation, not the setting decision: the
    # attachment rule removes its marker, leaving the statement as the claim
    # the sentence dates -- and that claim's quote does not contain the date.
    assert answer.attachment_stripped == [second.claim_id]
    assert {flag.claim_id for flag in flags} == {first.claim_id}
    assert {flag.kind for flag in flags} == {"claim_period_unquoted"}
    assert {tuple(flag.periods) for flag in flags} == {("2024-12",)}


def test_a_year_claim_is_covered_by_a_month_or_day_in_the_quote() -> None:
    year = _claim_with_quote(
        "Acme grew in 2024.",
        "December 2024: Acme grew.",
    )
    month = _claim_with_quote(
        "Acme grew in December 2024.",
        "2024-12-09: Acme grew.",
        SOURCE_B,
    )
    answer = finalise_answer(
        f"Acme grew in 2024 [{year.claim_id}] and in December 2024 [{month.claim_id}].",
        [year, month],
    )
    assert find_period_flags(answer, [year, month]) == []


def test_a_claim_whose_quote_states_the_date_is_not_flagged() -> None:
    first = _claim_with_quote(
        "Apple's total net sales for the three months ended September 28, 2024 were "
        "$94,930 million.",
        """Three Months Ended September 28, 2024
Total net sales (1) 94,930 89,498""",
    )
    answer = finalise_answer(
        "Apple's total net sales for the three months ended September 28, 2024 were "
        f"$94,930 million [{first.claim_id}].",
        [first],
    )
    assert find_period_flags(answer, [first]) == []


def test_the_period_line_reads_correctly_for_one_and_many() -> None:
    assert period_line(1) == ("One cited claim carries a period that its quote does not contain.")
    assert period_line(3) == ("Three cited claims carry periods that their quotes do not contain.")


Q5_CLAIM = (
    "Well-mixed greenhouse gases likely contributed a warming of 1.0\u00b0C to 2.0\u00b0C, "
    "other human drivers (principally aerosols) contributed a cooling of 0.0\u00b0C to "
    "0.8\u00b0C, natural drivers changed global surface temperature by \u20130.1\u00b0C to "
    "0.1\u00b0C, and internal variability changed it by \u20132\u00b0C to 0.2\u00b0C."
)
Q5_QUOTE = (
    "It is likely that well-mixed GHGs contributed a warming of 1.0\u00b0C to 2.0\u00b0C, "
    "other human drivers (principally aerosols) contributed a cooling of 0.0\u00b0C to "
    "0.8\u00b0C, natural drivers changed global surface temperature by \u20130.1\u00b0C to "
    "0.1\u00b0C, and internal variability changed it by \u20132\u00b0C to 0.2\u00b0C."
)


def test_a_figure_the_quote_does_not_state_is_flagged() -> None:
    """The phase-21 Q5 answer corrected -2\u00b0C to -0.2\u00b0C; the quote kept -2."""
    claim = _claim_with_quote(Q5_CLAIM, Q5_QUOTE)
    sentence = Q5_CLAIM.replace("\u20132\u00b0C", "\u20130.2\u00b0C")
    answer = finalise_answer(f"{sentence} [{claim.claim_id}]", [claim])
    flags = find_quantity_flags(answer, [claim])
    assert len(flags) == 1
    assert flags[0].value == "\u20130.2\u00b0C"
    assert flags[0].normalised == -0.2
    assert flags[0].claim_ids == [claim.claim_id]
    completed, report = complete_answer(answer, [claim])
    assert report.quantity_flags == flags
    assert report.appended == ["One cited figure does not appear in the quotes behind it."]
    assert completed.text.endswith(report.appended[0])
    assert completed.word_count == answer.word_count
    twice, second = complete_answer(completed, [claim])
    assert second.appended == []
    assert twice.text == completed.text


def test_a_figure_one_cited_claim_states_is_supported() -> None:
    first = _claim_with_quote("Acme revenue was $4.03 trillion.", "$4.03 trillion in 2024.")
    second = _claim_with_quote("Acme grew 12% in 2024.", "Revenue grew 12% in 2024.", SOURCE_B)
    answer = finalise_answer(
        f"Acme's revenue was $4.03 trillion and grew 12% [{first.claim_id}][{second.claim_id}].",
        [first, second],
    )
    assert find_quantity_flags(answer, [first, second]) == []


def test_a_bare_count_is_checked_even_though_a_year_is_not() -> None:
    """Phase 22 reads a bare count; the year stays with the period check."""
    claim = _claim_with_quote(
        "Around 600,000 civilians died in 2023.",
        "Around 600,000 civilians died in 2023.",
    )
    answer = finalise_answer(
        "Around 550,000 civilians died in 2024. [" + claim.claim_id + "]",
        [claim],
    )
    flags = find_quantity_flags(answer, [claim])
    assert [flag.value for flag in flags] == ["550,000"]
    assert flags[0].normalised == 550_000
    assert flags[0].evidence_values == ["600,000", "2023"]


def test_the_matching_count_in_the_quote_is_not_flagged() -> None:
    claim = _claim_with_quote(
        "Around 600,000 civilians died in 2023.",
        "Around 600,000 civilians died in 2023.",
    )
    answer = finalise_answer(
        "Around 600,000 civilians died in 2023. [" + claim.claim_id + "]",
        [claim],
    )
    assert find_quantity_flags(answer, [claim]) == []


def test_an_uncited_sentence_is_not_figure_checked() -> None:
    claim = _claim_with_quote(Q5_CLAIM, Q5_QUOTE)
    answer = finalise_answer("The report puts the bound at \u20132\u00b0C.", [claim])
    assert find_quantity_flags(answer, [claim]) == []


def test_the_figure_line_reads_correctly_for_one_and_many() -> None:
    assert quantity_line(1) == "One cited figure does not appear in the quotes behind it."
    assert quantity_line(2) == "Two cited figures do not appear in the quotes behind them."
