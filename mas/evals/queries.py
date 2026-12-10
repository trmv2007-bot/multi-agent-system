"""The ``queries`` eval suite: the deterministic shaper, without a network.

The ten questions are the ones this system was asked in phase 17's audit and
phase 18's live check. Each case pins the exact queries the shaper produces,
because the query shape is the difference between a search that is answered and
one that every provider challenges: a drift here is a silent retrieval
regression, not a style preference.

Cases also pin what the filter must never do: keep a question word, drop the
year, invent a query of its own, or emit more than three.

Case spec keys:

* ``scenario`` — ``shape``, ``budget`` or ``cap`` (required);
* ``question`` — the question the ``shape`` scenario filters.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from mas.runtime.queries import (
    MAX_QUERIES,
    MAX_QUERY_CHARS,
    MAX_QUERY_WORDS,
    fits_budget,
    shape_query,
)

QUESTION_WORDS: Final = frozenset(
    {"what", "how", "why", "when", "where", "who", "which", "did", "does", "was", "were"}
)

OVER_LONG_PLAN: Final = (
    "How did US electric vehicle sales change in 2024 and what drove the growth in that market?"
)
OVER_LONG_QUESTION: Final = "How did US electric vehicle sales change in 2024?"

CAP_QUESTIONS: Final = (
    OVER_LONG_QUESTION,
    "US vs China electric vehicle sales 2024",
    "How does the US electric vehicle market compare to China in 2024?",
    "Compare US GDP with China population",
    "Difference between US and China electric vehicle sales in 2024",
    "How did Japan's and Germany's nominal gross domestic product compare in 2024?",
    "Could you please tell me how the US and China compare on electric vehicle sales in 2024?",
)


def run_queries(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one queries eval case and return what the shaper did."""
    del workdir
    scenario = str(spec.get("scenario", ""))
    if scenario == "shape":
        return _shape_case(str(spec.get("question", "")))
    if scenario == "budget":
        return _budget_case()
    if scenario == "cap":
        return _cap_case()
    raise ValueError(f"unknown queries eval scenario {scenario!r}")


def _shape_case(question: str) -> Mapping[str, Any]:
    queries = shape_query(question)
    words = {word.strip("\"'").lower() for query in queries for word in query.split()}
    years = [str(year) for year in (1900, 2024, 2026, 2025) if str(year) in question]
    return {
        "question": question,
        "queries": queries,
        "count": len(queries),
        "question_words": sorted(words & QUESTION_WORDS),
        "years_in_question": years,
        "years_in_queries": sorted(year for year in years if any(year in query for query in queries)),
        "all_years_kept": all(any(year in query for query in queries) for year in years),
        "within_budget": all(fits_budget(query) for query in queries),
        "max_queries": len(queries) <= MAX_QUERIES,
        "budget": {"words": MAX_QUERY_WORDS, "chars": MAX_QUERY_CHARS},
    }


def _budget_case() -> Mapping[str, Any]:
    queries = shape_query(OVER_LONG_QUESTION, plan_hint=OVER_LONG_PLAN)
    return {
        "question": OVER_LONG_QUESTION,
        "plan_hint": OVER_LONG_PLAN,
        "queries": queries,
        "count": len(queries),
        "first": queries[0] if queries else "",
        "last": queries[-1] if queries else "",
        "first_fits": bool(queries) and fits_budget(queries[0]),
        "hint_fits": fits_budget(OVER_LONG_PLAN),
        "hint_kept": " ".join(OVER_LONG_PLAN.split()) in queries,
        "max_queries": len(queries) <= MAX_QUERIES,
    }


def _cap_case() -> Mapping[str, Any]:
    counts = [len(shape_query(question)) for question in CAP_QUESTIONS]
    hinted = [len(shape_query(question, plan_hint=" ".join(["word"] * 30))) for question in CAP_QUESTIONS]
    return {
        "questions": list(CAP_QUESTIONS),
        "counts": counts,
        "hinted_counts": hinted,
        "max_count": max(counts),
        "max_hinted": max(hinted),
        "asked": len(CAP_QUESTIONS),
    }


__all__ = ["run_queries"]
