"""Quote resolution: the one function that decides whether a quote is real.

A verdict is only worth something if the evidence behind it exists in the text
the model was shown. That check cannot be a request in a prompt; it is this
module. :func:`find_quote` answers one question — *where, if anywhere, does this
quote occur in this snapshot?* — and every claim and every verdict goes through
it before it is written down.

Matching is **whitespace-normalised and case-sensitive**:

* runs of whitespace (spaces, tabs, newlines, non-breaking and other Unicode
  spaces) collapse to one space, so a quote survives re-flowed HTML;
* typographic quotes, en/em dashes and the ellipsis character normalise to their
  ASCII forms, so a model that types ``"`` instead of ``"`` is not punished for
  it;
* zero-width characters (ZWSP, ZWJ, soft hyphen, BOM) are dropped;
* everything else, including case, must match exactly.

The match maps back to an offset in the **original** text, because that offset
is what a UI highlights and what a later challenge re-checks. A normalised
offset would point into a string nobody stored.

A quote under :data:`MIN_QUOTE_CHARS` characters is refused with
:class:`QuoteTooShortError` rather than reported as "not found": it is not
evidence and the caller must be able to say which of the two happened.
"""

from __future__ import annotations

import bisect
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, model_validator

MIN_QUOTE_CHARS: Final[int] = 12
"""Shorter than this a quote is too weak to distinguish a real sentence from noise."""

