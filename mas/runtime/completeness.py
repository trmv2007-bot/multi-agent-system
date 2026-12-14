"""Answer-level completeness: what the answer says, and what it leaves unsaid.

The writer's checks (phase 3) prove that every citation resolves and that the
uncited sentences are counted. They do not answer the two questions a reader of
the answer actually has:

* **Is this figure the only source that says so?** A number from one captured
  page reads exactly like a number two pages agree on. This module labels every
  supported claim that has a comparable figure ``corroborated``,
  ``single_source`` or ``conflict``, and when the answer cites a single-source
  figure it appends one short sentence naming how many were cited. The model
  never writes that sentence; code does, after the draft is final, so it cannot
  be argued away, forgotten or embellished.
* **Was a disagreement left out?** Phase 9/10 let the writer present both sides
  of a detected disagreement or omit the group entirely. Omission is not
  resolution: the run records ``conclusion = unresolved`` and the answer's final
  line names the claims that were left unresolved. The run never picks a winner
  — there is no code path here that says which side is right.

Everything in this module is deterministic post-processing of the writer's own
text plus the records the run already has. It makes no model call, reads no
network and holds no configuration.

**What is assessed and what is not.** ``single_source`` is decided only for a
claim whose text parses to a signature (subject, metric, period, unit class) —
a *figure*. "Nobody else says this" is checkable for a number the parser can
compare and is not checkable for prose, so a claim with no signature carries no
corroboration value at all rather than a guessed one. That distinction is also
why the appended sentence says *figures* and never *statements*.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.writer import (
    Answer,
    ConflictOutcome,
    SentenceClass,
    SentenceRecord,
    sentence_spans,
)
from mas.ledger.models import Claim, ConflictRecord
from mas.runtime.consistency import parse_signature
from mas.runtime.contested import ContestedReport, disclosure
from mas.runtime.periods import (
    claim_periods,
    clause_spans,
    period_covered,
    period_tokens,
)
from mas.runtime.quantities import (
    evidence_values,
    missing_numerals,
    quantity_tokens,
)
from mas.runtime.temporal import (
    RelationFlag,
    find_relation_flags,
    relation_line,
)

Corroboration = Literal["corroborated", "single_source", "conflict"]
"""How many independent sources stand behind one figure.

``corroborated``: at least two captured sources support the same subject,
metric, period and unit class. ``single_source``: exactly one does.
``conflict``: the figure belongs to a detected disagreement group, so counting
sources would hide the fact that they disagree.
"""

Conclusion = Literal["resolved", "unresolved"]
"""What the answer did with the disagreements the run detected.

``resolved`` is the only value that means every detected group had *all* of its
claims cited: the answer showed both sides. ``unresolved`` means at least one
group was omitted, one-sided, or lost its citations to the strip rule. Neither
value says which side is right; there is no such value.
"""

_NUMBER_WORDS: Final[dict[int, str]] = {
    0: "No",
    1: "One",
    2: "Two",
    3: "Three",
    4: "Four",
    5: "Five",
    6: "Six",
    7: "Seven",
    8: "Eight",
    9: "Nine",
    10: "Ten",
}


class UnresolvedGroup(BaseModel):
    """One detected disagreement the answer did not present in full."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    group_id: str
    kind: str
    claim_ids: list[str] = Field(default_factory=list)
    label: str
    """The group in the words a person reads: metric, subject and period."""
    sides: list[str] = Field(default_factory=list)
    """Each side's own words (or value), in the group's order."""
    handling: str = ""
    """What the writer's outcome recorded: ``presented``, ``omitted`` or ``violated``."""


