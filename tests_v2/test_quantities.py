"""Quantities: what a sentence measures, what the evidence measures.

The extractor is small on purpose: a unit-bearing figure in the answer is a
measurement a reader may check, and a bare integer is a date, a count or a
score. These pin the four rules that keep the check from crying wolf, and the
sign rule that catches the real phase-21 answer.
"""

from __future__ import annotations

from mas.runtime.quantities import (
    missing_numerals,
    missing_quantities,
    quantities_stated,
    quantity_tokens,
)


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


def test_separators_are_normalised_before_comparison() -> None:
    """1,000 and 1000 are one number; 7,1 is a decimal comma."""
    assert missing_numerals("the share was 1,000", quantities_stated("1000")) == {}
    assert missing_numerals("the share was 1,000.5", quantities_stated("1000.5")) == {}
    assert missing_numerals("the share was 7,1%", quantities_stated("7.1 percent")) == {}
    assert missing_numerals("the value was 1.234,56", quantities_stated("1,234.56")) == {}


def test_a_spelled_unit_is_the_same_quantity_as_a_symbol() -> None:
    assert missing_numerals("it rose 7.1%", quantities_stated("7.1 percent")) == {}
    assert missing_numerals("it rose 2°C", quantities_stated("2 °C")) == {}
    assert missing_numerals("it rose 2 degrees Celsius", quantities_stated("2°C")) == {}


def test_every_dash_spelling_is_one_minus_sign() -> None:
    for dash in ("-", "\u2212", "\u2013"):
        assert missing_numerals(f"it changed by {dash}2°C", quantities_stated("-2 °C")) == {}


def test_a_wrong_decimal_or_sign_is_caught() -> None:
    assert missing_numerals("it changed by \u22120.2°C", quantities_stated("\u22122°C")) == {
        -0.2: "\u22120.2°C"
    }
    assert missing_numerals("the bound was 2", quantities_stated("20")) == {2.0: "2"}
    assert missing_numerals("it fell \u22122%", quantities_stated("2%")) == {-2.0: "\u22122%"}


def test_scientific_and_spelled_magnitudes_agree() -> None:
    assert quantities_stated("4.03e12") == quantities_stated("4.03 trillion")
    assert missing_numerals("$4.03 trillion", quantities_stated("4.03e12")) == {}


def test_a_currency_sign_before_or_after_the_minus_is_read() -> None:
    assert quantities_stated("-$20 million") == quantities_stated("\u2212$20,000,000")
    assert quantities_stated("$-20 million") == quantities_stated("$-20,000,000")


def test_dates_and_quarters_are_left_to_the_period_check() -> None:
    evidence: set[float] = set()
    for text in (
        "from 1850\u20131900 to 2010\u20132019",
        "in 2024",
        "in Q1 2026",
        "in 2Q24",
        "on 2024-12-09",
        "on 28 September 2024",
        "at 14:30",
        "5-year growth",
        "COVID-19 data",
    ):
        assert missing_numerals(text, evidence) == {}, text


def test_a_bare_count_is_read_even_without_a_unit() -> None:
    assert missing_numerals("550,000 civilians", quantities_stated("600,000 civilians")) == {
        550_000.0: "550,000"
    }


def test_a_range_is_two_values_not_one() -> None:
    assert missing_numerals(
        "the range was 0.8°C to 1.3°C", quantities_stated("0.8°C to 1.6°C")
    ) == {1.3: "1.3°C"}
