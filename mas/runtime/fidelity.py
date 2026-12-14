"""Fidelity, enforced: check the draft, repair it once, never bluff.

Phase 21 detected a figure its evidence did not state and appended a caveat.
That is not enough for this class: a reader who skims the number has already
been misinformed, and a caveat line does not undo it. Phase 22 therefore treats
a figure the quote does not state as a violation with a fixed remedy. Phase 31
found the same shape with no numeral in it — a quote said a warming happened
**between** 1850-1900 and the answer said **since** 1850-1900 — so a temporal
relation the quote does not state is the second value in this class, checked by
:mod:`mas.runtime.temporal` with the same remedy:

1. **Check.** Every numeral in every cited sentence (dates aside) is compared
   with the text and quotes of the claims that sentence cites, and every
   temporal relation word is compared with the relations those quotes state.
2. **Repair once.** One model call — and only when a violation exists — rewrites
   the affected sentences. The prompt names the offending value or relation and
   supplies the quoted values and relations the writer may use instead. Code
   accepts a replacement only when it is one sentence, keeps every original
   marker and states no figure or relation the evidence lacks (checked by the
   same comparators).
3. **Strip if it still violates.** A sentence the repair could not fix keeps
   its words and loses its citations, is marked ``uncited_numeric_violation`` or
   ``uncited_relation_violation`` on its
   :class:`~mas.agents.writer.SentenceRecord`, and the answer gains one appended
   line naming the count. The sentence is never silently deleted and the wrong
   number or time span is never left looking sourced.

The module makes no network call of its own; the caller supplies the one repair
function, which is how the run keeps the "at most one extra model call" bound.
:func:`enforce_numeric_fidelity` is the phase-22 numeric-only entry point, kept
so existing callers and tests keep their exact behaviour; the run uses
:func:`enforce_fidelity`, which checks both classes in the same one call.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.context import AgentContext
from mas.agents.writer import (
    DEFAULT_MAX_WORDS,
    Answer,
    finalise_answer,
    sentence_spans,
)
from mas.ledger.models import Claim
from mas.runtime.completeness import (
    FidelityReport,
    NumericRepair,
    NumericStrip,
    QuantityFlag,
    RelationRepair,
    RelationStrip,
    find_quantity_flags,
)
from mas.runtime.quantities import quantity_records
from mas.runtime.temporal import RelationFlag, find_relation_flags, relation_tokens
from mas.supervisor import REPAIR_ROLE, SupervisorError

REPAIR_MAX_TOKENS = 1200
"""Enough for one short sentence per violation; the answer cap is 220 words."""

_MARKER_RE = re.compile(r"\[c_[0-9A-HJKMNP-TV-Z]{26}\]")

RepairFn = Callable[[Sequence[QuantityFlag]], Mapping[int, str]]
"""One numeric repair attempt: sentence index to replacement sentence."""

FidelityRepairFn = Callable[[Sequence[QuantityFlag], Sequence[RelationFlag]], Mapping[int, str]]
"""One repair attempt for both classes: sentence index to replacement sentence."""


class NumericRepairItem(BaseModel):
    """One replacement sentence the repair model returned."""

    model_config = ConfigDict(extra="ignore")

    index: int = 0
    text: str = ""


class NumericRepairPayload(BaseModel):
    """The JSON shape the repair call must return."""

    model_config = ConfigDict(extra="ignore")

    sentences: list[NumericRepairItem] = Field(default_factory=list)


_REPAIR_SYSTEM = """\
You correct sentences from a cited research answer so that every figure and
every time span they state appears in the evidence behind them.

For each sentence you are given:
- the sentence as it was written;
- the figure or the time span that does not appear in its evidence, and the
  values or relations the evidence does state instead;
- the claim text and the verbatim evidence quote for every claim the sentence
  cites.

Rewrite the sentence using only values and relations that appear in the claim
text or the quote. Keep the same meaning and the same citation markers [c_...];
never add or remove a marker. Do not change any other sentence. If the evidence
does not state the figure or the time span at all, rewrite around it without
inventing a replacement.

