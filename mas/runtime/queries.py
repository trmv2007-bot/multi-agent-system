"""Deterministic query shaping: a question in, the shortest honest queries out.

Phase 18 proved a coupling the hard way. The planner is the only thing that
turns a question into keywords, and when it fails the run used to send the whole
question to the search engine. Every provider this system talks to answers a
long natural-language sentence with a challenge page; three of phase 18's live
failures and three of phase 17's audit runs were exactly that shape, while the
same engines served four- to six-word keyword queries seconds later.

This module is the filter that closes that hole. It never writes a query it did
not find in the question: it strips the question's interrogative lead, its
politeness and its stopwords, keeps the entities, numbers, years and quoted
phrases, drops the dates that are not the year in question, splits a comparison
into one query per operand, and caps every query at a measured word and
character budget.

**A filter, not a writer.** There is no synonym list, no operator, no entity
inference and no model here. A shaped query is a subsequence of the words the
person wrote (plus quotes the person already used), so a bad question can only
produce a bad query, never a wrong fact.

**The budget is measured.** The keyword queries that served in phase 18 were
four to six words and 30-36 characters; the three natural-language questions
that every provider challenged were eight to ten words and 46-56 characters.
Seven words and seventy characters sits between the two, and both limits are
tested at the boundary.

**Plan-aware.** :func:`shape_query` takes an optional ``plan_hint``: the query
the planner produced. A hint that fits is returned unchanged, because the
planner is a better query writer than a filter when it is working. A hint over
the budget returns the shaped fallback **first** and the hint after it, so the
run tries the query that gets answered before the one that gets challenged.
:func:`plan_queries` is the whole plan decision: it says which path produced the
queries (``planned``, ``shaped_after_plan_failure``, ``shaped_for_budget``) so
the run can record it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

MAX_QUERIES: Final = 3
"""A run never spends more than three chain passes on one question."""

MAX_QUERY_WORDS: Final = 7
MAX_QUERY_CHARS: Final = 70

_MIN_COMPARISON_QUERIES: Final = 2
_ACRONYM_MAX_CHARS: Final = 3
_OPERAND_MAX_WORDS: Final = 3
"""The measured ceiling for one query; see the module docstring for the evidence."""

PLANNED: Final = "planned"
SHAPED_AFTER_PLAN_FAILURE: Final = "shaped_after_plan_failure"
SHAPED_FOR_BUDGET: Final = "shaped_for_budget"

PlanPath = Literal["planned", "shaped_after_plan_failure", "shaped_for_budget"]
"""Which path produced a run's queries.

