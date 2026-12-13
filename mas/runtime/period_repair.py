"""Period repair, enforced: state only the periods the cited quotes contain.

Phase 17 detected a sentence that dated a figure its quote did not date. Phase
26 asks the writer to state only the periods its evidence carries and gives it
the quoted period of every claim; this module is the one bounded recovery for a
draft that still gets one wrong:

1. **Check.** :func:`~mas.runtime.completeness.find_period_flags` finds every
   sentence period none of its cited quotes contains.
2. **Repair once.** One model call rewrites only the affected sentences. The
   prompt names the unquoted period, the claims the sentence cites with their
   quotes, and any other supported claim whose quote states the period. A
   replacement is accepted only when it is one sentence, keeps every original
   marker, states no period its (possibly enlarged) citation set does not quote,
   and does not make the answer's prose longer.
3. **Never lengthen.** A replacement that adds prose is rejected; the original
   sentence stands and the disclosure line still fires. The prose count excludes
   markers, so citing the dated claim the writer should have cited is free.

The module makes no network call of its own; the caller supplies the one repair
function, which keeps the "at most one extra model call" bound. That call runs on
:data:`~mas.supervisor.REPAIR_ROLE`, not the writer's role: the repair is
optional, and its failure must never be recorded as the writer having no link
left on a run whose answer call served (round 4's R4-6).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.context import AgentContext
from mas.agents.writer import (
    DEFAULT_MAX_WORDS,
    Answer,
    finalise_answer,
    sentence_spans,
)
from mas.ledger.models import Claim
from mas.runtime.completeness import PeriodFlag, PeriodRepair, find_period_flags
from mas.runtime.periods import (
    claim_periods,
    period_covered,
    period_labels,
    period_tokens,
)
from mas.supervisor import REPAIR_ROLE, SupervisorError

REPAIR_MAX_TOKENS: Final = 1200
"""Enough for one short sentence per violation; the answer cap is 220 words."""

_MARKER_RE: Final = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")

RepairFn = Callable[[Sequence[PeriodFlag]], Mapping[int, str]]
"""One repair attempt: sentence index to replacement sentence."""


class PeriodRepairItem(BaseModel):
    """One replacement sentence the repair model returned."""

    model_config = ConfigDict(extra="ignore")

    index: int = 0
    text: str = ""


class PeriodRepairPayload(BaseModel):
    """The JSON shape the repair call must return."""

    model_config = ConfigDict(extra="ignore")

    sentences: list[PeriodRepairItem] = Field(default_factory=list)


_REPAIR_SYSTEM = """\
You correct sentences from a cited research answer so that every period they
state appears in the evidence behind them.

For each sentence you are given:
- the sentence as it was written, with its citation markers;
- the period that none of the claims it cites quotes;
- the claim text and verbatim evidence quote for every claim it cites;
- any other claim whose quote does state the period, which you may cite instead.

