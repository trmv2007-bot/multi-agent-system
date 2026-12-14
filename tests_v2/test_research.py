"""The research graph's decisions: a bad plan, a dead URL, no evidence."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from mas.evals.runtime import (
    SNAPSHOT_TEXT,
    URL_A,
    ScriptedProvider,
    ScriptedStep,
    fetch_result,
    fixture_settings,
    open_stores,
    research_fixture,
    research_registry,
    run_graph,
    scripted_registry,
)
from mas.runtime.breadth import capture_page
from mas.runtime.engine import Graph
from mas.runtime.queries import SHAPED_AFTER_PLAN_FAILURE, SHAPED_FOR_BUDGET
from mas.runtime.research import (
    EXTERNAL_PERMISSIONS,
    GatherNode,
    PlanNode,
    normalise_queries,
    research_context,
    research_nodes,
)
from mas.runtime.state import RunState
from mas.settings import Settings
from mas.supervisor import Supervisor, SupervisorError, SupervisorResult
from mas.tools.fetch import FetchInput
from mas.tools.registry import DefaultPermissions, Registry, Tool, ToolTimeoutError
from mas.tools.search import SearchHit, SearchOutcome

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
        "How did US electric vehicle sales change in 2024 and what drove the growth in that market?"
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
        [ScriptedStep(match="Return the JSON object", payload={"queries": ["acme revenue 2021"]})]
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


# ---------------------------------------------------------------------------
# Retrieval: the plan's queries, a timed-out capture, a challenge page
# ---------------------------------------------------------------------------


class _QueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    max_results: int = 6


def _gather_registry(
    *,
    results: dict[str, list[str]],
    pages: dict[str, str],
    timeout_once: list[str] | None = None,
    challenge: set[str] | None = None,
) -> tuple[Registry, list[str], list[str]]:
    """A registry for the gather-only tests: the real tool contract, a scripted web."""
    searches: list[str] = []
    fetches: list[str] = []
    timed_out = list(timeout_once or ())
    challenges = set(challenge or ())

    def search(query: str, max_results: int = 6) -> SearchOutcome:
        searches.append(query)
        return SearchOutcome(
            query=query,
            results=tuple(
                SearchHit(title="result", url=url) for url in results.get(query, ())[:max_results]
            ),
        )

    def fetch_page(
        url: str,
        max_bytes: int = 5_000_000,
        timeout_s: float = 20.0,
        allow_private: bool = False,
    ) -> object:
        fetches.append(url)
        if url in timed_out:
            timed_out.remove(url)
            raise ToolTimeoutError("fetch", 5.0)
        if url in challenges:
            return fetch_result(url, "Checking your browser - reCAPTCHA")
        return fetch_result(url, pages.get(url, ""))

    registry = Registry()
    registry.register(
        Tool(
            name="search",
            fn=search,
            description="scripted search",
            input_model=_QueryInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=fetch_page,
            description="scripted fetch",
            input_model=FetchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    return registry, searches, fetches


def _run_gather(
    settings: Settings,
    *,
    question: str,
    queries: list[str],
    registry: Registry,
    max_sources: int = 4,
) -> RunState:
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            max_sources=max_sources,
        )
        state = RunState.new(question, run_id=run_id)
        state.queries = list(queries)
        final = asyncio.run(Graph([GatherNode()], ctx).run(state))
    return final


def test_a_two_query_plan_searches_both_before_filling_the_budget(tmp_path: Path) -> None:
    """The first query has four results; the second must still be searched."""
    settings = fixture_settings(tmp_path, deadline_s=600.0)
    germany = "germany nominal gdp 2024"
    japan = "japan nominal gdp 2024"
    german_urls = [f"https://fixture.test/de/{index}" for index in range(4)]
    japan_urls = ["https://fixture.test/jp/0"]
    registry, searches, _ = _gather_registry(
        results={germany: german_urls, japan: japan_urls},
        pages={
            **{url: f"Germany {index}" for index, url in enumerate(german_urls)},
            japan_urls[0]: "Japan 4.03 trillion",
        },
    )

    final = _run_gather(
        settings,
        question="How do Germany's and Japan's nominal GDP compare in 2024?",
        queries=[germany, japan],
        registry=registry,
    )

    assert searches == [germany, japan]
    captured = [source.url for source in final.sources if source.ok]
    assert len(captured) == 4
    assert any(url in german_urls for url in captured)
    assert any(url in japan_urls for url in captured)


def test_a_timed_out_capture_is_retried_once(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    url = "https://fixture.test/fy24-q4.pdf"
    registry, _, fetches = _gather_registry(
        results={"apple q4 fy2024": [url]},
        pages={url: "Fourth quarter net sales were 94.9 billion dollars."},
        timeout_once=[url],
    )

    final = _run_gather(
        settings,
        question="What were Apple's fourth-quarter fiscal 2024 results?",
        queries=["apple q4 fy2024"],
        registry=registry,
        max_sources=1,
    )

    assert fetches == [url, url]
    assert final.counters.sources_fetched == 1
    assert any("timed out; retrying once" in note for note in final.notes)
    assert any("succeeded after a timeout" in note for note in final.notes)


def test_a_capture_that_times_out_twice_is_not_retried_again(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    url = "https://fixture.test/fy24-q4.pdf"
    registry, _, fetches = _gather_registry(
        results={"apple q4 fy2024": [url]},
        pages={url: "Fourth quarter net sales were 94.9 billion dollars."},
        timeout_once=[url, url],
    )

    final = _run_gather(
        settings,
        question="What were Apple's fourth-quarter fiscal 2024 results?",
        queries=["apple q4 fy2024"],
        registry=registry,
        max_sources=1,
    )

    assert fetches == [url, url]
    assert final.counters.sources_fetched == 0
    assert final.sources and final.sources[0].error is not None


def test_a_challenge_page_is_a_failed_capture(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    challenge_url = "https://fixture.test/challenge"
    registry, _, _ = _gather_registry(results={}, pages={}, challenge={challenge_url})
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        ctx = research_context(settings, trace=trace, store=store, run_id=run_id, registry=registry)
        state = RunState.new("Does a challenge page count as a source?", run_id=run_id)
        source, error = capture_page(state, ctx, challenge_url, prefix="gather")

    assert error is not None and "challenge" in error
    assert source.ok is False
    assert source.sha256 == ""
    assert [item for item in state.sources if item.ok] == []


def test_gather_moves_past_a_challenge_page_to_the_next_candidate(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path, deadline_s=600.0)
    challenge_url = "https://fixture.test/challenge"
    registry, _, fetches = _gather_registry(
        results={"acme revenue 2021": [challenge_url, URL_A]},
        pages={URL_A: SNAPSHOT_TEXT},
        challenge={challenge_url},
    )

    final = _run_gather(
        settings,
        question="How did Acme's revenue change in 2021?",
        queries=["acme revenue 2021"],
        registry=registry,
        max_sources=2,
    )

    assert fetches == [challenge_url, URL_A]
    assert final.counters.sources_fetched == 1
    assert [source.url for source in final.sources if source.ok] == [URL_A]


RELATION_QUESTION = "How much warming did the report find?"
RELATION_QUERY = "report warming 1850-1900"
RELATION_URL = "https://fixture.test/report"
RELATION_PAGE = (
    "The report states approximately 1.1 C of warming between 1850-1900, according "
    "to the assessment's own summary of the findings."
)
RELATION_CLAIM = "The report states approximately 1.1C of warming between 1850-1900."
RELATION_QUOTE = "approximately 1.1 C of warming between 1850-1900"

NO_RELATION_URL = "https://fixture.test/statement"
NO_RELATION_QUERY = "rate held 2024"
NO_RELATION_PAGE = (
    "The statement says the rate was held at 5 percent in 2024, unchanged from the prior meeting."
)
NO_RELATION_CLAIM = "The rate was held at 5 percent in 2024."
NO_RELATION_QUOTE = "the rate was held at 5 percent in 2024"

ATTACHMENT_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "p31" / "q1_attachment.json").read_text(encoding="utf-8")
)
ATTACHMENT_QUERY = "federal funds target range December 2024"
DIRECTIVE_URL = ATTACHMENT_FIXTURE["directive"]["url"]
STATEMENT_URL = ATTACHMENT_FIXTURE["statement"]["url"]
ATTACHMENT_CLAIM = ATTACHMENT_FIXTURE["claim_text"]
ATTACHMENT_DIRECTIVE_QUOTE = ATTACHMENT_FIXTURE["directive"]["quote"]
ATTACHMENT_DECISION_QUOTE = ATTACHMENT_FIXTURE["statement"]["quote"]
ATTACHMENT_DIRECTIVE_PAGE = ATTACHMENT_FIXTURE["directive"]["text"]
ATTACHMENT_STATEMENT_PAGE = ATTACHMENT_FIXTURE["statement"]["text"]

_MARKER = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")


def _cite(prompt: str, sentence: str) -> str:
    """The sentence, its final punctuation, then the first marker the prompt lists."""
    ids = _MARKER.findall(prompt)
    marker = f"[{ids[0]}]" if ids else ""
    return f"{sentence}. {marker}"


def _supported(claim_text: str, quote: str) -> ScriptedStep:
    return ScriptedStep(
        match=claim_text,
        payload={
            "verdict": "supported",
            "reason": "The quote states the claim.",
            "evidence_quote": quote,
        },
    )


def test_a_changed_temporal_relation_is_rewritten_to_the_quoted_one(tmp_path: Path) -> None:
    """Q5's shape: the quote says ``between``, the answer says ``since``."""
    settings = fixture_settings(tmp_path, deadline_s=600.0)
    registry = scripted_registry(
        pages={RELATION_URL: RELATION_PAGE},
        results={RELATION_QUERY: [RELATION_URL]},
    )
    provider = ScriptedProvider(
        [
            ScriptedStep(match="Return the JSON object", payload={"queries": [RELATION_QUERY]}),
            ScriptedStep(
                match=RELATION_PAGE,
                text=json.dumps({"claims": [{"text": RELATION_CLAIM, "quote": RELATION_QUOTE}]}),
            ),
            ScriptedStep(
                match="Write the answer now",
                text_for=lambda prompt: _cite(
                    prompt,
                    "The report states approximately 1.1 C of warming since 1850-1900",
                ),
            ),
            ScriptedStep(
                match="You correct sentences",
                text_for=lambda prompt: json.dumps(
                    {
                        "sentences": [
                            {
                                "index": 1,
                                "text": (
                                    "The report states approximately 1.1 C of warming "
                                    "between 1850-1900 "
                                    f"[{_MARKER.findall(prompt)[0]}]"
                                ),
                            }
                        ]
                    }
                ),
            ),
            _supported(RELATION_CLAIM, RELATION_QUOTE),
        ]
    )
    final, _ = run_graph(
        settings,
        nodes=research_nodes(),
        provider=provider,
        registry=registry,
        question=RELATION_QUESTION,
    )
    text = final.answer.text if final.answer is not None else ""
    assert "since 1850-1900" not in text
    assert "between 1850-1900" in text
    assert final.fidelity is not None
    assert [flag.relation for flag in final.fidelity.relation_violations] == ["since"]
    assert [record.relations for record in final.fidelity.relation_repairs] == [["since"]]
    assert final.fidelity.checked_relations == 1
    assert "relation_repaired" in [cause.code for cause in final.degraded_causes]