class PeriodFlag(BaseModel):
    """One period the answer states that its cited quotes do not contain.

    ``claim_period_unquoted`` means an answer sentence states a period that none
    of the claims it cites quotes, and a cited claim's own text states a period
    (so the sentence is dating that claim from evidence that does not carry the
    date). ``sentence_period_unclaimed`` means the sentence dates a claim whose
    text and quote carry no period at all. Neither kind says the date is wrong:
    the date is often in the document header, which the quote is not. It says
    the quoted evidence alone does not establish it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str
    sentence_index: int = Field(ge=0)
    kind: Literal["claim_period_unquoted", "sentence_period_unclaimed"]
    periods: list[str] = Field(default_factory=list)
    claim_text: str = ""
    quote: str = ""
    sentence: str = ""
    """The answer sentence that states the period, as the writer left it."""


class QuantityFlag(BaseModel):
    """One figure in a cited sentence that its evidence does not state.

    The sentence may cite several claims; the check is against all of them, so a
    figure one cited claim carries is supported. ``value`` is the figure as the
    answer wrote it (``-0.2°C``), not a normalised number, because the reader
    needs to recognise it in the sentence. ``evidence_values`` are the written
    forms of the quoted figures that share its unit shape, nearest first, so a
    repair prompt can say ``your sentence says -0.2°C; the source says -2°C``
    without the model having to guess. The flag never says the figure is wrong —
    a writer may have corrected a source's typo — only that the quoted evidence
    does not contain it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_index: int = Field(ge=0)
    claim_ids: list[str] = Field(default_factory=list)
    value: str = ""
    normalised: float = 0.0
    sentence: str = ""
    evidence_values: list[str] = Field(default_factory=list)
    """The quoted values a repair may use, in the unit shape the sentence used."""


class NumericRepair(BaseModel):
    """One sentence the repair pass rewrote, before and after.

    The pair is kept so a reader can see what changed without re-running the
    model, and so the eval can prove the repaired sentence is the source's one.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_index: int = Field(ge=1)
    before: str = ""
    after: str = ""
    values: list[str] = Field(default_factory=list)
    """The figures the first draft stated that the evidence did not."""


class NumericStrip(BaseModel):
    """One sentence whose citations code removed after the repair failed.

    ``reason`` is the fixed string ``uncited_numeric_violation``: a sentence
    whose figure still cannot be matched to its quote is not allowed to keep a
    citation, and the sentence itself is never silently deleted.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_index: int = Field(ge=1)
    value: str = ""
    sentence: str = ""
    reason: str = "uncited_numeric_violation"


class RelationRepair(BaseModel):
    """One sentence the relation repair rewrote, before and after.

    The pair is kept so a reader can see what changed without re-running the
    model. ``relations`` are the sentence's relations the quotes did not state.
    The record is not a verdict: a repaired sentence is a valid answer, but a
    run that needed the repair is a writer that changed the span its evidence
    set.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_index: int = Field(ge=1)
    before: str = ""
    after: str = ""
    relations: list[str] = Field(default_factory=list)


class RelationStrip(BaseModel):
    """One sentence whose citations code removed after the relation repair failed.

    ``reason`` is the fixed string ``uncited_relation_violation``: a sentence
    whose time span still cannot be matched to its quote keeps its words and
    loses the citation, and the answer says so.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_index: int = Field(ge=1)
    relation: str = ""
    sentence: str = ""
    reason: str = "uncited_relation_violation"


