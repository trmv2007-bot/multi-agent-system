"""The research graph's decisions: a bad plan, a dead URL, no evidence."""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from mas.evals.runtime import (
    SNAPSHOT_TEXT,
    URL_A,
    ScriptedProvider,
    ScriptedStep,
    fixture_settings,
    open_stores,
    research_fixture,
    research_registry,
    run_graph,
    scripted_registry,
)
from mas.runtime.engine import Graph
from mas.runtime.queries import SHAPED_AFTER_PLAN_FAILURE, SHAPED_FOR_BUDGET
from mas.runtime.research import (
    EXTERNAL_PERMISSIONS,
    PlanNode,
    normalise_queries,
    research_context,
    research_nodes,
)
from mas.runtime.state import RunState
from mas.settings import Settings
from mas.supervisor import Supervisor, SupervisorError, SupervisorResult
from mas.tools.fetch import FetchInput
from mas.tools.registry import DefaultPermissions, Registry, Tool
from mas.tools.search import SearchOutcome

RUN = "run_01M90RM4WMNRYCF223PDCRZDKG"


class _BrokenPlanner:
    """A supervisor whose only call fails, with an honest health report."""

    def call(self, *args: object, **kwargs: object) -> SupervisorResult:
        raise SupervisorError("classify", attempts=1, last_kind="auth", links_tried=["gateway"])

    def health(self) -> object:
        class _Health:
            calls = 1
            retries = 0

        return _Health()


class _EmptySearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    max_results: int = 6


