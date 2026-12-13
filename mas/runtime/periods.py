"""Periods in claims and answers: which date does the quoted text actually state?

Phase 17's audit found the same shape in four real runs: a claim or a sentence
carried a date that the *quote* behind the claim did not contain. The date was
often correct because it appeared in the document's header or a table heading,
but a reader who checks the quote alone cannot see it. This module is the
deterministic check for that gap: it extracts the normalised periods from a
claim, from its quote and from the answer sentence, and reports the ones the
quoted evidence does not state.

It is deliberately a detector, not a rewriter. Deleting a period from a correct
sentence would invent a different fact; adding the source's header to a quote
would not be the quote the extractor chose. The honest move is to say which
claim's period the quote does not contain, and let the reader open the source.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

_MONTHS: Final[dict[str, int]] = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "sept": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}

_MONTH_PATTERN: Final = (
    r"(january|february|march|april|may|june|july|august|september|sept|october|"
    "november|december)"
)
_ISO_DATE: Final = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_US_DATE: Final = re.compile(
    rf"\b{_MONTH_PATTERN}\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.IGNORECASE
)
_DAY_MONTH_YEAR: Final = re.compile(
    rf"\b(\d{{1,2}})\s+{_MONTH_PATTERN}\s+(\d{{4}})\b", re.IGNORECASE
)
_MONTH_YEAR: Final = re.compile(
    rf"\b{_MONTH_PATTERN}\s+(\d{{4}})\b", re.IGNORECASE
)
_YEAR_MONTH: Final = re.compile(
    rf"\b(\d{{4}})\s+{_MONTH_PATTERN}\b", re.IGNORECASE
)
_QUARTER: Final = re.compile(r"\bQ([1-4])\s*[/ -]?\s*(\d{4})\b", re.IGNORECASE)
_QUARTER_REVERSE: Final = re.compile(r"\b([1-4])Q(\d{2}|\d{4})\b", re.IGNORECASE)
_QUARTER_WORD: Final = re.compile(
    r"\b(first|second|third|fourth)\s+quarter(?:\s+of)?\s+(?:fiscal\s+)?(\d{4})\b",
    re.IGNORECASE,
)
_YEAR: Final = re.compile(r"\b((?:19|20)\d{2})\b")
_TWO_DIGIT_YEAR: Final = 100
_CENTURY: Final = 2000
_YEAR_TOKEN_LEN: Final = 4
"""Length of the ``YYYY`` normalised form."""
_MONTH_TOKEN_LEN: Final = 7
"""Length of the ``YYYY-MM`` normalised form; a quarter is also seven, so the
suffix is checked as well."""

_QUARTER_ORDINALS: Final[dict[str, int]] = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
}

_CLAUSE_SPLIT: Final = re.compile(r";|\b(?:and|but|while|yet)\b", re.IGNORECASE)


class _Found:
    """One period token and the span it came from, so overlaps are dropped."""

    __slots__ = ("end", "start", "token")

    def __init__(self, start: int, end: int, token: str) -> None:
        self.start = start
        self.end = end
        self.token = token


def _add(found: list[_Found], start: int, end: int, token: str) -> None:
    for item in found:
        if not (end <= item.start or start >= item.end):
            return
    found.append(_Found(start, end, token))


def _month(name: str) -> int:
    return _MONTHS[name.casefold().rstrip(".")]


def _year(text: str) -> int:
    value = int(text)
    return _CENTURY + value if value < _TWO_DIGIT_YEAR else value


def period_tokens(text: str) -> set[str]:
    """The normalised periods a piece of text states.

    Full dates become ``YYYY-MM-DD``, month-year pairs ``YYYY-MM``, quarters
    ``YYYY-Qn`` and bare years ``YYYY``. The parser is small on purpose: it
    recognises the forms the sources actually use, and a form it does not know
    is absent rather than guessed.
    """
    found: list[_Found] = []
    for match in _ISO_DATE.finditer(text):
        _add(found, match.start(), match.end(), match.group(0))
    for match in _US_DATE.finditer(text):
        month = _month(match.group(1))
        day = int(match.group(2))
        year = int(match.group(3))
        _add(found, match.start(), match.end(), f"{year:04d}-{month:02d}-{day:02d}")
    for match in _DAY_MONTH_YEAR.finditer(text):
        day = int(match.group(1))
        month = _month(match.group(2))
        year = int(match.group(3))
        _add(found, match.start(), match.end(), f"{year:04d}-{month:02d}-{day:02d}")
    for match in _MONTH_YEAR.finditer(text):
        month = _month(match.group(1))
        year = int(match.group(2))
        _add(found, match.start(), match.end(), f"{year:04d}-{month:02d}")
    for match in _YEAR_MONTH.finditer(text):
        year = int(match.group(1))
        month = _month(match.group(2))
        _add(found, match.start(), match.end(), f"{year:04d}-{month:02d}")
    for match in _QUARTER.finditer(text):
        quarter = int(match.group(1))
        year = int(match.group(2))
        _add(found, match.start(), match.end(), f"{year:04d}-Q{quarter}")
    for match in _QUARTER_REVERSE.finditer(text):
        quarter = int(match.group(1))
        year = _year(match.group(2))
        _add(found, match.start(), match.end(), f"{year:04d}-Q{quarter}")
    for match in _QUARTER_WORD.finditer(text):
        quarter = _QUARTER_ORDINALS[match.group(1).casefold()]
        year = int(match.group(2))
        _add(found, match.start(), match.end(), f"{year:04d}-Q{quarter}")
    for match in _YEAR.finditer(text):
        _add(found, match.start(), match.end(), match.group(1))
    return {item.token for item in found}


def clause_spans(text: str) -> list[tuple[int, int]]:
    """Split a sentence at its coordinating conjunctions and semicolons.

    The span is the text between separators; a clause that only connects two
    cited clauses has no marker and is skipped by the caller. Keeping the
    separators out means a marker that follows "and" stays with the clause it
    supports.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _CLAUSE_SPLIT.finditer(text):
        if match.start() > start:
            spans.append((start, match.start()))
        start = match.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