Return JSON only:
{"sentences": [{"index": 1, "text": "the rewritten sentence, with its markers"}]}

The index is the sentence number you were given. Return every sentence you were
asked about exactly once."""

_REPAIR_USER = """\
Question: {question}

Sentences to correct:
{body}

Return the JSON object with one rewritten sentence per index."""


def repair_prompt(
    violations: Sequence[QuantityFlag],
    claims: Mapping[str, Claim],
    *,
    question: str = "",
) -> tuple[str, str]:
    """The system and user messages for one numeric-only repair call."""
    return fidelity_prompt(violations, (), claims, question=question)


def fidelity_prompt(
    quantities: Sequence[QuantityFlag],
    relations: Sequence[RelationFlag],
    claims: Mapping[str, Claim],
    *,
    question: str = "",
) -> tuple[str, str]:
    """The system and user messages for the one repair call of a run.

    A sentence may need both corrections, so the body groups every complaint by
    sentence index and lists the claim quotes once per sentence.
    """
    lines: list[str] = []
    seen: set[int] = set()
    for index in _indexes(quantities, relations):
        seen.add(index)
        sentence = _sentence_of(index, quantities, relations)
        lines.append(f"Sentence {index}: {sentence}")
        for flag in quantities:
            if flag.sentence_index != index:
                continue
            quoted = ", ".join(flag.evidence_values) or "(no figure in that unit)"
            lines.append(f"  Your sentence says {flag.value}; the evidence states: {quoted}.")
        for relation in relations:
            if relation.sentence_index != index:
                continue
            quoted = ", ".join(relation.evidence) or "(no relation stated)"
            lines.append(
                f"  Your sentence sets the time span with {relation.relation_label!r}; "
                f"the quote states: {quoted}."
            )
        for claim_id in _claim_ids(index, quantities, relations):
            claim = claims.get(claim_id)
            if claim is None:
                continue
            lines.append(f"  [{claim_id}] claim: {claim.text}")
            lines.append(f"  [{claim_id}] quote: {claim.quote}")
        lines.append("")
    user = _REPAIR_USER.format(
        question=question.strip() or "(no question)", body="\n".join(lines).strip()
    )
    return _REPAIR_SYSTEM, user


def make_numeric_repairer(
    ctx: AgentContext, claims: Sequence[Claim], *, question: str = ""
) -> RepairFn:
    """The one numeric repair call a run may make, as a function the caller invokes.

    Kept as the phase-22 entry point; it delegates to the combined repairer with
    an empty relation set, so the prompt and the role are the same call.
    """
    combined = make_fidelity_repairer(ctx, claims, question=question)
    return lambda violations: combined(violations, ())


def make_fidelity_repairer(
    ctx: AgentContext, claims: Sequence[Claim], *, question: str = ""
) -> FidelityRepairFn:
    """The one repair call a run may make for figures and temporal relations.

    A supervisor failure is not a failed run: the caller treats an empty mapping
    as "the repair did not happen" and strips the citations, which is the
    remedy the breach already earned. The call runs on ``REPAIR_ROLE``, not the
    writer's role, so its failure is never recorded as the writer having no link
    left on a run whose answer call served (phase 29).
    """
    index = {claim.claim_id: claim for claim in claims}

    def repair(
        quantities: Sequence[QuantityFlag], relations: Sequence[RelationFlag]
    ) -> Mapping[int, str]:
        system, user = fidelity_prompt(quantities, relations, index, question=question)
        try:
            result = ctx.supervisor.call(
                REPAIR_ROLE,
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                schema=NumericRepairPayload,
                max_tokens=REPAIR_MAX_TOKENS,
                temperature=0.0,
                budget=ctx.budget,
            )
        except SupervisorError:
            return {}
        payload = result.parsed if isinstance(result.parsed, NumericRepairPayload) else None
        if payload is None:
            return {}
        wanted = set(_indexes(quantities, relations))
        return {
            item.index: " ".join(item.text.split())
            for item in payload.sentences
            if item.index in wanted and item.text.strip()
        }

    return repair


def enforce_numeric_fidelity(
    answer: Answer,
    claims: Sequence[Claim],
    *,
    repair: RepairFn | None = None,
    max_words: int = DEFAULT_MAX_WORDS,
) -> tuple[Answer, FidelityReport]:
    """Check every cited sentence's figures, repair once, strip what will not.

    The phase-22 behaviour, unchanged: relation flags are not checked by this
    entry point. The run calls :func:`enforce_fidelity`.
    """
    adapted: FidelityRepairFn | None = (
        (lambda quantities, relations: repair(quantities)) if repair is not None else None
    )
    return _enforce(
        answer,
        claims,
        repair=adapted,
        check_relations=False,
        max_words=max_words,
    )


def enforce_fidelity(
    answer: Answer,
    claims: Sequence[Claim],
    *,
    repair: FidelityRepairFn | None = None,
    max_words: int = DEFAULT_MAX_WORDS,
) -> tuple[Answer, FidelityReport]:
    """Check every cited sentence, repair what violates, strip what will not.

    ``repair`` is called at most once and only when a violation of either class
    exists. With no repair function, or a failed one, every violation is
    stripped: the answer keeps its words and loses the citation that no longer
    supports them.
    """
    return _enforce(
        answer,
        claims,
        repair=repair,
        check_relations=True,
        max_words=max_words,
    )


def _enforce(  # noqa: C901 - one state per class and one strip path
    answer: Answer,
    claims: Sequence[Claim],
    *,
    repair: FidelityRepairFn | None,
    check_relations: bool,
    max_words: int,
) -> tuple[Answer, FidelityReport]:
    checked_sentences, checked_numerals, checked_relations = _checked(
        answer, check_relations=check_relations
    )
    quantities = find_quantity_flags(answer, claims)
    relations = find_relation_flags(answer, claims) if check_relations else []
    if not quantities and not relations:
        return answer, FidelityReport(
            checked_sentences=checked_sentences,
            checked_numerals=checked_numerals,
            checked_relations=checked_relations,
        )

    replacements: Mapping[int, str] = {}
    attempted = repair is not None
    if repair is not None:
        try:
            replacements = repair(quantities, relations) or {}
        except Exception:  # a repair failure is a strip, never a crashed run
            replacements = {}
    candidate, numeric_repairs, relation_repairs = _apply_repairs(
        answer, replacements, quantities, relations, claims, max_words=max_words
    )
    remaining_quantities = find_quantity_flags(candidate, claims)
    remaining_relations = find_relation_flags(candidate, claims) if check_relations else []
    still_numeric = {flag.sentence_index for flag in remaining_quantities}
    still_relation = {flag.sentence_index for flag in remaining_relations}
    numeric_repairs = [
        record for record in numeric_repairs if record.sentence_index not in still_numeric
    ]
    relation_repairs = [
        record for record in relation_repairs if record.sentence_index not in still_relation
    ]
    if not remaining_quantities and not remaining_relations:
        return candidate, FidelityReport(
            checked_sentences=checked_sentences,
            checked_numerals=checked_numerals,
            checked_relations=checked_relations,
            violations=list(quantities),
            repairs=numeric_repairs,
            repair_attempted=attempted,
            relation_violations=list(relations),
            relation_repairs=relation_repairs,
        )

    final = _strip_sentences(
        candidate,
        [index for index in (*still_numeric, *still_relation)],
        claims,
        max_words=max_words,
    )
    values_by_sentence: dict[int, str] = {}
    for flag in remaining_quantities:
        values_by_sentence.setdefault(flag.sentence_index, flag.value)
    relations_by_sentence: dict[int, str] = {}
    for relation in remaining_relations:
        relations_by_sentence.setdefault(relation.sentence_index, relation.relation)
    records = list(final.sentences)
    for index in values_by_sentence:
        if 1 <= index <= len(records):
            records[index - 1] = records[index - 1].model_copy(
                update={"reason": "uncited_numeric_violation"}
            )
    for index in relations_by_sentence:
        if 1 <= index <= len(records) and index not in values_by_sentence:
            records[index - 1] = records[index - 1].model_copy(
                update={"reason": "uncited_relation_violation"}
            )
    final = final.model_copy(update={"sentences": records})
    numeric_strips = [
        NumericStrip(
            sentence_index=index,
            value=value,
            sentence=_sentence_text(final, index),
        )
        for index, value in sorted(values_by_sentence.items())
    ]
    relation_strips = [
        RelationStrip(
            sentence_index=index,
            relation=relation,
            sentence=_sentence_text(final, index),
        )
        for index, relation in sorted(relations_by_sentence.items())
    ]
    return final, FidelityReport(
        checked_sentences=checked_sentences,
        checked_numerals=checked_numerals,
        checked_relations=checked_relations,
        violations=list(quantities),
        repairs=numeric_repairs,
        stripped=numeric_strips,
        repair_attempted=attempted,
        relation_violations=list(relations),
        relation_repairs=relation_repairs,
        relation_stripped=relation_strips,
    )


def _checked(answer: Answer, *, check_relations: bool = True) -> tuple[int, int, int]:
    """How many cited sentences, numerals and relations the check compared."""
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    sentences = 0
    numerals = 0
    relations = 0
    for record, (start, end) in zip(answer.sentences, spans):
        if not record.markers:
            continue
        sentences += 1
        body = answer.text[start:end]
        numerals += len(quantity_records(body, skip_periods=True))
        if check_relations and relation_tokens(_MARKER_RE.sub("", body)):
            relations += 1
    return sentences, numerals, relations


def _apply_repairs(  # noqa: PLR0913 - one argument per sentence fact
    answer: Answer,
    replacements: Mapping[int, str],
    quantities: Sequence[QuantityFlag],
    relations: Sequence[RelationFlag],
    claims: Sequence[Claim],
    *,
    max_words: int,
) -> tuple[Answer, list[NumericRepair], list[RelationRepair]]:
    """Apply the accepted replacements and rebuild the answer records.

    A replacement is accepted only when it is one sentence and still carries
    every marker the original sentence carried. A model that drops a citation
    while "fixing" a number has not fixed anything, and code does not accept it:
    the original sentence stays and is stripped by the caller.
    """
    if not replacements:
        return answer, [], []
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    by_index = {record.index: record for record in answer.sentences}
    numeric_wanted: dict[int, list[str]] = {}
    for flag in quantities:
        numeric_wanted.setdefault(flag.sentence_index, []).append(flag.value)
    relation_wanted: dict[int, list[str]] = {}
    for relation in relations:
        relation_wanted.setdefault(relation.sentence_index, []).append(relation.relation)
    wanted = set(numeric_wanted) | set(relation_wanted)
    pieces: list[str] = []
    last = 0
    numeric_repairs: list[NumericRepair] = []
    relation_repairs: list[RelationRepair] = []
    for index, (start, end) in enumerate(spans, start=1):
        pieces.append(answer.text[last:start])
        original = answer.text[start:end]
        replacement = replacements.get(index)
        record = by_index.get(index)
        if (
            replacement
            and record is not None
            and index in wanted
            and _is_one_sentence(replacement)
            and _keeps_markers(original, replacement, record.markers)
            and _fits(answer, original, replacement, max_words)
        ):
            pieces.append(replacement)
            if index in numeric_wanted:
                numeric_repairs.append(
                    NumericRepair(
                        sentence_index=index,
                        before=original.strip(),
                        after=replacement.strip(),
                        values=numeric_wanted[index],
                    )
                )
            if index in relation_wanted:
                relation_repairs.append(
                    RelationRepair(
                        sentence_index=index,
                        before=original.strip(),
                        after=replacement.strip(),
                        relations=relation_wanted[index],
                    )
                )
        else:
            pieces.append(original)
        last = end
    pieces.append(answer.text[last:])
    text = re.sub(r"[ \t]{2,}", " ", "".join(pieces)).strip()
    return (
        _rebuild(text, answer, claims, max_words=max_words),
        numeric_repairs,
        relation_repairs,
    )


def _indexes(quantities: Sequence[QuantityFlag], relations: Sequence[RelationFlag]) -> list[int]:
    return sorted(
        dict.fromkeys(
            [flag.sentence_index for flag in quantities]
            + [flag.sentence_index for flag in relations]
        )
    )


def _sentence_of(
    index: int, quantities: Sequence[QuantityFlag], relations: Sequence[RelationFlag]
) -> str:
    for quantity in quantities:
        if quantity.sentence_index == index:
            return quantity.sentence
    for relation in relations:
        if relation.sentence_index == index:
            return relation.sentence
    return ""


def _claim_ids(
    index: int, quantities: Sequence[QuantityFlag], relations: Sequence[RelationFlag]
) -> list[str]:
    ids: list[str] = []
    for quantity in quantities:
        if quantity.sentence_index != index:
            continue
        for claim_id in quantity.claim_ids:
            if claim_id not in ids:
                ids.append(claim_id)
    for relation in relations:
        if relation.sentence_index != index:
            continue
        for claim_id in relation.claim_ids:
            if claim_id not in ids:
                ids.append(claim_id)
    return ids


def _is_one_sentence(text: str) -> bool:
    return len(sentence_spans(text)) == 1


def _keeps_markers(original: str, replacement: str, markers: Sequence[str]) -> bool:
    return all(f"[{marker}]" in replacement for marker in markers) and set(
        _MARKER_RE.findall(replacement)
    ) <= set(_MARKER_RE.findall(original))


def _fits(answer: Answer, original: str, replacement: str, max_words: int) -> bool:
    """A repair may not push the answer over the word cap it was written under."""
    total = len(answer.text.split()) - len(original.split()) + len(replacement.split())
    return total <= max(max_words, answer.word_count)


def _strip_sentences(
    answer: Answer,
    indexes: Sequence[int],
    claims: Sequence[Claim],
    *,
    max_words: int,
) -> Answer:
    """Remove every marker from each violating sentence and rebuild the answer."""
    wanted = set(indexes)
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    pieces: list[str] = []
    last = 0
    for index, (start, end) in enumerate(spans, start=1):
        pieces.append(answer.text[last:start])
        part = answer.text[start:end]
        if index in wanted:
            part = _MARKER_RE.sub("", part)
        pieces.append(part)
        last = end
    pieces.append(answer.text[last:])
    text = re.sub(r"[ \t]{2,}", " ", "".join(pieces)).strip()
    return _rebuild(text, answer, claims, max_words=max_words)


def _rebuild(text: str, previous: Answer, claims: Sequence[Claim], *, max_words: int) -> Answer:
    conflict_claims = {
        marker
        for record in previous.sentences
        if record.sentence_class == "conflict"
        for marker in record.markers
    }
    return finalise_answer(
        text,
        claims,
        max_words=max(max_words, previous.word_count)
        if len(text.split()) <= max_words
        else len(text.split()),
        conflict_claims=conflict_claims,
    )


def _sentence_text(answer: Answer, index: int) -> str:
    spans = sentence_spans(answer.text)
    if not 1 <= index <= len(spans):
        return ""
    start, end = spans[index - 1]
    return answer.text[start:end].strip()


__all__ = [
    "FidelityRepairFn",
    "NumericRepairItem",
    "NumericRepairPayload",
    "RepairFn",
    "enforce_fidelity",
    "enforce_numeric_fidelity",
    "fidelity_prompt",
    "make_fidelity_repairer",
    "make_numeric_repairer",
    "repair_prompt",
]
