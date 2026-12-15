"""The ``deep`` eval suite: a scripted deep run over a fixture set, offline.

Every case runs the real phase-38 code — the deep planner and its facet
expansion, the round-based gather, the site spread, the checkpoint, the real
extract and validate agents, the real consistency detector and the real writer
— with a scripted provider standing in for the model and a twelve-page web
standing in for the network. The only things fixed are the answers a model
would give and the pages a search would return.

Two scenarios, the phase's two promises:

``cap``     a deep run searches many queries, captures its cap across several
            sites rather than one, reads every page it captured, and its answer
            carries the census of what it used.
``budget``  a deep run whose clock runs out mid-plan stops, answers from what it
            validated, and says in the answer itself that it stopped early and
            how many sources it captured, analysed and used.

Case spec keys:

* ``scenario`` — ``cap`` or ``budget``;
* ``cap`` — how many pages the run may capture (default 12);
* ``deadline_s`` — the run's wall clock (default 120);
* ``resume_with`` — a second gather over the same state, to prove the checkpoint.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from mas.contracts import digest
from mas.evals.runtime import (
    ScriptedProvider,
    ScriptedStep,
    fetch_result,
    open_stores,
)
from mas.runtime.engine import Graph
from mas.runtime.research import (
    DEEP_MODE,
    GatherNode,
    deep_report,
    research_context,
    research_nodes,
)
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.tools.fetch import FetchInput
from mas.tools.registry import Registry, Tool
from mas.tools.search import SearchHit, SearchInput, SearchOutcome

QUESTION: Final = "How did Acme's revenue change in fiscal 2021?"
SITES: Final[tuple[str, ...]] = ("alpha.test", "beta.test", "gamma.test", "delta.test")
PAGES_PER_SITE: Final = 3
PLANNED: Final[tuple[str, ...]] = (
    "acme revenue 2021",
    "acme cloud growth",
    "acme hardware sales",
    "acme margins 2021",
    "acme guidance 2022",
    "acme competitors",
    "acme risks",
    "acme annual report",
)
HTTP_ERROR_THRESHOLD: Final = 400
RESULTS_PER_QUERY: Final = 8


def run_deep(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one deep case and return what was observed."""
    scenario = str(spec.get("scenario", "cap"))
    if scenario == "cap":
        return _run(Path(workdir), cap=int(spec.get("cap", 12)), expire_after=None)
    if scenario == "budget":
        return _run(
            Path(workdir),
            cap=int(spec.get("cap", 20)),
            expire_after=int(spec.get("expire_after", 6)),
        )
    raise ValueError(f"unknown deep scenario {scenario!r}")


# ---------------------------------------------------------------------------
# The fixture web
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


def _claim_ids(prompt: str) -> list[str]:
    return re.findall(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]", prompt)


def _writer_text(prompt: str) -> str:
    ids = _claim_ids(prompt)
    first = f"[{ids[0]}]" if ids else ""
    second = f"[{ids[1]}]" if len(ids) > 1 else first
    return (
        f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 {first}. "
        f"The same figure was reported for the year in page-level detail {second}. "
        "Both findings come from the captured pages."
    )


