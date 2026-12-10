"""Figures in an answer, and whether the evidence behind the sentence states them.

Phase 21's audit found the one defect no earlier check could see: the writer
turned ``internal variability changed it by -2°C to 0.2°C`` into ``-0.2°C to
0.2°C``. The corrected number is the value the IPCC reports, so the sentence
reads better than its source — and that is exactly the problem. The citation no
longer supports the figure, and nothing in the run said so.

This module is the deterministic check for that class, the sibling of
:mod:`mas.runtime.periods`: it extracts the *unit-bearing* quantities from a
sentence and from the claims the sentence cites, and a quantity the evidence
does not state is reported.

Three deliberate limits, each of which keeps the check from crying wolf:

* **A unit or a magnitude is required in the sentence.** ``2024``, ``600,000``
  and ``12`` are dates, counts and scores; a bare integer is ambiguous and the
  period check already owns the date-shaped ones. A figure with ``%``, a
  currency, a degree, or a scale word (``million``) is a measurement, and a
  measurement the evidence does not contain is worth a line.
* **The evidence side is permissive.** Every number in the cited claims' text
  and quotes counts, unit or not, because a source may write ``0.8C`` where the
  answer writes ``0.8°C``. A permissive evidence side can only miss a defect, it
  cannot invent one.
* **A sign is read from the character before the dash.** ``1850-1900`` is a
  range, ``-0.2°C`` is negative, and ``-4.4%`` is negative: the same dash
  character carries both meanings in real pages.

The check says the quote does not state the figure. It never says the figure is
wrong: the writer may have corrected a source's typo, and the honest move is to
show the reader that the correction happened instead of hiding it or undoing it.
"""

from __future__ import annotations

import re
from typing import Final

_MARKER: Final = re.compile(r"\[c_[0-9A-HJKMNP-TV-Z]{26}\]")
"""Citation markers are not evidence: their ids contain digits."""

_DASHES: Final = "\u2010\u2011\u2012\u2013\u2014\u2212"
"""Hyphen, non-breaking hyphen, figure dash, en dash, em dash, minus sign."""

_UNIT: Final = (
    r"(?:%|percent\b|per\s+cent\b|degrees?\b|\u00b0c\b|\u00b0f\b|"
    r"dollars?\b|euros?\b|usd\b|eur\b|gbp\b|pounds?\b|sterling\b)"
)

_QUANTITY: Final = re.compile(
    r"(?P<dash>[" + _DASHES + r"]?)(?P<num>\d[\d,]*(?:\.\d+)?)"
    r"(?:\s*(?P<mag>thousand|million|billion|trillion|bn|mn|tn|k)\b)?"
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

_MIN_NONZERO: Final = 1e-9
_SIGNIFICANT_DIGITS: Final = 12
"""Enough to keep a ratio distinct; twelve digits collapse float noise."""


def _normalise(value: float) -> float:
    """One float shape for comparison, so 4.03e12 and 4.03e12 do not differ."""
    return float(format(value, f".{_SIGNIFICANT_DIGITS}g"))


def quantity_tokens(text: str, *, require_unit: bool = False) -> dict[float, str]:
    """The quantities a piece of text states, normalised value to written form.

    The value is the number with its magnitude applied and its sign resolved;
    ``-0.2`` and ``-0.2°C`` are the same key. The written form is kept so a
    report can quote what the answer actually said. When two forms normalise to
    one value the first is kept, because the first is the one the reader meets.
    """
    body = _MARKER.sub(" ", text)
    found: dict[float, str] = {}
    for match in _QUANTITY.finditer(body):
        if require_unit and not match.group("mag") and not match.group("unit"):
            continue
        try:
            value = float(match.group("num").replace(",", ""))
        except ValueError:  # pragma: no cover - the pattern admits only numbers
            continue
        dash = match.group("dash")
        start = match.start("dash") if dash else match.start("num")
        before = body[start - 1] if start > 0 else ""
        if dash and not before.isdigit():
            value = -value
        magnitude = (match.group("mag") or "").casefold()
        if magnitude:
            value *= _MAGNITUDES[magnitude]
        found.setdefault(_normalise(value), match.group(0).strip())
    return found


def quantities_stated(text: str) -> set[float]:
    """The normalised values a piece of evidence text states, units or not."""
    return set(quantity_tokens(text))


def missing_quantities(sentence: str, evidence: set[float]) -> dict[float, str]:
    """The sentence's unit-bearing figures that ``evidence`` does not state.

    Zero is exempt: it is the one value every page mentions, and a zero that is
    not in the quote says nothing about the quote.
    """
    missing: dict[float, str] = {}
    for value, display in quantity_tokens(sentence, require_unit=True).items():
        if abs(value) < _MIN_NONZERO or value in evidence:
            continue
        missing[value] = display
    return missing


__all__ = ["missing_quantities", "quantities_stated", "quantity_tokens"]
