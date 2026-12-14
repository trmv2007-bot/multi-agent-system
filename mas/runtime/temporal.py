"""Temporal relations, checked when a sentence changes the words that set a time.

Phase 22 made a figure the quote does not state a violation: detect, repair once,
strip the citation if the repair fails. Round 4 found the same failure with no
numeral in it: a quote said a warming happened **between** 1850-1900 and the
answer said **since** 1850-1900. The period tokens matched, so the period check
was blind, and there was no numeral for the figure check to compare. The relation
word is part of what the claim asserts, exactly as the figure is.

This module is the deterministic detector for that class. The vocabulary is
closed and small: the words a source uses to set a temporal relation. A word only
counts when it governs a period the text states, so ``by the Committee`` is not a
relation and ``by 2024`` is.

* ``range`` — ``between X and Y`` / ``between X`` / ``from X to Y``: a bounded
  interval. The two spellings are one relation because a writer paraphrasing a
  range is not changing the claim.
* ``since`` — open at the start, running to now.
* ``until`` — stops at the point named.
* ``by`` — no later than the point named.
* ``through`` — inclusive of the point named.
* ``before`` / ``after`` — strictly on one side of the point named.
* ``as_of`` — the state at the point named.

A sentence that states a relation its cited quotes do not state is a violation of
the numeric class: :mod:`mas.runtime.fidelity` gives it the one repair call, and
a repair that fails costs the sentence its citations. A quote that states no
relation is silent evidence: the sentence may use any relation, and no flag
fires. The detector never says the sentence's relation is false — only that the
quoted evidence does not contain it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.writer import Answer, sentence_spans
from mas.ledger.models import Claim
from mas.runtime.periods import period_tokens

Relation = Literal["range", "since", "until", "by", "through", "before", "after", "as_of"]
"""The closed vocabulary, one value per temporal relation a source can set."""

RELATION_LABELS: Final[dict[str, str]] = {
    "range": "a bounded range (between/from ... to)",
    "since": "since (open at the start)",
    "until": "until",
    "by": "by (no later than)",
    "through": "through (inclusive)",
    "before": "before",
    "after": "after",
    "as_of": "as of",
}
"""One relation in the words a person reads, for a flag and a repair prompt."""

_WORDS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("range", re.compile(r"\bbetween\b", re.IGNORECASE)),
    ("range", re.compile(r"\bfrom\b[^.;:!?]{1,80}?\bto\b", re.IGNORECASE)),
    ("since", re.compile(r"\bsince\b", re.IGNORECASE)),
    ("until", re.compile(r"\buntil\b", re.IGNORECASE)),
    ("by", re.compile(r"\bby\b", re.IGNORECASE)),
    ("through", re.compile(r"\bthrough\b", re.IGNORECASE)),
    ("before", re.compile(r"\bbefore\b", re.IGNORECASE)),
    ("after", re.compile(r"\bafter\b", re.IGNORECASE)),
    ("as_of", re.compile(r"\bas\s+of\b", re.IGNORECASE)),
)

_LOOKAHEAD_WORDS: Final = 2
"""How many words after the relation word may hold the period it governs."""

_MARKER_RE: Final = re.compile(r"\[c_[0-9A-HJKMNP-TV-Z]{26}\]")


class RelationFlag(BaseModel):
    """One temporal relation in a cited sentence that its evidence does not state.

    ``relation`` is the sentence's relation in the closed vocabulary;
    ``relation_label`` is that relation in the words a person reads;
    ``evidence`` is what the cited quotes actually say, in their own words
    (``between``, ``since``, ...), so a repair prompt can name the quoted
    relation without the model having to guess. The flag never says the
    sentence's time span is false — only that the quoted evidence does not
    contain it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    sentence_index: int = Field(ge=0)
    claim_ids: list[str] = Field(default_factory=list)
    relation: str = ""
    relation_label: str = ""
    sentence: str = ""
    evidence: list[str] = Field(default_factory=list)


def _has_period_within(text: str, start: int, words: int) -> bool:
    """True when a period the parser knows begins within ``words`` of ``start``."""
    tail = text[start:].lstrip()
    window = " ".join(tail.split()[:words])
    return bool(period_tokens(window))


def relation_forms(text: str) -> dict[str, str]:
    """The temporal relations ``text`` states, each as the words it used.

    One relation per code; the first spelling that governs a period wins, in the
    order the text states them. A relation word that does not govern a period is
    not a temporal relation and is left out.
    """
    found: dict[str, str] = {}
    forms: list[tuple[int, str, str]] = []
    for code, pattern in _WORDS:
        for match in pattern.finditer(text):
            span = match.group(0)
            if code == "range" and span.casefold().startswith("from"):
                if not period_tokens(span) or not _has_period_within(text, match.end(), 2):
                    continue
                forms.append((match.start(), code, "from ... to"))
                continue
            if not _has_period_within(text, match.end(), _LOOKAHEAD_WORDS):
                continue
            forms.append((match.start(), code, span.strip()))
    for _, code, form in sorted(forms):
        found.setdefault(code, form)
    return found


def relation_tokens(text: str) -> set[str]:
    """The temporal relations ``text`` states, closed vocabulary only."""
    return set(relation_forms(text))


def relation_labels(codes: Sequence[str] | set[str]) -> str:
    """Several relations as one display string, in vocabulary order."""
    ordered = [code for code in RELATION_LABELS if code in set(codes)]
    return ", ".join(RELATION_LABELS[code] for code in ordered)


def find_relation_flags(answer: Answer, claims: Sequence[Claim]) -> list[RelationFlag]:
    """Every cited sentence whose temporal relation its quotes do not state.

    The check is per sentence, against the union of the cited quotes: a sentence
    citing two claims is supported when one of them states its relation. A quote
    that states no relation at all makes the sentence free to use any, because
    an undated or unqualified quote says nothing about how the period is bounded.
    Only cited sentences are checked; an uncited sentence is already visible.
    """
    by_id = {claim.claim_id: claim for claim in claims}
    flags: list[RelationFlag] = []
    spans = sentence_spans(answer.text)[: len(answer.sentences)]
    for record, (start, end) in zip(answer.sentences, spans):
        markers = [marker for marker in record.markers if marker in by_id]
        if not markers:
            continue
        sentence = _MARKER_RE.sub("", answer.text[start:end])
        stated = relation_tokens(sentence)
        if not stated:
            continue
        quoted: set[str] = set()
        evidence: list[str] = []
        for marker in markers:
            forms = relation_forms(by_id[marker].quote)
            quoted.update(forms)
            evidence.extend(forms.values())
        if not quoted:
            continue
        for code in sorted(stated - quoted):
            flags.append(
                RelationFlag(
                    sentence_index=record.index,
                    claim_ids=markers,
                    relation=code,
                    relation_label=RELATION_LABELS[code],
                    sentence=answer.text[start:end].strip(),
                    evidence=sorted(dict.fromkeys(evidence)),
                )
            )
    return flags


def relation_line(count: int) -> str:
    """The one sentence that says how many relations the quotes do not state."""
    if count == 1:
        return "One cited time span does not appear in the quoted evidence."
    return f"{count} cited time spans do not appear in the quoted evidence."


__all__ = [
    "RELATION_LABELS",
    "Relation",
    "RelationFlag",
    "find_relation_flags",
    "relation_forms",
    "relation_labels",
    "relation_line",
    "relation_tokens",
]