class PeriodRepair(BaseModel):
    """One sentence the period pass rewrote, before and after.

    The pair is kept so a reader can see what changed without re-running the
    model. ``periods`` are the unwritten periods the first sentence stated; the
    replacement either cites a claim whose quote carries them or leaves them
    out. The record is not a verdict: a repaired answer is a valid answer, but a
    run that needs the repair is a writer that did not follow the prompt.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_index: int = Field(ge=1)
    before: str = ""
    after: str = ""
    periods: list[str] = Field(default_factory=list)


class FidelityReport(BaseModel):
    """What the numeric and relation checks found and what the run did about it.

    ``violations`` is the first draft's record. ``repairs`` are the sentences
    the one repair call fixed, and ``stripped`` are the ones it did not: those
    keep their words and lose their citations. ``checked_sentences``,
    ``checked_numerals`` and ``checked_relations`` are the denominators, so a
    zero-violation run says how much was actually checked instead of claiming
    silence as a pass. The ``relation_*`` fields are the same record for the
    temporal-relation class (phase 31).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    checked_sentences: int = Field(default=0, ge=0)
    checked_numerals: int = Field(default=0, ge=0)
    checked_relations: int = Field(default=0, ge=0)
    violations: list[QuantityFlag] = Field(default_factory=list)
    repairs: list[NumericRepair] = Field(default_factory=list)
    stripped: list[NumericStrip] = Field(default_factory=list)
    repair_attempted: bool = False
    relation_violations: list[RelationFlag] = Field(default_factory=list)
    relation_repairs: list[RelationRepair] = Field(default_factory=list)
    relation_stripped: list[RelationStrip] = Field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.violations and not self.relation_violations

    @property
    def line(self) -> str:
        """The one sentence a reader needs when a citation was removed."""
        lines = []
        if self.stripped:
            if len(self.stripped) == 1:
                lines.append(
                    "One sentence's citation was removed because its figure does not "
                    "appear in the quoted evidence."
                )
            else:
                lines.append(
                    f"{len(self.stripped)} sentences' citations were removed because "
                    "their figures do not appear in the quoted evidence."
                )
        if self.relation_stripped:
            if len(self.relation_stripped) == 1:
                lines.append(
                    "One sentence's citation was removed because its time span does "
                    "not appear in the quoted evidence."
                )
            else:
                lines.append(
                    f"{len(self.relation_stripped)} sentences' citations were removed "
                    "because their time spans do not appear in the quoted evidence."
                )
        return "\n\n".join(lines)


class CompletenessReport(BaseModel):
    """The answer's completeness record: sentence classes, corroboration, outcome.

    Stored on :class:`~mas.runtime.state.RunState` so the API, the CLI and the
    dashboard read one record instead of recomputing the same judgement three
    ways and disagreeing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    conclusion: Conclusion | None = None
    """``None`` when the run detected no disagreement, so there is nothing to conclude."""
    cited: int = Field(default=0, ge=0)
    uncited: int = Field(default=0, ge=0)
    conflict_sentences: int = Field(default=0, ge=0)
    sentences: int = Field(default=0, ge=0)
    """Sentences in the model's own text. Appended lines are not counted."""
    corroboration: dict[str, Corroboration] = Field(default_factory=dict)
    """One value per supported claim that has a comparable figure."""
    single_source: list[str] = Field(default_factory=list)
    """Cited claims that are ``single_source``, in citation order."""
    corroborated: list[str] = Field(default_factory=list)
    """Cited claims that are ``corroborated``, in citation order."""
    conflicted: list[str] = Field(default_factory=list)
    """Cited claims that belong to a disagreement group, in citation order."""
    unresolved: list[UnresolvedGroup] = Field(default_factory=list)
    period_flags: list[PeriodFlag] = Field(default_factory=list)
    """Periods the answer attributes to a claim that its quote does not state."""
    quantity_flags: list[QuantityFlag] = Field(default_factory=list)
    """Figures the answer states that its cited claims' evidence does not state."""
    relation_flags: list[RelationFlag] = Field(default_factory=list)
    """Temporal relations the answer states that the cited quotes do not state."""
    numeric_violations: list[QuantityFlag] = Field(default_factory=list)
    """The first draft's figures the evidence did not state (phase 22)."""
    numeric_repairs: list[NumericRepair] = Field(default_factory=list)
    """Sentences the one repair call fixed."""
    numeric_stripped: list[NumericStrip] = Field(default_factory=list)
    """Sentences whose citations were removed after the repair failed."""
    numeric_checked: int = Field(default=0, ge=0)
    """Numerals compared against their evidence, zero-violation runs included."""
    relation_violations: list[RelationFlag] = Field(default_factory=list)
    """The first draft's temporal relations the quotes did not state (phase 31)."""
    relation_repairs: list[RelationRepair] = Field(default_factory=list)
    """Sentences the one repair call fixed of a changed temporal relation."""
    relation_stripped: list[RelationStrip] = Field(default_factory=list)
    """Sentences whose citations were removed after the relation repair failed."""
    relation_checked: int = Field(default=0, ge=0)
    """Cited sentences whose temporal relation was compared (phase 31)."""
    period_repairs: list[PeriodRepair] = Field(default_factory=list)
    """Sentences the one period repair call fixed."""
    period_repair_attempted: bool = False
    """Whether a period flag existed and the one repair call was made."""
    appended: list[str] = Field(default_factory=list)
    """The lines code added at the end of the answer, in the order added."""

    @property
    def line(self) -> str:
        """The appended lines as one string, or ``""`` when nothing was added."""
        return "\n\n".join(self.appended)

    @property
    def sentence_counts(self) -> dict[SentenceClass, int]:
        return {
            "cited": self.cited,
            "uncited": self.uncited,
            "conflict": self.conflict_sentences,
        }


