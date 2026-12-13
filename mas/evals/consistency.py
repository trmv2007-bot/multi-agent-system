"""The ``consistency`` eval suite: the detector, the writer and the honest outcome.

Every case is offline and deterministic. A scripted supervisor stands in for
the model, so the cases prove what the code decides, not what a model happens
to say: the signature parser is the real one, the detector is the real one, the
writer's citation checks are the real ones, and the ``consistency`` node runs
inside the real engine context.

Two kinds of case live here:

* **the parser and detector**, fed claim text and checked on the signature or
  the conflict record, including the pairs that must *not* conflict;
* **the writer**, fed a disagreement and a scripted draft, checked on whether
  the final answer presents both sides, omits them, or has a one-sided citation
  removed and the violation counted.

Case spec keys:

* ``scenario`` — which scenario below to run;
* ``texts`` — claim texts for the parser scenarios;
* ``claims`` — ``[{"source": "a", "text": "...", "quote": "..."}]``; the quote is
  placed in that source's generated page so the ledger's guard accepts it;
* ``scripts`` — ``{"write": [...], "classify": [...]}`` scripted replies;
* ``label`` — ``fail``, ``same_quantity`` or ``different_measure`` for the
  ambiguity call.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final, cast

from mas.agents.context import AgentContext
from mas.agents.writer import Answer, write_answer, writer_prompt
from mas.contracts import digest, new_claim_id, utc_now
from mas.evals.ledger import ScriptedSupervisor
from mas.ledger.models import (
    AmbiguityVerdict,
    Claim,
    QualitativeLabel,
    SnapshotText,
    finalise_verdict,
)
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.runtime.breadth import select_breadth_targets, target_outcomes
from mas.runtime.cli import status_line
from mas.runtime.completeness import (
    complete_answer,
    find_period_flags,
    find_quantity_flags,
    period_line,
    quantity_line,
)
from mas.runtime.consistency import (
    MAX_PAIRS,
    Pair,
    PairJudgement,
    candidate_pairs,
    detect_conflicts,
    detect_qualitative,
    parse_signature,
    signatures_of,
)
from mas.runtime.engine import RunContext, RunStore
from mas.runtime.fidelity import enforce_numeric_fidelity, make_numeric_repairer
from mas.runtime.period_repair import make_period_repairer, repair_periods
from mas.runtime.research import ConsistencyNode, FinishNode
from mas.runtime.state import RunState
from mas.settings import load_settings
from mas.supervisor import RunBudget
from mas.tools import DefaultPermissions, Registry
from mas.tools.fetch import FetchResult
from mas.trace import TraceStore

PERMISSIONS: Final = DefaultPermissions(
    allowed_effects=frozenset({"read", "external"})
)
DEFAULT_SOURCE_TEXT: Final = "The rest of the page is context for the claim below."
FIXTURES_DIR: Final = Path(__file__).resolve().parent / "fixtures" / "consistency"
"""Captured claims, kept as files so a live defect stays a regression case."""


@dataclass
class _Fixture:
    workdir: Path
    settings: Any
    trace: TraceStore
    run_id: str
    snapshots: SnapshotStore
    ledger: LedgerStore
    supervisor: Any
    ctx: Any
    sources: dict[str, SnapshotText] = field(default_factory=dict)
    claims: list[Claim] = field(default_factory=list)
    state: RunState | None = None

    def claim(self, index: int) -> Claim:
        return self.claims[index]


def run_consistency(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one consistency case and return what was observed."""
    scenario = str(spec.get("scenario", ""))
    handler = _SCENARIOS.get(scenario)
    if handler is None:
        raise ValueError(f"unknown consistency scenario {scenario!r}")
    spec = _materialise(spec)
    fixture = _fixture(spec, Path(workdir))
    try:
        return handler(fixture, spec)
    finally:
        fixture.trace.close()


