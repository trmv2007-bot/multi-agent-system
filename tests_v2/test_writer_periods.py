"""The writer states the period its evidence supports, and attaches the decision.

Two rules, both from the round-3 audit's Q1 shape:

* a sentence may state a period only when a claim it cites quotes that period;
  a claim's own paraphrase may add a date the quote does not, and the writer
  must not carry that date into the answer as the quote's;
* a sentence that states a decision cites the claim whose quote carries the
  decision, not an implementation directive that repeats the number.

The fixture is round 3's own run (`run_01M9MFBDPXS2F3ACXD7G84TGND`), copied
from `docs/audit/2026-12-12/q1.json`: the Goodwood summary, the AgWest report's
statement and implementation directive, and the FOMC minutes' meeting date.
"""

from __future__ import annotations

import json
from pathlib import Path

from mas.agents.writer import WriterSource, finalise_answer, writer_prompt
from mas.contracts import new_claim_id
from mas.ledger.models import Claim
from mas.runtime.completeness import find_period_flags

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "mas"
    / "evals"
    / "fixtures"
    / "consistency"
    / "audit_q1_round3_decision.json"
)


def _claims() -> tuple[list[Claim], list[WriterSource]]:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    claims: list[Claim] = []
    sources: list[WriterSource] = []
    source_ids: dict[str, str] = {}
    for item in data["claims"]:
        key = str(item["source"])
        if key not in source_ids:
            source_ids[key] = f"s_{len(source_ids) + 1:026d}"
            sources.append(
                WriterSource(
                    source_id=source_ids[key],
                    url=item["url"],
                    title=f"fixture {key}",
                )
            )
        claims.append(
            Claim(
                claim_id=new_claim_id(),
                run_id="run_01M90RM4WMNRYCF223PDCRZDKG",
                source_id=source_ids[key],
                source_sha256="a" * 64,
                text=item["text"],
                quote=item["quote"],
                quote_offset=0,
                extracted_by="test",
            )
        )
    return claims, sources


def test_a_claim_line_states_the_period_its_quote_contains() -> None:
    claims, sources = _claims()
    system, user = writer_prompt(
        "What was the federal funds target range set by the FOMC at its December 2024 meeting?",
        claims,
        sources,
    )
    goodwood, _statement, _directive, minutes = claims
    assert "quote period: none; text adds December 2024; quote: decision" in user
    assert "quote period: none; quote: decision" in user
    assert "quote period: December 19, 2024; quote: implementation" in user
    assert "quote period: December 17, 2024, December 18, 2024" in user
    assert "fixture a" in user and "fixture d" in user
    assert goodwood.claim_id in user and minutes.claim_id in user
    flat = " ".join(system.split())
    assert "Each claim line ends with the periods its quote contains" in flat
    assert "State a period only when the quote or the recorded heading" in flat


def test_the_prompt_says_which_quote_carries_the_decision() -> None:
    claims, sources = _claims()
    system, _ = writer_prompt("q", claims, sources)
    assert "cite the claim whose quote carries that act" in system
    assert "only implements or repeats it" in system
    assert "prefer the statement, filing or table" in system
    assert "release date is not the date of" in system


def test_the_directive_is_not_the_attachment_for_the_setting() -> None:
    claims, _ = _claims()
    goodwood, statement, directive, minutes = claims
    draft = (
        "The Federal Open Market Committee set the federal funds target range at "
        "4.25%\u20134.50% at its December 2024 meeting. "
        f"[{goodwood.claim_id}][{statement.claim_id}][{directive.claim_id}]"
        f"[{minutes.claim_id}]"
    )
    answer = finalise_answer(draft, claims)
    assert answer.attachment_stripped == [directive.claim_id]
    assert directive.claim_id not in answer.text
    assert goodwood.claim_id in answer.text
    assert statement.claim_id in answer.text
    assert minutes.claim_id in answer.text
    assert answer.stripped_citations == 0
    assert answer.word_count <= 20


def test_the_directive_stays_when_the_sentence_also_implements() -> None:
    claims, _ = _claims()
    statement, directive = claims[1], claims[2]
    draft = (
        "The FOMC decided the target range and directed the Desk to maintain it. "
        f"[{statement.claim_id}][{directive.claim_id}]"
    )
    answer = finalise_answer(draft, claims)
    assert answer.attachment_stripped == []
    assert directive.claim_id in answer.text


