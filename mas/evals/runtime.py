"""The ``runtime`` eval suite: persistence, resume, cancel, failure, replay.

Every case runs offline. A scripted *provider* stands in for the gateway, so the
:class:`~mas.supervisor.Supervisor` still does its real work (retries, repair,
tracing, the response blobs replay needs) and the code under test is the real
engine, the real stores and the real agents. The only thing faked is the model.

Two cases really kill a process: a child interpreter runs a graph and calls
``os._exit`` between nodes (or inside a node after it wrote claims), and the
parent inspects SQLite, the trace and the ledger before resuming. An in-process
exception would be a different test — it would exercise the failure path, not
the crash path — and the property this suite exists to prove is the crash path.

Case spec keys:

* ``scenario`` — one of the names in :data:`SCENARIOS`
* ``verdicts`` — for the research-shaped cases, ``{"a": "supported", ...}``

The runner returns one JSON object per case; ``mas/evals/cases/runtime.json``
asserts on its fields.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict

from mas.agents.extractor import extract_claims
from mas.agents.writer import Answer, finalise_answer
from mas.contracts import derived_claim_id, digest, new_source_id
from mas.ledger.models import Claim, SnapshotText, finalise_verdict
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.providers.recorded import recorded_from_trace
from mas.providers.types import (
    Completion,
    Messages,
    ProviderError,
    ProviderErrorKind,
    ResponseSchema,
)
from mas.runtime.analysis import mark_analysed
from mas.runtime.cli import status_line
from mas.runtime.completeness import complete_answer
from mas.runtime.engine import Graph, NodeResult, RunContext, RunStore
from mas.runtime.research import (
    EXTERNAL_PERMISSIONS,
    FinishNode,
    GatherNode,
    PlanNode,
    WriteNode,
    research_context,
    research_nodes,
)
from mas.runtime.state import (
    RunState,
    SearchProviderCount,
    SearchQueryRecord,
    SearchReport,
    SourceRef,
    now_ts,
)
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.tools.fetch import FetchInput, FetchResult
from mas.tools.registry import Registry, Tool, ToolTimeoutError
from mas.tools.search import SearchAttempt, SearchHit, SearchOutcome
from mas.trace import TraceStore

PROMPT_TOKENS: Final = 10
COMPLETION_TOKENS: Final = 5
KILL_EXIT_CODE: Final = 86
HTTP_ERROR_THRESHOLD: Final = 400
CHILD_ARGV_LENGTH: Final = 4
MAX_RESULTS_DEFAULT: Final = 6

SNAPSHOT_TEXT: Final = (
    "Acme Corporation reported revenue of 4.2 billion dollars for the fiscal year "
    "2021, up 12 percent from 2020. Acme said its cloud services business grew "
    "faster than hardware in 2021. Acme employs about 18,000 people across Europe."
)
SECOND_PAGE: Final = (
    "Acme published its annual review in March 2022. The review repeats that cloud "
    "services grew faster than the hardware business during 2021."
)

URL_A: Final = "https://fixture.test/acme"
URL_B: Final = "https://fixture.test/review"
QUESTION: Final = "How did Acme's revenue change in 2021?"
CLAIM_A: Final = "Acme reported revenue of 4.2 billion dollars in fiscal 2021."
CLAIM_B: Final = "Acme's cloud business grew faster than hardware in 2021."
QUOTE_A: Final = "revenue of 4.2 billion dollars for the fiscal year 2021"
QUOTE_B: Final = "cloud services grew faster than the hardware business"
QUOTE_B_IN_SNAPSHOT: Final = "cloud services business grew faster than hardware"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class ScriptExhausted(RuntimeError):
    """The case did not script a reply for a call the graph made."""


@dataclass
class ScriptedStep:
    """One scripted answer, matched to a call by a substring of its prompt.

    ``after`` runs once the answer is built and before it is returned, which is
    how a case can expire a budget between two calls without sleeping.
    """

    match: str
    text: str | None = None
    payload: Mapping[str, Any] | None = None
    text_for: Callable[[str], str] | None = None
    fail: ProviderErrorKind | None = None
    after: Callable[[], None] | None = None


class ScriptedProvider:
    """A provider that answers from the case's script, never from a model."""

    name = "gateway"

    def __init__(self, steps: Sequence[ScriptedStep]) -> None:
        self._steps = list(steps)
        self.calls: list[dict[str, Any]] = []

    @property
    def roles(self) -> list[str]:
        return [str(call["role"]) for call in self.calls]

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol
        self,
        messages: Messages,
        *,
        model: str,
        response_schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        role: str | None = None,
        attempt: int | None = None,
    ) -> Completion:
        prompt = "\n".join(str(message.get("content", "")) for message in messages)
        self.calls.append({"role": role, "attempt": attempt, "prompt": prompt})
        for index, step in enumerate(self._steps):
            if step.match not in prompt:
                continue
            del self._steps[index]
            if step.fail is not None:
                raise ProviderError(step.fail, f"scripted {step.fail} for {step.match!r}")
            if step.text_for is not None:
                text = step.text_for(prompt)
            elif step.payload is not None:
                text = json.dumps(step.payload)
            else:
                text = step.text or ""
            if step.after is not None:
                step.after()
            return Completion(
                text=text,
                model=model,
                prompt_tokens=PROMPT_TOKENS,
                completion_tokens=COMPLETION_TOKENS,
                finish_reason="stop",
            )
        raise ScriptExhausted(f"no scripted reply for a prompt containing {prompt[:160]!r}")


def fixture_settings(workdir: Path, *, deadline_s: float = 120.0) -> Settings:
    """Settings with every directory under ``workdir`` and a fake gateway key."""
    return load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": "eval-key-not-real",
            "MAS_BUDGETS__RUN_DEADLINE_S": str(deadline_s),
        },
    )


@contextmanager
def open_stores(settings: Settings) -> Iterator[tuple[TraceStore, RunStore]]:
    """A trace and a state store that are closed even when a case fails."""
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        yield trace, store
    finally:
        store.close()
        trace.close()


def fetch_result(url: str, text: str, *, status: int = 200, challenge: bool = False) -> FetchResult:
    body = text.encode("utf-8")
    return FetchResult(
        url=url,
        final_url=url,
        status=status,
        content_type="text/plain",
        fetched_at=datetime.now(timezone.utc),
        body_sha256=digest(body),
        text="" if challenge else text,
        text_chars=0 if challenge else len(text),
        extractor_version="text-v1",
        extractor_ok=status < HTTP_ERROR_THRESHOLD and not challenge,
        warnings=("browser challenge page, not the document",) if challenge else (),
        challenge=challenge,
    )