_WHITESPACE: Final[frozenset[str]] = frozenset(
    " \t\n\r\v\f\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)

_DROPPED: Final[frozenset[str]] = frozenset(
    "\u200b\u200c\u200d\u2060\ufeff\u00ad"
)
"""Invisible characters: an extracted page is full of them and they carry no meaning."""

_TRANSLATED: Final[dict[str, str]] = {
    # typographic double quotes and guillemets
    "\u201c": '"',
    "\u201d": '"',
    "\u201e": '"',
    "\u201f": '"',
    "\u2033": '"',
    "\u00ab": '"',
    "\u00bb": '"',
    # typographic single quotes, primes and acute/grave accents used as quotes
    "\u2018": "'",
    "\u2019": "'",
    "\u201a": "'",
    "\u201b": "'",
    "\u2032": "'",
    "\u2039": "'",
    "\u203a": "'",
    "`": "'",
    "\u00b4": "'",
    # dashes and minus signs
    "\u2010": "-",
    "\u2011": "-",
    "\u2012": "-",
    "\u2013": "-",
    "\u2014": "-",
    "\u2015": "-",
    "\u2212": "-",
    "\ufe58": "-",
    "\ufe63": "-",
    "\uff0d": "-",
}

_ELLIPSES: Final[tuple[str, ...]] = ("\u2026", "\u22ef")


class QuoteError(Exception):
    """A quote that cannot be evidence at all, as opposed to one not found."""


class QuoteTooShortError(QuoteError):
    """The quote is below :data:`MIN_QUOTE_CHARS` and is refused, not searched for."""

    def __init__(self, quote: str, minimum: int = MIN_QUOTE_CHARS) -> None:
        super().__init__(
            f"quote of {len(quote.strip())} characters is below the {minimum}-character "
            "minimum for evidence"
        )
        self.quote = quote
        self.minimum = minimum


class QuoteMatch(BaseModel):
    """One occurrence of a quote, located in the original text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    offset: int = Field(ge=0)
    end: int = Field(ge=0)
    text: str
    """The exact slice of the original document, byte for byte."""
    normalised: str
    """The normalised form that actually matched, which may differ from ``text``."""
    exact: bool
    """``True`` when the raw quote occurs verbatim, before any normalisation."""

    @model_validator(mode="after")
    def _ordered(self) -> QuoteMatch:
        if self.end < self.offset:
            raise ValueError("a quote match cannot end before it starts")
        if not self.text:
            raise ValueError("a quote match cannot be empty")
        return self


def normalise(text: str) -> tuple[str, list[int]]:
    """Return ``(normalised, index_map)``; ``index_map[i]`` is the source index.

    The map is non-decreasing and always inside the original string, so a match
    at ``[start, end)`` in the normalised text becomes ``index_map[start]`` in
    the original, and an offset a reader can display.
    """
    out: list[str] = []
    index_map: list[int] = []
    pending_space = False
    for index, char in enumerate(text):
        if char in _WHITESPACE:
            pending_space = True
            continue
        if char in _DROPPED:
            continue
        if pending_space and out:
            out.append(" ")
            index_map.append(index)
        pending_space = False
        translated = _TRANSLATED.get(char)
        if translated is not None:
            out.append(translated)
            index_map.append(index)
        elif char in _ELLIPSES:
            # One character, three ASCII dots: "wait..." and "wait…" must agree.
            out.extend("...")
            index_map.extend((index, index, index))
        else:
            out.append(char)
            index_map.append(index)
    return "".join(out), index_map


def _edges_are_words(text: str) -> tuple[bool, bool]:
    """Whether the first and last character are alphanumeric (need a boundary)."""
    if not text:
        return False, False
    return text[0].isalnum(), text[-1].isalnum()


def _boundary_ok(text: str, start: int, end: int, left_word: bool, right_word: bool) -> bool:
    if left_word and start > 0 and text[start - 1].isalnum():
        return False
    return not (right_word and end < len(text) and text[end].isalnum())


def find_quote(
    snapshot_text: str,
    quote: str,
    *,
    min_chars: int = MIN_QUOTE_CHARS,
) -> QuoteMatch | None:
    """Locate ``quote`` in ``snapshot_text``, or return ``None``.

    Raises :class:`QuoteTooShortError` when the quote is too weak to be evidence
    (including an empty one). A match must sit on word boundaries when the quote
    starts or ends with a letter or digit, so ``increase`` does not match inside
    ``increases``: a quote that only exists as part of a longer word is a
    paraphrase, not a quote.
    """
    needle = quote.strip()
    norm_needle, _ = normalise(needle)
    if len(norm_needle) < min_chars:
        raise QuoteTooShortError(quote, min_chars)
    left_word, right_word = _edges_are_words(norm_needle)

    exact = snapshot_text.find(needle)
    while exact >= 0:
        end = exact + len(needle)
        if _boundary_ok(snapshot_text, exact, end, left_word, right_word):
            return QuoteMatch(
                offset=exact,
                end=end,
                text=needle,
                normalised=norm_needle,
                exact=True,
            )
        exact = snapshot_text.find(needle, exact + 1)

    norm_text, index_map = normalise(snapshot_text)
    start = norm_text.find(norm_needle)
    while start >= 0:
        end = start + len(norm_needle)
        if _boundary_ok(norm_text, start, end, left_word, right_word):
            offset = index_map[start]
            original_end = index_map[end - 1] + 1
            return QuoteMatch(
                offset=offset,
                end=original_end,
                text=snapshot_text[offset:original_end],
                normalised=norm_text[start:end],
                exact=False,
            )
        start = norm_text.find(norm_needle, start + 1)
    return None


def quote_at_offset(snapshot_text: str, offset: int, quote: str) -> bool:
    """Whether an occurrence of ``quote`` starts exactly at ``offset``.

    Used as the construction invariant: a record that names an offset must be
    naming a place where its own quote really starts. It accepts any occurrence,
    not only the first, so a repeated sentence is not misreported as a bad
    offset.
    """
    if offset < 0 or offset > len(snapshot_text):
        return False
    needle = quote.strip()
    if snapshot_text.startswith(needle, offset):
        return True
    norm_needle, _ = normalise(needle)
    if len(norm_needle) < MIN_QUOTE_CHARS:
        return False
    norm_text, index_map = normalise(snapshot_text)
    start = bisect.bisect_left(index_map, offset)
    if start >= len(index_map) or index_map[start] != offset:
        return False
    return norm_text.startswith(norm_needle, start)