Rewrite the sentence so every period it states is in the quote of a claim it
cites. Keep every citation marker it already has. You may add a marker for one
of the other claims listed, and only when that claim's quote states the period.
If no available quote states the period, drop the period from the sentence.
When more than one claim quotes the period, prefer the one that dates the event
the sentence is about (the meeting, the filing, the report) over one that dates
a document's release; a release date is not the event date. Keep the sentence's
facts and wording otherwise: do not add a date, do not add explanation, do not
make the sentence longer, and do not change any other sentence.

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
    flags: Sequence[PeriodFlag],
    claims: Mapping[str, Claim],
    *,
    question: str = "",
    alternatives: Sequence[Claim] = (),
    headings: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, str]:
    """The system and user messages for one period repair call."""
    heading_by_source = headings or {}
    lines: list[str] = []
    seen: set[int] = set()
    for flag in flags:
        if flag.sentence_index in seen:
            continue
        seen.add(flag.sentence_index)
        unquoted = period_labels(flag.periods) or "(no period)"
        lines.append(f"Sentence {flag.sentence_index}: {flag.sentence}")
        lines.append(f"  The sentence states {unquoted}; no quote it cites contains it.")
        for claim_id in _markers_in(flag.sentence):
            claim = claims.get(claim_id)
            if claim is None:
                continue
            periods = claim_periods(
                claim.text,
                claim.quote,
                heading=heading_by_source.get(claim.source_id, ()),
            )
            quoted_label = period_labels(periods.quoted)
            heading_label = period_labels(periods.heading)
            lines.append(f"  [{claim_id}] claim: {claim.text}")
            lines.append(f"  [{claim_id}] quote: {claim.quote}")
            lines.append(
                f"  [{claim_id}] the quote states: {quoted_label or 'no period'}"
            )
            if periods.heading:
                lines.append(
                    f"  [{claim_id}] the source's title or heading states: "
                    f"{heading_label}"
                )
        for claim in alternatives:
            available = claim_periods(
                claim.text,
                claim.quote,
                heading=heading_by_source.get(claim.source_id, ()),
            ).evidence
            if not any(period_covered(token, set(available)) for token in flag.periods):
                continue
            lines.append(
                f"  Other claim whose quote or heading states it: "
                f"[{claim.claim_id}] {claim.text}"
            )
            lines.append(f"  [{claim.claim_id}] quote: {claim.quote}")
        lines.append("")
    user = _REPAIR_USER.format(
        question=question.strip() or "(no question)", body="\n".join(lines).strip()
    )
    return _REPAIR_SYSTEM, user


def _markers_in(text: str) -> list[str]:
    return list(dict.fromkeys(match.group(1) for match in _MARKER_RE.finditer(text)))


def make_period_repairer(
    ctx: AgentContext,
    claims: Sequence[Claim],
    *,
    question: str = "",
    headings: Mapping[str, Sequence[str]] | None = None,
) -> RepairFn:
    """The one repair call a run may make, as a function the enforcement calls.

    A supervisor failure is not a failed run: an empty mapping means "the
    repair did not happen" and the existing disclosure line is the remedy.
    """
    index = {claim.claim_id: claim for claim in claims}

    def repair(flags: Sequence[PeriodFlag]) -> Mapping[int, str]:
        cited = {marker for flag in flags for marker in _markers_in(flag.sentence)}
        alternatives = [claim for claim in claims if claim.claim_id not in cited]
        system, user = repair_prompt(
            flags,
            index,
            question=question,
            alternatives=alternatives,
            headings=headings,
        )
        try:
            result = ctx.supervisor.call(
                REPAIR_ROLE,
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                schema=PeriodRepairPayload,
                max_tokens=REPAIR_MAX_TOKENS,
                temperature=0.0,
                budget=ctx.budget,
            )
        except SupervisorError:
            return {}
        payload = (
            result.parsed if isinstance(result.parsed, PeriodRepairPayload) else None
        )
        if payload is None:
            return {}
        wanted = {flag.sentence_index for flag in flags}
        return {
            item.index: " ".join(item.text.split())
            for item in payload.sentences
            if item.index in wanted and item.text.strip()
        }

    return repair