class _SearchToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    max_results: int = MAX_RESULTS_DEFAULT


def scripted_registry(  # noqa: PLR0913 - each knob is a case's fixture
    *,
    pages: Mapping[str, str],
    results: Mapping[str, Sequence[str]],
    fail_urls: Sequence[str] = (),
    fetch_log: list[str] | None = None,
    search_log: list[str] | None = None,
    timeout_once_urls: Sequence[str] = (),
    challenge_urls: Sequence[str] = (),
) -> Registry:
    """A real registry whose search and fetch tools answer from the case's web.

    ``fetch_log`` records every URL the fetch tool was asked for, so a case can
    prove a refusal happened *before* the request rather than after it.
    ``search_log`` records every query the search tool was asked for.
    ``timeout_once_urls`` fail their first fetch with a typed timeout and
    succeed afterwards; ``challenge_urls`` answer with a challenge interstitial.
    """
    registry = Registry()
    timeouts = list(timeout_once_urls)
    challenges = set(challenge_urls)

    def do_search(query: str, max_results: int = MAX_RESULTS_DEFAULT) -> SearchOutcome:
        if search_log is not None:
            search_log.append(query)
        hits = tuple(
            SearchHit(title=f"result {index}", url=url)
            for index, url in enumerate(results.get(query, ())[:max_results])
        )
        return SearchOutcome(query=query, results=hits)

    def do_fetch(
        url: str,
        max_bytes: int = 5_000_000,
        timeout_s: float = 20.0,
        allow_private: bool = False,
    ) -> FetchResult:
        if fetch_log is not None:
            fetch_log.append(url)
        if url in timeouts:
            timeouts.remove(url)
            raise ToolTimeoutError("fetch", 5.0)
        if url in challenges:
            return fetch_result(url, "", challenge=True)
        if url in fail_urls:
            raise ProviderError("network", f"scripted connection failure for {url}")
        text = pages.get(url)
        if text is None:
            return fetch_result(url, "", status=404)
        return fetch_result(url, text)

    registry.register(
        Tool(
            name="search",
            fn=do_search,
            description="scripted search",
            input_model=_SearchToolInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=do_fetch,
            description="scripted fetch",
            input_model=FetchInput,
            effect="external",
            timeout_s=5.0,
        )
    )
    return registry


def run_graph(  # noqa: PLR0913 - one argument per fixture knob
    settings: Settings,
    *,
    nodes: Sequence[Any],
    provider: ScriptedProvider,
    registry: Registry,
    question: str = QUESTION,
    mode: str = "research",
    max_sources: int = 4,
) -> tuple[RunState, str]:
    """Run a graph to completion and return its final state and run id."""
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run(mode, digest(question))
        state = RunState.new(question, mode=mode, run_id=run_id)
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
            max_sources=max_sources,
        )
        final = asyncio.run(Graph(nodes, ctx).run(state))
    return final, run_id


def _claim_ids(prompt: str) -> list[str]:
    return re.findall(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]", prompt)


def _writer_text(prompt: str) -> str:
    ids = _claim_ids(prompt)
    first = f"[{ids[0]}]" if ids else ""
    second = f"[{ids[1]}]" if len(ids) > 1 else first
    return (
        f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 {first} "
        f"Its cloud business grew faster than hardware that year {second}. "
        "Both findings come from the captured pages."
    )


def research_fixture(
    *,
    verdicts: Mapping[str, str] | None = None,
    include_second_source: bool = True,
) -> list[ScriptedStep]:
    """The scripted research run: two pages, two claims, verdicts as asked."""
    chosen = dict(verdicts or {})
    steps = [
        ScriptedStep(match="Return the JSON object", payload={"queries": ["acme revenue 2021"]}),
        ScriptedStep(
            match="Acme Corporation reported revenue",
            text=json.dumps({"claims": [{"text": CLAIM_A, "quote": QUOTE_A}]}),
        ),
    ]
    if include_second_source:
        steps.append(
            ScriptedStep(
                match="Acme published its annual review",
                text=json.dumps({"claims": [{"text": CLAIM_B, "quote": QUOTE_B}]}),
            )
        )
    steps.append(
        ScriptedStep(
            match=CLAIM_A,
            payload={
                "verdict": chosen.get("a", "supported"),
                "reason": "The quantity and period checks pass.",
                "evidence_quote": QUOTE_A,
            },
        )
    )
    if include_second_source:
        steps.append(
            ScriptedStep(
                match=CLAIM_B,
                payload={
                    "verdict": chosen.get("b", "supported"),
                    "reason": "The scope and quantity checks pass.",
                    "evidence_quote": QUOTE_B,
                },
            )
        )
    steps.append(ScriptedStep(match="Write the answer now", text_for=_writer_text))
    return steps


def research_registry(*, include_second_source: bool = True) -> Registry:
    urls = [URL_A] + ([URL_B] if include_second_source else [])
    return scripted_registry(
        pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
        results={"acme revenue 2021": urls},
    )


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


SCENARIOS: dict[str, Callable[[Mapping[str, Any], Path], Mapping[str, Any]]] = {}


def scenario(
    name: str,
) -> Callable[[Callable[..., Mapping[str, Any]]], Callable[..., Mapping[str, Any]]]:
    def register(fn: Callable[..., Mapping[str, Any]]) -> Callable[..., Mapping[str, Any]]:
        SCENARIOS[name] = fn
        return fn

    return register