def test_the_directive_stays_when_no_decision_quote_is_cited() -> None:
    claims, _ = _claims()
    directive = claims[2]
    answer = finalise_answer(
        "The FOMC directed the Desk to maintain the target range. "
        f"[{directive.claim_id}]",
        claims,
    )
    assert answer.attachment_stripped == []
    assert directive.claim_id in answer.text


def test_the_directive_stays_when_the_other_citations_lack_a_figure() -> None:
    claims, _ = _claims()
    statement = claims[1]
    directive = claims[2]
    draft = (
        "The Committee set the target range at 5.00% to 5.25%. "
        f"[{statement.claim_id}][{directive.claim_id}]"
    )
    answer = finalise_answer(draft, claims)
    assert answer.attachment_stripped == []


def test_a_dated_sentence_is_clean_when_a_cited_quote_carries_the_date() -> None:
    claims, _ = _claims()
    goodwood, statement, directive, minutes = claims
    draft = (
        "The Federal Open Market Committee set the federal funds target range at "
        "4.25%\u20134.50% at its December 2024 meeting. "
        f"[{goodwood.claim_id}][{statement.claim_id}][{directive.claim_id}]"
        f"[{minutes.claim_id}]"
    )
    answer = finalise_answer(draft, claims)
    assert find_period_flags(answer, claims) == []


def test_the_same_sentence_without_the_dated_claim_is_flagged() -> None:
    claims, _ = _claims()
    goodwood, statement = claims[0], claims[1]
    draft = (
        "The Federal Open Market Committee set the federal funds target range at "
        "4.25%\u20134.50% at its December 2024 meeting. "
        f"[{goodwood.claim_id}][{statement.claim_id}]"
    )
    answer = finalise_answer(draft, claims)
    flags = find_period_flags(answer, claims)
    assert [flag.claim_id for flag in flags] == [goodwood.claim_id]
    assert flags[0].kind == "claim_period_unquoted"
    assert flags[0].periods == ["2024-12"]


def test_a_contribution_sentence_stays_clean_when_the_period_is_quoted() -> None:
    first = _claim_with_quote(
        "Well-mixed greenhouse gases contributed a warming of 1.0°C to 2.0°C from "
        "1850\u20131900 to 2010\u20132019.",
        "it is likely that well-mixed greenhouse gases (GHGs) contributed a warming "
        "of 1.0°C to 2.0°C",
    )
    second = _claim_with_quote(
        "Other human drivers, principally aerosols, contributed a cooling of 0.0°C to "
        "0.8°C from 1850\u20131900 to 2010\u20132019.",
        "other human drivers (principally aerosols) contributed a cooling of 0.0°C to "
        "0.8°C",
    )
    period = _claim_with_quote(
        "The likely range of total human-caused global surface temperature increase "
        "from 1850-1900 to 2010-2019 is 0.8°C to 1.3°C, with a best estimate of 1.07°C.",
        "The likely range of total human-caused global surface temperature increase "
        "from 1850-1900 to 2010-2019 is 0.8C to 1.3C, with a best estimate of 1.07C.",
    )
    sentence = (
        "Well-mixed greenhouse gases contributed a warming of 1.0°C to 2.0°C from "
        "1850\u20131900 to 2010\u20132019, while other human drivers, principally aerosols, "
        "contributed a cooling of 0.0°C to 0.8°C. "
    )
    without = finalise_answer(
        f"{sentence}[{first.claim_id}][{second.claim_id}]", [first, second, period]
    )
    assert len(find_period_flags(without, [first, second, period])) == 2
    with_period = finalise_answer(
        f"{sentence}[{first.claim_id}][{second.claim_id}][{period.claim_id}]",
        [first, second, period],
    )
    assert find_period_flags(with_period, [first, second, period]) == []


