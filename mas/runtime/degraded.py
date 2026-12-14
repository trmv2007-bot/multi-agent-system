"""One meaning for ``degraded``: a step the run needed failed and was worked around.

The audit found the word doing two jobs. A run that answered honestly and said
"the claims available do not let me compare..." was marked degraded because its
limitation sentence carried no citation; a run whose search provider was
challenged, rotated to another provider and succeeded was not. The badge meant
"the writer wrote a sentence without a marker" in one place and nothing at all
in another.

This module is the one definition, checked in code:

* **Degraded.** The run produced an answer, and at least one step it needed
  failed and was worked around: a search provider was challenged and another
  served the query; a planned search no provider could serve; a captured source
  the answer needed could not be analysed; a claim validation call failed and
  the claim was dropped; a consistency label call failed and fell back; the
  numeric or temporal check found a value the evidence did not state, and a
  repair fixed it or removed the citation; a contested question's contrary
  search ran and the pages it returned could not be read, so the answer has one
  side and says so.
* **Not degraded.** Every step that ran succeeded. A period flag, a conflict, a
  single-source figure, an uncited connective sentence and a stripped marker are
  findings about the answer; they are already on the record and in the answer's
  own lines. They do not make a run degraded. A capture no claim was drawn from
  is an *unused capture*: it was not read, and nothing the answer needed went
  missing, so it is not a failed step (phase 31). A contested question whose
  contrary search ran and found nothing is not degraded either: the literature
  has nothing there, which is an answer, not a failure. The distinction is the
  one this module exists for, so it is a test, not a comment: the cause fires on
  pages that were returned and could not be read, never on a search that came
  back empty.

A run with an empty answer is not degraded either: the answer's ``reason`` is
the honest signal, and the definition requires an answer to have been produced.
"""

from __future__ import annotations

from mas.runtime.contested import ContestedReport
from mas.runtime.state import DegradedCause, RunState

DETAIL_URLS = 3
"""How many of the unread pages the cause's detail names before eliding."""


def compute_degraded(  # noqa: C901, PLR0912 - one branch per documented cause
    state: RunState,
) -> tuple[bool, list[DegradedCause]]:
    """The run's status word and the causes behind it, from the final state."""
    if state.answer is None or not state.answer.text.strip():
        return False, []

    causes: list[DegradedCause] = []
    search = state.search
    rotations = search.rotations or sum(1 for query in search.queries if query.rotated)
    if rotations:
        causes.append(
            DegradedCause(
                code="search_rotated",
                label=(
                    "a search provider was blocked and another served the query"
                    if rotations == 1
                    else f"search providers were blocked on {rotations} queries and others served them"
                ),
                detail=search.line(),
            )
        )
    if search.unavailable:
        causes.append(
            DegradedCause(
                code="search_unavailable",
                label=(
                    "one search no provider could serve"
                    if search.unavailable == 1
                    else f"{search.unavailable} searches no provider could serve"
                ),
                detail=search.blocked_line(),
            )
        )

    contested = state.contested
    if contested is not None and contested.refused():
        sides = contested.sides
        assert sides is not None
        causes.append(
            DegradedCause(
                code="evidence_one_sided",
                label=(
                    "the contrary search ran and its pages could not be read, so the "
                    "answer has one side"
                ),
                detail=_one_sided_detail(contested),
            )
        )

    unanalysed = sum(
        1
        for source in state.sources
        if source.ok and source.analysis == "unanalysed" and not source.unused
    )
    if unanalysed:
        causes.append(
            DegradedCause(
                code="source_unanalysed",
                label=(
                    "one captured source the answer needed could not be analysed"
                    if unanalysed == 1
                    else f"{unanalysed} captured sources the answer needed could not be analysed"
                ),
                detail=state.analysis_line(),
            )
        )

    if state.counters.validations_failed:
        count = state.counters.validations_failed
        causes.append(
            DegradedCause(
                code="validation_failed",
                label=(
                    "one claim validation failed and the claim was dropped"
                    if count == 1
                    else f"{count} claim validations failed and the claims were dropped"
                ),
            )
        )

    label_failures = state.counters.ambiguity_failures
    judged_failure = (
        state.qualitative is not None and state.qualitative.status == "judgement_failed"
    )
    if label_failures or judged_failure:
        parts = []
        if label_failures:
            parts.append(f"{label_failures} consistency label call(s) failed and fell back")
        if judged_failure:
            parts.append("the qualitative comparison failed and its pairs were not judged")
        causes.append(
            DegradedCause(
                code="consistency_check_failed",
                label="; ".join(parts),
                detail=state.qualitative.reason if state.qualitative is not None else "",
            )
        )

    fidelity = state.fidelity
    if fidelity is not None and fidelity.repairs:
        count = len(fidelity.repairs)
        causes.append(
            DegradedCause(
                code="numeric_repaired",
                label=(
                    "one sentence was rewritten to match its quoted figures"
                    if count == 1
                    else f"{count} sentences were rewritten to match their quoted figures"
                ),
                detail="; ".join(
                    record.values[0] if record.values else "" for record in fidelity.repairs
                ),
            )
        )
    if fidelity is not None and fidelity.stripped:
        count = len(fidelity.stripped)
        causes.append(
            DegradedCause(
                code="numeric_citation_stripped",
                label=(
                    "one sentence lost its citation because its figure could not be matched to the quote"
                    if count == 1
                    else f"{count} sentences lost their citations because their figures could not be matched to the quotes"
                ),
                detail="; ".join(record.value for record in fidelity.stripped),
            )
        )
    if fidelity is not None and fidelity.relation_repairs:
        count = len(fidelity.relation_repairs)
        causes.append(
            DegradedCause(
                code="relation_repaired",
                label=(
                    "one sentence was rewritten to match the time span its evidence states"
                    if count == 1
                    else f"{count} sentences were rewritten to match the time spans their evidence states"
                ),
                detail="; ".join(
                    ", ".join(record.relations) for record in fidelity.relation_repairs
                ),
            )
        )
    if fidelity is not None and fidelity.relation_stripped:
        count = len(fidelity.relation_stripped)
        causes.append(
            DegradedCause(
                code="relation_citation_stripped",
                label=(
                    "one sentence lost its citation because its time span could not be matched to the quote"
                    if count == 1
                    else f"{count} sentences lost their citations because their time spans could not be matched to the quotes"
                ),
                detail="; ".join(record.relation for record in fidelity.relation_stripped),
            )
        )
    return bool(causes), causes


def _one_sided_detail(report: ContestedReport) -> str:
    """Which pages of the contrary search the run could not read, and the query."""
    sides = report.sides
    if sides is None:  # pragma: no cover - refused() implies sides
        return ""
    pages = sides.contrary_pages
    unreadable = sides.unreadable
    count = len(unreadable)
    noun = "page" if pages == 1 else "pages"
    listed = ", ".join(unreadable[:DETAIL_URLS]) + (" …" if count > DETAIL_URLS else "")
    return f"{count} of {pages} {noun} from {report.contrary.query!r} could not be read: {listed}"


def refresh_degraded(state: RunState) -> bool:
    """Recompute and store the status word; return whether it is degraded."""
    degraded, causes = compute_degraded(state)
    state.degraded = degraded
    state.degraded_causes = causes
    return degraded


__all__ = ["compute_degraded", "refresh_degraded"]
