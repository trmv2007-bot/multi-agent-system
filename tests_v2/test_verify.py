"""Quote resolution: the one function every verdict in the system depends on.

If these tests are green and the code is right, a model cannot record a verdict
about a sentence that is not in the snapshot. If they are wrong, everything
downstream is decoration.
"""

from __future__ import annotations

import pytest

from mas.ledger.verify import (
    MIN_QUOTE_CHARS,
    QuoteTooShortError,
    find_quote,
    normalise,
    quote_at_offset,
)

SNAPSHOT = (
    "Acme\tCorporation   reported revenue of $4.2 billion\n\n"
    "for the fiscal year 2021, up 12% from 2020."
)


def test_an_exact_quote_is_found_at_its_own_offset() -> None:
    match = find_quote(SNAPSHOT, "reported revenue of $4.2 billion")
    assert match is not None
    assert match.exact is True
    assert match.offset == SNAPSHOT.index("reported revenue")
    assert SNAPSHOT[match.offset : match.end] == match.text


def test_tabs_double_spaces_and_a_paragraph_break_still_match() -> None:
    quote = "Acme Corporation reported revenue of $4.2 billion for the fiscal year 2021"
    match = find_quote(SNAPSHOT, quote)
    assert match is not None
    assert match.exact is False
    assert match.offset == 0
    assert "\t" in match.text
    assert "   " in match.text
    assert "\n\n" in match.text
    assert match.normalised == quote


def test_every_match_maps_back_to_the_original_text() -> None:
    for quote in (
        "Acme Corporation reported revenue of $4.2 billion",
        "up 12% from 2020",
        "for the fiscal year 2021, up 12%",
    ):
        match = find_quote(SNAPSHOT, quote)
        assert match is not None, quote
        assert SNAPSHOT[match.offset : match.end] == match.text
        assert match.text.strip()
        assert match.end > match.offset


def test_non_breaking_spaces_and_typographic_quotes_normalise() -> None:
    text = "The company said \u201cgrowth was strong\u201d across\u00a0Europe."
    match = find_quote(text, '"growth was strong" across Europe')
    assert match is not None
    assert match.text == "\u201cgrowth was strong\u201d across\u00a0Europe"


def test_dashes_and_the_ellipsis_character_normalise() -> None:
    text = "The 2019\u20132020 period ran late\u2026 and then stopped."
    dash = find_quote(text, "2019-2020 period ran")
    assert dash is not None
    ellipsis = find_quote(text, "ran late... and then")
    assert ellipsis is not None
    assert ellipsis.text == "ran late\u2026 and then"


def test_a_quote_that_only_matches_inside_a_longer_word_is_not_a_quote() -> None:
    assert find_quote("turnover increased sharply", "over increased") is None


def test_matching_is_case_sensitive() -> None:
    assert find_quote("Revenue rose 12% in 2021", "revenue rose 12%") is None


def test_a_quote_under_the_minimum_is_refused_not_reported_missing() -> None:
    with pytest.raises(QuoteTooShortError) as caught:
        find_quote(SNAPSHOT, "up 12%")
    assert caught.value.minimum == MIN_QUOTE_CHARS
    assert "below the 12-character minimum" in str(caught.value)


def test_a_quote_of_exactly_the_minimum_is_accepted() -> None:
    quote = "abcdefghijkl"
    assert len(quote) == MIN_QUOTE_CHARS
    match = find_quote(f"xx {quote} yy", quote)
    assert match is not None and match.offset == 3


def test_an_absent_quote_returns_none() -> None:
    assert find_quote(SNAPSHOT, "Acme revenue tripled in 2021") is None


def test_quote_at_offset_accepts_any_occurrence() -> None:
    text = "revenue rose sharply. revenue rose sharply."
    second = text.rindex("revenue rose sharply")
    assert quote_at_offset(text, 0, "revenue rose sharply") is True
    assert quote_at_offset(text, second, "revenue rose sharply") is True
    assert quote_at_offset(text, 1, "revenue rose sharply") is False


def test_quote_at_offset_understands_normalised_whitespace() -> None:
    assert quote_at_offset(SNAPSHOT, 0, "Acme Corporation reported revenue") is True
    assert quote_at_offset(SNAPSHOT, 5, "Acme Corporation reported revenue") is False


def test_normalise_maps_each_output_character_to_its_source_index() -> None:
    text = "a\tb\u00a0c\u201cd\u201d"
    normalised, index_map = normalise(text)
    assert normalised == 'a b c"d"'
    assert len(normalised) == len(index_map)
    assert index_map == sorted(index_map)
    assert all(0 <= index < len(text) for index in index_map)


def test_normalise_drops_invisible_characters_without_moving_offsets() -> None:
    text = "rev\u200benue rose"
    normalised, index_map = normalise(text)
    assert normalised == "revenue rose"
    assert text[index_map[-1]] == "e"
    match = find_quote(text, "revenue rose")
    assert match is not None
    assert match.offset == 0
    assert match.text == text


def test_an_all_whitespace_quote_is_refused() -> None:
    with pytest.raises(QuoteTooShortError):
        find_quote(SNAPSHOT, "      \t   ")