def test_a_sentence_that_never_states_the_date_is_not_flagged() -> None:
    income = _claim_with_quote(
        "Apple's net income for the fiscal year ended September 28, 2024 totaled "
        "$93.7 billion.",
        "Net income for the period totaled $93.7 billion",
    )
    fiscal = _claim_with_quote(
        "Apple generated net income of $93.7B in FY2024.",
        "Apple generated net income of $93.7B in FY2024.",
    )
    answer = finalise_answer(
        "Apple's net income of $93.7 billion ["
        f"{income.claim_id}][{fiscal.claim_id}] was earned over the fiscal year.",
        [income, fiscal],
    )
    assert find_period_flags(answer, [income, fiscal]) == []


def test_the_period_label_is_a_display_not_a_new_fact() -> None:
    from mas.runtime.periods import period_label

    assert period_label("2024-12-09") == "December 9, 2024"
    assert period_label("2024-12") == "December 2024"
    assert period_label("2024-Q2") == "Q2 2024"
    assert period_label("2024") == "2024"
    assert period_label("not-a-period") == "not-a-period"


def test_claim_periods_separates_the_quote_from_the_paraphrase() -> None:
    from mas.runtime.periods import claim_periods

    facts = claim_periods(
        "The FOMC cut the range at its December 2024 meeting.",
        "Today the FOMC cut the range to 4.25%-4.50%.",
    )
    assert facts.quoted == ()
    assert facts.unquoted == ("2024-12",)
    assert facts.note == "quote period: none; text adds December 2024"


def test_quote_act_reads_the_verb_the_quote_uses() -> None:
    from mas.agents.writer import claim_act, quote_act

    assert quote_act("the Committee decided to lower the target range") == "decision"
    assert quote_act("the FOMC directs the Desk to undertake open market operations") == (
        "implementation"
    )
    assert quote_act("Net income for the period totaled $93.7 billion") == ""
    assert claim_act(_claim_with_quote("x", "the Fed cut rates")) == "decision"


def _claim_with_quote(text: str, quote: str) -> Claim:
    return Claim(
        claim_id=new_claim_id(),
        run_id="run_01M90RM4WMNRYCF223PDCRZDKG",
        source_id="s_01M90RM4WMNRYCF223PDCRZDKG",
        source_sha256="a" * 64,
        text=text,
        quote=quote,
        quote_offset=0,
        extracted_by="test",
    )


def test_the_period_repair_drops_an_unquoted_date() -> None:
    from mas.runtime.period_repair import repair_periods

    claims, _ = _claims()
    goodwood = claims[0]
    draft = finalise_answer(
        "The Federal Open Market Committee set the federal funds target range at "
        "4.25%\u20134.50% at its December 2024 meeting. "
        f"[{goodwood.claim_id}]",
        claims,
    )
    assert len(find_period_flags(draft, claims)) == 1
    repaired, repairs, attempted = repair_periods(
        draft,
        claims,
        repair=lambda _flags: {
            1: "The Federal Open Market Committee set the federal funds target range "
            "at 4.25%\u20134.50%."
            f" [{goodwood.claim_id}]"
        },
    )
    assert attempted is True
    assert len(repairs) == 1
    assert "December 2024" not in repaired.text
    assert find_period_flags(repaired, claims) == []
    assert repaired.word_count <= draft.word_count + 1


def test_a_repair_that_adds_the_dated_claim_keeps_the_date() -> None:
    from mas.runtime.period_repair import repair_periods

    claims, _ = _claims()
    goodwood, _statement, _directive, minutes = claims
    sentence = (
        "The Federal Open Market Committee set the federal funds target range at "
        "4.25%\u20134.50% at its December 2024 meeting."
    )
    draft = finalise_answer(f"{sentence} [{goodwood.claim_id}]", claims)
    assert len(find_period_flags(draft, claims)) == 1
    repaired, repairs, _ = repair_periods(
        draft,
        claims,
        repair=lambda _flags: {
            1: f"{sentence} [{goodwood.claim_id}][{minutes.claim_id}]"
        },
    )
    assert len(repairs) == 1
    assert "December 2024" in repaired.text
    assert minutes.claim_id in repaired.cited_claim_ids
    assert find_period_flags(repaired, claims) == []