_MONTH_NAMES: Final[dict[int, str]] = {
    value: name.capitalize() for name, value in _MONTHS.items() if name != "sept"
}
_MONTH_NAMES[9] = "September"


def period_label(token: str) -> str:
    """One normalised period in the words a person reads.

    ``2024-12-09`` becomes ``December 9, 2024``, ``2024-12`` becomes
    ``December 2024``, ``2024-Q2`` becomes ``Q2 2024`` and ``2024`` stays a
    year. An unknown shape is returned exactly as it is: a label is a display,
    never a new fact.
    """
    iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", token)
    if iso is not None:
        year, month_number, day = (int(part) for part in iso.groups())
        return f"{_MONTH_NAMES.get(month_number, month_number)} {day}, {year}"
    month = re.fullmatch(r"(\d{4})-(\d{2})", token)
    if month is not None:
        year, month_number = (int(part) for part in month.groups())
        return f"{_MONTH_NAMES.get(month_number, month_number)} {year}"
    quarter = re.fullmatch(r"(\d{4})-Q([1-4])", token)
    if quarter is not None:
        return f"Q{quarter.group(2)} {quarter.group(1)}"
    return token


def period_labels(tokens: tuple[str, ...] | list[str] | set[str]) -> str:
    """Several normalised periods as one comma-separated display string."""
    return ", ".join(period_label(token) for token in tokens)


def period_covered(token: str, quoted: set[str]) -> bool:
    """True when the quoted periods establish this one, at equal or finer grain.

    A claim that says ``2024`` is supported by a quote that says
    ``December 2024``; a claim that says ``December 2024`` is supported by a
    quote that says ``2024-12-09``. The reverse is not true: a year does not
    establish a month, and a month does not establish a day.
    """
    if token in quoted:
        return True
    if len(token) == _YEAR_TOKEN_LEN:
        return any(item.startswith(f"{token}-") for item in quoted)
    if len(token) == _MONTH_TOKEN_LEN and not token.endswith(("Q1", "Q2", "Q3", "Q4")):
        return any(item.startswith(f"{token}-") for item in quoted)
    return False


@dataclass(frozen=True, slots=True)
class ClaimPeriods:
    """What a claim's quote establishes and what its own words add.

    ``quoted`` are the periods the verbatim quote states; ``unquoted`` are the
    periods the claim's paraphrase states that the quote does not. The second
    list is the provenance gap phase 17 disclosed and phase 26 asks the writer
    to stop writing past: the writer may use the claim's content, but it must
    not present an unquoted date as the quote's.
    """

    quoted: tuple[str, ...] = ()
    unquoted: tuple[str, ...] = ()

    @property
    def quoted_label(self) -> str:
        return period_labels(self.quoted) if self.quoted else "none"

    @property
    def unquoted_label(self) -> str:
        return period_labels(self.unquoted) if self.unquoted else "none"

    @property
    def note(self) -> str:
        """The one fragment the writer's claim line carries."""
        parts = [f"quote period: {self.quoted_label}"]
        if self.unquoted:
            parts.append(f"text adds {self.unquoted_label}")
        return "; ".join(parts)


def claim_periods(text: str, quote: str) -> ClaimPeriods:
    """The quoted and unquoted periods of one claim, normalised."""
    quoted = period_tokens(quote)
    unquoted = tuple(
        sorted(token for token in period_tokens(text) if not period_covered(token, quoted))
    )
    return ClaimPeriods(quoted=tuple(sorted(quoted)), unquoted=unquoted)