def sentence_counts(answer: Answer) -> dict[str, int]:
    """Counts by class over the answer's own sentences."""
    return answer.sentence_counts


def assess_corroboration(
    claims: Sequence[Claim], conflicts: Sequence[ConflictRecord] = ()
) -> dict[str, Corroboration]:
    """One corroboration value per supported claim that has a comparable figure.

    Grouping is the consistency detector's own: same signature ``group_key``
    means the same subject, metric, period and unit class, with values inside
    the 1% tolerance (a pair outside it is a conflict, not a corroboration).
    A source only corroborates *another* source, never itself: two claims from
    one page are one source saying one thing twice.
    """
    conflicted = {claim_id for record in conflicts for claim_id in record.claim_ids}
    signatures = {
        claim.claim_id: parse_signature(claim.text, claim_id=claim.claim_id) for claim in claims
    }
    sources: dict[tuple[str, str, str, str], set[str]] = {}
    for claim in claims:
        signature = signatures.get(claim.claim_id)
        if signature is None:
            continue
        sources.setdefault(signature.group_key, set()).add(claim.source_id)

    assessed: dict[str, Corroboration] = {}
    for claim in claims:
        if claim.claim_id in conflicted:
            assessed[claim.claim_id] = "conflict"
            continue
        signature = signatures.get(claim.claim_id)
        if signature is None:
            continue
        corroborating = sources.get(signature.group_key, set())
        assessed[claim.claim_id] = "corroborated" if len(corroborating) > 1 else "single_source"
    return assessed


def unresolved_groups(
    conflicts: Sequence[ConflictRecord],
    cited: Sequence[str],
    outcomes: Sequence[ConflictOutcome] = (),
) -> list[UnresolvedGroup]:
    """Every group whose claims are not all cited by the final answer.

    A group is unresolved when *any* of its claims is missing from the cited
    set: the answer showed one side, no side, or lost a citation to the strip
    rule. The run records it instead of quietly treating the omission as a
    judgement about the evidence.
    """
    cited_set = set(cited)
    handling = {outcome.group_id: outcome.handling for outcome in outcomes}
    unresolved: list[UnresolvedGroup] = []
    for record in conflicts:
        missing = [claim_id for claim_id in record.claim_ids if claim_id not in cited_set]
        if not missing:
            continue
        unresolved.append(
            UnresolvedGroup(
                group_id=record.group_id,
                kind=record.kind,
                claim_ids=record.claim_ids,
                label=_group_label(record),
                sides=[item.display for item in record.values],
                handling=str(handling.get(record.group_id, "")),
            )
        )
    return unresolved


def conclusion_of(
    unresolved: Sequence[UnresolvedGroup], conflicts: Sequence[ConflictRecord]
) -> Conclusion | None:
    """``resolved`` when every group was presented in full, else ``unresolved``.

    ``None`` when the run detected no disagreement at all: a run with nothing to
    resolve has no conclusion to draw, and inventing ``resolved`` would claim a
    check that never happened.
    """
    if not conflicts:
        return None
    return "unresolved" if unresolved else "resolved"


