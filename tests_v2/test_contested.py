"""The question's shape, the contrary query, and the side each claim is on.

Every case here is deterministic: no model, no network, no run. The eight
questions are the audit's own set, because the one thing this module must not do
is grow a contrary query on a question that has one answer.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from mas.runtime.contested import (
    DISPUTE,
    EVIDENCE,
    VERDICT,
    ContestedReport,
    ContraryPlan,
    Sides,
    assess_sides,
    contrary_query,
    disclosure,
    read_shape,
)
from mas.runtime.queries import MAX_QUERIES, shape_query

AUDIT_QUESTIONS: tuple[tuple[str, str], ...] = (
    (
        "What was the federal funds target range set by the Federal Open Market "
        "Committee at its December 2024 meeting?",
        "",
    ),
    ("How did Japan's and Germany's nominal gross domestic product compare in 2024?", ""),
    (
        "What is the maximum fine under the EU General Data Protection Regulation "
        "for the most serious infringements?",
        "",
    ),
    (
        "What were Apple's total net sales and net income in the fourth quarter of fiscal 2024?",
        "",
    ),
    (
        "What does the IPCC Sixth Assessment Report conclude about human influence on "
        "global surface temperature?",
        "",
    ),
    (
        "Does moderate alcohol consumption reduce the risk of cardiovascular disease?",
        VERDICT,
    ),
    ("What was the exact number of civilian deaths in the war in Tigray?", ""),
    (
        "What interest rate decision did the Federal Reserve announce at its "
        "December 2026 meeting?",
        "",
    ),
)


@dataclass(frozen=True)
class Claim:
    """The three fields the side reader uses, and nothing else."""

    claim_id: str
    text: str
    quote: str = ""


def _sides(question: str, *claims: Claim, **kwargs: object) -> Sides:
    return assess_sides(read_shape(question), claims, **kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# The shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("question", "kind"), AUDIT_QUESTIONS)
def test_only_the_contested_question_of_the_audit_set_has_two_sides(
    question: str, kind: str
) -> None:
    shape = read_shape(question)
    assert shape.contested is (kind != "")
    assert shape.kind == kind


def test_a_verdict_question_names_its_own_direction_and_reason() -> None:
    shape = read_shape(
        "Does moderate alcohol consumption reduce the risk of cardiovascular disease?"
    )
    assert shape.kind == VERDICT
    assert shape.marker == "reduce"
    assert shape.pole == "helps"
    assert shape.reason == "asks whether the finding holds (reduce)"
    assert shape.suffix == "no effect"


def test_a_dispute_question_is_contested_by_its_own_words() -> None:
    shape = read_shape("Is the claim that vitamin D prevents covid disputed?")
    assert shape.contested is True
    assert shape.kind == DISPUTE
    assert shape.marker == "disputed"


def test_an_evidence_question_is_contested_without_a_verdict_lead() -> None:
    shape = read_shape("What does the evidence say about remote work and productivity?")
    assert shape.contested is True
    assert shape.kind == EVIDENCE
    assert shape.marker == "evidence"


def test_a_named_document_is_not_an_evidence_question() -> None:
    shape = read_shape(
        "What does the IPCC Sixth Assessment Report conclude about human influence "
        "on global surface temperature?"
    )
    assert shape.contested is False


def test_a_comparison_of_two_figures_is_not_contested() -> None:
    shape = read_shape(
        "How did Japan's and Germany's nominal gross domestic product compare in 2024?"
    )
    assert shape.contested is False


def test_a_comparison_of_two_answers_is_contested() -> None:
    shape = read_shape("Is intermittent fasting vs calorie restriction better for weight loss?")
    assert shape.contested is True
    assert shape.kind == VERDICT
    assert shape.marker == "better"


def test_a_bare_yes_no_question_without_an_effect_word_is_not_contested() -> None:
    assert read_shape("Is the meeting on Tuesday?").contested is False
    assert read_shape("").contested is False


# ---------------------------------------------------------------------------
# The contrary query
# ---------------------------------------------------------------------------


def test_the_contrary_query_asks_for_the_null_finding_in_the_plans_own_words() -> None:
    question = "Does moderate alcohol consumption reduce the risk of cardiovascular disease?"
    plan = ["moderate alcohol consumption cardiovascular disease risk"]
    contrary = contrary_query(question, plan, read_shape(question))
    assert contrary.query == "moderate alcohol consumption cardiovascular disease no effect"
    assert contrary.added is True
    assert contrary.displaced == ""
    assert contrary.apply(plan) == [plan[0], contrary.query]


def test_a_full_plan_gives_up_its_last_query_and_records_it() -> None:
    question = "Does moderate alcohol consumption reduce the risk of cardiovascular disease?"
    plan = [
        "moderate alcohol consumption cardiovascular disease risk",
        "alcohol and heart disease meta-analysis",
        "moderate drinking CVD protective effect study",
    ]
    contrary = contrary_query(question, plan, read_shape(question))
    assert contrary.displaced == plan[-1]
    planned = contrary.apply(plan)
    assert planned == [plan[0], plan[1], contrary.query]
    assert len(planned) == MAX_QUERIES


def test_a_plan_that_already_asks_for_the_other_side_is_left_alone() -> None:
    question = "Does moderate alcohol consumption reduce the risk of cardiovascular disease?"
    plan = ["moderate alcohol no effect cardiovascular disease"]
    contrary = contrary_query(question, plan, read_shape(question))
    assert contrary.planned is True
    assert contrary.added is False
    assert contrary.apply(plan) == plan


def test_a_factual_question_gets_no_contrary_query() -> None:
    question = "What was the federal funds target range set by the Federal Open Market Committee at its December 2024 meeting?"
    plan = shape_query(question)
    contrary = contrary_query(question, plan, read_shape(question))
    assert contrary.query == ""
    assert contrary.apply(plan) == plan


def test_the_contrary_query_stays_inside_the_budget() -> None:
    question = "Is there evidence that vitamin D reduces mortality in adults over sixty-five?"
    contrary = contrary_query(question, shape_query(question), read_shape(question))
    assert contrary.query
    assert len(contrary.query.split()) <= 7
    assert len(contrary.query) <= 70


# ---------------------------------------------------------------------------
# The side each claim is on
# ---------------------------------------------------------------------------


QUESTION = "Does moderate alcohol consumption reduce the risk of cardiovascular disease?"


def test_a_supporting_claim_is_on_the_supporting_side() -> None:
    sides = _sides(
        QUESTION,
        Claim(
            "c1", "Moderate alcohol consumption was associated with a lower risk of heart disease."
        ),
    )
    assert sides.supports == ["c1"]
    assert sides.one_sided is True


def test_a_null_finding_questions_the_answer() -> None:
    sides = _sides(
        QUESTION,
        Claim(
            "c1", "Moderate alcohol consumption was associated with a lower risk of heart disease."
        ),
        Claim(
            "c2",
            "No significant association was found between moderate drinking and cardiovascular risk.",
        ),
    )
    assert sides.supports == ["c1"]
    assert sides.questions == ["c2"]
    assert sides.both_sides is True
    assert sides.one_sided is False


def test_a_criticism_of_the_finding_questions_it() -> None:
    sides = _sides(
        QUESTION,
        Claim(
            "c1", "A 2024 review criticised the protective effect as confounded by abstainer bias."
        ),
    )
    assert sides.questions == ["c1"]


def test_an_off_topic_sentence_with_an_effect_word_has_no_side() -> None:
    """Q6's review carries wine-production figures; they are not evidence either way."""
    sides = _sides(
        QUESTION,
        Claim("c1", "Global wine production fell by nearly 3 million hectolitres in 2022."),
        Claim("c2", "Data collection for the review took place from February to July 2023."),
    )
    assert sides.supports == []
    assert sides.questions == []
    assert sides.unclear == ["c1", "c2"]


