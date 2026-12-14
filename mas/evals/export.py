"""The ``export`` eval suite: one answer, one file, every quote inside it.

Two cases, both offline, over the same scripted model and web the runtime suite
uses. They measure the export as the thing a stranger opens rather than as a
serialiser:

* **every cited claim's evidence is in the file** — the answer's own markers
  number the claims one for one, and each claim's quote, its source's address
  and the capture's sha256 are present, in a document with no script and no
  link to fetch;
* **the disclosures survive the trip** — a run that recorded a failed step and a
  one-sided split prints both, in the words the state recorded, so a reader who
  was not there is not given a cleaner answer than the run gave.

The second case sets the disclosure fields on the finished run's state before
exporting. That is deliberate: the run's own pipeline writes those fields, and
what this case asserts is the *renderer* — that a recorded cause and a recorded
one-sided split reach the page — not that a scripted run can fail. The first
case asserts the opposite direction with no editing at all.
"""

from __future__ import annotations

import asyncio
import html
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from mas.contracts import digest
from mas.evals.runtime import (
    QUESTION,
    ScriptedProvider,
    fixture_settings,
    open_stores,
    research_fixture,
    research_registry,
)
from mas.ledger.store import LedgerStore
from mas.runtime.contested import ContestedReport, ContraryPlan, Shape, Sides, disclosure
from mas.runtime.engine import Graph
from mas.runtime.export import build_export
from mas.runtime.research import research_context, research_nodes
from mas.runtime.state import DegradedCause, RunState, status_line
from mas.settings import Settings
from mas.supervisor import Supervisor


def _run(
    settings: Settings,
    *,
    question: str,
    steps: list[Any],
    registry: Any,
) -> tuple[RunState, str]:
    """One scripted research run, through the real graph, trace, ledger and guard."""
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", digest(question))
        state = RunState.new(question, mode="research", run_id=run_id)
        store.create_run(state)
        supervisor = Supervisor(
            settings,
            providers={"gateway": ScriptedProvider(steps)},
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
            breadth=False,
        )
        final = asyncio.run(Graph(research_nodes(breadth=False), ctx).run(state))
    return final, run_id


def _one_sided(state: RunState, claim_ids: list[str]) -> ContestedReport:
    """A contested question whose captured claims all sit on one side."""
    return ContestedReport(
        shape=Shape(contested=True),
        contrary=ContraryPlan(query="acme revenue did not grow"),
        sides=Sides(supports=list(claim_ids), contrary_state="ok", contrary_pages=1),
    )


def _document(workdir: Path, *, disclose: bool) -> tuple[RunState, str, str, str]:
    settings = fixture_settings(workdir)
    state, run_id = _run(
        settings,
        question=QUESTION,
        steps=research_fixture(),
        registry=research_registry(),
    )
    cause = ""
    side = ""
    document_state = state
    if disclose:
        cause = "the search used a second provider"
        report = _one_sided(state, list(state.claims))
        side = disclosure(report)
        document_state = state.model_copy(
            update={
                "degraded": True,
                "degraded_causes": [
                    DegradedCause(
                        code="search_rotated",
                        label=cause,
                        detail="the first provider answered with a challenge page",
                    )
                ],
                "contested": report,
            }
        )
    return document_state, run_id, cause, side


def run_export(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """The eval harness entry point: one case, one export."""
    scenario = str(spec.get("scenario", ""))
    handler: Callable[[Path], Mapping[str, Any]] | None = _SCENARIOS.get(scenario)
    if handler is None:
        raise KeyError(f"unknown export scenario {scenario!r}")
    return handler(workdir)


def _observe(
    document_state: RunState, run_id: str, document: str, workdir: Path
) -> Mapping[str, Any]:
    ledger = LedgerStore(workdir / "ledger", run_id)
    cited = list(document_state.answer.cited_claim_ids) if document_state.answer else []
    quotes = [
        record.claim.quote
        for record in (ledger.record(claim_id) for claim_id in cited)
        if record is not None
    ]
    sources = [source for source in document_state.sources if source.ok]
    urls = sorted({(source.final_url or source.url) for source in sources})
    shas = sorted({source.sha256 for source in sources})
    lowered = document.lower()
    return {
        "run_id": run_id,
        "status": document_state.status,
        "cited": len(cited),
        "markers": document.count('class="cite"'),
        "size_bytes": len(document.encode("utf-8")),
        "carries_quotes": bool(quotes) and all(quote in document for quote in quotes),
        "carries_urls": bool(urls) and all(url in document for url in urls),
        "carries_sha": bool(shas) and all(sha in document for sha in shas),
        "has_doctype": document.startswith("<!doctype html>"),
        "no_script": "<script" not in lowered,
        "no_link": "<link" not in lowered,
        "no_src": " src=" not in lowered,
        "no_local_path": "C:\\Users" not in document and "/home/" not in document,
        "has_status_line": html.escape(status_line(document_state)) in document,
    }


def _scene_evidence(workdir: Path) -> Mapping[str, Any]:
    document_state, run_id, _, _ = _document(workdir, disclose=False)
    ledger = LedgerStore(workdir / "ledger", run_id)
    document = build_export(document_state, ledger.records(), title="An Acme answer")
    observations = dict(_observe(document_state, run_id, document, workdir))
    observations["has_title"] = "<title>An Acme answer</title>" in document
    return observations


def _scene_disclosures(workdir: Path) -> Mapping[str, Any]:
    document_state, run_id, cause, side = _document(workdir, disclose=True)
    ledger = LedgerStore(workdir / "ledger", run_id)
    document = build_export(document_state, ledger.records())
    observations = dict(_observe(document_state, run_id, document, workdir))
    observations["has_cause"] = bool(cause) and cause in document
    observations["has_cause_detail"] = (
        "the first provider answered with a challenge page" in document
    )
    observations["has_one_sided"] = bool(side) and html.escape(side) in document
    observations["one_sided_label"] = "one side only" in document
    return observations


_SCENARIOS: Final[dict[str, Callable[[Path], Mapping[str, Any]]]] = {
    "evidence": _scene_evidence,
    "disclosures": _scene_disclosures,
}

__all__ = ["run_export"]