def test_a_repair_that_drops_a_marker_is_rejected() -> None:
    from mas.runtime.period_repair import repair_periods

    claims, _ = _claims()
    goodwood = claims[0]
    draft = finalise_answer(
        "The Federal Open Market Committee set the target range at 4.25%\u20134.50% "
        f"at its December 2024 meeting. [{goodwood.claim_id}]",
        claims,
    )
    repaired, repairs, attempted = repair_periods(
        draft,
        claims,
        repair=lambda _flags: {1: "The Federal Open Market Committee set the range."},
    )
    assert attempted is True
    assert repairs == []
    assert repaired == draft


def test_a_repair_that_lengthens_the_prose_is_rejected() -> None:
    from mas.runtime.period_repair import repair_periods

    claims, _ = _claims()
    goodwood = claims[0]
    draft = finalise_answer(
        "The Federal Open Market Committee set the target range at 4.25%\u20134.50% "
        f"at its December 2024 meeting. [{goodwood.claim_id}]",
        claims,
    )
    repaired, repairs, _ = repair_periods(
        draft,
        claims,
        repair=lambda _flags: {
            1: "The Federal Open Market Committee set the target range at "
            "4.25%\u20134.50% in the meeting it held during December of the year 2024."
            f" [{goodwood.claim_id}]"
        },
    )
    assert repairs == []
    assert repaired == draft


def test_no_period_flag_makes_no_repair_call() -> None:
    from mas.runtime.period_repair import repair_periods

    claims, _ = _claims()
    answer = finalise_answer(
        "The Federal Open Market Committee set the target range at 4.25%\u20134.50% "
        f"at its December 17\u201318, 2024 meeting. [{claims[3].claim_id}]",
        claims,
    )

    def exploding(_flags: object) -> object:
        raise AssertionError("the repair must not be called with no flag")

    repaired, repairs, attempted = repair_periods(answer, claims, repair=exploding)
    assert repaired == answer
    assert repairs == []
    assert attempted is False


def test_the_repair_prompt_names_the_unquoted_period_and_the_dated_claim() -> None:
    from mas.runtime.period_repair import repair_prompt

    claims, _ = _claims()
    goodwood, _statement, _directive, minutes = claims
    draft = finalise_answer(
        "The Federal Open Market Committee set the target range at 4.25%\u20134.50% "
        f"at its December 2024 meeting. [{goodwood.claim_id}]",
        claims,
    )
    flags = find_period_flags(draft, claims)
    system, user = repair_prompt(
        flags,
        {claim.claim_id: claim for claim in claims},
        question="What was the range?",
        alternatives=[claim for claim in claims if claim.claim_id != goodwood.claim_id],
    )
    assert "The sentence states December 2024" in user
    assert "no quote it cites contains it" in user
    assert goodwood.quote in user
    assert minutes.claim_id in user
    assert "Keep every citation marker" in system
    assert "make the sentence longer" in system
    assert "release date is not the event date" in system


def test_a_single_clause_sentence_dating_an_undated_claim_is_flagged() -> None:
    claim = _claim_with_quote(
        "The Committee decided to lower the target range for the federal funds rate "
        "by 1/4 percentage point to 4-1/4 to 4-1/2 percent.",
        "In support of its goals, the Committee decided to lower the target range for "
        "the federal funds rate by 1/4 percentage point to 4-1/4 to 4-1/2 percent.",
    )
    answer = finalise_answer(
        "The Federal Open Market Committee set the target range at 4-1/4 to 4-1/2 "
        f"percent at its December 2024 meeting. [{claim.claim_id}]",
        [claim],
    )
    flags = find_period_flags(answer, [claim])
    assert len(flags) == 1
    assert flags[0].kind == "sentence_period_unclaimed"
    assert flags[0].periods == ["2024-12"]
    assert flags[0].sentence.startswith("The Federal Open Market Committee set")


def test_a_spliced_replacement_keeps_the_space_between_sentences() -> None:
    from mas.runtime.period_repair import _apply_replacements

    sales = _claim_with_quote(
        "Apple's total net sales were $94,930 million.",
        "Total net sales $94,930",
    )
    income = _claim_with_quote(
        "Apple's net income was $14,736 million.",
        "Net income $14,736",
    )
    answer = finalise_answer(
        "Apple's total net sales were $94,930 million "
        f"[{sales.claim_id}].  Apple's net income was $14,736 million "
        f"[{income.claim_id}].",
        [sales, income],
    )
    applied = _apply_replacements(
        answer,
        {2: f"Apple's net income was $14,736 million [{income.claim_id}]."},
        [sales, income],
    )
    assert applied is not None
    joined, _, _ = applied
    assert "]. Apple's net income" in joined