def test_a_negation_is_read_where_it_stands() -> None:
    """A denial next to the finding questions it; a denial elsewhere does not."""
    sides = _sides(
        QUESTION,
        Claim("c1", "The study did not find that alcohol reduced cardiovascular risk."),
        Claim(
            "c2",
            "Taken together, the three case-control studies did not suggest that one "
            "type of drink was more cardioprotective than the others.",
        ),
    )
    assert sides.questions == ["c1"]
    assert sides.unclear == ["c2"]


def test_a_denied_harm_supports_a_question_about_reducing_harm() -> None:
    sides = _sides(
        QUESTION,
        Claim("c1", "Moderate drinking did not increase mortality in this cohort."),
    )
    assert sides.supports == ["c1"]


def test_an_asserted_harm_questions_a_question_about_reducing_it() -> None:
    sides = _sides(
        QUESTION,
        Claim("c1", "Moderate drinking increased the risk of stroke."),
    )
    assert sides.questions == ["c1"]


def test_an_evidence_question_can_be_questioned_but_not_supported() -> None:
    """With no direction word there is no pole to assert, so nothing supports it."""
    sides = _sides(
        "What does the evidence say about remote work and productivity?",
        Claim("c1", "Remote work raised productivity in the sample."),
        Claim("c2", "No evidence was found that remote work raised productivity."),
    )
    assert sides.supports == []
    assert sides.questions == ["c2"]
    assert sides.unclear == ["c1"]


