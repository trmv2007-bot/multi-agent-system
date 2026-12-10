"""The deterministic query shaper: what it keeps, what it drops, and its budget.

Every case here runs without a network and without a model. The ten questions
are the ones this system was actually asked in phase 17's audit and phase 18's
live check; the expected queries are pinned because a shaper that drifts is a
silent retrieval regression, not a style choice.
"""

from __future__ import annotations

import pytest

from mas.runtime.queries import (
    MAX_QUERIES,
    MAX_QUERY_CHARS,
    MAX_QUERY_WORDS,
    PLANNED,
    SHAPED_AFTER_PLAN_FAILURE,
    SHAPED_FOR_BUDGET,
    fits_budget,
    plan_queries,
    shape_query,
)

REAL_QUESTIONS: tuple[tuple[str, list[str]], ...] = (
    (
        "What was the federal funds target range set by the Federal Open Market "
        "Committee at its December 2024 meeting?",
        ["federal funds Open Market Committee December 2024"],
    ),
    (
        "How did Japan's and Germany's nominal gross domestic product compare in 2024?",
        [
            "Japan nominal gross domestic product 2024",
            "Germany nominal gross domestic product 2024",
        ],
    ),
    (
        "What is the maximum fine under the EU General Data Protection Regulation "
        "for the most serious infringements?",
        ["maximum fine EU General Data Protection Regulation"],
    ),
    (
        "What were Apple's total net sales and net income in the fourth quarter of "
        "fiscal 2024?",
        ["Apple's total net sales income fiscal 2024"],
    ),
    (
        "What does the IPCC Sixth Assessment Report conclude about human influence "
        "on global surface temperature?",
        ["IPCC Sixth Assessment Report conclude human influence"],
    ),
    (
        "Does moderate alcohol consumption reduce the risk of cardiovascular disease?",
        ["moderate alcohol consumption reduce risk cardiovascular disease"],
    ),
    (
        "What was the exact number of civilian deaths in the war in Tigray?",
        ["exact number civilian deaths war Tigray"],
    ),
    (
        "What interest rate decision did the Federal Reserve announce at its "
        "December 2026 meeting?",
        ["interest rate decision Federal Reserve December 2026"],
    ),
    (
        "How did US electric vehicle sales change in 2024?",
        ["US electric vehicle sales change 2024"],
    ),
    (
        "What was the US federal funds rate in December 2024?",
        ["US federal funds rate December 2024"],
    ),
)

QUESTION_WORDS = frozenset(
    {"what", "how", "why", "when", "where", "who", "which", "did", "does", "was", "were"}
)


@pytest.mark.parametrize(("question", "expected"), REAL_QUESTIONS)
def test_a_real_question_shapes_to_its_expected_queries(
    question: str, expected: list[str]
) -> None:
    assert shape_query(question) == expected


@pytest.mark.parametrize(("question", "expected"), REAL_QUESTIONS)
def test_no_shaped_query_keeps_a_question_word(question: str, expected: list[str]) -> None:
    del expected
    for query in shape_query(question):
        words = {word.strip("\"'").lower() for word in query.split()}
        assert not words & QUESTION_WORDS, query


@pytest.mark.parametrize(("question", "expected"), REAL_QUESTIONS)
def test_every_shaped_query_is_keyword_shaped_and_inside_the_budget(
    question: str, expected: list[str]
) -> None:
    del expected
    queries = shape_query(question)
    assert 1 <= len(queries) <= MAX_QUERIES
    for query in queries:
        assert fits_budget(query), query
        assert "?" not in query
        assert not query.endswith((".", ",", ";", ":"))


def test_a_year_in_the_question_survives_every_shaped_query() -> None:
    for question, _ in REAL_QUESTIONS:
        if "2024" not in question and "2026" not in question:
            continue
        queries = shape_query(question)
        assert all(any(year in query for year in ("2024", "2026")) for query in queries), (
            question,
            queries,
        )


def test_a_comparison_splits_into_one_query_per_operand() -> None:
    assert shape_query("US vs China electric vehicle sales 2024") == [
        "US electric vehicle sales 2024",
        "China electric vehicle sales 2024",
    ]
    assert shape_query("How does the US electric vehicle market compare to China in 2024?") == [
        "US electric vehicle market 2024",
        "China 2024 electric vehicle market",
    ]
    assert shape_query("Difference between US and China electric vehicle sales in 2024") == [
        "US electric vehicle sales 2024",
        "China electric vehicle sales 2024",
    ]