def run_runtime(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """The eval harness entry point for one case."""
    name = str(spec.get("scenario", ""))
    handler = SCENARIOS.get(name)
    if handler is None:
        raise KeyError(f"unknown runtime scenario {name!r}")
    return handler(spec, workdir)


class _CountingNode:
    """A node that records that it ran; ``kill`` turns it into a process death."""

    def __init__(self, name: str, workdir: Path, *, kill: bool = False) -> None:
        self.name = name
        self._workdir = workdir
        self._kill = kill

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        with (self._workdir / "ran.log").open("a", encoding="utf-8") as stream:
            stream.write(f"{self.name}\n")
        if self._kill:
            os._exit(KILL_EXIT_CODE)  # the node never completes and never persists
        return NodeResult(state, label=f"{self.name} done")


def counting_nodes(workdir: Path, *, kill: bool = False) -> list[Any]:
    return [
        _CountingNode("node1", workdir),
        _CountingNode("node2", workdir, kill=kill),
        _CountingNode("node3", workdir),
    ]


def capture_node(workdir: Path) -> Any:
    """A node that captures one source and persists it in the state."""

    class _CaptureNode:
        name = "gather"

        async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
            with (workdir / "ran.log").open("a", encoding="utf-8") as stream:
                stream.write("gather\n")
            snapshot = ctx.snapshots.put(
                fetch_result(URL_A, SNAPSHOT_TEXT), trace=ctx.trace, run_id=ctx.run_id
            )
            state.sources.append(
                SourceRef(
                    source_id=snapshot.source_id,
                    url=URL_A,
                    final_url=URL_A,
                    sha256=snapshot.sha256,
                    status=200,
                    extractor_version="text-v1",
                    chars=len(SNAPSHOT_TEXT),
                )
            )
            return NodeResult(state, label="1 source")

    return _CaptureNode()


def claims_node(workdir: Path, *, kill: bool = False) -> Any:
    """A node that writes two real claims to the ledger, then may die."""

    class _ClaimsNode:
        name = "extract"

        async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
            with (workdir / "ran.log").open("a", encoding="utf-8") as stream:
                stream.write("extract\n")
            if state.sources:
                # A real extract node works from the sources the state already
                # has; minting a new capture on every resume would give the same
                # claims a new (source, text) id and duplicate them.
                source_id = state.sources[0].source_id
                sha256 = state.sources[0].sha256
            else:
                snapshot = ctx.snapshots.put(
                    fetch_result(URL_A, SNAPSHOT_TEXT), trace=ctx.trace, run_id=ctx.run_id
                )
                source_id, sha256 = snapshot.source_id, snapshot.sha256
                state.sources.append(
                    SourceRef(
                        source_id=source_id,
                        url=URL_A,
                        final_url=URL_A,
                        sha256=sha256,
                        status=200,
                        extractor_version="text-v1",
                        chars=len(SNAPSHOT_TEXT),
                    )
                )
            for text, quote in ((CLAIM_A, QUOTE_A), (CLAIM_B, QUOTE_B_IN_SNAPSHOT)):
                claim = Claim(
                    claim_id=derived_claim_id(source_id, text),
                    run_id=ctx.run_id,
                    source_id=source_id,
                    source_sha256=sha256,
                    text=text,
                    quote=quote,
                    quote_offset=SNAPSHOT_TEXT.index(quote),
                    extracted_by="scripted",
                )
                ctx.ledger.add_claim(claim, snapshot_text=SNAPSHOT_TEXT, reuse=True)
                state.add_claims([claim.claim_id])
            if kill:
                os._exit(KILL_EXIT_CODE + 1)
            return NodeResult(state, label="2 claims")

    return _ClaimsNode()


def finish_node(workdir: Path) -> Any:
    """A second node for the claims scenario: proves the resume went on."""

    class _FinishNode:
        name = "finish"

        async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
            with (workdir / "ran.log").open("a", encoding="utf-8") as stream:
                stream.write("finish\n")
            state.answer = Answer(text="", reason="fixture reached its end")
            state.status = "succeeded"
            return NodeResult(state)

    return _FinishNode()


# -- 1. a kill between nodes -------------------------------------------------


@scenario("kill_between_nodes")
def _kill_between_nodes(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    code = _run_child(workdir, "kill_between_nodes")
    run_id = _read_run_id(workdir)
    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        rows = store.node_rows(run_id)
        status_after_kill = store.load_state(run_id).status
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        final = asyncio.run(Graph(counting_nodes(workdir), ctx).resume(run_id))
        return {
            "child_exit_code": code,
            "rows_after_kill": len(rows),
            "completed_after_kill": [row.name for row in rows if row.status == "completed"],
            "status_after_kill": status_after_kill,
            "ran_after_kill": _read_ran(workdir)[:2],
            "status_after_resume": final.status,
            "completed_after_resume": store.completed_nodes(run_id),
            "runs": _counts(_read_ran(workdir)),
            "trace": _trace_kinds(trace, run_id),
            "finished_events": _event_kinds(trace, run_id).count("run.finished"),
        }


# -- 2. a kill after claims were written ------------------------------------


@scenario("kill_after_claims")
def _kill_after_claims(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    code = _run_child(workdir, "kill_after_claims")
    run_id = _read_run_id(workdir)
    settings = fixture_settings(workdir)
    claims_after_kill = LedgerStore(settings.ledger_dir, run_id).summary().claims
    with open_stores(settings) as (trace, store):
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        final = asyncio.run(
            Graph([capture_node(workdir), claims_node(workdir), finish_node(workdir)], ctx).resume(
                run_id
            )
        )
        reopened = LedgerStore(settings.ledger_dir, run_id)
        claim_lines = sum(
            1
            for line in reopened.path.read_text(encoding="utf-8").splitlines()
            if json.loads(line).get("record") == "claim"
        )
        return {
            "child_exit_code": code,
            "claims_after_kill": claims_after_kill,
            "claims_after_resume": reopened.summary().claims,
            "claim_lines": claim_lines,
            "status_after_resume": final.status,
            "extract_rows": len([row for row in store.node_rows(run_id) if row.name == "extract"]),
            "ran": _read_ran(workdir),
        }


# -- 3. cancel between nodes -------------------------------------------------


@scenario("cancel_between_nodes")
def _cancel_between_nodes(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    class _CancelNode:
        name = "node2"

        async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
            with (workdir / "ran.log").open("a", encoding="utf-8") as stream:
                stream.write("node2\n")
            ctx.store.request_cancel(ctx.run_id, by="eval")
            return NodeResult(state)

    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("eval", digest("cancel"))
        state = RunState.new("cancel", mode="eval", run_id=run_id)
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        nodes: list[Any] = [
            _CountingNode("node1", workdir),
            _CancelNode(),
            _CountingNode("node3", workdir),
        ]
        final = asyncio.run(Graph(nodes, ctx).run(state))
        return {
            "status": final.status,
            "cancel_requested": final.cancel_requested,
            "ran": _read_ran(workdir),
            "completed": store.completed_nodes(run_id),
            "trace": _trace_kinds(trace, run_id),
            "cancel_events": _event_kinds(trace, run_id).count("run.cancelled"),
        }


# -- 4. a node raises --------------------------------------------------------


@scenario("node_failure")
def _node_failure(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    class _FailNode:
        name = "node2"

        async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
            raise RuntimeError("scripted explosion")

    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("eval", digest("failure"))
        state = RunState.new("failure", mode="eval", run_id=run_id)
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        graph = Graph(
            [_CountingNode("node1", workdir), _FailNode(), _CountingNode("node3", workdir)],
            ctx,
        )
        raised: BaseException | None = None
        try:
            asyncio.run(graph.run(state))
        except BaseException as exc:  # the case reports what was raised
            raised = exc
        stored = store.load_state(run_id)
        rows = {row.name: row for row in store.node_rows(run_id)}
        return {
            "raised": type(raised).__name__ if raised is not None else None,
            "raised_node": getattr(raised, "node", None),
            "status": stored.status,
            "error": stored.error,
            "ran": _read_ran(workdir),
            "node2_status": rows["node2"].status if "node2" in rows else None,
            "node2_error": rows["node2"].error if "node2" in rows else None,
            "run_failed_events": [
                event.payload.model_dump()
                for event in trace.read(run_id)
                if event.kind == "run.failed"
            ],
            "trace": _trace_kinds(trace, run_id),
        }


# -- 5/6/8. the research graph, replayed and exhausted ----------------------


def _research_run(
    workdir: Path,
    *,
    verdicts: Mapping[str, str] | None = None,
    include_second_source: bool = True,
) -> tuple[RunState, str, ScriptedProvider]:
    settings = fixture_settings(workdir)
    provider = ScriptedProvider(
        research_fixture(verdicts=verdicts, include_second_source=include_second_source)
    )
    final, run_id = run_graph(
        settings,
        nodes=research_nodes(),
        provider=provider,
        registry=research_registry(include_second_source=include_second_source),
    )
    return final, run_id, provider


@scenario("replay_matches")
def _replay_matches(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    final, run_id, _ = _research_run(workdir)
    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        report = asyncio.run(Graph(research_nodes(), ctx).replay(run_id))
        return {
            "original_status": final.status,
            "original_claims": len(final.claims),
            "replay": {
                "ok": report.ok,
                "status": report.status,
                "start_node": report.start_node,
                "claims_total": report.claims_total,
                "claims_matched": report.claims_matched,
                "verdicts_total": report.verdicts_total,
                "verdicts_matched": report.verdicts_matched,
            },
            "replay_events": [
                event.payload.model_dump()
                for event in trace.read(report.run_id)
                if event.kind == "replay.finished"
            ],
            "trace": _trace_kinds(trace, report.run_id),
            "answer": final.answer.model_dump() if final.answer else None,
        }


@scenario("replay_exhausted")
def _replay_exhausted(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    _, run_id, _ = _research_run(workdir)
    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        recorded = recorded_from_trace(trace, run_id)
        error: BaseException | None = None
        try:
            asyncio.run(Graph(research_nodes(), ctx).replay(run_id, recorded=recorded[:-1]))
        except BaseException as exc:  # the case reports the typed failure
            error = exc
        replay_run = next(
            (
                row
                for row in store.list_runs(limit=10)
                if row.run_id != run_id and row.mode.startswith("replay:")
            ),
            None,
        )
        finished = (
            [
                event.payload.model_dump()
                for event in trace.read(replay_run.run_id)
                if event.kind == "replay.finished"
            ]
            if replay_run is not None
            else []
        )
        terminal = _event_kinds(trace, replay_run.run_id)[-1] if replay_run else None
        return {
            "error_type": type(error).__name__ if error is not None else None,
            "error_message": str(error) if error is not None else None,
            "recorded": len(recorded),
            "provided": len(recorded) - 1,
            "replay_finished": finished,
            "replay_terminal": terminal,
        }


@scenario("zero_supported")
def _zero_supported(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    final, run_id, provider = _research_run(
        workdir, verdicts={"a": "contradicted", "b": "contradicted"}
    )
    ledger = LedgerStore(fixture_settings(workdir).ledger_dir, run_id)
    return {
        "status": final.status,
        "answer_text": final.answer.text if final.answer else None,
        "answer_reason": final.answer.reason if final.answer else None,
        "verdicts": ledger.summary().by_verdict,
        "supported": ledger.summary().supported,
        "write_calls": len([role for role in provider.roles if role == "write"]),
        "claims": len(final.claims),
    }


# -- 7. the writer strips an unsupported citation ---------------------------


@scenario("writer_strips")
def _writer_strips(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("eval", digest("writer"))
        state = RunState.new("writer", mode="eval", run_id=run_id)
        snapshots = SnapshotStore(settings.ledger_dir, trace=trace, run_id=run_id)
        ledger = LedgerStore(settings.ledger_dir, run_id, trace=trace, snapshots=snapshots)
        snapshot = snapshots.put(fetch_result(URL_A, SNAPSHOT_TEXT))
        supported = _add_claim(
            ledger,
            snapshots,
            run_id,
            snapshot.source_id,
            snapshot.sha256,
            CLAIM_A,
            QUOTE_A,
        )
        contradicted = _add_claim(
            ledger,
            snapshots,
            run_id,
            snapshot.source_id,
            snapshot.sha256,
            CLAIM_B,
            QUOTE_B_IN_SNAPSHOT,
        )
        ledger.add_verdict(
            finalise_verdict(
                claim=supported,
                version=1,
                snapshot_text=SNAPSHOT_TEXT,
                verdict="supported",
                reason="The quantity and the period both match.",
                validator_model="eval",
                evidence_quote=QUOTE_A,
            )
        )
        ledger.add_verdict(
            finalise_verdict(
                claim=contradicted,
                version=1,
                snapshot_text=SNAPSHOT_TEXT,
                verdict="contradicted",
                reason="The period differs from the one the claim names.",
                validator_model="eval",
                evidence_quote="up 12 percent from 2020",
            )
        )
        state.add_claims([supported.claim_id, contradicted.claim_id])
        state.sources.append(
            SourceRef(
                source_id=snapshot.source_id,
                url=URL_A,
                final_url=URL_A,
                sha256=snapshot.sha256,
                status=200,
                extractor_version="text-v1",
                chars=len(SNAPSHOT_TEXT),
            )
        )
        markers = f"[{supported.claim_id}][{contradicted.claim_id}]"
        provider = ScriptedProvider(
            [
                ScriptedStep(
                    match="Write the answer now",
                    text=(
                        f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 "
                        f"{markers}. That is the only figure the sources settle."
                    ),
                )
            ]
        )
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            supervisor=supervisor,
            concurrency=1,
        )
        final = asyncio.run(Graph([WriteNode()], ctx).run(state))
        answer = final.answer or Answer(text="")
        return {
            "text": answer.text,
            "cited_claim_ids": answer.cited_claim_ids,
            "stripped_citations": answer.stripped_citations,
            "uncited_sentences": answer.uncited_sentences,
            "word_count": answer.word_count,
            "supported_id": supported.claim_id,
            "contradicted_id": contradicted.claim_id,
            "contradicted_marker_present": f"[{contradicted.claim_id}]" in answer.text,
            "cited_is_supported": answer.cited_claim_ids == [supported.claim_id],
            "status": final.status,
            "degraded": final.degraded,
        }


# ---------------------------------------------------------------------------
# Phase 14: sentence classes, the appended line, and the word cap
# ---------------------------------------------------------------------------

ZERO_SHA: Final = "0" * 64
SINGLE_SOURCE_TEXT: Final = (
    "Battery electric vehicle sales accounted for 7.1% of the U.S. light-duty "
    "vehicle market in 2Q24."
)
FILLER_SENTENCE: Final = "So."


def _answer_claim(text: str, source_id: str) -> Claim:
    """A real claim record for the writer path, with no ledger behind it.

    ``finalise_answer`` and the completeness pass read claim text, id and
    source, so a claim built here exercises the real code without a snapshot.
    """
    return Claim(
        claim_id=derived_claim_id(source_id, text),
        run_id="run_eval_completeness",
        source_id=source_id,
        source_sha256=ZERO_SHA,
        text=text,
        quote=text,
        quote_offset=0,
        extracted_by="eval",
    )


@scenario("answer_sentences")
def _scene_answer_sentences(
    spec: Mapping[str, Any], workdir: Path
) -> Mapping[str, Any]:
    """Every sentence is classified, with its position, hash and markers."""
    del spec, workdir
    claim = _answer_claim(CLAIM_A, new_source_id())
    marker = f"[{claim.claim_id}]"
    draft = (
        f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 {marker}. "
        "The figures are provisional and the year is not over."
    )
    answer = finalise_answer(draft, [claim])
    return {
        "text": answer.text,
        "sentences": [item.model_dump(mode="json") for item in answer.sentences],
        "count": len(answer.sentences),
        "classes": [item.sentence_class for item in answer.sentences],
        "indexes": [item.index for item in answer.sentences],
        "hashes": [item.text_sha256 for item in answer.sentences],
        "hash_lengths": [len(item.text_sha256) for item in answer.sentences],
        "markers": [item.markers for item in answer.sentences],
        "uncited_sentences": answer.uncited_sentences,
        "unique_hashes": len({item.text_sha256 for item in answer.sentences}),
    }


@scenario("answer_baseline")
def _scene_answer_baseline(
    spec: Mapping[str, Any], workdir: Path
) -> Mapping[str, Any]:
    """No single-source figure and no conflict: the answer is exactly as written."""
    del spec, workdir
    first = _answer_claim(SINGLE_SOURCE_TEXT, new_source_id())
    second = _answer_claim(SINGLE_SOURCE_TEXT, new_source_id())
    draft = f"{SINGLE_SOURCE_TEXT} [{first.claim_id}][{second.claim_id}]"
    base = finalise_answer(draft, [first, second])
    completed, report = complete_answer(base, [first, second], ())
    return {
        "text": completed.text,
        "baseline": base.text,
        "same_text": completed.text == base.text,
        "appended": report.appended,
        "single_source": report.single_source,
        "corroborated": report.corroborated,
        "corroboration": list(report.corroboration.values()),
        "conclusion": report.conclusion,
        "word_count": completed.word_count,
        "words": len(completed.text.split()),
        "words_equal": completed.word_count == len(completed.text.split()),
    }


@scenario("answer_word_cap")
def _scene_answer_word_cap(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """The appended line never counts toward the cap and never appears twice."""
    del workdir
    max_words = int(spec.get("max_words", 40))
    claim = _answer_claim(CLAIM_A, new_source_id())
    marker = f"[{claim.claim_id}]"
    draft = f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 {marker}."
    while len(draft.split()) < max_words:
        draft = f"{draft} {FILLER_SENTENCE}"
    base = finalise_answer(draft, [claim], max_words=max_words)
    completed, report = complete_answer(base, [claim], ())
    twice, twice_report = complete_answer(completed, [claim], ())
    line = report.appended[0] if report.appended else ""
    return {
        "text": completed.text,
        "max_words": max_words,
        "draft_words": len(draft.split()),
        "word_count": completed.word_count,
        "text_words": len(completed.text.split()),
        "appended": report.appended,
        "appended_words": len(line.split()),
        "appears": completed.text.count(line) if line else 0,
        "twice_text": twice.text,
        "twice_same": twice.text == completed.text,
        "twice_appended": twice_report.appended,
        "twice_appears": twice.text.count(line) if line else 0,
        "over_cap": len(completed.text.split()) > max_words,
        "counted_over_cap": completed.word_count > max_words,
    }


def _add_claim(  # noqa: PLR0913, PLR0917 - the arguments are the record's fields
    ledger: LedgerStore,
    snapshots: SnapshotStore,
    run_id: str,
    source_id: str,
    sha256: str,
    text: str,
    quote: str,
) -> Claim:
    text_all = snapshots.get(sha256)
    claim = Claim(
        claim_id=derived_claim_id(source_id, text),
        run_id=run_id,
        source_id=source_id,
        source_sha256=sha256,
        text=text,
        quote=quote,
        quote_offset=text_all.index(quote),
        extracted_by="eval",
    )
    return ledger.add_claim(claim, snapshot_text=text_all, reuse=True)



# ---------------------------------------------------------------------------
# Phase 13: the analysis reservation, the honest partial run, and resume
# ---------------------------------------------------------------------------

EV_QUESTION: Final = "How did the US electric vehicle market change in 2024?"
EV_QUERIES: Final = ("us electric vehicle share 2024",)
EV_URLS: Final = tuple(f"https://fixture.test/ev-survey-{index}" for index in range(1, 5))
EV_TEXTS: Final = (
    "The US electric vehicle market recorded a 7.1 percent share in the second "
    "quarter of 2024 in the first survey of registrations.",
    "A second survey put the electric vehicle share at 7.4 percent in the second "
    "quarter of 2024 after a revision.",
    "A third survey counted 1.3 million electric vehicle sales in the United "
    "States during 2024.",
    "A fourth survey said electric vehicle registrations rose by twelve percent "
    "across the United States in 2024.",
)
EV_CLAIMS: Final = tuple(
    f"Survey {index} reported its electric vehicle figure for 2024."
    for index in range(1, 5)
)


def ev_quote(index: int) -> str:
    return EV_TEXTS[index][:72]


def ev_script() -> list[ScriptedStep]:
    """Four pages, one claim each, every claim unsupported: no writer call."""
    steps = [
        ScriptedStep(
            match="Return the JSON object", payload={"queries": list(EV_QUERIES)}
        )
    ]
    for index, text in enumerate(EV_TEXTS):
        steps.append(
            ScriptedStep(
                match=text[:40],
                text=json.dumps(
                    {"claims": [{"text": EV_CLAIMS[index], "quote": ev_quote(index)}]}
                ),
            )
        )
    for index, claim in enumerate(EV_CLAIMS):
        steps.append(
            ScriptedStep(
                match=claim,
                payload={
                    "verdict": "insufficient_evidence",
                    "reason": "The survey is not the authority the claim needs.",
                    "evidence_quote": ev_quote(index),
                },
            )
        )
    return steps


def reservation_settings(workdir: Path) -> Settings:
    """A short deadline whose equal share is 35 s and a configured floor of 40 s."""
    base = fixture_settings(workdir, deadline_s=140.0)
    analysis = base.analysis.model_copy(update={"reserve_per_source_s": 40.0})
    return base.model_copy(update={"analysis": analysis})


def analysis_document(state: RunState, run_id: str, trace: TraceStore) -> dict[str, Any]:
    """The phase-13 fields every new case checks, in one shape."""
    captured, analysed, unanalysed = state.analysis_counts()
    return {
        "status": state.status,
        "error": state.error,
        "partial": state.partial,
        "analysis_line": state.analysis_line(),
        "captured": captured,
        "analysed": analysed,
        "unanalysed": unanalysed,
        "outcome": state.outcome,
        "notes_text": "\n".join(state.notes),
        "sources": [
            {
                "source_id": source.source_id,
                "url": source.url,
                "analysis": source.analysis,
                "analysis_claims": source.analysis_claims,
                "analysis_reason": source.analysis_reason,
            }
            for source in state.sources
        ],
        "events": [event.kind for event in trace.read(run_id)],
    }


@scenario("degraded_status")
def _degraded_status(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """A writer + finish run whose status word is the case's whole subject.

    The round-2 runs split the word in two: Q2/Q6/Q7 were called degraded for an
    honest uncited sentence, and Q3/Q8 were not called degraded although a
    search provider was challenged and another served. This scenario builds the
    same shapes from a real claim and a real answer, and returns the CLI summary
    line and the terminal trace payload so both surfaces are asserted.
    """
    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("eval", digest("degraded-status"))
        state = RunState.new(QUESTION, mode="eval", run_id=run_id)
        snapshots = SnapshotStore(settings.ledger_dir, trace=trace, run_id=run_id)
        ledger = LedgerStore(settings.ledger_dir, run_id, trace=trace, snapshots=snapshots)
        snapshot = snapshots.put(fetch_result(URL_A, SNAPSHOT_TEXT))
        claim = _add_claim(
            ledger,
            snapshots,
            run_id,
            snapshot.source_id,
            snapshot.sha256,
            CLAIM_A,
            QUOTE_A,
        )
        ledger.add_verdict(
            finalise_verdict(
                claim=claim,
                version=1,
                snapshot_text=SNAPSHOT_TEXT,
                verdict="supported",
                reason="The quantity and the period both match.",
                validator_model="eval",
                evidence_quote=QUOTE_A,
            )
        )
        state.add_claims([claim.claim_id])
        state.sources.append(
            SourceRef(
                source_id=snapshot.source_id,
                url=URL_A,
                final_url=URL_A,
                sha256=snapshot.sha256,
                status=200,
                extractor_version="text-v1",
                chars=len(SNAPSHOT_TEXT),
                analysis="analysed",
                analysis_claims=1,
            )
        )
        if spec.get("search") == "rotated":
            state.search = SearchReport(
                queries=[
                    SearchQueryRecord(
                        query="acme revenue 2021",
                        provider="duckduckgo-lite",
                        state="ok",
                        results=2,
                        rotated=True,
                        attempts=[
                            SearchAttempt(
                                provider="duckduckgo-html",
                                state="challenged",
                                detail="the page was a challenge page",
                                status=202,
                            ),
                            SearchAttempt(
                                provider="duckduckgo-lite",
                                state="ok",
                                detail="2 result(s)",
                                status=200,
                            ),
                        ],
                    )
                ],
                providers=[
                    SearchProviderCount(provider="duckduckgo-html", attempts=1, failures=1),
                    SearchProviderCount(provider="duckduckgo-lite", attempts=1, served=1),
                ],
                attempts=2,
                rotations=1,
                served=1,
            )
        if spec.get("partial"):
            state.sources[0].analysis = "unanalysed"
            state.sources[0].analysis_reason = "deadline"
            state.sources[0].analysis_claims = 0
            state.partial = True
        marker = f"[{claim.claim_id}]"
        if spec.get("answer") == "meta":
            text = (
                f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 {marker}. "
                "The claims cover one fiscal year. That is all the evidence settles."
            )
        else:
            text = f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 {marker}."
        provider = ScriptedProvider(
            [ScriptedStep(match="Write the answer now", text=text)]
        )
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            supervisor=supervisor,
            concurrency=1,
        )
        final = asyncio.run(Graph([WriteNode(), FinishNode()], ctx).run(state))
        terminal = next(
            (
                event.payload.model_dump()
                for event in trace.read(run_id)
                if event.kind == "run.finished"
            ),
            None,
        )
    return {
        "status": final.status,
        "degraded": final.degraded,
        "causes": [cause.code for cause in final.degraded_causes],
        "labels": [cause.label for cause in final.degraded_causes],
        "status_line": status_line(final),
        "terminal": terminal,
        "answer_text": final.answer.text if final.answer else None,
        "uncited": final.answer.uncited_sentences if final.answer else None,
        "notes_text": "\n".join(final.notes),
    }


@scenario("reservation_stops_fetch")
def _reservation_stops_fetch(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 1: the fetch that would spend the last source's share is refused.

    Deadline 140 s over four planned pages gives a 35 s share. Three fetches
    leave 3 x 35 = 105 s reserved; a fourth would need 140 s, so it is never
    made and the note says the arithmetic.
    """
    del spec
    settings = reservation_settings(workdir)
    fetches: list[str] = []
    registry = scripted_registry(
        pages={url: text for url, text in zip(EV_URLS, EV_TEXTS)},
        results={EV_QUERIES[0]: EV_URLS},
        fetch_log=fetches,
    )
    final, run_id = run_graph(
        settings,
        nodes=research_nodes(),
        provider=ScriptedProvider(ev_script()),
        registry=registry,
        question=EV_QUESTION,
        max_sources=4,
    )
    with open_stores(settings) as (trace, _store):
        document = analysis_document(final, run_id, trace)
    document.update(
        {
            "fetches": fetches,
            "fetch_refusals": final.counters.fetch_refusals,
            "fetch_attempts": len(fetches),
            "claims": len(final.claims),
        }
    )
    return document


def _gather_run(
    settings: Settings,
    *,
    question: str,
    queries: Sequence[str],
    registry: Registry,
    max_sources: int = 4,
) -> tuple[RunState, str]:
    """One gather-only graph over a scripted web, for the retrieval cases.

    The retrieval defects live in search allocation and capture, so these cases
    stop at gather: no model call, no extraction, nothing that could mask a
    retrieval failure behind a scripted answer.
    """
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", digest(question))
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            max_sources=max_sources,
        )
        state = RunState.new(question, mode="research", run_id=run_id)
        state.queries = list(queries)
        final = asyncio.run(Graph([GatherNode()], ctx).run(state))
    return final, run_id


@scenario("gather_budget_split")
def _gather_budget_split(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case: a two-query plan searches both and spends the budget across them.

    The first query has more results than the budget; before the fix it filled
    all four and the second query was never sent. After it, the first pass gives
    each query one result, then the first query takes the rest.
    """
    del spec
    settings = fixture_settings(workdir, deadline_s=600.0)
    germany = "germany nominal gdp 2024"
    japan = "japan nominal gdp 2024"
    german_urls = [f"https://fixture.test/de/{index}" for index in range(4)]
    japan_urls = ["https://fixture.test/jp/0"]
    searches: list[str] = []
    pages = {
        url: f"Germany nominal GDP result {index} for 2024."
        for index, url in enumerate(german_urls)
    }
    pages[japan_urls[0]] = "Japan nominal GDP was 4.03 trillion dollars in 2024."
    registry = scripted_registry(
        pages=pages,
        results={germany: german_urls, japan: japan_urls},
        search_log=searches,
    )
    final, _ = _gather_run(
        settings,
        question="How do Germany's and Japan's nominal GDP compare in 2024?",
        queries=[germany, japan],
        registry=registry,
    )
    captured = [source.url for source in final.sources if source.ok]
    return {
        "searches": searches,
        "captured": len(captured),
        "urls": captured,
        "germany_count": sum(1 for url in captured if url in german_urls),
        "japan_count": sum(1 for url in captured if url in japan_urls),
        "both_sides": any(url in german_urls for url in captured)
        and any(url in japan_urls for url in captured),
        "notes_text": "\n".join(final.notes),
    }


@scenario("fetch_timeout_retried")
def _fetch_timeout_retried(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case: a capture that times out gets one bounded second attempt."""
    del spec
    settings = fixture_settings(workdir)
    url = "https://fixture.test/fy24-q4.pdf"
    fetches: list[str] = []
    registry = scripted_registry(
        pages={url: "Fourth quarter net sales were 94.9 billion dollars."},
        results={"apple fourth quarter fiscal 2024": [url]},
        timeout_once_urls=[url],
        fetch_log=fetches,
    )
    final, _ = _gather_run(
        settings,
        question="What were Apple's fourth-quarter fiscal 2024 results?",
        queries=["apple fourth quarter fiscal 2024"],
        registry=registry,
        max_sources=1,
    )
    return {
        "fetches": fetches,
        "attempts": len(fetches),
        "captured": sum(1 for source in final.sources if source.ok),
        "notes_text": "\n".join(final.notes),
    }


def _expiring_script(holder: dict[str, Any]) -> list[ScriptedStep]:
    def expire() -> None:
        budget = holder["budget"]
        budget.started_at = budget.clock() - budget.deadline_s - 0.5

    return [
        ScriptedStep(
            match="Return the JSON object", payload={"queries": ["acme revenue 2021"]}
        ),
        ScriptedStep(
            match="Acme Corporation reported revenue",
            text=json.dumps({"claims": []}),
            after=expire,
        ),
    ]


@scenario("deadline_leaves_one_unanalysed")
def _deadline_leaves_one_unanalysed(
    spec: Mapping[str, Any], workdir: Path
) -> Mapping[str, Any]:
    """Case 2: the second source's analysis hits the deadline and is recorded.

    The first extract answers with zero claims and then expires the run budget,
    so the second source's extract call is refused as a deadline failure. The
    run still finishes (no claim, so no validate or write call) and says partial.
    """
    del spec
    settings = fixture_settings(workdir, deadline_s=300.0)
    holder: dict[str, Any] = {}
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", digest("deadline-one-unanalysed"))
        budget = settings.budgets.to_budget()
        holder["budget"] = budget
        supervisor = Supervisor(
            settings,
            providers={"gateway": ScriptedProvider(_expiring_script(holder))},
            trace=trace,
            run_id=run_id,
        )
        snapshots = SnapshotStore(settings.ledger_dir)
        ctx = RunContext(
            settings=settings,
            trace=trace,
            run_id=run_id,
            store=store,
            ledger=LedgerStore(settings.ledger_dir, run_id, snapshots=snapshots),
            snapshots=snapshots,
            registry=research_registry(),
            permissions=EXTERNAL_PERMISSIONS,
            supervisor=supervisor,
            budget=budget,
            max_sources=2,
            max_claims_per_source=4,
            breadth_enabled=False,
        )
        final = asyncio.run(
            Graph(research_nodes(breadth=False), ctx).run(
                RunState.new(QUESTION, mode="research", run_id=run_id)
            )
        )
        document = analysis_document(final, run_id, trace)
    document.update(
        {
            "answer_text": final.answer.text if final.answer else None,
            "answer_reason": final.answer.reason if final.answer else None,
            "claims": len(final.claims),
        }
    )
    return document


@scenario("all_sources_analysed")
def _all_sources_analysed(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 3: every captured source is analysed, so the run is not partial."""
    del spec
    final, run_id, _provider = _research_run(workdir)
    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, _store):
        document = analysis_document(final, run_id, trace)
    document.update({"claims": len(final.claims)})
    return document


@scenario("gateway_base_url_shapes")
def _gateway_base_url_shapes(
    spec: Mapping[str, Any], workdir: Path
) -> Mapping[str, Any]:
    """Case 4: bare, /v1 and trailing-slash base URLs hit the same request path."""
    del spec
    from mas.evals.fixture_server import FixtureServer
    from mas.providers.openai_compat import OpenAICompatProvider

    base_urls: list[str] = []
    request_paths: list[str] = []
    with FixtureServer() as server:
        shapes = [server.base_url, f"{server.base_url}/v1", f"{server.base_url}/v1/"]
        for shape in shapes:
            settings = load_settings(
                env_file=None,
                environ={
                    "MAS_GATEWAY__BASE_URL": shape,
                    "MAS_GATEWAY__API_KEY": "eval-key-not-real",
                    "MAS_TRACE_DIR": str(workdir / "traces"),
                    "MAS_LEDGER_DIR": str(workdir / "ledger"),
                    "MAS_STATE_DIR": str(workdir / "state"),
                },
            )
            base_urls.append(settings.gateway.base_url)
            provider = OpenAICompatProvider(
                base_url=settings.gateway.base_url,
                api_key="eval-key-not-real",
                default_model="fixture-model",
                timeout_s=10.0,
            )
            try:
                provider.complete([{"role": "user", "content": "ping"}], model="fixture-model")
            finally:
                provider.close()
        request_paths = list(server.posted_paths)
    return {
        "base_urls": base_urls,
        "request_paths": request_paths,
        "unique_paths": sorted(set(request_paths)),
        "requests": len(request_paths),
    }


def _save_completed(store: RunStore, state: RunState, name: str, seq: int) -> None:
    """Persist one node exactly as the engine does between nodes."""
    state.phase = name
    state.completed_nodes = [*state.completed_nodes, name]
    state.touch()
    started = now_ts()
    store.save_node(
        state,
        name=name,
        seq=seq,
        status="completed",
        started_at=started,
        finished_at=state.updated_at,
    )


def _child_kill_mid_extract(workdir: Path) -> int:
    """Plan, gather, read the first source, then die without saving the state.

    The run row stays at gather; the trace holds one ``source.analysed`` event.
    A resume must read the trace, not re-fetch and not re-extract that source.
    """
    settings = fixture_settings(workdir)
    provider = ScriptedProvider(
        [
            ScriptedStep(
                match="Return the JSON object",
                payload={"queries": ["acme revenue 2021"]},
            ),
            ScriptedStep(
                match="Acme Corporation reported revenue",
                text=json.dumps({"claims": [{"text": CLAIM_A, "quote": QUOTE_A}]}),
            ),
        ]
    )
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", digest("kill-mid-extract"))
        (workdir / "run_id.txt").write_text(run_id, encoding="utf-8")
        state = RunState.new(QUESTION, mode="research", run_id=run_id)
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
            max_sources=4,
        )
        store.create_run(state)
        state = asyncio.run(PlanNode().run(state, ctx)).state
        _save_completed(store, state, "plan", 1)
        state = asyncio.run(GatherNode().run(state, ctx)).state
        _save_completed(store, state, "gather", 2)
        source = next(item for item in state.sources if item.ok)
        text = ctx.snapshots.get(source.sha256)
        outcome = extract_claims(
            ctx.agent(),
            state.question,
            SnapshotText(source_id=source.source_id, sha256=source.sha256, text=text),
            max_claims=4,
        )
        mark_analysed(state, ctx, source, claims=len(outcome.claims))
        os._exit(88)
    return 88


@scenario("resume_partial")
def _scene_resume_partial(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Case 5: resume does not re-fetch or re-extract the page it already read."""
    del spec
    code = _run_child(workdir, "kill_mid_extract")
    settings = fixture_settings(workdir)
    fetches: list[str] = []
    provider = ScriptedProvider(
        [
            ScriptedStep(
                match="Acme published its annual review",
                text=json.dumps({"claims": []}),
            ),
            ScriptedStep(
                match=CLAIM_A,
                payload={
                    "verdict": "supported",
                    "reason": "The quantity and period checks pass.",
                    "evidence_quote": QUOTE_A,
                },
            ),
            ScriptedStep(match="Write the answer now", text_for=_writer_text),
        ]
    )
    with open_stores(settings) as (trace, store):
        run_id = _read_run_id(workdir)
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=scripted_registry(
                pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
                results={"acme revenue 2021": [URL_A, URL_B]},
                fetch_log=fetches,
            ),
            supervisor=supervisor,
        )
        final = asyncio.run(Graph(research_nodes(), ctx).resume(run_id))
        document = analysis_document(final, run_id, trace)
    return {
        **document,
        "child_exit": code,
        "extract_calls": len([role for role in provider.roles if role == "extract"]),
        "analysed_events": document["events"].count("source.analysed"),
        "extract_prompts": [call["prompt"] for call in provider.calls if call["role"] == "extract"],
        "fetches": fetches,
        "claims": len(final.claims),
    }


# ---------------------------------------------------------------------------
# Child process: the real kill
# ---------------------------------------------------------------------------


def _run_child(workdir: Path, scenario_name: str) -> int:
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(root)}
    completed = subprocess.run(
        [sys.executable, "-m", "mas.evals.runtime", "child", str(workdir), scenario_name],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return completed.returncode


def _child(workdir: Path, scenario_name: str) -> int:
    if scenario_name == "kill_mid_extract":
        return _child_kill_mid_extract(workdir)
    settings = fixture_settings(workdir)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("eval", digest(scenario_name))
        (workdir / "run_id.txt").write_text(run_id, encoding="utf-8")
        state = RunState.new(scenario_name, mode="eval", run_id=run_id)
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider([])}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        if scenario_name == "kill_between_nodes":
            nodes = counting_nodes(workdir, kill=True)
        else:
            nodes = [
                capture_node(workdir),
                claims_node(workdir, kill=True),
                finish_node(workdir),
            ]
        asyncio.run(Graph(nodes, ctx).run(state))
    return 0


def _read_run_id(workdir: Path) -> str:
    return (workdir / "run_id.txt").read_text(encoding="utf-8").strip()


def _read_ran(workdir: Path) -> list[str]:
    path = workdir / "ran.log"
    if not path.exists():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _counts(values: Sequence[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return counts


def _event_kinds(trace: TraceStore, run_id: str) -> list[str]:
    return [event.kind for event in trace.read(run_id)]


def _trace_kinds(trace: TraceStore, run_id: str) -> list[str]:
    return [kind for kind in _event_kinds(trace, run_id) if kind.startswith(("run.", "replay."))]


if __name__ == "__main__":
    if len(sys.argv) >= CHILD_ARGV_LENGTH and sys.argv[1] == "child":
        sys.exit(_child(Path(sys.argv[2]), sys.argv[3]))
    print("usage: python -m mas.evals.runtime child <workdir> <scenario>", file=sys.stderr)
    sys.exit(2)