``planned`` is the model's own queries, all inside the budget. The two shaped
paths are not failures: they are the run choosing a shorter query over no query.
"""

_LEAD: Final = frozenset(
    {
        "what", "which", "who", "whom", "whose", "when", "where", "why", "how",
        "is", "was", "were", "are", "am", "do", "does", "did", "done",
        "has", "have", "had", "can", "could", "should", "would", "will", "shall",
        "may", "might", "must", "tell", "explain", "describe", "give", "list",
        "find", "show", "please", "kindly",
    }
)

_POLITE_PHRASES: Final = (
    ("could", "you", "please"),
    ("can", "you", "please"),
    ("would", "you", "please"),
    ("could", "you"),
    ("can", "you"),
    ("would", "you"),
    ("will", "you"),
    ("i", "would", "like", "to", "know"),
    ("i", "d", "like", "to", "know"),
    ("i", "want", "to", "know"),
    ("i", "need", "to", "know"),
    ("i", "am", "trying", "to"),
    ("i", "m", "trying", "to"),
    ("what", "do", "you", "know", "about"),
    ("do", "you", "know"),
    ("help", "me", "find"),
    ("tell", "me"),
    ("give", "me"),
    ("please",),
    ("kindly",),
)

_STOPWORDS: Final = frozenset(
    {
        "a", "an", "the", "of", "in", "on", "at", "to", "for", "from", "by",
        "with", "about", "into", "over", "under", "between", "during", "per",
        "via", "and", "or", "but", "nor", "so", "yet",
        "is", "are", "was", "were", "be", "been", "being", "am", "do", "does",
        "did", "done", "has", "have", "had", "having", "can", "could",
        "should", "would", "will", "shall", "may", "might", "must",
        "this", "that", "these", "those", "it", "its", "they", "them", "their",
        "there", "here", "which", "who", "whom", "whose", "what", "when",
        "where", "why", "how", "than", "then", "as", "also", "just", "very",
        "really", "actually", "currently", "current", "tell", "me", "please",
        "kindly", "know", "wondering", "wonder", "trying", "find", "show",
        "give", "explain", "describe", "list", "i", "we", "you", "your", "our",
        "my", "s", "t", "d", "m",
    }
)

_COMPARE_WORDS: Final = frozenset(
    {"compare", "compares", "compared", "comparing", "vs", "versus", "difference"}
)

_MONTHS: Final = frozenset(
    {
        "january", "february", "march", "april", "may", "june", "july",
        "august", "september", "october", "november", "december",
        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct",
        "nov", "dec",
    }
)

_QUARTERS: Final = frozenset(
    {"q1", "q2", "q3", "q4", "quarter", "quarters", "quarterly", "h1", "h2", "half"}
)

_ORDINALS: Final = frozenset(
    {
        "first", "second", "third", "fourth", "fifth", "sixth", "seventh",
        "eighth", "ninth", "tenth", "eleventh", "twelfth",
    }
)

_QUOTED: Final = re.compile(r'"([^"]{1,})"|“([^”]{1,})”')
_YEAR: Final = re.compile(r"^(?:19|20)\d{2}$")
_DAY: Final = re.compile(r"^\d{1,2}(?:st|nd|rd|th)?$", re.IGNORECASE)
_TRIM: Final = ".,;:!?()[]{}\"\u201c\u201d'\u2019\u00ab\u00bb\u2026"


def shape_query(
    question: str,
    plan_hint: str | None = None,
    *,
    keep: Iterable[str] = (),
) -> list[str]:
    """The one to three queries a question may be searched with.

    Without a hint the question is filtered down to its own content words. With
    a hint (the planner's query) a hint inside the budget is returned as it is;
    a hint over the budget returns the shaped fallback first and the hint after
    it, because the budget exists to make the first attempt succeed.

    ``keep`` names words the filter must not drop while any other word can go:
    the metric and the period of a claim's signature, which are what the query
    is about. A budget cut takes them last, because a query that keeps a
    descriptive word and loses the measure is a query for a different fact.

    The result is always a subsequence of the question's own words, and never
    more than :data:`MAX_QUERIES` entries.
    """
    protected = _protected(keep)
    if plan_hint is not None:
        hint = " ".join(plan_hint.split())
        if hint and fits_budget(hint):
            return [hint]
        shaped = _shape(question, protected)
        if not hint:
            return shaped
        if not shaped:
            return [hint]
        return _dedupe([*shaped, hint])[:MAX_QUERIES]
    return _shape(question, protected)


def _protected(keep: Iterable[str]) -> frozenset[str]:
    """The words a budget cut leaves for last, case-folded for comparison."""
    words: set[str] = set()
    for item in keep:
        words.update(word.casefold() for word in str(item).split())
    return frozenset(words)


def fits_budget(query: str) -> bool:
    """Whether one query is inside the measured word and character budget."""
    words = query.split()
    return _word_count(words) <= MAX_QUERY_WORDS and len(" ".join(words)) <= MAX_QUERY_CHARS


def plan_queries(question: str, planned: Sequence[object]) -> tuple[list[str], PlanPath]:
    """The queries to try, and which path produced them.

    The planner's own queries are used unchanged when they exist and fit. An
    empty answer is the same as a failed planner. A query over the budget makes
    the whole plan a shaped plan: the shaped fallback goes first, the planner's
    queries follow it in their own order, and the three-query cap still holds.
    """
    cleaned: list[str] = []
    for item in planned:
        if not isinstance(item, str):
            continue
        query = " ".join(item.split())
        if query and query not in cleaned:
            cleaned.append(query)
        if len(cleaned) >= MAX_QUERIES:
            break
    if not cleaned:
        return _shape(question), SHAPED_AFTER_PLAN_FAILURE
    if all(fits_budget(query) for query in cleaned):
        return cleaned, PLANNED
    shaped = _shape(question)
    if not shaped:
        return cleaned, PLANNED
    return _dedupe([*shaped, *cleaned])[:MAX_QUERIES], SHAPED_FOR_BUDGET


# ---------------------------------------------------------------------------
# The filter
# ---------------------------------------------------------------------------


def _shape(question: str, keep: frozenset[str] = frozenset()) -> list[str]:
    """Filter ``question`` into one or two queries, or ``[]`` for no question."""
    if not question.strip():
        return []
    phrases, rest = _quoted_phrases(question)
    tokens = _strip_lead(_tokens(rest))
    comparison = _split_comparison(tokens) if tokens else None
    if comparison is not None:
        left, right, shared = comparison
        queries = _comparison_queries(left, right, shared, phrases, keep)
        if len(queries) >= _MIN_COMPARISON_QUERIES:
            return queries[:MAX_QUERIES]
    words = [*_quoted_tokens(phrases), *_contents(tokens)]
    if not words:
        return [_fallback(question, keep)]
    return [_fit(words, keep)]


def _tokens(text: str) -> list[str]:
    """Whitespace tokens with edge punctuation removed, internal punctuation kept."""
    tokens: list[str] = []
    for raw in text.split():
        cleaned = raw.strip(_TRIM)
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _quoted_phrases(text: str) -> tuple[list[str], str]:
    """The phrases the person quoted, and the question with them taken out."""
    phrases: list[str] = []

    def take(match: re.Match[str]) -> str:
        phrase = " ".join((match.group(1) or match.group(2) or "").split())
        if phrase:
            phrases.append(phrase)
        return " "

    return phrases, _QUOTED.sub(take, text)


def _quoted_tokens(phrases: Iterable[str]) -> list[str]:
    return [f'"{phrase}"' for phrase in phrases]


def _strip_lead(tokens: list[str]) -> list[str]:
    """Drop politeness and the interrogative lead, one phrase or word at a time."""
    remaining = list(tokens)
    changed = True
    while changed and remaining:
        changed = False
        for phrase in _POLITE_PHRASES:
            size = len(phrase)
            if tuple(word.lower() for word in remaining[:size]) == phrase:
                del remaining[:size]
                changed = True
                break
        if changed:
            continue
        first = remaining[0].lower()
        if first in _LEAD or (first in _STOPWORDS and not _keep_acronym(remaining[0])):
            del remaining[0]
            changed = True
    return remaining


def _keep_acronym(token: str) -> bool:
    """``US`` is a country, ``us`` is a pronoun: an all-caps short token survives."""
    return token.isupper() and len(token) <= _ACRONYM_MAX_CHARS


def _is_year(token: str) -> bool:
    return bool(_YEAR.match(token))


def _month_at(tokens: Sequence[str], index: int) -> bool:
    return tokens[index].lower() in _MONTHS


def _adjacent_to_year(tokens: Sequence[str], index: int) -> bool:
    before = index > 0 and _is_year(tokens[index - 1])
    after = index + 1 < len(tokens) and _is_year(tokens[index + 1])
    return before or after


def _adjacent_month(tokens: Sequence[str], index: int) -> bool:
    before = index > 0 and _month_at(tokens, index - 1)
    after = index + 1 < len(tokens) and _month_at(tokens, index + 1)
    return before or after


def _is_other_date(tokens: Sequence[str], index: int) -> bool:
    """A day number, an ordinal, or a date word that is not the year in question."""
    token = tokens[index]
    word = token.lower()
    if word in _QUARTERS:
        return True
    if _month_at(tokens, index) and not _adjacent_to_year(tokens, index):
        return True
    if word in _ORDINALS and index + 1 < len(tokens) and tokens[index + 1].lower() in _QUARTERS:
        return True
    return bool(_DAY.match(token)) and _adjacent_month(tokens, index)


def _contents(tokens: Sequence[str]) -> list[str]:
    """The content words: dates trimmed to the year, stops and filler dropped."""
    words: list[str] = []
    for index, token in enumerate(tokens):
        word = token.lower()
        if not token or word in _COMPARE_WORDS:
            continue
        if _is_other_date(tokens, index):
            continue
        if word in _STOPWORDS and not _keep_acronym(token):
            continue
        words.append(token)
    return _dedupe(words)


def _dedupe(words: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    kept: list[str] = []
    for word in words:
        key = word.lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(word)
    return kept


def _word_count(words: Sequence[str]) -> int:
    return sum(len(word.split()) for word in words)


def _weight(token: str) -> int:
    """How much a word is worth keeping when the budget forces a cut.

    A quoted phrase or a number is the last thing to go, a proper noun or an
    acronym next, and an ordinary content word first. The order is measured on
    phase 18's questions: cutting from the end alone turned "Federal Open Market
    Committee" into "Open", which is a fragment no engine can use.
    """
    if token.startswith('"') or any(character.isdigit() for character in token):
        return 3
    if token[:1].isupper() or token.isupper() or _possessive(token):
        return 2
    return 1


def _fit(words: Sequence[str], keep: frozenset[str] = frozenset()) -> str:
    """Cap one query at the budget, dropping the least load-bearing word first.

    ``keep`` words are taken last: while any other word is left, a kept one is
    not a candidate. When only kept words remain the budget still wins, because
    an over-long query is challenged by every provider and is worth less than a
    short one that keeps the measure.
    """
    kept = list(words)
    while kept and (_word_count(kept) > MAX_QUERY_WORDS or len(" ".join(kept)) > MAX_QUERY_CHARS):
        optional = [index for index, word in enumerate(kept) if word.casefold() not in keep]
        index = _cut_index(kept, optional or list(range(len(kept))))
        del kept[index]
    text = " ".join(kept)
    if len(text) > MAX_QUERY_CHARS:
        cut = text[:MAX_QUERY_CHARS]
        text = cut.rsplit(" ", 1)[0] if " " in cut else cut
    return text


def _cut_index(words: Sequence[str], candidates: Sequence[int]) -> int:
    """The last of the least load-bearing candidates: the shaper's one cut rule."""
    weights = [_weight(words[index]) for index in candidates]
    lowest = min(weights)
    return candidates[len(candidates) - 1 - weights[::-1].index(lowest)]


def _optional_cut(words: Sequence[str], keep: frozenset[str]) -> int | None:
    """The least load-bearing word a cut may take, or ``None`` when all are kept."""
    optional = [index for index, word in enumerate(words) if word.casefold() not in keep]
    return None if not optional else _cut_index(words, optional)


def head_words(text: str, count: int = 2) -> tuple[str, ...]:
    """The first content words of a phrase: what the phrase is about.

    A claim's subject phrase is a head noun phrase followed by the words that
    qualify it ("Battery electric vehicle sales of the US light-duty vehicle
    market"): the head is what a budget cut must keep, and the qualifiers are
    what it may take. This is the shaper's own tokenizer, so "content" means
    what it means everywhere else in this module.
    """
    return tuple(_contents(_strip_lead(_tokens(text)))[: max(0, count)])


@dataclass(frozen=True)
class QueryPair:
    """A base query and the variant that asks for a disagreement.

    Both fit the budget. ``shaped`` says the base is not the text it was built
    from; ``suffix_dropped`` says the suffix could not be kept, which is the one
    outcome a reader has to see, because the pass lost its ability to ask for
    the other side of a figure.
    """

    base: str
    adversarial: str = ""
    suffix: str = ""
    shaped: bool = False
    suffix_dropped: bool = False

    def queries(self) -> list[str]:
        """The queries to send, the base first."""
        return [query for query in (self.base, self.adversarial) if query]


def shape_pair(
    text: str, suffix: str, *, keep: Sequence[str] = ()
) -> QueryPair:
    """A base query and a suffixed variant that both fit the budget.

    The base is ``text`` filtered to the budget with ``keep`` words taken last.
    The adversarial variant is the same construction over ``text`` plus the
    suffix, with the suffix kept as well: the budget cut then falls on the
    descriptive words rather than on the measure or on the question the suffix
    asks. Both are shaped by the same filter, so neither can be over budget.

    A suffix that the filter would have to drop — no room for it once the
    protected words are kept, a comparison split that puts it in neither query,
    or a candidate identical to the base — is dropped, and ``suffix_dropped``
    records it. Keeping the suffix is what the variant is for; a base word is
    what pays for it, never the metric, the period or the subject's head.
    """
    text = " ".join(text.split())
    suffix = " ".join(suffix.split())
    base = shape_query(text, keep=keep)
    query = base[0] if base else ""
    shaped = bool(query) and query != text
    if not query:
        return QueryPair(base="", suffix=suffix, suffix_dropped=bool(suffix))
    if not suffix:
        return QueryPair(base=query, shaped=shaped)
    protected = [*keep, *suffix.split()]
    candidates = shape_query(f"{text} {suffix}", keep=protected)
    candidate = candidates[0] if candidates else ""
    if (
        not candidate
        or candidate.casefold() == query.casefold()
        or suffix.casefold() not in candidate.casefold()
    ):
        return QueryPair(base=query, suffix=suffix, shaped=shaped, suffix_dropped=True)
    return QueryPair(base=query, adversarial=candidate, suffix=suffix, shaped=shaped)


def _fallback(question: str, keep: frozenset[str] = frozenset()) -> str:
    """The question itself, trimmed and capped: the only query a blank filter can make."""
    tokens = _tokens(question)
    if not tokens:
        return " ".join(question.split())
    return _fit(tokens, keep)


# ---------------------------------------------------------------------------
# Comparison questions
# ---------------------------------------------------------------------------


def _possessive(token: str) -> bool:
    return token.lower().endswith(("'s", "\u2019s"))


def _without_possessive(token: str) -> str:
    return token[:-2] if _possessive(token) else token


Split = tuple[list[str], list[str], list[str]]
ComparisonFinder = Callable[[Sequence[str]], "Split | None"]
"""Two operands and the words both queries should carry."""

_COMPARISON_VERBS: Final = frozenset({"compare", "compares", "compared", "comparing"})


def _split_comparison(tokens: Sequence[str]) -> Split | None:
    """Split a comparison into its two operands and the words they share."""
    for finder in _COMPARISON_FINDERS:
        split = finder(tokens)
        if split is not None:
            return split
    return None


def _possessive_pair(tokens: Sequence[str]) -> Split | None:
    """``A's and B's <shared>``: the two subjects are the operands."""
    lower = [token.lower() for token in tokens]
    for index in range(len(tokens) - 2):
        if (
            _possessive(tokens[index])
            and lower[index + 1] == "and"
            and _possessive(tokens[index + 2])
        ):
            return (
                [_without_possessive(tokens[index])],
                [_without_possessive(tokens[index + 2])],
                list(tokens[index + 3 :]),
            )
    return None


def _vs_split(tokens: Sequence[str]) -> Split | None:
    for index, token in enumerate(tokens):
        if token.lower() in {"vs", "versus"}:
            return _operands(list(tokens[:index]), list(tokens[index + 1 :]))
    return None


def _leading_compare(tokens: Sequence[str]) -> Split | None:
    """``Compare X with Y``: the verb leads, so the preposition splits the rest."""
    if not tokens or tokens[0].lower() not in _COMPARISON_VERBS:
        return None
    rest = list(tokens[1:])
    for place, token in enumerate(rest):
        if token.lower() in {"to", "with", "against", "and"}:
            return _operands(rest[:place], rest[place + 1 :])
    return None


def _compare_to(tokens: Sequence[str]) -> Split | None:
    """``X compare(s|d) to|with Y``: the marker splits the two operands."""
    for index, token in enumerate(tokens[:-1]):
        if token.lower() in _COMPARISON_VERBS and tokens[index + 1].lower() in {
            "to",
            "with",
            "against",
        }:
            return _operands(list(tokens[:index]), list(tokens[index + 2 :]))
    return None


def _difference_between(tokens: Sequence[str]) -> Split | None:
    for index, token in enumerate(tokens[:-1]):
        if token.lower() == "difference" and tokens[index + 1].lower() == "between":
            return _and_split(tokens[index + 2 :])
    return None


def _and_split(tokens: Sequence[str]) -> Split | None:
    at = next((place for place, token in enumerate(tokens) if token.lower() == "and"), None)
    if at is None:
        return None
    return _operands(list(tokens[:at]), list(tokens[at + 1 :]))


def _and_compare(tokens: Sequence[str]) -> Split | None:
    """``X and Y compare``: the conjunction splits, the tail belongs to both."""
    compare_at = next(
        (index for index, token in enumerate(tokens) if token.lower() in _COMPARISON_VERBS),
        None,
    )
    if compare_at is None:
        return None
    split = _and_split(tokens[:compare_at])
    if split is None:
        return None
    left, right, shared = split
    return left, right, _dedupe([*shared, *_contents(tokens[compare_at + 1 :])])


_COMPARISON_FINDERS: Final[tuple[ComparisonFinder, ...]] = (
    _possessive_pair,
    _vs_split,
    _leading_compare,
    _compare_to,
    _difference_between,
    _and_compare,
)


def _proper(token: str) -> bool:
    """A capitalised or all-caps word: the shaper's only named-entity signal."""
    return token[:1].isupper() or token.isupper() or _possessive(token)


def _operand_span(words: Sequence[str]) -> int:
    """How many leading words name the operand, as opposed to describe it.

    A proper-noun run ("United States", "Federal Reserve") is the operand; the
    rest is context that applies to both sides of a comparison. One word is
    always the operand, so a lowercase subject still splits.
    """
    span = 0
    while span < len(words) and span < _OPERAND_MAX_WORDS and _proper(words[span]):
        span += 1
    return max(1, span) if len(words) > 1 else len(words)


def _operands(left: list[str], right: list[str]) -> tuple[list[str], list[str], list[str]] | None:
    """Two sides of a marker; a bare operand inherits the other side's context."""
    left_words = _contents(left)
    right_words = _contents(right)
    if not left_words or not right_words:
        return None
    left_context = left_words[_operand_span(left_words) :]
    right_context = right_words[_operand_span(right_words) :]
    left_bare = len([word for word in left_words if not _is_year(word)]) <= 1
    right_bare = len([word for word in right_words if not _is_year(word)]) <= 1
    shared: list[str] = []
    if left_bare and not right_bare:
        shared = right_context
    elif right_bare and not left_bare:
        shared = left_context
    years = [word for word in (*left_context, *right_context) if _is_year(word)]
    return left_words, right_words, _dedupe([*shared, *years])


def _comparison_queries(
    left: Sequence[str],
    right: Sequence[str],
    shared: Sequence[str],
    phrases: Sequence[str],
    keep: frozenset[str] = frozenset(),
) -> list[str]:
    """One query per operand, each with the shared words and the quoted phrases."""
    quoted = _quoted_tokens(phrases)
    queries: list[str] = []
    for operand in (left, right):
        words = _dedupe([*quoted, *operand, *_contents(shared)])
        if not words:
            return []
        queries.append(_fit(words, keep))
    if len({query.lower() for query in queries}) < _MIN_COMPARISON_QUERIES:
        return []
    return queries


__all__ = [
    "MAX_QUERIES",
    "MAX_QUERY_CHARS",
    "MAX_QUERY_WORDS",
    "PLANNED",
    "SHAPED_AFTER_PLAN_FAILURE",
    "SHAPED_FOR_BUDGET",
    "PlanPath",
    "QueryPair",
    "Split",
    "fits_budget",
    "head_words",
    "plan_queries",
    "shape_pair",
    "shape_query",
]
