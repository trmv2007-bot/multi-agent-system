"""The ``contested`` eval suite: a question's two sides, offline and deterministic.

Phase 30's acceptance properties, each pinned as a case: the audit's one
contested question gains a contrary query, the seven factual ones gain nothing,
a comparison of two figures is not a comparison of two answers, a plan that
already asks for the other side is left alone, a full plan gives up its last
query and says which, the split is read from the claims, and the sentence and
the run's status follow the split rather than the question.

Nothing here calls a model or the network: the subject is a reading of the
question and of the claims, so a case is a pinned answer, not a sampled one.

Case spec keys:

* ``scenario`` — ``shape``, ``plan`` or ``sides``;
* ``question`` — the question to read;
* ``planned`` — for ``plan``, the queries a planner returned;
* ``claims`` — for ``sides``, ``{"id", "text", "quote"}`` objects;
* ``contrary_state``, ``contrary_pages``, ``unreadable`` — for ``sides``, what
  the contrary search did.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from mas.runtime.contested import (
    ContestedReport,
    ContraryPlan,
    assess_sides,
    contrary_query,
    disclosure,
    read_shape,
)
from mas.runtime.queries import MAX_QUERIES, shape_query


@dataclass(frozen=True)
class _Claim:
    """The three fields the side reader uses."""

    claim_id: str
    text: str
    quote: str = ""


def run_contested(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one contested eval case and return what the reading decided."""
    del workdir
    scenario = str(spec.get("scenario", ""))
    if scenario == "shape":
        return _shape_case(str(spec.get("question", "")))
    if scenario == "plan":
        return _plan_case(str(spec.get("question", "")), _strings(spec.get("planned")))
    if scenario == "sides":
        return _sides_case(spec)
    raise ValueError(f"unknown contested eval scenario {scenario!r}")


def _strings(value: object) -> list[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [str(item) for item in value]


def _shape_case(question: str) -> Mapping[str, Any]:
    shape = read_shape(question)
    plan = shape_query(question)
    contrary = contrary_query(question, plan, shape)
    return {
        "question": question,
        "contested": shape.contested,
        "kind": shape.kind,
        "reason": shape.reason,
        "marker": shape.marker,
        "direction": shape.direction,
        "pole": shape.pole,
        "subject": list(shape.subject),
        "plan": plan,
        "queries": contrary.apply(plan),
        "contrary": contrary.query,
        "displaced": contrary.displaced,
        "within_cap": len(contrary.apply(plan)) <= MAX_QUERIES,
    }


def _plan_case(question: str, planned: list[str]) -> Mapping[str, Any]:
    shape = read_shape(question)
    contrary = contrary_query(question, planned, shape)
    queries = contrary.apply(planned)
    return {
        "question": question,
        "contested": shape.contested,
        "planned": planned,
        "queries": queries,
        "count": len(queries),
        "contrary": contrary.query,
        "added": contrary.added,
        "planned_contrary": contrary.planned,
        "displaced": contrary.displaced,
        "within_cap": len(queries) <= MAX_QUERIES,
    }


def _sides_case(spec: Mapping[str, Any]) -> Mapping[str, Any]:
    question = str(spec.get("question", ""))
    claims = [
        _Claim(
            claim_id=str(item.get("id", "")),
            text=str(item.get("text", "")),
            quote=str(item.get("quote", "")),
        )
        for item in _objects(spec.get("claims"))
    ]
    sides = assess_sides(
        read_shape(question),
        claims,
        contrary_state=str(spec.get("contrary_state", "not_searched")),
        contrary_pages=int(spec.get("contrary_pages", 0)),
        unreadable=_strings(spec.get("unreadable")),
    )
    report = ContestedReport(
        shape=read_shape(question),
        contrary=ContraryPlan(query=str(spec.get("contrary_query", ""))),
        sides=sides,
    )
    return {
        "question": question,
        "supports": sides.supports,
        "questions": sides.questions,
        "unclear": sides.unclear,
        "split": sides.split(),
        "one_sided": sides.one_sided,
        "both_sides": sides.both_sides,
        "all_question": sides.all_question,
        "sentence": disclosure(report),
        "refused": report.refused(),
    }


def _objects(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return []
    return [item for item in value if isinstance(item, Mapping)]


__all__: Final = ["run_contested"]
