"""The ``follow_up`` eval suite: a new question standing on captured evidence.

Three cases, each a parent run and then a child that follows up on it, over the
same scripted model and web the runtime suite uses. They measure the three
promises the feature makes:

* a parent capture that still answers the new question is **reused**, and no
  request is made for it;
* a question the parent never captured **fetches** its evidence, and the run
  says so instead of pretending the parent covered it;
* a child that can only produce the parent's own claim **refuses it** and says
  it cannot answer, rather than recycling the previous answer's words.

The model is scripted, so a case is deterministic and offline; every number in
the result document is read from the child's own state, trace and ledger after
the run, never from the script.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Final

from mas.contracts import digest
from mas.evals.runtime import (
    SECOND_PAGE,
    SNAPSHOT_TEXT,
    URL_A,
    URL_B,
    ScriptedProvider,
    ScriptedStep,
    fixture_settings,
    open_stores,
    scripted_registry,
)
from mas.ledger.store import LedgerStore
from mas.runtime.engine import Graph
from mas.runtime.research import research_context, research_nodes
from mas.runtime.state import RunState
from mas.settings import Settings
from mas.supervisor import Supervisor
from mas.trace import TraceStore

QUESTION: Final = "How did Acme's revenue change in 2021?"
CHILD_PEOPLE: Final = "How many people does Acme employ across Europe?"
CHILD_NEW: Final = "What was Acme's revenue in 2022?"
CHILD_UNSUPPORTED: Final = "How many people does Acme employ across Europe?"

CLAIM_A: Final = "Acme reported revenue of 4.2 billion dollars in fiscal 2021."
QUOTE_A: Final = "revenue of 4.2 billion dollars for the fiscal year 2021"
CLAIM_B: Final = "Acme's cloud business grew faster than hardware in 2021."
QUOTE_B: Final = "cloud services grew faster than the hardware business"

PEOPLE_CLAIM: Final = "Acme employs about 18,000 people across Europe."
PEOPLE_QUOTE: Final = "Acme employs about 18,000 people across Europe"
NEW_URL: Final = "https://fixture.test/acme-2022"
NEW_TEXT: Final = "Acme reported revenue of 5.1 billion dollars for the fiscal year 2022."
NEW_CLAIM: Final = "Acme reported revenue of 5.1 billion dollars for the fiscal year 2022."
NEW_QUOTE: Final = "revenue of 5.1 billion dollars for the fiscal year 2022"

MARKER = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")


def _markers(text: str) -> list[str]:
    return MARKER.findall(text)


def _payload(*pairs: tuple[str, str]) -> str:
    return json.dumps({"claims": [{"text": text, "quote": quote} for text, quote in pairs]})


def _verdict(quote: str) -> dict[str, str]:
    return {
        "verdict": "supported",
        "reason": "The quote states what the claim says.",
        "evidence_quote": quote,
    }


def _answer_from(sentence: str) -> Callable[[str], str]:
    def compose(prompt: str) -> str:
        ids = _markers(prompt)
        return f"{sentence} [{ids[0]}]" if ids else sentence

    return compose


def _parent_answer(prompt: str) -> str:
    ids = _markers(prompt)
    first = ids[0] if ids else ""
    second = ids[1] if len(ids) > 1 else first
    return (
        f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 [{first}] "
        f"Its cloud business grew faster than hardware that year [{second}]. "
        "Both findings come from the captured pages."
    )


def _parent_steps() -> list[ScriptedStep]:
    return [
        ScriptedStep(match="Return the JSON object", payload={"queries": ["acme revenue 2021"]}),
        ScriptedStep(match="Acme Corporation reported revenue", text=_payload((CLAIM_A, QUOTE_A))),
        ScriptedStep(match="Acme published its annual review", text=_payload((CLAIM_B, QUOTE_B))),
        ScriptedStep(match=CLAIM_A, payload=_verdict(QUOTE_A)),
        ScriptedStep(match=CLAIM_B, payload=_verdict(QUOTE_B)),
        ScriptedStep(match="Write the answer now", text_for=_parent_answer),
    ]


def _run(
    settings: Settings,
    *,
    question: str,
    steps: list[ScriptedStep],
    registry: Any,
    follow_up_of: str = "",
) -> tuple[RunState, str]:
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", digest(question))
        state = RunState.new(question, mode="research", run_id=run_id)
        state.follow_up_of = follow_up_of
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
            follow_up_of=follow_up_of or None,
        )
        final = asyncio.run(Graph(research_nodes(breadth=False), ctx).run(state))
    return final, run_id


def _run_parent(settings: Settings) -> tuple[RunState, str]:
    return _run(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )


def _child_steps(
    query: str, *, extract_match: str, claims: str, sentence: str, verdict_quote: str
) -> list[ScriptedStep]:
    steps = [
        ScriptedStep(match="Follow-up question", payload={"queries": [query]}),
        ScriptedStep(match=extract_match, text=claims),
    ]
    if verdict_quote:
        steps.append(ScriptedStep(match=verdict_quote, payload=_verdict(verdict_quote)))
    steps.append(ScriptedStep(match="Write the answer now", text_for=_answer_from(sentence)))
    return steps


def _observe(
    parent: RunState, parent_id: str, child: RunState, child_id: str, workdir: Path
) -> Mapping[str, Any]:
    report = child.follow_up
    parent_answer = parent.answer.text if parent.answer else ""
    child_answer = child.answer.text if child.answer else ""
    trace = TraceStore(workdir / "traces")
    inherited_ids = sorted(source.source_id for source in child.sources if source.inherited_from)
    parent_source_ids = sorted(source.source_id for source in parent.sources if source.ok)
    return {
        "parent": {
            "run_id": parent_id,
            "status": parent.status,
            "claims": list(parent.claims),
            "answer": parent_answer,
            "sources": [
                {"source_id": source.source_id, "url": source.url}
                for source in parent.sources
                if source.ok
            ],
        },
        "child": {
            "run_id": child_id,
            "status": child.status,
            "claims": list(child.claims),
            "answer": child_answer,
            "supported": sum(
                1
                for claim_id in child.claims
                if _verdict_of(workdir, child_id, claim_id) == "supported"
            ),
            "follow_up": report.model_dump(mode="json") if report is not None else None,
            "sources": [
                {
                    "source_id": source.source_id,
                    "inherited_from": source.inherited_from,
                    "reused": source.reused,
                }
                for source in child.sources
            ],
        },
        "fetches": _fetches(child),
        "reused_events": [
            {
                "source_id": getattr(payload, "source_id", ""),
                "inherited_from": getattr(payload, "inherited_from", ""),
            }
            for payload in _payloads(trace, child_id, "source.reused")
        ],
        "follow_up_events": [
            payload.model_dump(mode="json")
            for payload in _payloads(trace, child_id, "follow_up.inherited")
        ],
        "dropped_events": [
            payload.model_dump(mode="json")
            for payload in _payloads(trace, child_id, "follow_up.claims_dropped")
        ],
        "child_cites_parent_claim": bool(set(_markers(child_answer)) & set(parent.claims)),
        "child_holds_parent_claim": bool(set(child.claims) & set(parent.claims)),
        "parent_answer_in_child": bool(parent_answer) and parent_answer in child_answer,
        "inherited_source_ids": inherited_ids,
        "parent_source_ids": parent_source_ids,
        "inherited_are_parent_captures": bool(inherited_ids)
        and set(inherited_ids) <= set(parent_source_ids),
    }


def _payloads(trace: Any, run_id: str, kind: str) -> list[Any]:
    values = []
    for event in trace.read(run_id):
        if event.kind != kind:
            continue
        payload = event.typed_payload()
        if payload is not None:
            values.append(payload)
    return values


def _fetches(state: RunState) -> list[str]:
    """The URLs this run fetched from the network, read from its own sources."""
    return [source.url for source in state.sources if source.ok and not source.reused]


def _verdict_of(workdir: Path, run_id: str, claim_id: str) -> str:
    ledger = LedgerStore(workdir / "ledger", run_id)
    record = ledger.record(claim_id)
    return record.state if record is not None else ""


def run_follow_up(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """The eval harness entry point: one case, one parent and one child."""
    name = str(spec.get("scenario", ""))
    handler = _SCENARIOS.get(name)
    if handler is None:
        raise KeyError(f"unknown follow_up scenario {name!r}")
    return handler(workdir)


def _scene_reuses(workdir: Path) -> Mapping[str, Any]:
    settings = fixture_settings(workdir)
    parent, parent_id = _run_parent(settings)
    fetches: list[str] = []
    child, child_id = _run(
        settings,
        question=CHILD_PEOPLE,
        steps=_child_steps(
            "acme people europe",
            extract_match="Acme Corporation reported revenue",
            claims=_payload((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            sentence=PEOPLE_CLAIM,
            verdict_quote=PEOPLE_QUOTE,
        ),
        registry=scripted_registry(
            pages={},
            results={"acme people europe": [URL_A]},
            fetch_log=fetches,
        ),
        follow_up_of=parent_id,
    )
    document = dict(_observe(parent, parent_id, child, child_id, workdir))
    document["requests"] = list(fetches)
    return document


def _scene_new_evidence(workdir: Path) -> Mapping[str, Any]:
    settings = fixture_settings(workdir)
    parent, parent_id = _run_parent(settings)
    fetches: list[str] = []
    child, child_id = _run(
        settings,
        question=CHILD_NEW,
        steps=_child_steps(
            "acme revenue 2022",
            extract_match="Acme reported revenue of 5.1 billion dollars",
            claims=_payload((NEW_CLAIM, NEW_QUOTE)),
            sentence=NEW_CLAIM,
            verdict_quote=NEW_QUOTE,
        ),
        registry=scripted_registry(
            pages={NEW_URL: NEW_TEXT},
            results={"acme revenue 2022": [NEW_URL]},
            fetch_log=fetches,
        ),
        follow_up_of=parent_id,
    )
    document = dict(_observe(parent, parent_id, child, child_id, workdir))
    document["requests"] = list(fetches)
    return document


def _scene_unsupported(workdir: Path) -> Mapping[str, Any]:
    settings = fixture_settings(workdir)
    parent, parent_id = _run_parent(settings)
    fetches: list[str] = []
    # The child inherits the parent's page, re-reads it, and the only claim it
    # can draw is the parent's own revenue sentence - which answers the parent's
    # question, not this one. The search finds nothing new, so the run says it
    # cannot answer instead of recycling the previous answer.
    child, child_id = _run(
        settings,
        question=CHILD_UNSUPPORTED,
        steps=[
            ScriptedStep(match="Follow-up question", payload={"queries": ["acme people europe"]}),
            ScriptedStep(
                match="Acme Corporation reported revenue",
                text=_payload((CLAIM_A, QUOTE_A)),
            ),
        ],
        registry=scripted_registry(
            pages={},
            results={"acme people europe": []},
            fetch_log=fetches,
        ),
        follow_up_of=parent_id,
    )
    document = dict(_observe(parent, parent_id, child, child_id, workdir))
    document["requests"] = list(fetches)
    return document


_SCENARIOS: Final[dict[str, Callable[[Path], Mapping[str, Any]]]] = {
    "reuses": _scene_reuses,
    "new_evidence": _scene_new_evidence,
    "unsupported": _scene_unsupported,
}

__all__ = ["run_follow_up"]
