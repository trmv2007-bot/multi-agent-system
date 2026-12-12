"""Figures in an answer, and whether the evidence behind the sentence states them.

Phase 21's audit found the one defect no earlier check could see: the writer
turned ``internal variability changed it by -2°C to 0.2°C`` into ``-0.2°C to
0.2°C``. The corrected number is the value the IPCC reports, so the sentence
reads better than its source — and that is exactly the problem. The citation no
longer supports the figure, and nothing in the run said so.

This module is the deterministic check for that class, the sibling of
:mod:`mas.runtime.periods`: it extracts the quantities from a sentence and from
the claims the sentence cites, and a quantity the evidence does not state is
reported. Phase 22 makes the check strict enough to repair against: every
numeral in a cited sentence is compared, not only the ones that carry a unit.

**What is a numeral.** A number with an optional currency symbol, sign,
magnitude word or unit: ``4.4%``, ``€20 million``, ``-2°C``, ``2 degrees
Celsius``, ``1,000`` and ``7,1`` are all numerals. Dates are not: a four-digit
year, ``Q1``, ``2Q24``, ``2024-12-09``, ``28 September 2024`` and a time are
period tokens, and :mod:`mas.runtime.periods` owns them. A numeral glued to a
word (``Q1``, ``GPT-4``, ``4K``) is part of a name, and ``5-year`` is a period
shape; neither is a figure the answer states.

**Normalisation.** Separators are resolved before comparison: ``1,000`` and
``1000`` are the same number, ``7,1`` is a decimal comma, ``1.234,56`` and
``1,234.56`` are the same value, every dash is a minus sign when the character
before it is not a digit, and a magnitude word multiplies the number. Unit
spelling does not matter because the value is compared, not the display:
``7.1%`` and ``7.1 percent`` are the same quantity, as are ``2°C`` and
``2 °C``.

**Two readers, two strictness levels.** :func:`quantity_tokens` is the raw
extractor: it reads every numeral, including years, and it is what the evidence
side uses. :func:`missing_numerals` is the sentence-side comparison: it skips
period tokens, reads a bare count, and reports every value the evidence does not
state. :func:`missing_quantities` keeps phase 21's unit-bearing reader for
callers that want the narrower question.

The check says the quote does not state the figure. It never says the figure is
wrong: the writer may have corrected a source's typo, and phase 22's repair pass
is where that correction is made explicit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

_MARKER: Final = re.compile(r"\[c_[0-9A-HJKMNP-TV-Z]{26}\]")
"""Citation markers are not evidence: their ids contain digits."""

_DASHES: Final = "\u2010\u2011\u2012\u2013\u2014\u2212-"
"""Hyphen, non-breaking hyphen, figure dash, en dash, em dash, minus sign."""

_DASH_CLASS: Final = "-\u2010\u2011\u2012\u2013\u2014\u2212"
"""The same characters for a regex class; the ASCII hyphen leads, where it is literal."""

_UNIT: Final = (
    r"(?:%|percent\b|per\s+cent\b|degrees?\b|celsius\b|fahrenheit\b|kelvin\b|"
    r"\u00b0\s*c\b|\u00b0\s*f\b|dollars?\b|euros?\b|usd\b|eur\b|gbp\b|"
    r"pounds?\b|sterling\b)"
)

_QUANTITY: Final = re.compile(
    r"(?P<currency>[$€£])?"
    r"(?P<dash>[" + _DASH_CLASS + r"]?)"
    r"(?P<num>\d(?:[\d.,]*\d)?(?:[eE][+-]?\d+)?)"
    r"(?:\s*(?:-\s*)?(?P<mag>thousand|million|billion|trillion|bn|mn|tn|k)\b)?"
    r"(?P<unit>\s*" + _UNIT + r")?",
    re.IGNORECASE,
)

_MAGNITUDES: Final[dict[str, float]] = {
    "thousand": 1_000,
    "k": 1_000,
    "million": 1_000_000,
    "mn": 1_000_000,
    "billion": 1_000_000_000,
    "bn": 1_000_000_000,
    "trillion": 1_000_000_000_000,
    "tn": 1_000_000_000_000,
}

_MONTH = (
    r"(?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|"
    r"Nov|Dec)"
)

_PERIOD_RES: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"\bQ[1-4]\b", re.IGNORECASE),
    re.compile(r"\b[1-4]Q\d{2}\b", re.IGNORECASE),
    re.compile(r"\b(?:1[5-9]\d{2}|2[01]\d{2})\b"),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b"),
    re.compile(r"\b\d{1,2}:\d{2}\b"),
    re.compile(rf"\b{_MONTH}\s+\d{{1,2}}(?:,\s*\d{{4}})?\b", re.IGNORECASE),
    re.compile(rf"\b\d{{1,2}}\s+{_MONTH}(?:\s+\d{{4}})?\b", re.IGNORECASE),
)
"""Shapes the period check owns, in the spelling real pages use."""

_SIGN_BEFORE_CURRENCY: Final = re.compile(
    r"([" + _DASH_CLASS + r"])\s*([$€£])\s*"
)
"""``-$20`` is negative; move the sign after the symbol before parsing."""

_MIN_NONZERO: Final = 1e-9
_SIGNIFICANT_DIGITS: Final = 12
"""Enough to keep a ratio distinct; twelve digits collapse float noise."""

_MAX_EVIDENCE_VALUES: Final = 8
"""How many quoted figures a report names for one missing value."""

_GROUP_DIGITS: Final = 3
"""Digits in one thousands group."""

_DECIMAL_PART_DIGITS: Final = 2
_TWO_PARTS: Final = 2
"""A comma followed by one or two digits is a decimal comma, not a group."""


@dataclass(frozen=True)
class Quantity:
    """One numeral read from text, with the value and the words that wrote it."""

    value: float
    display: str
    has_unit: bool
    start: int
    end: int


def _normalise(value: float) -> float:
    """One float shape for comparison, so 4.03e12 and 4.03e12 do not differ."""
    return float(format(value, f".{_SIGNIFICANT_DIGITS}g"))


def _number_of(raw: str) -> float | None:
    """Read one number whose separators may be English, European or Indian.

    ``1,000`` is a thousand, ``7,1`` is seven point one, ``1.234,56`` is a
    thousand two hundred and thirty-four point five six. A comma followed by
    three digits in a grouped number is a thousands separator; a single comma
    followed by one or two digits is a decimal comma.
    """
    text = raw.strip().rstrip(".,")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        grouped = len(parts) > 1 and all(
            len(part) == _GROUP_DIGITS and part.isdigit() for part in parts[1:]
        )
        if grouped and 1 <= len(parts[0]) <= _GROUP_DIGITS:
            text = "".join(parts)
        elif len(parts) == _TWO_PARTS and 1 <= len(parts[1]) <= _DECIMAL_PART_DIGITS:
            text = ".".join(parts)
        else:
            text = "".join(parts)
    elif text.count(".") > 1:
        parts = text.split(".")
        if all(len(part) == _GROUP_DIGITS and part.isdigit() for part in parts[1:]):
            text = "".join(parts)
    try:
        return float(text)
    except ValueError:  # pragma: no cover - the pattern admits only numbers
        return None


def _period_spans(body: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pattern in _PERIOD_RES:
        spans.extend(match.span() for match in pattern.finditer(body))
    return spans


def _overlaps(span: tuple[int, int], spans: list[tuple[int, int]]) -> bool:
    start, end = span
    return any(start < other_end and other_start < end for other_start, other_end in spans)


def quantity_records(  # noqa: C901 - the reader has one branch per shape it must refuse
    text: str, *, skip_periods: bool = False
) -> list[Quantity]:
    """Every numeral in ``text``, in reading order.

    With ``skip_periods`` the date and quarter shapes are left to the period
    check, and a numeral glued to a word (``Q1``, ``GPT-4``, ``4K``) or shaping a
    period (``5-year``) is not read as a figure. The default is the permissive
    evidence reader: a source may write a number in any shape, and a permissive
    evidence side can only miss a defect, never invent one.
    """
    body = _SIGN_BEFORE_CURRENCY.sub(r"\2\1", _MARKER.sub(" ", text))
    periods = _period_spans(body) if skip_periods else []
    records: list[Quantity] = []
    for match in _QUANTITY.finditer(body):
        start, end = match.span()
        if skip_periods and _overlaps((start, end), periods):
            continue
        if skip_periods:
            before = body[start - 1] if start else ""
            after = body[end] if end < len(body) else ""
            if before.isalnum() or before == "_" or after.isalnum() or after == "_":
                continue
            if after == "-" and end + 1 < len(body) and body[end + 1].isalpha():
                continue
            if (
                start > 1
                and body[start - 1] in _DASHES
                and body[start - 2].isalnum()
            ):
                continue
        value = _number_of(match.group("num"))
        if value is None:  # pragma: no cover - the pattern admits only numbers
            continue
        dash = match.group("dash")
        if dash:
            dash_at = match.start("dash")
            before_dash = body[dash_at - 1] if dash_at > 0 else ""
            if not before_dash.isdigit():
                value = -value
        magnitude = (match.group("mag") or "").casefold()
        if magnitude:
            value *= _MAGNITUDES[magnitude]
        display = "".join(
            part
            for part in (
                dash or "",
                match.group("num"),
                f" {match.group('mag')}" if match.group("mag") else "",
                match.group("unit") or "",
            )
            if part
        ).strip()
        records.append(
            Quantity(
                value=_normalise(value),
                display=display,
                has_unit=bool(match.group("currency") or magnitude or match.group("unit")),
                start=start,
                end=end,
            )
        )
    return records


def quantity_tokens(text: str, *, require_unit: bool = False) -> dict[float, str]:
    """The quantities a piece of text states, normalised value to written form.

    The value is the number with its magnitude applied and its sign resolved;
    ``-0.2`` and ``-0.2°C`` are the same key. The written form is kept so a
    report can quote what the answer actually said. When two forms normalise to
    one value the first is kept, because the first is the one the reader meets.
    """
    found: dict[float, str] = {}
    for quantity in quantity_records(text):
        if require_unit and not quantity.has_unit:
            continue
        found.setdefault(quantity.value, quantity.display)
    return found


def quantities_stated(text: str) -> set[float]:
    """The normalised values a piece of evidence text states, units or not."""
    return set(quantity_tokens(text))


def missing_quantities(sentence: str, evidence: set[float]) -> dict[float, str]:
    """The sentence's unit-bearing figures that ``evidence`` does not state.

    Zero is exempt: it is the one value every page mentions, and a zero that is
    not in the quote says nothing about the quote. Phase 22's repair pass uses
    :func:`missing_numerals` instead, which reads every numeral.
    """
    missing: dict[float, str] = {}
    for value, display in quantity_tokens(sentence, require_unit=True).items():
        if abs(value) < _MIN_NONZERO or value in evidence:
            continue
        missing[value] = display
    return missing


def missing_numerals(sentence: str, evidence: set[float]) -> dict[float, str]:
    """The sentence's figures that ``evidence`` does not state, dates aside.

    This is the strict reader phase 22 repairs against. It reads a bare count
    and a decimal, a sign and a magnitude, and skips only the shapes
    :mod:`mas.runtime.periods` owns.
    """
    missing: dict[float, str] = {}
    for quantity in quantity_records(sentence, skip_periods=True):
        if quantity.value in evidence:
            continue
        missing.setdefault(quantity.value, quantity.display)
    return missing


def unit_key(display: str) -> str:
    """The unit a written form carries, with the number removed.

    ``-2°C`` and ``0.2 °C`` share ``°c``; ``7.1%`` and ``7.1 percent`` do not,
    because a source may write either and the value comparison is what matters.
    The key is only used to choose which quoted values to show a repair prompt.
    """
    return re.sub(r"[\d.,+\-\u2010-\u2015\s]", "", display).casefold()


def evidence_values(
    missing: Quantity | tuple[float, str], stated: dict[float, str]
) -> list[str]:
    """The quoted figures to show next to one missing value.

    Same-unit values first, nearest in magnitude, because that is the set a
    person checks: ``-0.2°C`` against a quote containing ``-2°C`` and ``0.2°C``.
    """
    value, display = (
        (missing.value, missing.display) if isinstance(missing, Quantity) else missing
    )
    key = unit_key(display)
    same_unit = [
        (other_value, other_display)
        for other_value, other_display in stated.items()
        if not key or unit_key(other_display) == key
    ]
    candidates = same_unit or list(stated.items())
    candidates.sort(key=lambda item: abs(item[0] - value))
    return [other_display for _, other_display in candidates[:_MAX_EVIDENCE_VALUES]]


__all__ = [
    "Quantity",
    "evidence_values",
    "missing_numerals",
    "missing_quantities",
    "quantities_stated",
    "quantity_records",
    "quantity_tokens",
    "unit_key",
]
