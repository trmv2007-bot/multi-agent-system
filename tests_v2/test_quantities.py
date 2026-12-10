"""Quantities: what a sentence measures, what the evidence measures.

The extractor is small on purpose: a unit-bearing figure in the answer is a
measurement a reader may check, and a bare integer is a date, a count or a
score. These pin the four rules that keep the check from crying wolf, and the
sign rule that catches the real phase-21 answer.
"""

from __future__ import annotations

from mas.runtime.quantities import missing_quantities, quantities_stated, quantity_tokens


def test_a_unit_bearing_figure_is_a_quantity() -> None:
    assert set(quantity_tokens("growth was 4.4% in the year")) == {4.4}
    assert set(quantity_tokens("the ceiling is €20 million")) == {20_000_000.0}


def test_a_bare_year_or_count_is_not_a_quantity_in_the_sentence() -> None:
    assert quantity_tokens("in 2024 the figure was 600,000", require_unit=True) == {}
    assert set(quantity_tokens("in 2024 the figure was 600,000")) == {2024.0, 600_000.0}


def test_a_sign_is_read_from_the_character_before_the_dash() -> None:
    values = quantity_tokens("changed it by \u20130.2\u00b0C to 0.2\u00b0C", require_unit=True)
    assert set(values) == {-0.2, 0.2}
    assert values[-0.2] == "\u20130.2\u00b0C"


def test_a_dash_between_digits_is_a_range_not_a_sign() -> None:
    assert set(quantity_tokens("warmer than 1850\u20131900 by 1.1\u00b0C")) == {1850.0, 1900.0, 1.1}


def test_a_magnitude_is_applied_before_comparison() -> None:
    assert quantity_tokens("$4.03 trillion") == {4_030_000_000_000.0: "4.03 trillion"}
    assert quantity_tokens("4.03T", require_unit=True) == {}


def test_citation_markers_are_not_quantities() -> None:
    text = "Acme grew 12% [c_01M90RM4WMNRYCF223PDCRZDKG]"
    assert set(quantity_tokens(text)) == {12.0}


def test_the_evidence_side_accepts_a_bare_number_and_the_sentence_does_not() -> None:
    evidence = quantities_stated("observations 0.8 C to 1.3 C")
    assert 0.8 in evidence and 1.3 in evidence
    assert missing_quantities("the range is 0.8\u00b0C to 1.6\u00b0C", evidence) == {1.6: "1.6\u00b0C"}


def test_zero_is_exempt() -> None:
    assert missing_quantities("0% change", set()) == {}