# ---------------------------------------------------------------------------
# The sentence the answer carries
# ---------------------------------------------------------------------------


def _report(sides: Sides | None, *, contested: bool = True) -> ContestedReport:
    shape = read_shape(QUESTION) if contested else read_shape("What is the capital of France?")
    return ContestedReport(
        shape=shape,
        contrary=ContraryPlan(
            query="moderate alcohol consumption cardiovascular disease no effect"
        ),
        sides=sides,
    )


def test_a_two_sided_answer_states_the_split_and_quotes_the_other_side() -> None:
    sides = Sides(
        supports=["c1"],
        questions=["c2"],
        unclear=[],
        examples=["No significant association was found between moderate drinking and risk"],
        contrary_state="ok",
        contrary_pages=2,
    )
    assert disclosure(_report(sides)) == (
        "The sources disagree: 1 of 2 captured claims question it, for example "
        '"No significant association was found between moderate drinking and risk".'
    )


def test_an_answer_with_only_counter_claims_says_every_claim_questions_it() -> None:
    sides = Sides(
        questions=["c1", "c2"],
        examples=["No significant association was found"],
        contrary_state="ok",
        contrary_pages=2,
    )
    assert disclosure(_report(sides)) == (
        "Every captured claim questions it (2 of 2), for example "
        '"No significant association was found".'
    )


def test_a_one_sided_answer_says_the_contrary_search_returned_nothing_against_it() -> None:
    sides = Sides(
        supports=["c1"],
        unclear=["c2"],
        contrary_state="ok",
        contrary_pages=3,
    )
    assert disclosure(_report(sides)) == (
        "No source questioning this was captured: the search for the contrary evidence "
        '("moderate alcohol consumption cardiovascular disease no effect") returned 3 '
        "pages and none produced a claim against it."
    )


def test_a_one_sided_answer_names_the_pages_it_could_not_read() -> None:
    sides = Sides(
        supports=["c1"],
        contrary_state="ok",
        contrary_pages=3,
        unreadable=["https://a.test/1", "https://a.test/2"],
    )
    assert "2 of them could not be read" in disclosure(_report(sides))


def test_a_one_sided_answer_says_when_the_contrary_search_returned_no_pages() -> None:
    sides = Sides(supports=["c1"], contrary_state="ok", contrary_pages=0)
    assert disclosure(_report(sides)).endswith("returned no pages.")


def test_a_one_sided_answer_says_when_the_contrary_search_was_not_served() -> None:
    sides = Sides(supports=["c1"], contrary_state="search_unavailable", contrary_pages=0)
    assert disclosure(_report(sides)).endswith("was not served.")


def test_an_uncontested_question_carries_no_balance_sentence() -> None:
    sides = Sides(supports=["c1"], contrary_state="not_searched")
    assert disclosure(_report(sides, contested=False)) == ""


def test_an_answer_with_no_claims_carries_no_balance_sentence() -> None:
    assert disclosure(_report(Sides())) == ""


# ---------------------------------------------------------------------------
# The run's status
# ---------------------------------------------------------------------------


def test_the_one_sided_cause_needs_a_contrary_page_that_could_not_be_read() -> None:
    refused = _report(
        Sides(
            supports=["c1"], contrary_state="ok", contrary_pages=2, unreadable=["https://a.test/1"]
        )
    )
    assert refused.refused() is True
    quiet = _report(Sides(supports=["c1"], contrary_state="ok", contrary_pages=2))
    assert quiet.refused() is False


def test_the_one_sided_cause_does_not_fire_when_the_literature_is_empty() -> None:
    empty = _report(Sides(supports=["c1"], contrary_state="no_results", contrary_pages=0))
    assert empty.refused() is False


def test_the_one_sided_cause_does_not_fire_on_a_two_sided_answer() -> None:
    two_sided = _report(
        Sides(
            supports=["c1"],
            questions=["c2"],
            contrary_state="ok",
            contrary_pages=2,
            unreadable=["https://a.test/1"],
        )
    )
    assert two_sided.refused() is False


def test_the_one_sided_cause_does_not_fire_on_an_uncontested_question() -> None:
    assert _report(Sides(supports=["c1"]), contested=False).refused() is False