PDF_HEADING = "Three Months Ended September 28, 2024"


def _pdf_claims() -> tuple[Claim, Claim]:
    sales = _claim_with_quote(
        "Apple's total net sales in the fourth quarter of fiscal 2024 were $94,930 million.",
        "Total net sal es (1) 94,930 89,498 391,035 383,285",
    )
    income = _claim_with_quote(
        "Apple's net income in the fourth quarter of fiscal 2024 was $14,736 million.",
        "Net income $ 14,736 $ 22,956 $ 93,736 $ 96,995",
    )
    return sales, income


def test_a_source_heading_is_evidence_for_the_period_it_states() -> None:
    from mas.runtime.periods import source_framing

    pdf = (
        "Apple Inc. CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS (Unaudited) "
        "Three Months Ended Twelve Months Ended September 28, 2024 September 30, 2023"
    )
    frame = source_framing("", pdf, opening=True)
    assert frame is not None
    assert "2024-09-28" in frame.periods
    sales, _ = _pdf_claims()
    answer = finalise_answer(
        "Apple's total net sales were $94,930 million for the quarter ended "
        f"September 28, 2024. [{sales.claim_id}]",
        [sales],
    )
    assert len(find_period_flags(answer, [sales])) == 1
    headings = {sales.source_id: frame.periods}
    assert find_period_flags(answer, [sales], headings) == []


def test_a_heading_naming_another_period_is_not_evidence() -> None:
    sales, _ = _pdf_claims()
    answer = finalise_answer(
        "Apple's total net sales were $94,930 million in the fourth quarter of "
        f"fiscal 2024. [{sales.claim_id}]",
        [sales],
    )
    headings = {sales.source_id: ("2024-Q3", "2023-Q3")}
    flags = find_period_flags(answer, [sales], headings)
    assert len(flags) == 1
    assert flags[0].kind == "claim_period_unquoted"


def test_a_declared_title_absent_from_the_snapshot_is_not_evidence() -> None:
    from mas.runtime.periods import source_framing

    assert (
        source_framing("Apple FY24 Q4 Consolidated Financials", "Net sales $94,930 million")
        is None
    )


def test_the_writer_line_carries_the_heading_period() -> None:
    sales, _ = _pdf_claims()
    source = WriterSource(
        source_id=sales.source_id,
        url="https://example.test/q4.pdf",
        heading=PDF_HEADING,
        heading_periods=("2024-09-28",),
    )
    _, user = writer_prompt("What were Apple's Q4 FY2024 sales?", [sales], [source])
    assert "heading period: September 28, 2024" in user
    assert f'heading: "{PDF_HEADING}"' in user


def test_the_repair_may_use_a_heading_period_and_refuses_another() -> None:
    from mas.runtime.period_repair import repair_periods

    sales, _ = _pdf_claims()
    draft = finalise_answer(
        "Apple's total net sales in the fourth quarter of fiscal 2024 were "
        f"$94,930 million. [{sales.claim_id}]",
        [sales],
    )
    replacement = (
        "Apple's total net sales for the quarter ended September 28, 2024 were "
        f"$94,930 million. [{sales.claim_id}]"
    )
    repaired, repairs, _ = repair_periods(
        draft,
        [sales],
        repair=lambda _flags: {1: replacement},
        headings={sales.source_id: ("2024-09-28",)},
    )
    assert len(repairs) == 1
    assert "September 28, 2024" in repaired.text
    refused, none, _ = repair_periods(
        draft,
        [sales],
        repair=lambda _flags: {1: replacement},
        headings={sales.source_id: ("2024-Q3",)},
    )
    assert none == []
    assert "fourth quarter" in refused.text

def test_an_html_page_without_its_title_in_the_body_has_no_heading() -> None:
    from mas.runtime.periods import source_framing

    text = "Acme reported revenue of 4.2 billion dollars for the fiscal year 2021."
    assert source_framing("Acme annual results", text) is None