def test_a_quote_without_a_relation_leaves_the_writer_free(tmp_path: Path) -> None:
    """The guard: the quote's period is bare, so ``since`` is not contradicted."""
    settings = fixture_settings(tmp_path, deadline_s=600.0)
    registry = scripted_registry(
        pages={NO_RELATION_URL: NO_RELATION_PAGE},
        results={NO_RELATION_QUERY: [NO_RELATION_URL]},
    )
    provider = ScriptedProvider(
        [
            ScriptedStep(match="Return the JSON object", payload={"queries": [NO_RELATION_QUERY]}),
            ScriptedStep(
                match=NO_RELATION_PAGE,
                text=json.dumps(
                    {"claims": [{"text": NO_RELATION_CLAIM, "quote": NO_RELATION_QUOTE}]}
                ),
            ),
            ScriptedStep(
                match="Write the answer now",
                text_for=lambda prompt: _cite(prompt, "The rate was held at 5 percent since 2024"),
            ),
            _supported(NO_RELATION_CLAIM, NO_RELATION_QUOTE),
        ]
    )
    final, _ = run_graph(
        settings,
        nodes=research_nodes(),
        provider=provider,
        registry=registry,
        question="At what level was the rate held in 2024?",
    )
    assert final.answer is not None
    assert final.answer.cited_claim_ids == [final.claims[0]]
    assert final.fidelity is not None and final.fidelity.clean
    assert final.degraded is False