def repair_periods(
    answer: Answer,
    claims: Sequence[Claim],
    *,
    repair: RepairFn | None = None,
    max_words: int = DEFAULT_MAX_WORDS,
    headings: Mapping[str, Sequence[str]] | None = None,
) -> tuple[Answer, list[PeriodRepair], bool]:
    """Check every cited sentence, repair once, and never accept a longer answer.

    ``repair`` is called at most once and only when a flag exists. With no
    repair function, or a failed one, the answer stands and the completeness
    pass appends its disclosure line; the sentence is never silently rewritten.
    """
    flags = find_period_flags(answer, claims, headings)
    if not flags:
        return answer, [], False
    attempted = repair is not None
    replacements: Mapping[int, str] = {}
    if repair is not None:
        try:
            replacements = repair(flags) or {}
        except Exception:  # a repair failure leaves the disclosure, never a crash
            replacements = {}
    if not replacements:
        return answer, [], attempted
    applied = _apply_replacements(answer, replacements, claims, headings)
    if applied is None:
        return answer, [], attempted
    rewritten, before, after = applied
    candidate = finalise_answer(
        rewritten, claims, max_words=max(max_words, len(rewritten.split()))
    )
    if _prose_words(candidate.text) > _prose_words(answer.text):
        return answer, [], attempted
    remaining = find_period_flags(candidate, claims, headings)
    if len(remaining) >= len(flags):
        return answer, [], attempted
    still = {flag.sentence_index for flag in remaining}
    repairs = [
        PeriodRepair(
            sentence_index=index,
            before=before[index],
            after=after[index],
            periods=sorted(
                {
                    token
                    for flag in flags
                    for token in flag.periods
                    if flag.sentence_index == index
                }
            ),
        )
        for index in sorted(after)
        if index not in still
    ]
    return candidate, repairs, True


def _apply_replacements(
    answer: Answer,
    replacements: Mapping[int, str],
    claims: Sequence[Claim],
    headings: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, dict[int, str], dict[int, str]] | None:
    """Splice the accepted replacements into the answer's own sentences."""
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    by_index = {
        record.index: (start, end)
        for record, (start, end) in zip(answer.sentences, spans)
    }
    pieces: list[str] = []
    before: dict[int, str] = {}
    after: dict[int, str] = {}
    cursor = 0
    for record in answer.sentences:
        span = by_index.get(record.index)
        replacement = replacements.get(record.index)
        if span is None or replacement is None:
            continue
        start, end = span
        original = answer.text[start:end]
        candidate = _valid_replacement(original, replacement, claims, headings)
        if candidate is None:
            continue
        if original[:1].isspace() and not candidate.startswith(" "):
            # The span starts with the separator the previous sentence ended on;
            # a cleaned replacement drops it and glues the two sentences together.
            candidate = " " + candidate
        pieces.append(answer.text[cursor:start])
        pieces.append(candidate)
        cursor = end
        before[record.index] = original
        after[record.index] = candidate
    if not after:
        return None
    pieces.append(answer.text[cursor:])
    return "".join(pieces), before, after


def _valid_replacement(
    original: str,
    replacement: str,
    claims: Sequence[Claim],
    headings: Mapping[str, Sequence[str]] | None = None,
) -> str | None:
    """One accepted replacement sentence, or ``None`` when it breaks a rule."""
    cleaned = " ".join(replacement.split())
    if not cleaned:
        return None
    if len(sentence_spans(cleaned)) != 1:
        return None
    kept = _markers_in(original)
    if any(marker not in _markers_in(cleaned) for marker in kept):
        return None
    if _prose_words(cleaned) > _prose_words(original):
        return None
    # The replacement's own periods must be quoted by its own citations, or by
    # the source's own title or heading that a citation names.
    by_id = {claim.claim_id: claim for claim in claims}
    heading_by_source = headings or {}
    cited = [by_id[marker] for marker in _markers_in(cleaned) if marker in by_id]
    quoted = (
        set().union(
            *(
                claim_periods(
                    claim.text,
                    claim.quote,
                    heading=heading_by_source.get(claim.source_id, ()),
                ).evidence
                for claim in cited
            )
        )
        if cited
        else set()
    )
    if any(
        not period_covered(token, quoted) for token in period_tokens(cleaned)
    ):
        return None
    return cleaned


def _prose_words(text: str) -> int:
    """Words without citation markers, so citing the dated claim stays free."""
    return len(_MARKER_RE.sub("", text).split())


__all__ = [
    "PeriodRepairItem",
    "PeriodRepairPayload",
    "RepairFn",
    "make_period_repairer",
    "repair_periods",
    "repair_prompt",
]