def _materialise(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """Load a captured-claim fixture into the case, applying a named variant.

    A fixture is the real page's quotes and urls, so the case proves the
    detector on the data that failed rather than on a convenient rewrite of it.
    """
    name = spec.get("fixture")
    if not name:
        return spec
    path = FIXTURES_DIR / f"{name}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    overrides = data.get("variants", {}).get(str(spec.get("variant", "")), {})
    claims: list[dict[str, Any]] = []
    for item in data["claims"]:
        claim = dict(item)
        claim.update(overrides.get(claim["source"], {}))
        claims.append(claim)
    return {**spec, "claims": claims}


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


def _fixture(spec: Mapping[str, Any], workdir: Path) -> _Fixture:
    settings = load_settings(environ={}, env_file=None)
    trace = TraceStore(workdir / "traces")
    run_id = trace.start_run("consistency")
    snapshots = SnapshotStore(workdir / "ledger")
    ledger = LedgerStore(workdir / "ledger", run_id, trace=trace, snapshots=snapshots)
    fixture = _Fixture(
        workdir=workdir,
        settings=settings,
        trace=trace,
        run_id=run_id,
        snapshots=snapshots,
        ledger=ledger,
        supervisor=None,
        ctx=None,
    )
    _build_claims(fixture, spec.get("claims", []))
    scripts = _substituted_scripts(spec.get("scripts", {}), fixture.claims)
    fixture.supervisor = ScriptedSupervisor(scripts, settings)
    fixture.ctx = AgentContext(
        supervisor=fixture.supervisor,
        settings=settings,
        trace=trace,
        run_id=run_id,
        ledger=ledger,
    )
    return fixture


def _substituted_scripts(
    scripts: Mapping[str, Any], claims: Sequence[Claim]
) -> dict[str, list[Mapping[str, Any]]]:
    """Fill ``{{a}}``, ``{{b}}``... with the claim markers the fixture created.

    Only the two positions a case scripts are substituted: a writer reply's
    ``text`` and a numeric repair reply's ``sentences[].text``. The keys and
    indexes of a payload are left alone, so a placeholder can never rename a
    control field.
    """
    markers = {
        chr(ord("a") + index): f"[{claim.claim_id}]" for index, claim in enumerate(claims)
    }

    def fill_text(value: str) -> str:
        for key, marker in markers.items():
            value = value.replace(f"{{{{{key}}}}}", marker)
        return value

    def substituted_step(step: Mapping[str, Any]) -> Mapping[str, Any]:
        payload = dict(step.get("payload", {}))
        if isinstance(payload.get("text"), str):
            payload["text"] = fill_text(payload["text"])
        sentences = payload.get("sentences")
        if isinstance(sentences, list):
            payload["sentences"] = [
                {**item, "text": fill_text(item["text"])}
                if isinstance(item, dict) and isinstance(item.get("text"), str)
                else item
                for item in sentences
            ]
        return {**step, "payload": payload}

    return {
        call_type: [substituted_step(step) for step in steps]
        for call_type, steps in scripts.items()
    }


def _build_claims(fixture: _Fixture, specs: Sequence[Mapping[str, Any]]) -> None:
    by_source: dict[str, list[Mapping[str, Any]]] = {}
    for item in specs:
        by_source.setdefault(str(item.get("source", "a")), []).append(item)
    for key, items in by_source.items():
        url = str(items[0].get("url") or f"https://fixture.test/{key}")
        text = "\n".join(str(item["quote"]) for item in items) + "\n" + DEFAULT_SOURCE_TEXT
        result = FetchResult(
            url=url,
            final_url=url,
            status=200,
            content_type="text/plain",
            fetched_at=utc_now(),
            body_sha256=digest(text),
            text=text,
            text_chars=len(text),
            extractor_version="text-v1",
            extractor_ok=True,
        )
        captured = fixture.snapshots.put(result, trace=fixture.trace, run_id=fixture.run_id)
        snapshot = SnapshotText(
            source_id=captured.source_id, sha256=captured.sha256, text=text
        )
        fixture.sources[key] = snapshot
        for item in items:
            quote = str(item["quote"])
            text_of_claim = str(item["text"])
            claim = Claim(
                claim_id=new_claim_id(),
                run_id=fixture.run_id,
                source_id=snapshot.source_id,
                source_sha256=snapshot.sha256,
                text=text_of_claim,
                quote=quote,
                quote_offset=text.index(quote),
                extracted_by="scripted",
            )
            fixture.ledger.add_claim(claim, snapshot_text=text)
            verdict = finalise_verdict(
                claim=claim,
                version=1,
                snapshot_text=text,
                verdict=str(item.get("verdict", "supported")),
                reason="scripted support for the eval",
                validator_model="scripted",
                evidence_quote=quote,
                evidence_offset=claim.quote_offset,
            )
            fixture.ledger.add_verdict(verdict)
            fixture.claims.append(claim)


def _labels(spec: Mapping[str, Any]) -> Callable[[Sequence[Any], Mapping[str, Claim]], AmbiguityVerdict]:
    mode = str(spec.get("label", "same_quantity"))

    def label(members: Sequence[Any], index: Mapping[str, Claim]) -> AmbiguityVerdict:
        del index
        if mode == "fail":
            raise RuntimeError("the ambiguity provider refused")
        if mode == "different_measure":
            return AmbiguityVerdict(
                label="different_measure",
                reason="the two numbers count different things",
                method="model",
                model="scripted",
            )
        return AmbiguityVerdict(
            label="same_quantity",
            reason="the two numbers report the same quantity",
            method="model",
            model="scripted",
        )

    return label


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def _signature_document(signature: Any) -> dict[str, Any] | None:
    if signature is None:
        return None
    return {
        "subject": signature.subject,
        "metric": signature.metric,
        "unit": signature.unit,
        "value": signature.value,
        "scale": signature.scale,
        "period": signature.period,
        "scope": list(signature.scope),
        "group": signature.group_id,
        "display": signature.display(),
    }


def _scene_signatures(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    del fixture
    items = []
    for text in spec.get("texts", []):
        signature = parse_signature(str(text))
        items.append({"text": text, "signature": _signature_document(signature)})
    return {"signatures": items}


def _scene_detect(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    conflicts = detect_conflicts(fixture.claims, label=_labels(spec))
    return {
        "signatures": [
            _signature_document(signature) for signature in signatures_of(fixture.claims)
        ],
        "conflicts": [record.model_dump(mode="json") for record in conflicts],
        "conflict_count": len(conflicts),
        "kinds": [record.kind for record in conflicts],
        "ambiguity": [
            None if record.ambiguity is None else record.ambiguity.model_dump(mode="json")
            for record in conflicts
        ],
    }


def _scene_ambiguity(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    return _scene_detect(fixture, spec)


class _EvalSupervisor:
    """The scripted supervisor plus the health snapshot a node reads."""

    def __init__(self, inner: ScriptedSupervisor) -> None:
        self._inner = inner

    def call(self, *args: Any, **kwargs: Any) -> Any:
        return self._inner.call(*args, **kwargs)

    def health(self) -> Any:
        return SimpleNamespace(calls=len(self._inner.requests), retries=0)


def _run_context(
    fixture: _Fixture,
    supervisor: Any | None = None,
    *,
    remaining_s: float | None = None,
) -> RunContext:
    store = RunStore(fixture.workdir / "state")
    budget: RunBudget = fixture.settings.budgets.to_budget()
    budget.stop_check = lambda: False
    if remaining_s is not None:
        budget.started_at = budget.clock() - (budget.deadline_s - remaining_s)
    registry = Registry(permissions=PERMISSIONS)
    return RunContext(
        settings=fixture.settings,
        trace=fixture.trace,
        run_id=fixture.run_id,
        store=store,
        ledger=fixture.ledger,
        snapshots=fixture.snapshots,
        registry=registry,
        permissions=PERMISSIONS,
        supervisor=cast(Any, supervisor or _EvalSupervisor(fixture.supervisor)),
        budget=budget,
    )


def _scene_node(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    state = RunState.new("[conflict] Which share is right?", run_id=fixture.run_id)
    state.claims = [claim.claim_id for claim in fixture.claims]
    for key, snapshot in fixture.sources.items():
        state.add_source(_source_ref(snapshot, key))
    ctx = _run_context(fixture)
    result = asyncio.run(ConsistencyNode().run(state, ctx))
    fixture.state = state
    return {
        "state": state.model_dump(mode="json"),
        "label": result.label,
        "events": [event.kind for event in fixture.trace.read(fixture.run_id)],
        "claim_conflict_events": [
            event.model_dump(mode="json")
            for event in fixture.trace.read(fixture.run_id)
            if event.kind == "claim.conflict"
        ],
    }


def _source_ref(snapshot: SnapshotText, key: str) -> Any:
    from mas.runtime.state import SourceRef

    return SourceRef(
        source_id=snapshot.source_id,
        url=f"https://fixture.test/{key}",
        final_url=f"https://fixture.test/{key}",
        sha256=snapshot.sha256,
    )


def _scene_writer(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    conflicts = detect_conflicts(fixture.claims, label=_labels(spec))
    sources = [
        _writer_source(snapshot, key) for key, snapshot in fixture.sources.items()
    ]
    answer = write_answer(
        fixture.ctx,
        "[conflict] Which share is right?",
        fixture.claims,
        sources,
        conflicts=conflicts,
    )
    system, user = writer_prompt(
        "[conflict] Which share is right?", fixture.claims, sources, conflicts=conflicts
    )
    return {
        "conflicts": [record.model_dump(mode="json") for record in conflicts],
        "answer": answer.model_dump(mode="json"),
        "outcomes": [item.model_dump(mode="json") for item in answer.conflicts],
        "prompts": fixture.supervisor.prompts_for("write"),
        "conflict_section": "Sources disagree about these quantities" in user,
        "system_has_rules": "Cross-source disagreements" in system,
    }


def _scene_completeness(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """The writer's answer through phase 14: classes, corroboration, conclusion.

    The writer runs for real (scripted model, real citation checks), then the
    deterministic completeness pass classifies the sentences, labels each
    figure, appends its lines and records the conclusion. ``completeness`` is
    the whole point of the phase, so the case asserts on the append, not on a
    count alone.
    """
    conflicts = detect_conflicts(fixture.claims, label=_labels(spec))
    sources = [_writer_source(snapshot, key) for key, snapshot in fixture.sources.items()]
    question = str(spec.get("question", "Which share is right?"))
    max_words = int(spec.get("max_words", 220))
    answer = write_answer(
        fixture.ctx,
        question,
        fixture.claims,
        sources,
        conflicts=conflicts,
        max_words=max_words,
    )
    completed, report = complete_answer(answer, fixture.claims, conflicts)
    selection = select_breadth_targets(fixture.claims, question=question)
    outcomes = target_outcomes(selection.targets, fixture.claims, searched=True)
    twice = complete_answer(completed, fixture.claims, conflicts)[0] if spec.get("twice") else None
    marks = {
        chr(ord("a") + index): claim.claim_id for index, claim in enumerate(fixture.claims)
    }
    return {
        "conflicts": [record.model_dump(mode="json") for record in conflicts],
        "conflict_count": len(conflicts),
        "outcomes": [item.model_dump(mode="json") for item in answer.conflicts],
        "answer": answer.model_dump(mode="json"),
        "completed": completed.model_dump(mode="json"),
        "report": report.model_dump(mode="json"),
        "conclusion": report.conclusion,
        "corroboration": report.corroboration,
        "corroboration_of": {
            key: report.corroboration.get(claim_id) for key, claim_id in marks.items()
        },
        "single_source": report.single_source,
        "corroborated": report.corroborated,
        "unresolved": [group.model_dump(mode="json") for group in report.unresolved],
        "period_flags": [flag.model_dump(mode="json") for flag in report.period_flags],
        "period_flag_count": len(report.period_flags),
        "period_line": (
            period_line(len(report.period_flags)) if report.period_flags else ""
        ),
        "quantity_flags": [flag.model_dump(mode="json") for flag in report.quantity_flags],
        "quantity_flag_count": len(report.quantity_flags),
        "quantity_line": (
            quantity_line(len(report.quantity_flags)) if report.quantity_flags else ""
        ),
        "appended": report.appended,
        "text": completed.text,
        "text_words": len(completed.text.split()),
        "word_count": completed.word_count,
        "breadth": [item.model_dump(mode="json") for item in outcomes],
        "breadth_of": {
            key: next(
                (item.outcome for item in outcomes if item.claim_id == claim_id), None
            )
            for key, claim_id in marks.items()
        },
        "twice_text": None if twice is None else twice.text,
        "twice_appended": [] if twice is None else twice.appended,
        "twice_new_appended": (
            []
            if twice is None
            else [line for line in twice.appended if line not in completed.appended]
        ),
        "prompts": fixture.supervisor.prompts_for("write"),
    }


def _writer_source(snapshot: SnapshotText, key: str) -> Any:
    from mas.agents.writer import WriterSource

    return WriterSource(
        source_id=snapshot.source_id, url=f"https://fixture.test/{key}"
    )


def _scene_baseline(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """No conflict: the prompt and the answer are what phase 3 produced."""
    sources = [
        _writer_source(snapshot, key) for key, snapshot in fixture.sources.items()
    ]
    system, user = writer_prompt("How did Acme do?", fixture.claims, sources)
    answer = write_answer(fixture.ctx, "How did Acme do?", fixture.claims, sources)
    return {
        "conflicts": [],
        "answer": answer.model_dump(mode="json"),
        "user_prompt": user,
        "system_prompt": system,
        "has_conflict_section": "Sources disagree about these quantities" in user,
        "has_conflict_rules": "Cross-source disagreements" in system,
        "prompts": fixture.supervisor.prompts_for("write"),
    }


def _scene_finish(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    conflicts = detect_conflicts(fixture.claims, label=_labels(spec))
    state = RunState.new("Which share is right?", run_id=fixture.run_id)
    state.conflicts = conflicts
    state.answer = Answer(text="The two sources disagree.", word_count=4)
    ctx = _run_context(fixture)
    result = asyncio.run(FinishNode().run(state, ctx))
    return {
        "state": state.model_dump(mode="json"),
        "label": result.label,
        "outcome": state.outcome,
        "status": state.status,
        "degraded": state.degraded,
        "degraded_causes": [cause.code for cause in state.degraded_causes],
        "status_line": status_line(state),
    }


# ---------------------------------------------------------------------------
# Qualitative pairs
# ---------------------------------------------------------------------------


def _pair_document(pair: Pair) -> dict[str, Any]:
    return {
        "pair_id": pair.pair_id,
        "group_id": pair.group_id,
        "claim_ids": list(pair.claim_ids),
        "score": round(pair.score, 3),
        "shared": list(pair.shared),
        "subject": pair.subject,
        "period": pair.period,
    }


def _max_pairs(spec: Mapping[str, Any]) -> int:
    return int(spec.get("max_pairs", MAX_PAIRS))


def _scene_candidates(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """The deterministic pair set, twice, so a case can prove it repeats."""
    first = candidate_pairs(fixture.claims, max_pairs=_max_pairs(spec))
    second = candidate_pairs(fixture.claims, max_pairs=_max_pairs(spec))
    order = [pair.pair_id for pair in first]
    scores = [pair.score for pair in first]
    return {
        "pairs": [_pair_document(pair) for pair in first],
        "count": len(first),
        "leftover": first.leftover,
        "order": order,
        "order_again": [pair.pair_id for pair in second],
        "stable": order == [pair.pair_id for pair in second],
        "scores": scores,
        "sorted_desc": scores == sorted(scores, reverse=True),
        "shared": [list(pair.shared) for pair in first],
    }


def _scene_qualitative(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """The real node: pairs in, one judged call, conflicts and outcome out."""
    remaining = spec.get("remaining_s")
    state = RunState.new("Did the chief executive resign or stay?", run_id=fixture.run_id)
    state.claims = [claim.claim_id for claim in fixture.claims]
    for key, snapshot in fixture.sources.items():
        state.add_source(_source_ref(snapshot, key))
    ctx = _run_context(
        fixture, remaining_s=None if remaining is None else float(remaining)
    )
    asyncio.run(ConsistencyNode().run(state, ctx))
    if spec.get("finish", True):
        state.answer = Answer(text="The sources disagree.", word_count=3)
        asyncio.run(FinishNode().run(state, ctx))
    report = state.qualitative
    pairs = candidate_pairs(fixture.claims, max_pairs=_max_pairs(spec))
    return {
        "state": state.model_dump(mode="json"),
        "outcome": state.outcome,
        "status": report.status if report is not None else "",
        "reason": report.reason if report is not None else "",
        "report": None if report is None else report.model_dump(mode="json"),
        "kinds": [record.kind for record in state.conflicts],
        "conflict_count": len(state.conflicts),
        "conflicts": [record.model_dump(mode="json") for record in state.conflicts],
        "judgements": [
            verdict.model_dump(mode="json")
            for verdict in (report.judgements if report is not None else [])
        ],
        "pairs": [_pair_document(pair) for pair in pairs],
        "pairs_leftover": pairs.leftover,
        "validate_prompts": fixture.supervisor.prompts_for("validate"),
        "events": [event.kind for event in fixture.trace.read(fixture.run_id)],
        "counters": state.counters.model_dump(mode="json"),
    }


def _judge_from_spec(spec: Mapping[str, Any]) -> Any:
    """A scripted judgment: contradicts, fabricated, consistent, or a failure."""
    mode = str(spec.get("judge", "contradicts"))

    def judge(pairs: Sequence[Pair], index: Mapping[str, Claim]) -> list[PairJudgement]:
        del index
        if mode == "fail":
            raise RuntimeError("the judgment provider refused")
        verdicts: list[PairJudgement] = []
        for pair in pairs:
            verdict: QualitativeLabel = (
                "contradicts" if mode in {"contradicts", "fabricated"} else "consistent"
            )
            quote_a = pair.claim_a.quote
            if mode == "fabricated":
                quote_a = "this sentence never appears in the captured page"
            verdicts.append(
                PairJudgement(
                    pair_id=pair.pair_id,
                    verdict=verdict,
                    reason=(
                        "the two statements cannot both be true"
                        if verdict == "contradicts"
                        else "both can be true"
                    ),
                    quote_a=quote_a if verdict == "contradicts" else "",
                    quote_b=pair.claim_b.quote if verdict == "contradicts" else "",
                )
            )
        return verdicts

    return judge


def _claim_snapshots(fixture: _Fixture) -> dict[str, str]:
    by_source = {snapshot.source_id: snapshot.text for snapshot in fixture.sources.values()}
    return {
        claim.claim_id: by_source[claim.source_id] for claim in fixture.claims
    }


def _scene_qualitative_writer(
    fixture: _Fixture, spec: Mapping[str, Any]
) -> Mapping[str, Any]:
    """The writer is handed a qualitative conflict and checked like any other."""
    result = detect_qualitative(
        fixture.claims,
        judge=_judge_from_spec(spec),
        snapshots=_claim_snapshots(fixture),
        max_pairs=_max_pairs(spec),
    )
    conflicts = list(result.conflicts)
    sources = [_writer_source(snapshot, key) for key, snapshot in fixture.sources.items()]
    answer = write_answer(
        fixture.ctx,
        "Did the chief executive resign?",
        fixture.claims,
        sources,
        conflicts=conflicts,
    )
    system, user = writer_prompt(
        "Did the chief executive resign?", fixture.claims, sources, conflicts=conflicts
    )
    return {
        "status": result.report.status,
        "report": result.report.model_dump(mode="json"),
        "conflicts": [record.model_dump(mode="json") for record in conflicts],
        "outcomes": [item.model_dump(mode="json") for item in answer.conflicts],
        "answer": answer.model_dump(mode="json"),
        "prompts": fixture.supervisor.prompts_for("write"),
        "conflict_section": "Sources disagree about these claims" in user,
        "qualitative_group": "two supported statements" in user,
        "system_has_rules": "Cross-source disagreements" in system,
    }


def _scene_period(fixture: _Fixture, spec: Mapping[str, Any]) -> Mapping[str, Any]:
    """The writer, then phase 26's one period repair and the completeness pass.

    The writer runs on the ``write`` role and the repair on ``repair`` (phase
    29), so a case scripts them separately: the draft under ``write`` and the
    one repair under ``repair``.
    """
    conflicts = detect_conflicts(fixture.claims, label=_labels(spec))
    sources = [_writer_source(snapshot, key) for key, snapshot in fixture.sources.items()]
    question = str(spec.get("question", "What does the evidence say?"))
    answer = write_answer(fixture.ctx, question, fixture.claims, sources, conflicts=conflicts)
    initial = find_period_flags(answer, fixture.claims)
    repair = make_period_repairer(fixture.ctx, fixture.claims, question=question)
    final, repairs, attempted = repair_periods(answer, fixture.claims, repair=repair)
    completed, report = complete_answer(
        final,
        fixture.claims,
        conflicts,
        period_repairs=repairs,
        period_repair_attempted=attempted,
    )
    return {
        "draft_text": answer.text,
        "draft_words": answer.word_count,
        "initial_flags": [flag.model_dump(mode="json") for flag in initial],
        "initial_flag_count": len(initial),
        "repairs": [record.model_dump(mode="json") for record in repairs],
        "report": report.model_dump(mode="json"),
        "text": completed.text,
        "word_count": completed.word_count,
        "appended": report.appended,
        "write_calls": len(fixture.supervisor.prompts_for("write")),
        "repair_calls": len(fixture.supervisor.prompts_for("repair")),
        "model_calls": len(fixture.supervisor.prompts_for("write"))
        + len(fixture.supervisor.prompts_for("repair")),
        "prompts": fixture.supervisor.prompts_for("write"),
    }


def _scene_numeric(
    fixture: _Fixture, spec: Mapping[str, Any]
) -> Mapping[str, Any]:
    """The writer, then phase 22's enforcement and completeness pass.

    The writer runs on the ``write`` role and the one repair on ``repair``
    (phase 29), so a case scripts them separately. The returned record carries
    the first draft's flags, the final answer, the sentence reasons and every
    prompt the supervisor saw.
    """
    sources = [_writer_source(snapshot, key) for key, snapshot in fixture.sources.items()]
    question = str(spec.get("question", "What does the evidence say?"))
    answer = write_answer(fixture.ctx, question, fixture.claims, sources)
    initial = find_quantity_flags(answer, fixture.claims)
    repair = make_numeric_repairer(fixture.ctx, fixture.claims, question=question)
    final, fidelity = enforce_numeric_fidelity(answer, fixture.claims, repair=repair)
    completed, report = complete_answer(final, fixture.claims, (), fidelity=fidelity)
    return {
        "draft_text": answer.text,
        "initial_flags": [flag.model_dump(mode="json") for flag in initial],
        "fidelity": fidelity.model_dump(mode="json"),
        "report": report.model_dump(mode="json"),
        "text": completed.text,
        "appended": report.appended,
        "numeric_lines": [
            line
            for line in report.appended
            if "does not appear" in line or "citation was removed" in line
        ],
        "sentence_reasons": [record.reason for record in completed.sentences],
        "sentence_classes": [record.sentence_class for record in completed.sentences],
        "markers": [
            marker
            for record in completed.sentences
            for marker in record.markers
        ],
        "write_calls": len(fixture.supervisor.prompts_for("write")),
        "repair_calls": len(fixture.supervisor.prompts_for("repair")),
        "model_calls": len(fixture.supervisor.prompts_for("write"))
        + len(fixture.supervisor.prompts_for("repair")),
        "prompts": fixture.supervisor.prompts_for("write"),
        "repair_prompts": fixture.supervisor.prompts_for("repair"),
    }


_SCENARIOS: Final[dict[str, Callable[[_Fixture, Mapping[str, Any]], Mapping[str, Any]]]] = {
    "signatures": _scene_signatures,
    "detect": _scene_detect,
    "ambiguity": _scene_ambiguity,
    "node": _scene_node,
    "writer": _scene_writer,
    "completeness": _scene_completeness,
    "period": _scene_period,
    "numeric": _scene_numeric,
    "baseline": _scene_baseline,
    "finish": _scene_finish,
    "candidates": _scene_candidates,
    "qualitative": _scene_qualitative,
    "qualitative_writer": _scene_qualitative_writer,
}


__all__ = ["run_consistency"]
