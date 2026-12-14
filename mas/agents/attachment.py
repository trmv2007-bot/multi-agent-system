"""Attach a claim to the document that asserts it, not one that repeats it.

Round 4's Q1 asked for the federal funds target range the FOMC set in December
2024. The run captured the Implementation Note, whose directive repeats the
resulting range, and extracted the claim from it; the minutes page, captured in
the same run, states the decision itself. Both were evidence; the citation chose
the derivative.

This module is the evidence-based tie-break. A claim whose quote only *implements*
a decision is compared with every sentence in every captured document. A
candidate sentence must (a) state every non-period numeral the claim states,
(b) carry a decision verb and no implementation context, and (c) share at least
one adjacent pair of the claim's own content terms. Candidates are then ranked by
how many of the claim's own terms and adjacent term pairs they contain. A source
that merely repeats the resulting numbers never wins, because it either fails the
decision-verb test or states a different set of numerals.

The rule is deterministic and makes no model call. It is a *choice between
captured documents*, never a new fact: the replacement quote is a verbatim
sentence from a snapshot the run already holds, and its offset is proved by the
same :func:`~mas.ledger.verify.find_quote` the extractor uses.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Final

from mas.agents.writer import Act, implementation_context, quote_act, sentence_spans
from mas.ledger.models import SnapshotText
from mas.ledger.verify import find_quote
from mas.runtime.quantities import missing_numerals, quantity_records

MIN_OBJECT_TERMS: Final = 2
"""How many of the claim's own content terms a candidate must share."""

_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "about",
        "after",
        "again",
        "against",
        "also",
        "among",
        "and",
        "another",
        "are",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "can",
        "could",
        "did",
        "does",
        "each",
        "for",
        "from",
        "had",
        "has",
        "have",
        "having",
        "her",
        "here",
        "hers",
        "him",
        "his",
        "how",
        "into",
        "its",
        "itself",
        "more",
        "most",
        "not",
        "now",
        "off",
        "once",
        "only",
        "other",
        "our",
        "ours",
        "out",
        "over",
        "own",
        "per",
        "said",
        "same",
        "she",
        "should",
        "since",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "theirs",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "too",
        "under",
        "until",
        "very",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

_WORD_RE: Final = re.compile(r"[A-Za-z][A-Za-z-]{2,}")

_DECISION_CORE_RE: Final = re.compile(
    r"\b(?:decided|decides|decision|set|sets|cut|cuts|raised|raises|lowered|lowers|"
    r"held|holds|kept)\b",
    re.IGNORECASE,
)
"""The verbs that make the decision itself. Weaker verbs (announced, voted,
approved, agreed) are a decision too, but a sentence that uses one of these is
the better attachment when both assert the claim."""


@dataclass(frozen=True, slots=True)
class Attachment:
    """One candidate sentence that asserts the claim, with its evidence."""

    source_id: str
    sha256: str
    quote: str
    offset: int
    score: int
    """How much of the claim's own wording this sentence carries."""
    shared_terms: tuple[str, ...]

    @property
    def act(self) -> Act:
        return quote_act(self.quote)


def object_terms(text: str) -> list[str]:
    """The claim's own content words, in reading order, stopwords removed."""
    return [word.casefold() for word in _WORD_RE.findall(text) if word.casefold() not in _STOPWORDS]


def _phrases(terms: Sequence[str]) -> set[tuple[str, str]]:
    return set(pairwise(terms))


def rank_attachments(  # noqa: C901 - one branch per candidate gate
    text: str, quote: str, snapshots: Sequence[SnapshotText]
) -> list[Attachment]:
    """Every captured sentence that asserts the claim better than a directive.

    Only a claim currently attached to an implementation directive is a
    candidate for reattachment: a decision quote is already the document that
    made the decision, and a quote with neither act is not a derivative.
    """
    if quote_act(quote) != "implementation":
        return []
    terms = object_terms(text)
    if not terms:
        return []
    required = set(terms)
    phrases = _phrases(terms)
    ranked: list[Attachment] = []
    for position, snapshot in enumerate(snapshots):
        if not snapshot.text.strip():
            continue
        for start, end in sentence_spans(snapshot.text):
            sentence = snapshot.text[start:end].strip()
            if not sentence:
                continue
            if quote_act(sentence) != "decision" or implementation_context(sentence):
                continue
            values = {quantity.value for quantity in quantity_records(sentence, skip_periods=True)}
            if missing_numerals(text, values):
                continue
            found = object_terms(sentence)
            found_set = set(found)
            shared = required & found_set
            shared_phrases = phrases & _phrases(found)
            if len(shared) < MIN_OBJECT_TERMS and not shared_phrases:
                continue
            match = find_quote(snapshot.text, sentence)
            if match is None:
                continue
            score = (
                len(shared)
                + 2 * len(shared_phrases)
                + (2 if _DECISION_CORE_RE.search(sentence) else 1)
            )
            ranked.append(
                Attachment(
                    source_id=snapshot.source_id,
                    sha256=snapshot.sha256,
                    quote=match.text,
                    offset=match.offset,
                    score=score,
                    shared_terms=tuple(sorted(shared)),
                )
            )
    ranked.sort(key=lambda item: (-item.score, item.source_id, item.offset))
    return ranked


def prefer_attachment(
    text: str, quote: str, snapshots: Sequence[SnapshotText]
) -> Attachment | None:
    """The best captured sentence that asserts the claim, or ``None``."""
    ranked = rank_attachments(text, quote, snapshots)
    return ranked[0] if ranked else None


__all__ = [
    "MIN_OBJECT_TERMS",
    "Attachment",
    "object_terms",
    "prefer_attachment",
    "rank_attachments",
]
