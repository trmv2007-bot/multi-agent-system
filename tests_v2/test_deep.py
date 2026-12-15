"""Phase 38: deep research, up to a hundred sources, and honest about its cut.

The mode is a research run whose plan is breadth. These cases are the phase's
acceptance properties, at the level the unit tests can hold:

* the mode is parsed by the CLI and its cap is resolved and refused, not clamped;
* the settings refuse a deep default above the hard ceiling;
* the plan fans out to more queries than a research plan, over deterministic
  facets, and a deep run captures pages from many sites rather than one;
* a deep run stops at its own time budget, still answers from what it validated,
  and says how many sources it captured, analysed and used;
* the state is checkpointed per capture and per read page, so a second attempt
  over the same state does not pay for the same page twice;
* the evidence discipline is the research one: a fabricated quote is still
  rejected, and the answer still carries the run's own census.

Every case is offline: a scripted provider stands in for the model and a
scripted web stands in for the search chain and the fetch tool.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.contracts import digest
from mas.evals.runtime import (
    ScriptedProvider,
    ScriptedStep,
    fetch_result,
    fixture_settings,
    open_stores,
)
from mas.runtime.engine import Graph
from mas.runtime.research import (
    DEEP_FACETS,
    DEEP_MODE,
    DEEP_SOURCE_CEILING,
    GatherNode,
    SourceCapError,
    deep_plan_queries,
    deep_queries,
    deep_report,
    research_context,
    research_nodes,
    resolve_source_cap,
)
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.tools.fetch import FetchInput
from mas.tools.registry import Registry, Tool
from mas.tools.search import SearchHit, SearchInput, SearchOutcome

QUESTION = "How did Acme's revenue change in fiscal 2021?"
SITES: tuple[str, ...] = ("alpha.test", "beta.test", "gamma.test", "delta.test")
PAGES_PER_SITE = 3
DEEP_QUERIES: tuple[str, ...] = (
    "acme revenue 2021",
    "acme cloud growth",
    "acme hardware sales",
    "acme margins 2021",
    "acme guidance 2022",
    "acme competitors",
    "acme risks",
    "acme annual report",
)


# ---------------------------------------------------------------------------
# Fixtures: a web of twelve pages over four sites, and a provider that reads
# ---------------------------------------------------------------------------


def _url(site: str, index: int) -> str:
    return f"https://{site}/acme-{index}"


def _pages() -> dict[str, str]:
    pages: dict[str, str] = {}
    number = 0
    for site in SITES:
        for index in range(PAGES_PER_SITE):
            number += 1
            pages[_url(site, index)] = (
                f"Deep fixture page {number}. Acme Corporation reported revenue of "
                f"4.2 billion dollars for the fiscal year 2021 on page {number}, up "
                "12 percent from 2020."
            )
    return pages


def _claim(number: int) -> str:
    return f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 on page {number}."


def _quote(number: int) -> str:
    return f"revenue of 4.2 billion dollars for the fiscal year 2021 on page {number}"


def _page_number(prompt: str) -> int:
    match = re.search(r"Deep fixture page (\d+)", prompt)
    return int(match.group(1)) if match else 1


def _claim_ids(prompt: str) -> list[str]:
    return re.findall(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]", prompt)


def _writer_text(prompt: str) -> str:
    ids = _claim_ids(prompt)
    first = f"[{ids[0]}]" if ids else ""
    second = f"[{ids[1]}]" if len(ids) > 1 else first
    return (
        f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 {first}. "
        f"The figure was reported for page-level detail in 2021 {second}. "
        "Both findings come from the captured pages."
    )


def deep_steps(pages: int, *, after: Callable[[], None] | None = None) -> list[ScriptedStep]:
    """The scripted model for a deep run over ``pages`` fixture pages.

    The writer and the plan are matched first because their prompts are unique
    to them; each page then has one extraction step and one validation step,
    keyed on that page's own sentence and quote.
    """
    steps = [
        ScriptedStep(match="Write the answer now", text_for=_writer_text),
        ScriptedStep(match="You compare pairs of supported claims", payload={"verdicts": []}),
        ScriptedStep(
            match="up to eight queries",
            payload={"queries": list(DEEP_QUERIES)},
            after=after,
        ),
    ]
    for number in range(1, pages + 1):
        steps.append(
            ScriptedStep(
                match=f"Deep fixture page {number}.",
                text=json.dumps({"claims": [{"text": _claim(number), "quote": _quote(number)}]}),
            )
        )
    for number in range(1, pages + 1):
        steps.append(
            ScriptedStep(
                match=_claim(number),
                payload={
                    "verdict": "supported",
                    "reason": "The quote states the figure and the period.",
                    "evidence_quote": _quote(number),
                },
            )
        )
    return steps


def _every_page_search(query: str, max_results: int = 8) -> SearchOutcome:
    """A web where every query returns every page: the engine must dedupe."""
    urls = list(_pages())
    return SearchOutcome(
        query=query,
        provider="scripted",
        results=tuple(SearchHit(title="fixture", url=url) for url in urls[:max_results]),
    )


def deep_registry(*, fetch_hook: Callable[[str], None] | None = None) -> tuple[Registry, list[str]]:
    pages = _pages()
    fetches: list[str] = []
    registry = Registry()

    def do_search(query: str, max_results: int = 8, timeout_s: float = 5.0) -> SearchOutcome:
        return _every_page_search(query, max_results)

    def do_fetch(
        url: str,
        max_bytes: int = 5_000_000,
        timeout_s: float = 20.0,
        allow_private: bool = False,
    ) -> Any:
        fetches.append(url)
        if fetch_hook is not None:
            fetch_hook(url)
        text = pages.get(url)
        if text is None:
            return fetch_result(url, "", status=404)
        return fetch_result(url, text)

    registry.register(
        Tool(
            name="search",
            fn=do_search,
            description="scripted deep search",
            input_model=SearchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=do_fetch,
            description="scripted deep fetch",
            input_model=FetchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    return registry, fetches


def deep_settings(workdir: Path) -> Settings:
    base = fixture_settings(workdir)
    deep = base.deep.model_copy(update={"default_sources": 40, "max_seconds": 3_600.0})
    budgets = base.budgets.model_copy(update={"write_reserve_s": 10.0})
    analysis = base.analysis.model_copy(update={"reserve_per_source_s": 6.0})
    return base.model_copy(update={"deep": deep, "budgets": budgets, "analysis": analysis})


def _run_deep(  # noqa: PLR0913 - one argument per fixture knob
    settings: Settings,
    *,
    steps: Sequence[ScriptedStep],
    cap: int,
    registry: Registry,
    on_context: Callable[[Any], None] | None = None,
    mode: str = DEEP_MODE,
) -> tuple[RunState, str]:
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run(mode, digest(QUESTION))
        state = RunState.new(QUESTION, mode=mode, run_id=run_id)
        store.create_run(state)
        supervisor = Supervisor(
            settings,
            providers={"gateway": ScriptedProvider(list(steps))},
            trace=trace,
            run_id=run_id,
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            supervisor=supervisor,
            max_sources=cap,
        )
        if on_context is not None:
            on_context(ctx)
        graph = Graph(research_nodes(deep=mode == DEEP_MODE), ctx)
        final = asyncio.run(graph.run(state))
    return final, run_id


# ---------------------------------------------------------------------------
# 1. The mode and its cap
# ---------------------------------------------------------------------------


def test_a_deep_cap_defaults_to_forty_and_stops_at_the_ceiling() -> None:
    assert resolve_source_cap("research", None) == 4
    assert resolve_source_cap("research", 7) == 7
    assert resolve_source_cap(DEEP_MODE, None) == 40
    assert resolve_source_cap(DEEP_MODE, 100) == DEEP_SOURCE_CEILING
    assert DEEP_SOURCE_CEILING == 100


def test_a_deep_cap_above_the_ceiling_is_refused_not_clamped() -> None:
    with pytest.raises(SourceCapError) as refused:
        resolve_source_cap(DEEP_MODE, 101)
    assert "at most 100 sources" in str(refused.value)
    with pytest.raises(SourceCapError):
        resolve_source_cap(DEEP_MODE, 0)


def test_the_settings_refuse_a_deep_default_above_the_ceiling() -> None:
    with pytest.raises(ValidationError):
        load_settings(env_file=None, environ={"MAS_DEEP__DEFAULT_SOURCES": "101"})
    settings = load_settings(
        env_file=None,
        environ={"MAS_DEEP__DEFAULT_SOURCES": "100", "MAS_DEEP__MAX_SECONDS": "7200"},
    )
    assert settings.deep.default_sources == 100
    assert settings.deep.max_seconds == 7_200


def test_the_cli_parses_the_deep_mode_and_refuses_a_cap_over_the_ceiling() -> None:
    from mas.runtime.cli import _parser

    parser = _parser()
    args = parser.parse_args(["run", "a question", "--mode", "deep"])
    assert args.mode == "deep"
    assert args.max_sources is None
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "a question", "--mode", "deeper"])


def test_the_api_refuses_a_deep_cap_above_the_ceiling(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    settings = deep_settings(tmp_path)
    app = create_app(settings=settings, config=ApiConfig())
    with TestClient(app) as client:
        too_many = client.post(
            "/runs", json={"question": QUESTION, "mode": "deep", "max_sources": 101}
        )
        assert too_many.status_code == 422
        assert too_many.json()["error"]["kind"] == "invalid_request"
        assert "at most 100 sources" in too_many.json()["error"]["message"]
        research_too_many = client.post(
            "/runs", json={"question": QUESTION, "mode": "research", "max_sources": 11}
        )
        assert research_too_many.status_code == 422
        assert "deep mode" in research_too_many.json()["error"]["message"]


# ---------------------------------------------------------------------------
# 2. The plan's breadth
# ---------------------------------------------------------------------------


def test_a_deep_plan_expands_every_query_over_its_facets() -> None:
    queries, dropped = deep_queries(list(DEEP_QUERIES))
    assert len(queries) > 3
    assert queries[: len(DEEP_QUERIES)] == list(DEEP_QUERIES)
    assert queries[len(DEEP_QUERIES)] == "acme revenue 2021 statistics"
    assert queries[len(DEEP_QUERIES) + 1] == "acme cloud growth statistics"
    assert dropped == 0
    assert len(queries) <= 24


def test_a_facet_the_budget_cannot_hold_is_dropped_and_counted() -> None:
    long_query = "us electric vehicle battery share by quarter 2024"
    queries, dropped = deep_queries([long_query])
    assert dropped >= 1
    assert long_query not in queries
    assert all(len(query.split()) <= 7 for query in queries)
    assert all(not query.endswith(" by") for query in queries)


def test_a_facet_that_would_dangle_a_connector_is_dropped() -> None:
    # The live run cut this to six words and searched "growth 2024 vs statistics".
    queries, dropped = deep_queries(["US EV sales growth 2024 vs 2023"])
    assert queries == ["US EV sales growth 2024 vs 2023"]
    assert dropped == len(DEEP_FACETS) - 1
    assert not any("vs statistics" in query for query in queries)
    short, no_drops = deep_queries(["US EV sales 2024"])
    assert "US EV sales 2024 statistics" in short
    assert no_drops == 0


def test_a_deep_plan_keeps_eight_queries_and_drops_only_the_long_ones() -> None:
    planned = ["a query that is far too long for the engines to accept at all", *DEEP_QUERIES]
    queries, path, dropped = deep_plan_queries(QUESTION, planned)
    assert len(queries) == 8
    assert path == "planned"
    assert dropped == 1


# ---------------------------------------------------------------------------
# 3. The gather's breadth and its per-site ceiling
# ---------------------------------------------------------------------------


def test_a_deep_run_captures_across_many_sites_and_not_one(tmp_path: Path) -> None:
    settings = deep_settings(tmp_path)
    registry, fetches = deep_registry()
    final, _run_id = _run_deep(
        settings,
        steps=deep_steps(len(_pages())),
        cap=12,
        registry=registry,
    )
    report = deep_report(final)
    assert report.cap == 12
    assert report.captured == 12
    assert report.sites == len(SITES)
    counts = [sum(1 for url in fetches if site in url) for site in SITES]
    assert max(counts) == PAGES_PER_SITE
    assert min(counts) == PAGES_PER_SITE
    assert report.queries_issued > 3
    assert final.status == "succeeded"


def test_the_per_site_ceiling_holds_pages_back_for_the_next_round() -> None:
    from mas.runtime.breadth import spread_by_site

    urls = [f"https://one.test/page-{index}" for index in range(6)]
    counts: dict[str, int] = {}
    ordered, held = spread_by_site(urls, counts=counts, allowance=3)
    assert ordered == urls[:3]
    assert held == 3
    assert counts == {"one.test": 3}
    # The next round raises the ceiling and orders what the run does not hold.
    ordered_again, held_again = spread_by_site(urls[3:], counts=counts, allowance=6)
    assert ordered_again == urls[3:]
    assert held_again == 0
    assert counts == {"one.test": 6}


def test_the_site_spread_alternates_between_sites_and_ignores_subdomains() -> None:
    from mas.runtime.breadth import site_key, spread_by_site

    urls = [
        "https://www.alpha.test/a",
        "https://alpha.test/b",
        "https://beta.test/a",
        "https://news.beta.test/b",
    ]
    assert site_key("https://www.alpha.test/a") == "alpha.test"
    assert site_key("https://news.beta.test/b") == "beta.test"
    ordered, held = spread_by_site(urls, counts={}, allowance=None)
    assert held == 0
    assert len(ordered) == len(urls)
    assert ordered[0] == urls[0]
    assert ordered[1] == urls[2]
    assert ordered[2] == urls[1]
    assert ordered[3] == urls[3]


# ---------------------------------------------------------------------------
# 4. The budget: it stops, answers, and says what it cut
# ---------------------------------------------------------------------------


def test_a_deep_run_stops_at_its_budget_and_answers_with_its_census(tmp_path: Path) -> None:
    settings = deep_settings(tmp_path)
    budget: dict[str, Any] = {}

    def expire() -> None:
        ctx = budget["ctx"]
        ctx.budget.started_at = ctx.budget.clock() - (ctx.budget.deadline_s - 30.0)

    registry, _fetches = deep_registry()
    final, _run_id = _run_deep(
        settings,
        steps=deep_steps(len(_pages()), after=expire),
        cap=20,
        registry=registry,
        on_context=lambda ctx: budget.setdefault("ctx", ctx),
    )
    report = deep_report(final)
    assert final.status == "succeeded"
    assert report.stopped_early
    assert report.stop_reason in {"budget", "reservation"}
    assert 1 <= report.captured < report.cap
    assert report.analysed >= 1
    assert report.used >= 1
    assert final.answer is not None and final.answer.text
    assert "Deep research stopped early" in final.answer.text
    assert f"of a {report.cap}-source cap" in final.answer.text
    assert any("stopped early" in note for note in final.notes)
    assert final.degraded is False


def test_a_deep_run_with_no_page_at_all_names_the_budget_not_the_sources(tmp_path: Path) -> None:
    settings = deep_settings(tmp_path)

    def expire_at_once() -> None:
        ctx = budget["ctx"]
        ctx.budget.started_at = ctx.budget.clock() - (ctx.budget.deadline_s - 5.0)

    budget: dict[str, Any] = {}
    registry, fetches = deep_registry()
    final, _run_id = _run_deep(
        settings,
        steps=deep_steps(0, after=expire_at_once),
        cap=20,
        registry=registry,
        on_context=lambda ctx: budget.setdefault("ctx", ctx),
    )
    report = deep_report(final)
    assert fetches == []
    assert report.captured == 0
    assert report.stopped_early
    assert final.answer is not None
    assert final.answer.text == ""
    assert "deep plan issued" in (final.answer.reason or "")
    assert "did not guess" in (final.answer.reason or "")


# ---------------------------------------------------------------------------
# 5. The checkpoint: the state, not the trace, is what a resume reads
# ---------------------------------------------------------------------------


def test_a_deep_run_checkpoints_the_state_before_every_next_fetch(tmp_path: Path) -> None:
    settings = deep_settings(tmp_path)
    seen: list[int] = []
    holder: dict[str, Any] = {}

    def hook(url: str) -> None:
        store = holder["store"]
        seen.append(len(store.load_state(holder["run_id"]).sources))

    registry, _fetches = deep_registry(fetch_hook=hook)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run(DEEP_MODE, digest(QUESTION))
        state = RunState.new(QUESTION, mode=DEEP_MODE, run_id=run_id)
        store.create_run(state)
        holder.update(store=store, run_id=run_id)
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            supervisor=Supervisor(
                settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
            ),
            max_sources=8,
        )
        final = asyncio.run(GatherNode(deep=True).run(state, ctx)).state
        persisted = store.load_state(run_id)
    assert seen == list(range(len(seen)))
    assert len(seen) >= 3
    assert len(persisted.sources) == len(final.sources)
    assert deep_report(persisted).captured == 8


def test_a_second_attempt_over_the_same_state_does_not_fetch_the_pages_again(
    tmp_path: Path,
) -> None:
    settings = deep_settings(tmp_path)
    registry, fetches = deep_registry()
    final, run_id = _run_deep(
        settings,
        steps=deep_steps(len(_pages())),
        cap=6,
        registry=registry,
    )
    first = list(fetches)
    assert len(first) == 6
    registry_again, fetches_again = deep_registry()
    with open_stores(settings) as (trace, store):
        resumed = store.load_state(run_id)
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry_again,
            supervisor=Supervisor(
                settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
            ),
            max_sources=6,
        )
        again = asyncio.run(GatherNode(deep=True).run(resumed, ctx)).state
    assert fetches_again == []
    assert len([source for source in again.sources if source.ok]) == 6
    assert deep_report(again).stop_reason == "cap"
    assert final.status == "succeeded"


# ---------------------------------------------------------------------------
# 6. The evidence discipline is the research one
# ---------------------------------------------------------------------------


def test_a_fabricated_quote_is_still_rejected_in_a_deep_run(tmp_path: Path) -> None:
    settings = deep_settings(tmp_path)
    steps = [
        ScriptedStep(match="Write the answer now", text_for=_writer_text),
        ScriptedStep(
            match="up to eight queries",
            payload={"queries": list(DEEP_QUERIES)},
        ),
        ScriptedStep(
            match="Deep fixture page 1.",
            text=json.dumps(
                {
                    "claims": [
                        {
                            "text": _claim(1),
                            "quote": "revenue of nine trillion dollars in 1999",
                        }
                    ]
                }
            ),
        ),
    ]
    registry, _fetches = deep_registry()
    final, _run_id = _run_deep(settings, steps=steps, cap=1, registry=registry)
    assert final.counters.claims_rejected >= 1
    assert final.counters.claims_extracted == 0
    assert final.answer is not None and final.answer.text == ""
    assert any("no claim" in (final.answer.reason or "") for _ in [0])


def test_the_deep_census_counts_the_sources_the_answer_cites(tmp_path: Path) -> None:
    settings = deep_settings(tmp_path)
    registry, _fetches = deep_registry()
    final, run_id = _run_deep(
        settings,
        steps=deep_steps(len(_pages())),
        cap=6,
        registry=registry,
    )
    report = deep_report(final)
    assert final.answer is not None
    cited = set(final.answer.cited_claim_ids)
    assert cited
    assert report.used >= 1
    assert report.captured == 6
    assert report.analysed == 6
    with open_stores(settings) as (_trace, store):
        assert deep_report(store.load_state(run_id)).cap == 6