def _no_results_registry() -> Registry:
    registry = Registry()
    registry.register(
        Tool(
            name="search",
            fn=lambda query, max_results=6: SearchOutcome(
                query=query, results=(), state="no_results"
            ),
            description="a search that ran and returned nothing",
            input_model=_EmptySearchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    return registry


def test_a_planner_that_returns_nothing_falls_back_to_the_question() -> None:
    assert normalise_queries([], "How did Acme grow?") == ["How did Acme grow?"]
    assert normalise_queries(["", "  ", 3], " q ") == ["q"]


def test_a_planner_with_too_many_queries_is_capped_and_deduplicated() -> None:
    assert normalise_queries(["a", "a", "b", "c", "d"], "q") == ["a", "b", "c"]


def test_a_planner_model_failure_is_a_shaped_plan(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=scripted_registry(pages={}, results={}),
            supervisor=_BrokenPlanner(),  # type: ignore[arg-type]
        )
        state = RunState.new("How did Acme grow?", run_id=run_id)
        final = (asyncio.run(PlanNode().run(state, ctx))).state
        assert final.queries == ["Acme grow"]
        assert final.plan_path == SHAPED_AFTER_PLAN_FAILURE
        assert any("planner model failed" in note for note in final.notes)
        events = [event.kind for event in trace.read(run_id)]
        assert "plan.queries" in events


def test_a_planner_query_over_the_budget_is_shaped_and_tried_first(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    long_query = (
        "How did US electric vehicle sales change in 2024 and what drove the growth "
        "in that market?"
    )
    provider = ScriptedProvider(
        [
            ScriptedStep(
                match="turn a research question",
                payload={"queries": [long_query, "US EV sales 2024"]},
            )
        ]
    )
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=scripted_registry(pages={}, results={}),
            supervisor=supervisor,
        )
        state = RunState.new("How did US electric vehicle sales change in 2024?", run_id=run_id)
        final = (asyncio.run(PlanNode().run(state, ctx))).state
        assert final.plan_path == SHAPED_FOR_BUDGET
        assert final.queries[0] == "US electric vehicle sales change 2024"
        assert final.queries[1] == long_query
        assert len(final.queries) == 3
        assert any("over the search budget" in note for note in final.notes)


def test_a_failed_fetch_is_recorded_and_the_run_continues(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    registry = scripted_registry(
        pages={URL_A: SNAPSHOT_TEXT},
        results={"acme revenue 2021": [URL_A, "https://fixture.test/broken"]},
        fail_urls=["https://fixture.test/broken"],
    )
    provider = ScriptedProvider(research_fixture(include_second_source=False))
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            supervisor=supervisor,
        )
        final = asyncio.run(
            Graph(research_nodes(), ctx).run(
                RunState.new("How did Acme's revenue change in 2021?", run_id=run_id)
            )
        )
        assert final.status == "succeeded"
        assert final.counters.sources_fetched == 1
        assert final.counters.sources_failed == 1
        assert any("fetch failed" in note for note in final.notes)
        assert final.answer is not None and final.answer.text


def test_the_permissions_policy_grants_the_external_effects_the_graph_needs() -> None:
    tool = Tool(
        name="fetch",
        fn=lambda **kwargs: None,
        description="x",
        input_model=FetchInput,
        effect="external",
    )
    assert EXTERNAL_PERMISSIONS.allow(tool, {}) is True
    assert DefaultPermissions().allow(tool, {}) is False


def test_the_research_graph_has_the_documented_node_order() -> None:
    assert [node.name for node in research_nodes()] == [
        "plan",
        "gather",
        "extract",
        "validate",
        "breadth",
        "consistency",
        "write",
        "finish",
    ]
    assert [node.name for node in research_nodes(breadth=False)] == [
        "plan",
        "gather",
        "extract",
        "validate",
        "consistency",
        "write",
        "finish",
    ]


def test_zero_supported_claims_is_a_success_with_an_empty_answer(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        provider = ScriptedProvider(
            research_fixture(verdicts={"a": "contradicted", "b": "contradicted"})
        )
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=research_registry(),
            supervisor=supervisor,
        )
        final = asyncio.run(
            Graph(research_nodes(), ctx).run(
                RunState.new("How did Acme's revenue change in 2021?", run_id=run_id)
            )
        )
        assert final.status == "succeeded"
        assert final.answer is not None
        assert final.answer.text == ""
        assert final.answer.reason is not None and "no evidence" in final.answer.reason
        assert "write" not in provider.roles


def test_an_extraction_with_no_claims_names_the_extractor_not_the_validator(
    tmp_path: Path,
) -> None:
    settings = fixture_settings(tmp_path)
    provider = ScriptedProvider(
        [
            ScriptedStep(
                match="Return the JSON object", payload={"queries": ["acme revenue 2021"]}
            ),
            ScriptedStep(match="Acme Corporation reported revenue", payload={"claims": []}),
        ]
    )
    final, _ = run_graph(
        settings,
        nodes=research_nodes(),
        provider=provider,
        registry=research_registry(include_second_source=False),
    )
    assert final.status == "succeeded"
    assert final.counters.sources_fetched == 1
    assert final.counters.claims_extracted == 0
    assert final.answer is not None
    assert final.answer.reason is not None
    assert "the extractor produced no claim" in final.answer.reason
    assert "validator" not in final.answer.reason


def test_no_captured_source_still_blames_search(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    provider = ScriptedProvider(
        [
            ScriptedStep(
                match="Return the JSON object", payload={"queries": ["acme revenue 2021"]}
            )
        ]
    )
    final, _ = run_graph(
        settings,
        nodes=research_nodes(),
        provider=provider,
        registry=_no_results_registry(),
    )
    assert final.status == "succeeded"
    assert final.counters.sources_fetched == 0
    assert final.answer is not None
    assert final.answer.reason is not None
    assert "the search ran and returned no results" in final.answer.reason
    assert "extractor" not in final.answer.reason


def _settings_with_a_web() -> Registry:
    return research_registry()


def test_the_context_grants_external_effects_to_the_default_registry(tmp_path: Path) -> None:
    settings: Settings = fixture_settings(tmp_path)
    with open_stores(settings) as (trace, store):
        ctx = research_context(settings, trace=trace, store=store, run_id=RUN)
        assert ctx.permissions is EXTERNAL_PERMISSIONS
        assert ctx.registry.names() == ("search", "fetch")
        assert _settings_with_a_web().names() == ("search", "fetch")