def _steps(pages: int) -> list[ScriptedStep]:
    steps = [
        ScriptedStep(match="Write the answer now", text_for=_writer_text),
        ScriptedStep(match="You compare pairs of supported claims", payload={"verdicts": []}),
        ScriptedStep(match="up to eight queries", payload={"queries": list(PLANNED)}),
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


@dataclass
class _Web:
    """The scripted web, with the two hooks the cases need."""

    pages: Mapping[str, str]
    searches: list[str]
    fetches: list[str]
    expire_after_search: int | None = None
    on_expire: Callable[[], None] | None = None

    def search(
        self, query: str, max_results: int = RESULTS_PER_QUERY, timeout_s: float = 5.0
    ) -> Any:
        self.searches.append(query)
        if (
            self.expire_after_search is not None
            and len(self.searches) == self.expire_after_search
            and self.on_expire is not None
        ):
            self.on_expire()
        urls = list(self.pages)[:max_results]
        return SearchOutcome(
            query=query,
            provider="scripted",
            results=tuple(SearchHit(title="fixture", url=url) for url in urls),
        )

    def fetch(
        self,
        url: str,
        max_bytes: int = 5_000_000,
        timeout_s: float = 20.0,
        allow_private: bool = False,
    ) -> Any:
        self.fetches.append(url)
        text = self.pages.get(url)
        if text is None:
            return fetch_result(url, "", status=404)
        return fetch_result(url, text)


def _registry(web: _Web) -> Registry:
    registry = Registry()
    registry.register(
        Tool(
            name="search",
            fn=web.search,
            description="scripted deep search",
            input_model=SearchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=web.fetch,
            description="scripted deep fetch",
            input_model=FetchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    return registry


def _settings(workdir: Path, *, deadline_s: float) -> Settings:
    base = load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": "eval-key-not-real",
            "MAS_BUDGETS__RUN_DEADLINE_S": str(deadline_s),
            "MAS_BUDGETS__WRITE_RESERVE_S": "10",
            "MAS_ANALYSIS__RESERVE_PER_SOURCE_S": "6",
        },
    )
    return base


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def _run(
    workdir: Path,
    *,
    cap: int,
    expire_after: int | None,
) -> Mapping[str, Any]:
    settings = _settings(workdir, deadline_s=120.0)
    web = _Web(pages=_pages(), searches=[], fetches=[], expire_after_search=expire_after)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run(DEEP_MODE, digest(QUESTION))
        state = RunState.new(QUESTION, mode=DEEP_MODE, run_id=run_id)
        store.create_run(state)
        supervisor = Supervisor(
            settings,
            providers={"gateway": ScriptedProvider(_steps(len(_pages())))},
            trace=trace,
            run_id=run_id,
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=_registry(web),
            supervisor=supervisor,
            max_sources=cap,
        )
        if expire_after is not None:
            web.on_expire = lambda: setattr(
                ctx.budget,
                "started_at",
                ctx.budget.clock() - (ctx.budget.deadline_s - 30.0),
            )
        graph = Graph(research_nodes(deep=True), ctx)
        final = asyncio.run(graph.run(state))
        persisted = store.load_state(run_id)
        again = _second_gather(settings, trace, store, run_id, web, cap=cap)
        events = [event.kind for event in trace.read(run_id)]
    report = deep_report(final)
    answer = final.answer
    text = answer.text if answer is not None else ""
    return {
        "status": final.status,
        "outcome": final.outcome,
        "degraded": final.degraded,
        "cap": report.cap,
        "captured": report.captured,
        "analysed": report.analysed,
        "used": report.used,
        "sites": report.sites,
        "queries_total": len(report.queries),
        "queries_issued": report.queries_issued,
        "stopped_early": report.stopped_early,
        "stop_reason": report.stop_reason,
        "site_held": report.site_held,
        "answer": text,
        "answer_words": answer.word_count if answer is not None else 0,
        "empty_reason": (answer.reason or "") if answer is not None else "",
        "census_line": text.split("\n\n")[-1] if text else "",
        "persisted_cap": deep_report(persisted).cap,
        "persisted_sources": len([source for source in persisted.sources if source.ok]),
        "second_fetches": again,
        "notes": final.notes,
        "stop_notes": [note for note in final.notes if "stopped early" in note],
        "events": events,
    }


def _second_gather(  # noqa: PLR0913 - the stores the second attempt needs
    settings: Settings,
    trace: Any,
    store: Any,
    run_id: str,
    web: _Web,
    *,
    cap: int,
) -> int:
    """Gather again over the run's own state, and report what it fetched."""
    before = len(web.fetches)
    resumed = store.load_state(run_id)
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=_registry(web),
        supervisor=Supervisor(
            settings,
            providers={"gateway": ScriptedProvider([])},
            trace=trace,
            run_id=run_id,
        ),
        max_sources=cap,
    )
    asyncio.run(GatherNode(deep=True).run(resumed, ctx))
    return len(web.fetches) - before


__all__ = ["run_deep"]
