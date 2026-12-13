"""Numeric fidelity, enforced: check the draft, repair it once, never bluff.

Phase 21 detected a figure its evidence did not state and appended a caveat.
That is not enough for this class: a reader who skims the number has already
been misinformed, and a caveat line does not undo it. Phase 22 therefore treats
a figure the quote does not state as a violation with a fixed remedy:

1. **Check.** :func:`~mas.runtime.completeness.find_quantity_flags` compares
   every numeral in every cited sentence (dates aside) with the text and quotes
   of the claims that sentence cites.
2. **Repair once.** One model call, and only when a violation exists, rewrites
   the affected sentences. The prompt names the offending value and supplies
   the quoted values the writer may use instead. Code accepts a replacement
   only when it is one sentence, keeps every original marker and states no
   figure the evidence lacks (checked by the same comparator).
3. **Strip if it still violates.** A sentence the repair could not fix keeps
   its words and loses its citations, is marked ``uncited_numeric_violation``
   on its :class:`~mas.agents.writer.SentenceRecord`, and the answer gains one
   appended line naming the count. The sentence is never silently deleted and
   the wrong number is never left looking sourced.

The module makes no network call of its own; the caller supplies the one repair
function, which is how the run keeps the "at most one extra model call" bound.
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
    find_quantity_flags,
)
from mas.runtime.quantities import quantity_records
from mas.supervisor import REPAIR_ROLE, SupervisorError

REPAIR_MAX_TOKENS = 1200
"""Enough for one short sentence per violation; the answer cap is 220 words."""

_MARKER_RE = re.compile(r"\[c_[0-9A-HJKMNP-TV-Z]{26}\]")

RepairFn = Callable[[Sequence[QuantityFlag]], Mapping[int, str]]
"""One repair attempt: sentence index to replacement sentence."""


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
You correct sentences from a cited research answer so that every figure they
state appears in the evidence behind them.

For each sentence you are given:
- the sentence as it was written;
- the figure that does not appear in its evidence, and the figures the evidence
  does state in that unit;
- the claim text and the verbatim evidence quote for every claim the sentence
  cites.

Rewrite the sentence using only values that appear in the claim text or the
quote. Keep the same meaning and the same citation markers [c_...]; never add
or remove a marker. Do not change any other sentence. If the evidence does not
state the figure at all, rewrite around it without inventing a replacement.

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
    """The system and user messages for one repair call."""
    lines: list[str] = []
    seen: set[int] = set()
    for flag in violations:
        if flag.sentence_index in seen:
            continue
        seen.add(flag.sentence_index)
        quoted = ", ".join(flag.evidence_values) or "(no figure in that unit)"
        lines.append(f"Sentence {flag.sentence_index}: {flag.sentence}")
        lines.append(
            f"  Your sentence says {flag.value}; the evidence states: {quoted}."
        )
        for claim_id in flag.claim_ids:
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
    """The one repair call a run may make, as a function the enforcement calls.

    A supervisor failure is not a failed run: the caller treats an empty mapping
    as "the repair did not happen" and strips the citations, which is the
    remedy the breach already earned. The call runs on ``REPAIR_ROLE``, not the
    writer's role, so its failure is never recorded as the writer having no link
    left on a run whose answer call served (phase 29).
    """
    index = {claim.claim_id: claim for claim in claims}

    def repair(violations: Sequence[QuantityFlag]) -> Mapping[int, str]:
        system, user = repair_prompt(violations, index, question=question)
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
        wanted = {flag.sentence_index for flag in violations}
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
    """Check every cited sentence, repair what violates, strip what will not.

    ``repair`` is called at most once and only when ``violations`` is not empty.
    With no repair function, or a failed one, every violation is stripped: the
    answer keeps its words and loses the citation that no longer supports them.
    """
    checked_sentences, checked_numerals = _checked(answer)
    violations = find_quantity_flags(answer, claims)
    if not violations:
        return answer, FidelityReport(
            checked_sentences=checked_sentences,
            checked_numerals=checked_numerals,
        )

    replacements: Mapping[int, str] = {}
    attempted = repair is not None
    if repair is not None:
        try:
            replacements = repair(violations) or {}
        except Exception:  # a repair failure is a strip, never a crashed run
            replacements = {}
    candidate, repairs = _apply_repairs(
        answer, replacements, violations, claims, max_words=max_words
    )
    remaining = find_quantity_flags(candidate, claims)
    still = {flag.sentence_index for flag in remaining}
    repairs = [record for record in repairs if record.sentence_index not in still]
    if not remaining:
        return candidate, FidelityReport(
            checked_sentences=checked_sentences,
            checked_numerals=checked_numerals,
            violations=list(violations),
            repairs=repairs,
            repair_attempted=attempted,
        )

    stripped = _strip_sentences(candidate, remaining, claims, max_words=max_words)
    final = stripped
    values_by_sentence: dict[int, str] = {}
    for flag in remaining:
        values_by_sentence.setdefault(flag.sentence_index, flag.value)
    records = list(final.sentences)
    for index, value in values_by_sentence.items():
        if 1 <= index <= len(records):
            records[index - 1] = records[index - 1].model_copy(
                update={"reason": "uncited_numeric_violation"}
            )
    final = final.model_copy(update={"sentences": records})
    strip_records = [
        NumericStrip(
            sentence_index=index,
            value=value,
            sentence=_sentence_text(final, index),
        )
        for index, value in sorted(values_by_sentence.items())
    ]
    return final, FidelityReport(
        checked_sentences=checked_sentences,
        checked_numerals=checked_numerals,
        violations=list(violations),
        repairs=repairs,
        stripped=strip_records,
        repair_attempted=attempted,
    )


def _checked(answer: Answer) -> tuple[int, int]:
    """How many cited sentences and numerals the check actually compared."""
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    sentences = 0
    numerals = 0
    for record, (start, end) in zip(answer.sentences, spans):
        if not record.markers:
            continue
        sentences += 1
        numerals += len(quantity_records(answer.text[start:end], skip_periods=True))
    return sentences, numerals


def _apply_repairs(
    answer: Answer,
    replacements: Mapping[int, str],
    violations: Sequence[QuantityFlag],
    claims: Sequence[Claim],
    *,
    max_words: int,
) -> tuple[Answer, list[NumericRepair]]:
    """Apply the accepted replacements and rebuild the answer records.

    A replacement is accepted only when it is one sentence and still carries
    every marker the original sentence carried. A model that drops a citation
    while "fixing" a number has not fixed anything, and code does not accept it:
    the original sentence stays and is stripped by the caller.
    """
    if not replacements:
        return answer, []
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    by_index = {record.index: record for record in answer.sentences}
    wanted = {flag.sentence_index: flag for flag in violations}
    pieces: list[str] = []
    last = 0
    repairs: list[NumericRepair] = []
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
            repairs.append(
                NumericRepair(
                    sentence_index=index,
                    before=original.strip(),
                    after=replacement.strip(),
                    values=[wanted[index].value],
                )
            )
        else:
            pieces.append(original)
        last = end
    pieces.append(answer.text[last:])
    text = re.sub(r"[ \t]{2,}", " ", "".join(pieces)).strip()
    return _rebuild(text, answer, claims, max_words=max_words), repairs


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
    violations: Sequence[QuantityFlag],
    claims: Sequence[Claim],
    *,
    max_words: int,
) -> Answer:
    """Remove every marker from each violating sentence and rebuild the answer."""
    indexes = {flag.sentence_index for flag in violations}
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    pieces: list[str] = []
    last = 0
    for index, (start, end) in enumerate(spans, start=1):
        pieces.append(answer.text[last:start])
        part = answer.text[start:end]
        if index in indexes:
            part = _MARKER_RE.sub("", part)
        pieces.append(part)
        last = end
    pieces.append(answer.text[last:])
    text = re.sub(r"[ \t]{2,}", " ", "".join(pieces)).strip()
    return _rebuild(text, answer, claims, max_words=max_words)


def _rebuild(
    text: str, previous: Answer, claims: Sequence[Claim], *, max_words: int
) -> Answer:
    conflict_claims = {
        marker
        for record in previous.sentences
        if record.sentence_class == "conflict"
        for marker in record.markers
    }
    return finalise_answer(
        text,
        claims,
        max_words=max(max_words, previous.word_count) if len(text.split()) <= max_words else len(text.split()),
        conflict_claims=conflict_claims,
    )


def _sentence_text(answer: Answer, index: int) -> str:
    spans = sentence_spans(answer.text)
    if not 1 <= index <= len(spans):
        return ""
    start, end = spans[index - 1]
    return answer.text[start:end].strip()


__all__ = [
    "NumericRepairItem",
    "NumericRepairPayload",
    "RepairFn",
    "enforce_numeric_fidelity",
    "make_numeric_repairer",
    "repair_prompt",
]
