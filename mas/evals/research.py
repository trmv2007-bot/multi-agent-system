"""The ``research`` suite: six live questions, graded on the evidence trail.

This is the one suite that measures the whole product rather than one layer of
it. Each case is a real question, run through the real research graph against the
real gateway and the real web. It is graded without a human by reading the run's
own trace afterwards: how many sources were captured, how many claims the
extractor kept, whether every claim the answer cites carries a ``supported``
verdict, whether any sentence cites a ``contradicted`` claim, and whether the
answer is a paragraph (40-220 words) rather than a fragment or an essay.

The six questions are deliberately different shapes — a dated number, a
comparison, a policy change, a company fact, a scientific claim and a question
whose answer is genuinely contested — because a suite of six factual lookups
would only prove that one page of the web stayed up.

**It never runs in CI.** Without ``allow_network`` every case returns an
unmeasured document whose paths do not exist, so every check reports
``unmeasured``; ``--expect-unmeasured`` turns that into a passing CI step. A
live run is::

    set -a; . ~/.capy/work/keypool.env; set +a
    python -m mas.evals.runner --suite research --allow-network

A live case is graded on evidence, not on a golden answer. The suite cannot
prove that an answer is *correct* — the validator can be wrong — but it can
prove that the answer is checkable: it names its sources, its claims, its
quotes and its verdicts, and no citation points at a claim the system itself
marked as contradicted.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from mas.agents.writer import MARKER_PATTERN
from mas.contracts import digest
from mas.runtime.engine import RunFailed, RunStore
from mas.runtime.research import DEFAULT_MAX_SOURCES, research_graph
from mas.runtime.state import RunState
from mas.settings import load_settings
from mas.trace import TraceStore

RUN_MODE: Final = "research"
DEFAULT_DEADLINE_S: Final = 300.0
MIN_ANSWER_WORDS: Final = 40
MAX_ANSWER_WORDS: Final = 220

_MARKER_RE: Final = re.compile(MARKER_PATTERN)
_SENTENCE_END_RE: Final = re.compile(r"[.!?]+(?=\s|$)")
_TRAILING_MARKERS_RE: Final = re.compile(rf"(?:\s*{MARKER_PATTERN})*")


def _unmeasured(spec: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """A document whose measured fields are absent, so every check is unmeasured."""
    return {
        "case_id": spec.get("case_id"),
        "question": spec.get("question"),
        "measured": False,
        "skipped": reason,
    }


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """Sentence spans with the citation markers that follow their punctuation.

    The same rule the writer uses, restated here so the suite reads an answer
    the way a reader does: ``Text one. [c_x] Text two.`` has two sentences and
    the marker belongs to the first.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(text):
        end = match.end()
        trailing = _TRAILING_MARKERS_RE.match(text, end)
        if trailing is not None and trailing.end() > end:
            end = trailing.end()
        spans.append((start, end))
        start = end
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _document(  # noqa: PLR0913 - the fields are the document it returns
    *,
    spec: Mapping[str, Any],
    run_id: str,
    status: str,
    answer_text: str,
    sources_captured: int,
    claims: Mapping[str, Mapping[str, Any]],
    verdicts: Mapping[str, str],
    failure: str | None,
    summary: Mapping[str, Any],
) -> dict[str, Any]:
    """Grade one finished (or failed) run from the trace alone."""
    markers = list(dict.fromkeys(match.group(1) for match in _MARKER_RE.finditer(answer_text)))
    supported = {claim_id for claim_id, verdict in verdicts.items() if verdict == "supported"}
    contradicted = {claim_id for claim_id, verdict in verdicts.items() if verdict == "contradicted"}
    unsupported_citations = [claim_id for claim_id in markers if claim_id not in supported]
    sentences_with_contradicted = 0
    for start, stop in sentence_spans(answer_text):
        for match in _MARKER_RE.finditer(answer_text, start, stop):
            if match.group(1) in contradicted:
                sentences_with_contradicted += 1
                break
    by_verdict: dict[str, int] = {}
    for verdict in verdicts.values():
        by_verdict[verdict] = by_verdict.get(verdict, 0) + 1
    return {
        "case_id": spec.get("case_id"),
        "question": spec.get("question"),
        "measured": True,
        "run_id": run_id,
        "run_status": status,
        "failure": failure,
        "sources_captured": sources_captured,
        "claims_extracted": len(claims),
        "claims_with_verdict": len(verdicts),
        "verdicts": by_verdict,
        "supported": len(supported),
        "contradicted": len(contradicted),
        "cited_claims": len(markers),
        "citations_all_supported": bool(markers) and not unsupported_citations,
        "unsupported_citations": unsupported_citations,
        "sentences_citing_contradicted": sentences_with_contradicted,
        "answer_words": len(answer_text.split()),
        "answer_chars": len(answer_text),
        "answer": answer_text,
        "model_calls": summary.get("attempts", 0),
        "prompt_tokens": summary.get("prompt_tokens", 0),
        "completion_tokens": summary.get("completion_tokens", 0),
        "duration_ms": summary.get("wall_ms", 0),
    }