def test_the_answer_cites_the_page_that_decided_the_range(tmp_path: Path) -> None:
    """Q1's shape: extraction drew the setting from the Desk directive."""
    settings = fixture_settings(tmp_path, deadline_s=600.0)
    registry = scripted_registry(
        pages={
            DIRECTIVE_URL: ATTACHMENT_DIRECTIVE_PAGE,
            STATEMENT_URL: ATTACHMENT_STATEMENT_PAGE,
        },
        results={ATTACHMENT_QUERY: [DIRECTIVE_URL, STATEMENT_URL]},
    )
    provider = ScriptedProvider(
        [
            ScriptedStep(match="Return the JSON object", payload={"queries": [ATTACHMENT_QUERY]}),
            ScriptedStep(
                match=ATTACHMENT_DIRECTIVE_PAGE,
                text=json.dumps(
                    {
                        "claims": [
                            {
                                "text": ATTACHMENT_CLAIM,
                                "quote": ATTACHMENT_DIRECTIVE_QUOTE,
                            }
                        ]
                    }
                ),
            ),
            ScriptedStep(
                match=ATTACHMENT_STATEMENT_PAGE,
                text=json.dumps({"claims": []}),
            ),
            ScriptedStep(
                match=ATTACHMENT_STATEMENT_PAGE,
                text=json.dumps({"claims": []}),
            ),
            ScriptedStep(
                match="Write the answer now",
                text_for=lambda prompt: _cite(
                    prompt,
                    "The Federal Open Market Committee set the federal funds target "
                    "range at 4-1/4 to 4-1/2 percent",
                ),
            ),
            _supported(ATTACHMENT_CLAIM, ATTACHMENT_DECISION_QUOTE),
        ]
    )
    final, _ = run_graph(
        settings,
        nodes=research_nodes(),
        provider=provider,
        registry=registry,
        question=ATTACHMENT_FIXTURE["question"],
    )
    assert any(note.startswith("attachment: 1 claim(s)") for note in final.notes)
    assert final.answer is not None
    cited = final.answer.cited_claim_ids
    assert len(cited) == 1
    statement = next(source for source in final.sources if source.url == STATEMENT_URL)
    directive = next(source for source in final.sources if source.url == DIRECTIVE_URL)
    assert final.claim_sources[cited[0]] == statement.source_id
    assert final.claim_sources[cited[0]] != directive.source_id
    assert cited[0] in final.claims