def test_two_distinct_operands_do_not_borrow_each_others_attributes() -> None:
    assert shape_query("Compare US GDP with China population") == ["US GDP", "China population"]


def test_other_dates_are_dropped_and_the_year_is_kept() -> None:
    queries = shape_query("What did the report say about the fourth quarter of fiscal 2024?")
    assert queries == ["report say fiscal 2024"]


def test_a_quoted_phrase_is_kept_whole() -> None:
    queries = shape_query('What did the report say about "title 42" and border encounters in 2023?')
    assert queries == ['"title 42" report say border encounters 2023']


def test_politeness_and_the_interrogative_lead_are_stripped() -> None:
    assert shape_query("Could you please tell me how many people live in Tokyo?") == [
        "many people live Tokyo"
    ]


def test_a_blank_question_shapes_to_nothing() -> None:
    assert shape_query("   ") == []


def test_the_budget_is_the_measured_word_and_character_limit() -> None:
    assert fits_budget(" ".join(["word"] * MAX_QUERY_WORDS))
    assert not fits_budget(" ".join(["word"] * (MAX_QUERY_WORDS + 1)))
    assert fits_budget("x" * MAX_QUERY_CHARS)
    assert not fits_budget("x" * (MAX_QUERY_CHARS + 1))


def test_a_planned_query_inside_the_budget_is_returned_unchanged() -> None:
    hint = "US electric vehicle sales 2024"
    assert shape_query("How did US electric vehicle sales change in 2024?", plan_hint=hint) == [
        hint
    ]


def test_an_over_long_planned_query_is_tried_after_the_shaped_fallback() -> None:
    question = "How did US electric vehicle sales change in 2024?"
    hint = (
        "How did US electric vehicle sales change in 2024 and what drove the "
        "growth in that market?"
    )
    assert not fits_budget(hint)
    queries = shape_query(question, plan_hint=hint)
    assert queries[0] == "US electric vehicle sales change 2024"
    assert queries[-1] == " ".join(hint.split())
    assert len(queries) <= MAX_QUERIES


def test_a_planned_plan_keeps_the_planners_queries() -> None:
    queries, path = plan_queries(
        "How did US electric vehicle sales change in 2024?",
        ["US EV sales 2024", "electric vehicle tax credit 2024"],
    )
    assert path == PLANNED
    assert queries == ["US EV sales 2024", "electric vehicle tax credit 2024"]


def test_a_planner_that_returns_nothing_is_a_shaped_plan() -> None:
    queries, path = plan_queries("How did US electric vehicle sales change in 2024?", [])
    assert path == SHAPED_AFTER_PLAN_FAILURE
    assert queries == ["US electric vehicle sales change 2024"]


def test_a_planner_that_returns_junk_is_a_shaped_plan() -> None:
    queries, path = plan_queries("What was the US federal funds rate in December 2024?", [3, "  "])
    assert path == SHAPED_AFTER_PLAN_FAILURE
    assert queries == ["US federal funds rate December 2024"]


def test_an_over_long_plan_is_a_budget_plan_with_the_shaped_query_first() -> None:
    question = "How did US electric vehicle sales change in 2024?"
    long_query = "How did US electric vehicle sales change in 2024 and what drove the growth?"
    queries, path = plan_queries(question, [long_query, "US EV sales 2024"])
    assert path == SHAPED_FOR_BUDGET
    assert queries[0] == "US electric vehicle sales change 2024"
    assert queries[1] == long_query
    assert len(queries) <= MAX_QUERIES


def test_the_shaper_never_emits_more_than_three_queries() -> None:
    questions = [
        *[question for question, _ in REAL_QUESTIONS],
        "US vs China electric vehicle sales 2024",
        "How does the US electric vehicle market compare to China in 2024?",
        "Compare US GDP with China population",
        "Difference between US and China electric vehicle sales in 2024",
        "Could you please tell me how the US and China compare on electric vehicle sales in 2024?",
    ]
    hint = " ".join(["word"] * 30)
    for question in questions:
        assert len(shape_query(question)) <= MAX_QUERIES
        assert len(shape_query(question, plan_hint=hint)) <= MAX_QUERIES