def _read_trace(
    trace: TraceStore, run_id: str
) -> tuple[int, dict[str, dict[str, Any]], dict[str, str], str]:
    """Walk one trace: captured sources, extracted claims, latest verdicts, answer."""
    sources = 0
    claims: dict[str, dict[str, Any]] = {}
    verdicts: dict[str, str] = {}
    answer = ""
    for event in trace.read(run_id):
        payload = event.payload
        if event.kind == "source.captured":
            sources += 1
        elif event.kind == "claim.extracted":
            claims[str(getattr(payload, "claim_id", ""))] = {
                "text": getattr(payload, "text", ""),
                "source_id": getattr(payload, "source_id", ""),
            }
        elif event.kind == "claim.verdict":
            # Read order is seq order, so the last verdict for a claim wins; an
            # earlier one stays readable as history but is not the current state.
            verdicts[str(getattr(payload, "claim_id", ""))] = str(getattr(payload, "verdict", ""))
        elif event.kind == "answer.final":
            answer = str(getattr(payload, "text", ""))
    return sources, claims, verdicts, answer


def run_case(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one live research case, or report it unmeasured without the network."""
    if not spec.get("allow_network"):
        return _unmeasured(
            spec,
            "network disabled: pass --allow-network to measure this suite "
            "(the CI gate runs it with --expect-unmeasured)",
        )
    settings = load_settings()
    if settings.provider != "gateway":
        return _unmeasured(
            spec,
            f"MAS_PROVIDER={settings.provider!r}: a scripted provider cannot measure "
            "a live case; unset it to run against the gateway",
        )
    deadline = float(spec.get("budget_s", DEFAULT_DEADLINE_S))
    settings = settings.model_copy(
        update={
            "trace_dir": workdir / "traces",
            "ledger_dir": workdir / "ledger",
            "state_dir": workdir / "state",
            "build_dir": workdir / "builds",
            "budgets": settings.budgets.model_copy(
                update={
                    "run_deadline_s": deadline,
                    "attempt_timeout_s": min(90.0, deadline),
                }
            ),
        }
    )
    question = str(spec["question"])
    max_sources = max(1, int(spec.get("max_sources", DEFAULT_MAX_SOURCES)))
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = ""
    try:
        run_id = trace.start_run(RUN_MODE, digest(question))
        state = RunState.new(question, mode=RUN_MODE, run_id=run_id)
        graph = research_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            max_sources=max_sources,
        )
        failure: str | None = None
        try:
            asyncio.run(graph.run(state))
        except RunFailed as exc:
            # A failed run is a measurement of a failure, not an unmeasured case:
            # the checks below must go red, not grey.
            failure = f"{exc.kind}: {exc}"
        sources, claims, verdicts, answer = _read_trace(trace, run_id)
        summary = trace.summarize(run_id).model_dump(mode="json")
        return _document(
            spec=spec,
            run_id=run_id,
            status=str(summary.get("status", "unknown")),
            answer_text=answer,
            sources_captured=sources,
            claims=claims,
            verdicts=verdicts,
            failure=failure,
            summary=summary,
        )
    finally:
        store.close()
        trace.close()
