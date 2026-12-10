"""The breadth selector, the queries it builds, and the line it reports."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from mas.agents.context import AgentContext
from mas.api.manager import RunManager
from mas.ledger.models import Claim
from mas.runtime.breadth import (
    MAX_FETCHES,
    MAX_TARGETS,
    QUERIES_PER_TARGET,
    BreadthNode,
    BreadthTarget,
    _analysis_agent,
    _stop_reason,
    breadth_queries,
    breadth_query_plan,
    build_breadth_queries,
    normalise_url,
    select_breadth_targets,
)
from mas.runtime.cli import _report_rows
from mas.runtime.queries import MAX_QUERY_CHARS, MAX_QUERY_WORDS, fits_budget
from mas.runtime.state import BreadthReport, RunState
from mas.settings import load_settings
from mas.supervisor import RunBudget

STRONG_TEXT = "US electric vehicle sales were the highest ever recorded in 2024."
TRACKER_TEXT = (
    "Battery electric vehicle sales accounted for 7.1% of the U.S. light-duty "
    "vehicle market in 2Q24."
)


def _ulid_like(prefix: str, value: str) -> str:
    tag = value.removeprefix(prefix).upper()
    return f"{prefix}{tag:0<26}"


def claim(text: str, *, claim_id: str, source_id: str = "s_a") -> Claim:
    return Claim(
        claim_id=_ulid_like("c_", claim_id),
        run_id="run_test",
        source_id=_ulid_like("s_", source_id),
        source_sha256="a" * 64,
        text=text,
        quote=text,
        quote_offset=0,
        extracted_by="test",
    )


def test_a_numeric_claim_with_one_member_is_picked_first() -> None:
    selected = select_breadth_targets([claim(TRACKER_TEXT, claim_id="c_b")])
    assert len(selected.targets) == 1
    assert selected.targets[0].reason == "uncorroborated_numeric"
    assert selected.targets[0].signature is not None
    assert selected.overflow == 0


def test_a_group_with_two_members_is_corroborated_and_not_picked() -> None:
    selected = select_breadth_targets(
        [
            claim(TRACKER_TEXT, claim_id="c_a", source_id="s_a"),
            claim(TRACKER_TEXT, claim_id="c_b", source_id="s_b"),
        ]
    )
    assert selected.targets == ()
    assert selected.overflow == 0


def test_a_strong_claim_from_one_source_is_picked_and_a_shared_topic_is_not() -> None:
    alone = select_breadth_targets([claim(STRONG_TEXT, claim_id="c_a")])
    assert [target.reason for target in alone.targets] == ["strong_single_source"]

    corroborated = select_breadth_targets(
        [
            claim(STRONG_TEXT, claim_id="c_a", source_id="s_a"),
            claim("Electric vehicle sales rose again in 2024.", claim_id="c_b", source_id="s_b"),
        ]
    )
    assert corroborated.targets == ()


def test_selection_is_stable_and_counts_the_overflow() -> None:
    claims = [
        claim(
            "Acme reported revenue of 4.2 billion dollars in fiscal 2021.",
            claim_id="c_c",
        ),
        claim("Acme's cloud business grew 31% in 2021.", claim_id="c_a"),
        claim("Acme employed 18,000 people in 2021.", claim_id="c_b"),
    ]
    first = select_breadth_targets(claims)
    second = select_breadth_targets(list(reversed(claims)))
    expected = [claims[1].claim_id, claims[2].claim_id]
    assert [target.claim.claim_id for target in first.targets] == expected
    assert [target.claim.claim_id for target in second.targets] == expected
    assert first.overflow == 1
    assert len(first.targets) == MAX_TARGETS


def test_question_relevance_orders_two_uncorroborated_numbers() -> None:
    tesla = claim(
        "Tesla's market share accounted for 48.9% of the total electric vehicle market in 2Q24.",
        claim_id="c_a",
    )
    share = claim(TRACKER_TEXT, claim_id="c_z")
    growth = claim(
        "US electric vehicle sales increased 7.3% year-over-year in 2024, reaching "
        "1,301,411 units compared to 1,212,758 in 2023.",
        claim_id="c_m",
    )
    without = select_breadth_targets([tesla, share, growth])
    with_question = select_breadth_targets(
        [tesla, share, growth],
        question="How did US electric vehicle sales change in 2024?",
    )
    assert [target.claim.claim_id for target in without.targets] == [
        tesla.claim_id,
        growth.claim_id,
    ]
    assert [target.claim.claim_id for target in with_question.targets] == [
        growth.claim_id,
        share.claim_id,
    ]


def test_numeric_priority_wins_over_strong_prose() -> None:
    strong = claim(STRONG_TEXT, claim_id="c_a")
    numeric = claim(TRACKER_TEXT, claim_id="c_z")
    selected = select_breadth_targets([strong, numeric])
    assert selected.targets[0].claim.claim_id == numeric.claim_id
    assert selected.targets[0].reason == "uncorroborated_numeric"
    assert selected.targets[1].claim.claim_id == strong.claim_id


def test_two_queries_per_claim_one_asking_for_disagreement() -> None:
    target = select_breadth_targets([claim(TRACKER_TEXT, claim_id="c_a")]).targets[0]
    queries = build_breadth_queries(target)
    assert len(queries) == QUERIES_PER_TARGET == 2
    assert "2Q24" in queries[0]
    assert "share" in queries[0]
    assert queries[0].startswith("Battery electric vehicle sales")
    assert queries[1].endswith("different figure")
    assert queries[1] != f"{queries[0]} different figure"
    assert all(fits_budget(query) for query in queries)


def test_a_strong_claim_asks_for_a_disputed_topic() -> None:
    target = select_breadth_targets([claim(STRONG_TEXT, claim_id="c_a")]).targets[0]
    first, second = build_breadth_queries(target)
    assert first == "US electric vehicle sales 2024"
    assert second == f"{first} disputed"


def test_a_13_word_claim_sentence_is_shaped_to_the_budget() -> None:
    text = "Battery electric vehicle sales reached 7.1% of the US light-duty market in 2Q24"
    assert len(text.split()) == 13
    target = select_breadth_targets([claim(text, claim_id="c_a")]).targets[0]
    records = breadth_query_plan([target])
    assert [record.kind for record in records] == ["base", "adversarial"]
    for record in records:
        assert not record.dropped
        assert record.shaped
        assert record.words <= MAX_QUERY_WORDS
        assert record.chars <= MAX_QUERY_CHARS
        assert fits_budget(record.query)
    base, adversarial = records
    assert "share" in base.query
    assert "2Q24" in base.query
    assert adversarial.query.endswith("different figure")
    assert base.query not in adversarial.query


def test_a_suffix_the_budget_cannot_hold_is_dropped_and_recorded() -> None:
    text = (
        "The nationalelectricvehicleincentiveprogrammeindexrecordmarker was the "
        "highest ever recorded in 2024."
    )
    target = select_breadth_targets([claim(text, claim_id="c_a")]).targets[0]
    records = breadth_query_plan([target])
    base, adversarial = records
    assert not base.dropped
    assert base.words <= MAX_QUERY_WORDS and base.chars <= MAX_QUERY_CHARS
    assert adversarial.dropped
    assert adversarial.drop_reason == "budget"
    assert adversarial.query.endswith("disputed")
    assert build_breadth_queries(target) == [base.query]


def test_the_plan_records_which_queries_were_shaped() -> None:
    text = "Battery electric vehicle sales reached 7.1% of the US light-duty market in 2Q24"
    target = select_breadth_targets([claim(text, claim_id="c_a")]).targets[0]
    base = breadth_query_plan([target])[0]
    assert base.asked == (
        "Battery electric vehicle sales of the US light-duty market share 2Q24"
    )
    assert base.shaped
    assert base.query != base.asked


def test_the_query_plan_is_deduplicated_and_bounded() -> None:
    duplicate = claim(TRACKER_TEXT, claim_id="c_a")
    other = claim(TRACKER_TEXT, claim_id="c_b", source_id="s_b")
    targets = (
        BreadthTarget(
            claim=duplicate,
            signature=select_breadth_targets([duplicate]).targets[0].signature,
            reason="uncorroborated_numeric",
        ),
        BreadthTarget(
            claim=other,
            signature=select_breadth_targets([other]).targets[0].signature,
            reason="uncorroborated_numeric",
        ),
    )
    plan = breadth_queries(targets)
    assert len(plan) == 2
    assert {claim_id for claim_id, _ in plan} == {duplicate.claim_id}


@pytest.mark.parametrize(
    "left,right",
    [
        ("https://WWW.Example.com:443/a/?utm_source=x#top", "https://example.com/a"),
        ("http://example.com:80/a/", "http://example.com/a"),
        ("https://example.com/a?fbclid=1", "https://example.com/a"),
        ("https://example.com/a/", "https://example.com/a"),
    ],
)
def test_normalised_urls_that_are_the_same_page_compare_equal(left: str, right: str) -> None:
    assert normalise_url(left) == normalise_url(right)


@pytest.mark.parametrize(
    "left,right",
    [
        ("https://example.com/a", "https://example.com/b"),
        ("https://example.com/a?page=1", "https://example.com/a?page=2"),
        ("http://example.com/a", "https://example.com/a"),
    ],
)
def test_different_pages_do_not_compare_equal(left: str, right: str) -> None:
    assert normalise_url(left) != normalise_url(right)


def test_the_line_never_looks_like_an_error_when_nothing_is_found() -> None:
    assert BreadthReport(status="disabled").line() == ""
    assert BreadthReport(status="not_needed").line() == ""
    assert (
        BreadthReport(status="no_new_sources").line() == "widened the search: nothing new"
    )
    assert (
        BreadthReport(status="widened", fetched=2, new_claims=3).line()
        == "widened the search: 2 pages, 3 new claims"
    )
    assert (
        BreadthReport(status="widened", fetched=1, new_claims=1).line()
        == "widened the search: 1 page, 1 new claim"
    )
    assert (
        BreadthReport(status="skipped", skipped_reason="budget").line()
        == "widened the search: skipped (budget)"
    )


def test_the_report_round_trips_through_the_run_state() -> None:
    state = RunState.new("q", run_id="run_test")
    state.breadth = BreadthReport(
        status="widened", queries=["q1", "q2"], fetched=2, new_claims=3, overflow=1
    )
    restored = RunState.model_validate_json(state.model_dump_json())
    assert restored.breadth is not None
    assert restored.breadth.status == "widened"
    assert restored.breadth.new_claims == 3
    assert restored.breadth.line() == "widened the search: 2 pages, 3 new claims"


@pytest.mark.asyncio
async def test_a_disabled_node_changes_nothing() -> None:
    state = RunState.new("q", run_id="run_test")
    ctx = cast(Any, SimpleNamespace(breadth_enabled=False))
    result = await BreadthNode().run(state, ctx)
    assert result.label == "disabled"
    assert state.breadth is not None
    assert state.breadth.status == "disabled"
    assert state.breadth.line() == ""


def test_a_breadth_page_read_keeps_its_share_past_the_retrieval_ceiling(
    tmp_path: Any,
) -> None:
    """Phase 13: the 45 s ceiling bounds retrieval, not the page's read.

    Phase 12 lost the page exactly here: the pass fetched it inside the ceiling
    and then had only the few seconds the ceiling left to analyse it. The page's
    own share (90 s here) is what the extract and its validations run on.
    """
    del tmp_path
    budget = RunBudget(deadline_s=600.0, attempt_timeout_s=90.0)
    budget.started_at = budget.clock() - 100.0
    settings = load_settings(environ={}, env_file=None)
    ctx = cast(
        Any,
        SimpleNamespace(
            budget=budget,
            clock=budget.clock,
            max_sources=4,
            breadth_max_seconds=45.0,
            settings=settings,
            agent=lambda: AgentContext(supervisor=cast(Any, None), settings=settings),
        ),
    )
    agent = _analysis_agent(ctx)
    assert agent.budget is not None
    assert agent.budget.deadline_s <= 90.0
    assert agent.budget.remaining_s() > 45.0
    # Retrieval itself still stops at the pass ceiling.
    assert _stop_reason(ctx, started=ctx.clock() - 100.0, ceiling=45.0) == "ceiling"


def test_the_caps_are_the_phase_caps() -> None:
    assert MAX_TARGETS == 2
    assert MAX_FETCHES == 2


def test_the_api_summary_and_the_cli_row_carry_the_same_line(tmp_path: Any) -> None:
    settings = load_settings(
        environ={
            "MAS_TRACE_DIR": str(tmp_path / "traces"),
            "MAS_LEDGER_DIR": str(tmp_path / "ledger"),
            "MAS_STATE_DIR": str(tmp_path / "state"),
        },
        env_file=None,
    )
    state = RunState.new("q", run_id="run_test")
    state.breadth = BreadthReport(status="widened", fetched=2, new_claims=3)
    summary = RunManager(settings).summary(state)
    assert summary.breadth["line"] == "widened the search: 2 pages, 3 new claims"
    rows = dict(_report_rows(state, {}))
    assert rows["breadth"] == "widened the search: 2 pages, 3 new claims"


def test_the_cli_row_is_absent_when_there_was_no_wider_search() -> None:
    state = RunState.new("q", run_id="run_test")
    assert "breadth" not in dict(_report_rows(state, {}))
    state.breadth = BreadthReport(status="disabled")
    assert "breadth" not in dict(_report_rows(state, {}))