def single_source_line(count: int) -> str:
    """The one sentence that says how many figures rest on one source."""
    if count == 1:
        return "One figure in this answer comes from a single source."
    return f"{_number(count)} figures in this answer come from a single source each."


def unresolved_line(groups: Sequence[UnresolvedGroup]) -> str:
    """The one sentence that names what the answer left unresolved.

    Both sides are named and neither is chosen: the sentence reports that the
    evidence disagreed and that the answer did not present the disagreement.
    """
    if not groups:
        return ""
    parts = [f"{group.label} ({' vs '.join(group.sides)})" for group in groups]
    if len(parts) == 1:
        return (
            f"One disagreement is left unresolved: {parts[0]}; neither side is picked as correct."
        )
    return (
        f"{_number(len(parts))} disagreements are left unresolved: "
        f"{'; '.join(parts)}; neither side is picked as correct."
    )


def _claim_evidence(claim: Claim, headings: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """The periods this claim's quote or its source's heading establishes."""
    return claim_periods(
        claim.text, claim.quote, heading=headings.get(claim.source_id, ())
    ).evidence


def find_period_flags(
    answer: Answer,
    claims: Sequence[Claim],
    headings: Mapping[str, Sequence[str]] | None = None,
) -> list[PeriodFlag]:
    """Every period the answer states that its cited quotes do not contain.

    Two checks, both scoped to what the answer actually states. The sentence is
    the assertion unit, as it is for the figure check: a part's period is
    supported when a claim the sentence cites quotes it, and a claim's own
    paraphrase may add a period the quote lacks without the answer inheriting
    it. The first check fires when a sentence states a period that none of its
    cited quotes contains and a cited claim's text states it; the second when
    the sentence dates a claim whose text and quote carry no period at all.
    """
    by_id = {claim.claim_id: claim for claim in claims}
    heading_by_source = headings or {}
    cited = [claim_id for claim_id in answer.cited_claim_ids if claim_id in by_id]
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    tokens_by_sentence: dict[int, set[str]] = {}
    quoted_by_sentence: dict[int, set[str]] = {}
    text_by_sentence: dict[int, str] = {}
    for record, (start, end) in zip(answer.sentences, spans):
        markers = [marker for marker in record.markers if marker in by_id]
        sentence_text = answer.text[start:end]
        text_by_sentence[record.index] = sentence_text
        tokens_by_sentence[record.index] = period_tokens(sentence_text)
        quoted_by_sentence[record.index] = (
            set().union(*(_claim_evidence(by_id[marker], heading_by_source) for marker in markers))
            if markers
            else set()
        )

    flags, flagged = _claim_period_flags(
        cited,
        by_id,
        answer.sentences,
        tokens_by_sentence,
        quoted_by_sentence,
        text_by_sentence,
        heading_by_source,
    )
    flags.extend(
        _undated_sentence_flags(answer, by_id, tokens_by_sentence, flagged, heading_by_source)
    )
    flags.extend(_sentence_period_flags(answer, by_id, flagged, heading_by_source))
    return flags


def _undated_sentence_flags(
    answer: Answer,
    by_id: dict[str, Claim],
    tokens_by_sentence: dict[int, set[str]],
    flagged: set[str],
    headings: Mapping[str, Sequence[str]],
) -> list[PeriodFlag]:
    """A sentence states a period that none of its wholly undated claims quotes.

    The clause check below catches a date that bleeds onto an undated claim in
    a neighbouring clause. This check catches the same defect in one clause:
    the whole sentence is dated and every claim it cites carries no period at
    all. A sentence that cites any claim with a period is left to the
    claim-level check, which names the period the quote lacks.
    """
    flags: list[PeriodFlag] = []
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    for record, (start, end) in zip(answer.sentences, spans):
        markers = [marker for marker in record.markers if marker in by_id]
        if not markers:
            continue
        claims = [by_id[marker] for marker in markers]
        if any(period_tokens(claim.text) or _claim_evidence(claim, headings) for claim in claims):
            continue
        periods = tokens_by_sentence.get(record.index, set())
        if not periods:
            continue
        sentence_text = answer.text[start:end]
        for marker in markers:
            if marker in flagged:
                continue
            flags.append(
                PeriodFlag(
                    claim_id=marker,
                    sentence_index=record.index,
                    kind="sentence_period_unclaimed",
                    periods=sorted(periods),
                    claim_text=by_id[marker].text,
                    quote=by_id[marker].quote,
                    sentence=sentence_text,
                )
            )
            flagged.add(marker)
    return flags


def _claim_period_flags(  # noqa: PLR0913, PLR0917 - one argument per sentence fact
    cited: Sequence[str],
    by_id: dict[str, Claim],
    sentences: Sequence[SentenceRecord],
    tokens_by_sentence: dict[int, set[str]],
    quoted_by_sentence: dict[int, set[str]],
    text_by_sentence: dict[int, str],
    headings: Mapping[str, Sequence[str]],
) -> tuple[list[PeriodFlag], set[str]]:
    """The cited claims whose own period the answer states without a quote.

    A claim's text may add a period its quote lacks; that is a provenance gap
    in the extraction, not automatically an overreach in the answer. It becomes
    an answer defect when a sentence citing the claim states a period none of
    that sentence's cited quotes contains: the sentence is then dating the
    claim from evidence that does not carry the date. A sentence that never
    states the period (Q4's ``for the entire fiscal year`` followed by a quoted
    ``FY2024``) is left alone.
    """
    flags: list[PeriodFlag] = []
    flagged: set[str] = set()
    sentences_of: dict[str, list[int]] = {}
    for sentence in sentences:
        for marker in sentence.markers:
            if marker in by_id:
                sentences_of.setdefault(marker, []).append(sentence.index)
    for claim_id in cited:
        claim = by_id[claim_id]
        quoted = set(_claim_evidence(claim, headings))
        missing = sorted(
            token for token in period_tokens(claim.text) if not period_covered(token, quoted)
        )
        if not missing:
            continue
        for index in sentences_of.get(claim_id, []):
            stated = tokens_by_sentence.get(index, set())
            if not stated:
                continue
            quoted_here = quoted_by_sentence.get(index, set())
            uncovered = [token for token in stated if not period_covered(token, quoted_here)]
            if not uncovered:
                continue
            flags.append(
                PeriodFlag(
                    claim_id=claim_id,
                    sentence_index=index,
                    kind="claim_period_unquoted",
                    periods=missing,
                    claim_text=claim.text,
                    quote=claim.quote,
                    sentence=text_by_sentence.get(index, ""),
                )
            )
            flagged.add(claim_id)
            break
    return flags, flagged


def _sentence_period_flags(
    answer: Answer,
    by_id: dict[str, Claim],
    flagged: set[str],
    headings: Mapping[str, Sequence[str]],
) -> list[PeriodFlag]:
    """The cited claims an answer clause dates although their quote has none."""
    flags: list[PeriodFlag] = []
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    for record, (start, end) in zip(answer.sentences, spans):
        sentence_text = answer.text[start:end]
        sentence_periods = period_tokens(sentence_text)
        if not sentence_periods:
            continue
        for clause_start, clause_end in clause_spans(sentence_text):
            clause = sentence_text[clause_start:clause_end]
            markers = [
                marker for marker in record.markers if f"[{marker}]" in clause and marker in by_id
            ]
            if not markers or period_tokens(clause):
                continue
            if any(period_tokens(by_id[marker].text) for marker in markers):
                continue
            for marker in markers:
                if marker in flagged:
                    continue
                claim = by_id[marker]
                flags.append(
                    PeriodFlag(
                        claim_id=marker,
                        sentence_index=record.index,
                        kind="sentence_period_unclaimed",
                        periods=sorted(sentence_periods),
                        claim_text=claim.text,
                        quote=claim.quote,
                        sentence=sentence_text,
                    )
                )
                flagged.add(marker)
    return flags


def period_line(count: int) -> str:
    """The one sentence that says how many periods the quotes do not state."""
    if count == 1:
        return "One cited claim carries a period that its quote does not contain."
    return f"{_number(count)} cited claims carry periods that their quotes do not contain."


def find_quantity_flags(answer: Answer, claims: Sequence[Claim]) -> list[QuantityFlag]:
    """Every cited sentence figure that none of its cited claims' evidence states.

    The check is per sentence, against the union of the cited claims' text and
    quotes: a sentence that cites two claims for its two figures is supported if
    each figure is in one of them. Only cited sentences are checked, because an
    uncited sentence is already visible as uncited.
    """
    by_id = {claim.claim_id: claim for claim in claims}
    flags: list[QuantityFlag] = []
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    for record, (start, end) in zip(answer.sentences, spans):
        markers = [marker for marker in record.markers if marker in by_id]
        if not markers:
            continue
        sentence = answer.text[start:end]
        stated: dict[float, str] = {}
        for marker in markers:
            claim = by_id[marker]
            stated = {**quantity_tokens(f"{claim.text}\n{claim.quote}"), **stated}
        for value, display in sorted(missing_numerals(sentence, set(stated)).items()):
            flags.append(
                QuantityFlag(
                    sentence_index=record.index,
                    claim_ids=markers,
                    value=display,
                    normalised=value,
                    sentence=sentence.strip(),
                    evidence_values=evidence_values((value, display), stated),
                )
            )
    return flags


def quantity_line(count: int) -> str:
    """The one sentence that says how many figures the quotes do not state."""
    if count == 1:
        return "One cited figure does not appear in the quotes behind it."
    return f"{_number(count)} cited figures do not appear in the quotes behind them."


def complete_answer(  # noqa: C901, PLR0913 - the run's own records are explicit
    answer: Answer,
    claims: Sequence[Claim],
    conflicts: Sequence[ConflictRecord] = (),
    fidelity: FidelityReport | None = None,
    period_repairs: Sequence[PeriodRepair] = (),
    *,
    period_repair_attempted: bool = False,
    headings: Mapping[str, Sequence[str]] | None = None,
    contested: ContestedReport | None = None,
) -> tuple[Answer, CompletenessReport]:
    """Classify the answer, append the honest lines, and return the record.

    Pure and idempotent: running it twice on its own output adds nothing,
    because a line already at the end of the text is not appended again. An
    empty answer is never given a line — there is no text to be honest about —
    but its report still carries the conclusion, so an empty answer to a
    conflicted question is recorded as ``unresolved`` rather than silent.

    ``fidelity`` is phase 22's enforcement record. It is carried into the report
    and, when a repair failed, adds the one line that says a citation was
    removed. The sentence itself stays in the answer as an uncited sentence.

    ``contested`` is phase 30's record: when the question has two sides, the
    answer carries one sentence about the side it has. A question that is not
    contested adds nothing, because there is no other side to report on.
    """
    corroboration = assess_corroboration(claims, conflicts)
    cited = list(answer.cited_claim_ids)
    single = [claim_id for claim_id in cited if corroboration.get(claim_id) == "single_source"]
    corroborated = [claim_id for claim_id in cited if corroboration.get(claim_id) == "corroborated"]
    conflicted = [claim_id for claim_id in cited if corroboration.get(claim_id) == "conflict"]
    unresolved = unresolved_groups(conflicts, cited, answer.conflicts)
    conclusion = conclusion_of(unresolved, conflicts)
    periods = find_period_flags(answer, claims, headings)
    quantities = find_quantity_flags(answer, claims)
    relations = find_relation_flags(answer, claims)

    appended: list[str] = []
    text = answer.text
    if text.strip():
        lines: list[str] = []
        if single:
            lines.append(single_source_line(len(single)))
        if unresolved:
            lines.append(unresolved_line(unresolved))
        if periods:
            lines.append(period_line(len(periods)))
        if quantities:
            lines.append(quantity_line(len(quantities)))
        if relations:
            lines.append(relation_line(len(relations)))
        if fidelity is not None and fidelity.line:
            lines.append(fidelity.line)
        side_line = disclosure(contested)
        if side_line:
            lines.append(side_line)
        for line in lines:
            if line in answer.appended or text.rstrip().endswith(line):
                continue
            text = f"{text.rstrip()}\n\n{line}" if text.strip() else line
            appended.append(line)

    counts = answer.sentence_counts
    report = CompletenessReport(
        conclusion=conclusion,
        cited=counts["cited"],
        uncited=counts["uncited"],
        conflict_sentences=counts["conflict"],
        sentences=len(answer.sentences),
        corroboration=corroboration,
        single_source=single,
        corroborated=corroborated,
        conflicted=conflicted,
        unresolved=unresolved,
        period_flags=periods,
        quantity_flags=quantities,
        relation_flags=relations,
        numeric_violations=list(fidelity.violations) if fidelity else [],
        numeric_repairs=list(fidelity.repairs) if fidelity else [],
        numeric_stripped=list(fidelity.stripped) if fidelity else [],
        numeric_checked=fidelity.checked_numerals if fidelity else 0,
        relation_violations=list(fidelity.relation_violations) if fidelity else [],
        relation_repairs=list(fidelity.relation_repairs) if fidelity else [],
        relation_stripped=list(fidelity.relation_stripped) if fidelity else [],
        relation_checked=fidelity.checked_relations if fidelity else 0,
        period_repairs=list(period_repairs),
        period_repair_attempted=period_repair_attempted,
        appended=appended,
    )
    if appended:
        answer = answer.model_copy(update={"text": text, "appended": [*answer.appended, *appended]})
    return answer, report


def corroborating_claim_ids(
    claim: Claim, claims: Sequence[Claim], *, claim_id: str | None = None
) -> list[str]:
    """The other claims that support the same figure, from a different source."""
    signature = parse_signature(claim.text, claim_id=claim_id or claim.claim_id)
    if signature is None:
        return []
    found: list[str] = []
    for other in claims:
        if other.claim_id == claim.claim_id or other.source_id == claim.source_id:
            continue
        other_signature = parse_signature(other.text, claim_id=other.claim_id)
        if other_signature is not None and other_signature.group_key == signature.group_key:
            found.append(other.claim_id)
    return found


def _group_label(record: ConflictRecord) -> str:
    """The disagreement in the words a person reads, short enough for one line."""
    metric = record.metric or "value"
    subject = record.subject_label or record.subject or "the measure"
    period = record.period_label or record.period
    label = f"the {metric} of {subject}"
    if period:
        label += f" in {period}"
    return label


def _number(value: int) -> str:
    word = _NUMBER_WORDS.get(value)
    return word if word is not None else str(value)


__all__ = [
    "CompletenessReport",
    "Conclusion",
    "Corroboration",
    "FidelityReport",
    "NumericRepair",
    "NumericStrip",
    "PeriodFlag",
    "PeriodRepair",
    "QuantityFlag",
    "RelationFlag",
    "RelationRepair",
    "RelationStrip",
    "UnresolvedGroup",
    "assess_corroboration",
    "complete_answer",
    "conclusion_of",
    "corroborating_claim_ids",
    "find_period_flags",
    "find_quantity_flags",
    "find_relation_flags",
    "period_line",
    "quantity_line",
    "relation_line",
    "sentence_counts",
    "single_source_line",
    "unresolved_groups",
    "unresolved_line",
]
