"""Fetching and extraction: HTML, entities, JSON, PDF, HTTP errors, cap, timeout, SSRF."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from mas.evals.fixture_server import BIG_BODY_BYTES, PDF_TEXT, FixtureServer
from mas.tools import FetchError, FetchInput, FetchResult, fetch

ENTITIES_TEXT = (
    'Tom & Jerry \u2014 a "classic".\n'
    "\n"
    "N B S P\n"
    "\n"
    "First paragraph with spaces.\n"
    "\n"
    "Second paragraph."
)


def test_html_extraction_keeps_the_article_and_drops_the_noise(
    fixture_server: FixtureServer,
) -> None:
    result = fetch(fixture_server.url("/html"), allow_private=True)
    assert result.status == 200
    assert result.extractor_version == "lxml-main-v1"
    assert result.extractor_ok is True
    assert "The committee approved the budget on Tuesday after a long debate." in result.text
    for noise in (
        "SCRIPT_BODY",
        "STYLE_RULE",
        "NAV_LINK",
        "FOOTER_NOISE",
        "ASIDE_NOISE",
        "FORM_NOISE",
        "NOSCRIPT_NOISE",
    ):
        assert noise not in result.text
    assert result.text.count("\n\n") == 2
    assert "  " not in result.text
    assert result.text_chars == len(result.text)
    assert result.warnings == ()


def test_html_is_sniffed_when_the_server_does_not_say_html(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/html-octet"), allow_private=True)
    assert result.content_type == "application/octet-stream"
    assert result.extractor_version == "lxml-main-v1"
    assert "Committee approves the budget" in result.text


def test_entities_whitespace_and_paragraphs_are_normalised(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/entities"), allow_private=True)
    assert result.text == ENTITIES_TEXT


def test_json_is_pretty_printed_and_still_parses(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/json"), allow_private=True)
    assert result.extractor_version == "json-v1"
    assert json.loads(result.text) == {
        "name": "alpha",
        "count": 3,
        "nested": {"ok": True},
        "items": [1, 2],
    }
    assert '\n  "name": "alpha"' in result.text


def test_a_404_is_a_result_not_an_exception(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/missing"), allow_private=True)
    assert result.status == 404
    assert result.extractor_ok is True
    assert "gone fishing" in result.text


def test_a_500_is_a_result_too(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/broken"), allow_private=True)
    assert result.status == 500
    assert "gone fishing" in result.text


def test_an_oversized_body_is_cut_at_the_cap(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/big"), max_bytes=1024, allow_private=True)
    assert result.status == 200
    assert result.text_chars == 1024
    assert len(result.text.encode("utf-8")) <= 1024
    assert result.warnings and "max_bytes" in result.warnings[0]
    expected = hashlib.sha256(b"0123456789abcdef" * 64).hexdigest()
    assert result.body_sha256 == expected
    assert BIG_BODY_BYTES > 1024


def test_a_slow_endpoint_raises_a_typed_timeout(fixture_server: FixtureServer) -> None:
    started = time.perf_counter()
    with pytest.raises(FetchError) as info:
        fetch(fixture_server.url("/slow"), timeout_s=0.5, allow_private=True)
    elapsed = time.perf_counter() - started
    assert info.value.kind == "timeout"
    assert elapsed < 1.9


def test_loopback_is_refused_by_default_and_allowed_on_request(
    fixture_server: FixtureServer,
) -> None:
    url = fixture_server.url("/ok")
    with pytest.raises(FetchError) as info:
        fetch(url)
    assert info.value.kind == "blocked_address"
    assert url in str(info.value)
    result = fetch(url, allow_private=True)
    assert result.status == 200
    assert result.text == "ok"


def test_a_localhost_name_is_refused_after_resolution(fixture_server: FixtureServer) -> None:
    with pytest.raises(FetchError) as info:
        fetch(fixture_server.url("/ok").replace("127.0.0.1", "localhost"))
    assert info.value.kind == "blocked_address"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.1.2.3/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://100.64.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://metadata.google.internal/computeMetadata/v1/",
    ],
)
def test_the_guard_refuses_the_local_network_without_connecting(url: str) -> None:
    started = time.perf_counter()
    with pytest.raises(FetchError) as info:
        fetch(url)
    assert info.value.kind == "blocked_address"
    assert time.perf_counter() - started < 1.0


def test_redirects_are_followed_and_the_final_url_is_recorded(
    fixture_server: FixtureServer,
) -> None:
    result = fetch(fixture_server.url("/redirect"), allow_private=True)
    assert result.status == 200
    assert result.final_url.endswith("/ok")
    assert result.url.endswith("/redirect")
    assert result.text == "ok"


def test_a_pdf_is_read_page_by_page(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/pdf"), allow_private=True)
    assert result.content_type == "application/pdf"
    assert result.extractor_version == "pypdf-v1"
    assert result.extractor_ok is True
    assert result.text == PDF_TEXT


def test_an_encrypted_pdf_is_a_warning_not_an_exception(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/pdf-encrypted"), allow_private=True)
    assert result.status == 200
    assert result.extractor_ok is False
    assert result.text == ""
    assert any("encrypted" in warning for warning in result.warnings)


def test_a_broken_pdf_is_a_warning_not_an_exception(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/pdf-broken"), allow_private=True)
    assert result.extractor_ok is False
    assert result.text == ""
    assert any("pdf parse failed" in warning for warning in result.warnings)


def test_a_binary_body_is_not_decoded(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/binary"), allow_private=True)
    assert result.status == 200
    assert result.extractor_version == "none-v1"
    assert result.extractor_ok is False
    assert result.text == ""
    assert any("image/png" in warning for warning in result.warnings)


@pytest.mark.parametrize("url", ["", "   ", "ftp://example.com/x", "file:///c:/windows/win.ini"])
def test_a_non_http_url_is_refused_before_any_request(url: str) -> None:
    with pytest.raises(FetchError) as info:
        fetch(url)
    assert info.value.kind == "invalid_url"


def test_bad_limits_are_value_errors() -> None:
    with pytest.raises(ValueError):
        fetch("http://example.com/", max_bytes=0)
    with pytest.raises(ValueError):
        fetch("http://example.com/", timeout_s=0)


def test_the_result_carries_a_utc_timestamp_and_a_body_hash(fixture_server: FixtureServer) -> None:
    result = fetch(fixture_server.url("/ok"), allow_private=True)
    assert result.fetched_at.tzinfo is not None
    assert result.fetched_at.utcoffset() is not None
    assert len(result.body_sha256) == 64
    int(result.body_sha256, 16)
    dumped = result.model_dump(mode="json")
    assert dumped["fetched_at"].endswith("Z")
    assert isinstance(dumped["warnings"], list)


def test_the_result_refuses_an_inconsistent_char_count() -> None:
    with pytest.raises(ValidationError):
        FetchResult(
            url="http://example.com/",
            final_url="http://example.com/",
            status=200,
            content_type="text/plain",
            fetched_at=datetime.now(timezone.utc),
            body_sha256="0" * 64,
            text="abc",
            text_chars=2,
            extractor_version="text-v1",
            extractor_ok=True,
        )


def test_the_result_requires_an_aware_timestamp() -> None:
    with pytest.raises(ValidationError):
        FetchResult(
            url="http://example.com/",
            final_url="http://example.com/",
            status=200,
            content_type="text/plain",
            fetched_at=datetime(2026, 12, 4, 12, 0, 0),
            body_sha256="0" * 64,
            text="abc",
            text_chars=3,
            extractor_version="text-v1",
            extractor_ok=True,
        )


def test_the_input_model_defaults_to_the_documented_limits() -> None:
    payload = FetchInput(url="https://example.com/")
    assert payload.max_bytes == 5_000_000
    assert payload.timeout_s == 20.0
    assert payload.allow_private is False


def test_a_browser_challenge_page_is_a_failed_capture(fixture_server: FixtureServer) -> None:
    """A 200 with a tiny reCAPTCHA body is not a source, however good its status."""
    result = fetch(fixture_server.url("/challenge"), allow_private=True)
    assert result.status == 200
    assert getattr(result, "challenge", False) is True
    assert result.extractor_ok is False
    assert result.text == ""
    assert result.text_chars == 0
    assert any("challenge" in warning for warning in result.warnings)


def test_a_tiny_genuine_page_is_not_a_challenge(fixture_server: FixtureServer) -> None:
    """Small is not the rule: a short real page with no challenge phrase is kept."""
    result = fetch(fixture_server.url("/tiny"), allow_private=True)
    assert result.status == 200
    assert getattr(result, "challenge", False) is False
    assert result.extractor_ok is True
    assert result.text == "Acme reported 42 million in 2024."


def test_a_table_row_keeps_its_cells_together(fixture_server: FixtureServer) -> None:
    """The value and its year in adjacent cells must land in one paragraph."""
    result = fetch(fixture_server.url("/table"), allow_private=True)
    assert "Japan | Nominal GDP | $4.03T | ( 2024 )" in result.text
    assert "Japan\n\nNominal GDP" not in result.text
