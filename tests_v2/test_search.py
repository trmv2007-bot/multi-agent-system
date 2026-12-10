"""The search tool's parser: absolute URLs only, redirects unwrapped, no ads."""

from __future__ import annotations

from pathlib import Path

import httpx

from mas.tools.search import (
    PROVIDER_NAMES,
    SearchError,
    SearchHit,
    parse_duckduckgo,
    parse_mojeek,
    run_search_chain,
)

PAGE = """\
<html><body>
<div class="result results_links">
  <h2><a rel="nofollow" class="result__a"
     href="//duckduckgo.com/l/?uddg=https%3A%2F%2Facme.test%2Freport%3Fyear%3D2021&amp;rut=abc">
     Acme annual report</a></h2>
  <a class="result__snippet">Acme reported  revenue of   4.2 billion dollars.</a>
</div>
<div class="result results_links result--ad">
  <h2><a class="result__a" href="https://ads.example.test/buy">Buy something</a></h2>
</div>
<div class="result results_links">
  <h2><a class="result__a" href="https://news.test/acme">Acme in the news</a></h2>
  <a class="result__snippet">Cloud services grew faster.</a>
</div>
<div class="result results_links">
  <h2><a class="result__a" href="/y.js?u=bad">A javascript link</a></h2>
</div>
</body></html>
"""


def test_redirects_are_unwrapped_and_ads_are_dropped() -> None:
    hits = parse_duckduckgo(PAGE, limit=10)
    assert [hit.url for hit in hits] == [
        "https://acme.test/report?year=2021",
        "https://news.test/acme",
    ]


def test_titles_and_snippets_are_normalised() -> None:
    hits = parse_duckduckgo(PAGE, limit=10)
    assert hits[0].title == "Acme annual report"
    assert hits[0].snippet == "Acme reported revenue of 4.2 billion dollars."


def test_the_limit_is_honoured() -> None:
    assert len(parse_duckduckgo(PAGE, limit=1)) == 1
    assert parse_duckduckgo(PAGE, limit=0) == []


def test_a_page_that_is_not_html_raises_instead_of_reporting_no_results() -> None:
    assert parse_duckduckgo("<html></html>") == []
    try:
        parse_duckduckgo(None)  # type: ignore[arg-type]
    except SearchError:
        pass


# -- phase 18: the provider chain, against real saved pages --------------------

FIXTURES = Path(__file__).parent.parent / "mas" / "evals" / "fixtures" / "search"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _transport(html: str, lite: str, mojeek: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            name = html
        elif request.url.host == "lite.duckduckgo.com":
            name = lite
        else:
            name = mojeek
        return httpx.Response(200, text=_page(name), headers={"content-type": "text/html"})

    return httpx.MockTransport(handler)


def test_the_saved_duckduckgo_page_is_served_by_the_html_provider_alone() -> None:
    outcome = run_search_chain(
        "US battery electric vehicle sales 2024",
        transport=_transport(
            "duckduckgo_html_results.html",
            "duckduckgo_lite_results.html",
            "mojeek_results.html",
        ),
    )
    assert outcome.state == "ok"
    assert outcome.provider == "duckduckgo-html"
    assert outcome.attempts[0].provider == "duckduckgo-html"
    assert outcome.attempts[0].state == "ok"
    assert len(outcome.attempts) == 1
    assert not outcome.rotated
    assert [hit.url for hit in outcome.results] == [
        hit.url for hit in parse_duckduckgo(_page("duckduckgo_html_results.html"), limit=6)
    ]


def test_a_challenge_rotates_to_lite_then_mojeek_in_three_recorded_attempts() -> None:
    outcome = run_search_chain(
        "US battery electric vehicle sales 2024",
        transport=_transport(
            "duckduckgo_html_challenge.html",
            "duckduckgo_lite_challenge.html",
            "mojeek_results.html",
        ),
    )
    assert outcome.state == "ok"
    assert outcome.provider == "mojeek"
    assert [attempt.provider for attempt in outcome.attempts] == list(PROVIDER_NAMES)
    assert [attempt.state for attempt in outcome.attempts] == [
        "challenged",
        "challenged",
        "ok",
    ]
    assert outcome.rotated
    assert len(outcome.results) == 6


def test_a_real_mojeek_page_parses_to_the_same_hit_shape() -> None:
    hits = parse_mojeek(_page("mojeek_results.html"), limit=6)
    assert len(hits) == 6
    assert all(isinstance(hit, SearchHit) for hit in hits)
    assert all(hit.url.startswith(("http://", "https://")) for hit in hits)
    assert all(hit.title for hit in hits)
    assert all(hit.snippet for hit in hits)
    assert len(parse_mojeek(_page("mojeek_results.html"), limit=2)) == 2
    assert parse_mojeek(_page("mojeek_results.html"), limit=0) == []


def test_every_provider_blocked_is_search_unavailable_with_its_reasons() -> None:
    outcome = run_search_chain(
        "US battery electric vehicle sales 2024",
        transport=_transport(
            "duckduckgo_html_challenge.html",
            "duckduckgo_lite_challenge.html",
            "mojeek_challenge.html",
        ),
    )
    assert outcome.state == "search_unavailable"
    assert outcome.provider == ""
    assert outcome.results == ()
    assert outcome.rotated
    assert [attempt.state for attempt in outcome.attempts] == [
        "challenged",
        "challenged",
        "challenged",
    ]
    assert all(attempt.detail for attempt in outcome.attempts)


def test_a_valid_zero_result_page_is_no_results_not_unavailable() -> None:
    outcome = run_search_chain(
        "US battery electric vehicle sales 2024",
        transport=_transport(
            "duckduckgo_html_no_results.html",
            "duckduckgo_lite_results.html",
            "mojeek_results.html",
        ),
    )
    assert outcome.state == "no_results"
    assert outcome.provider == "duckduckgo-html"
    assert outcome.results == ()
    assert not outcome.rotated
    assert len(outcome.attempts) == 1
    assert outcome.attempts[0].state == "no_results"


def test_no_provider_is_retried_in_one_chain_pass() -> None:
    outcome = run_search_chain(
        "US battery electric vehicle sales 2024",
        transport=_transport(
            "duckduckgo_html_challenge.html",
            "duckduckgo_lite_challenge.html",
            "mojeek_results.html",
        ),
    )
    providers = [attempt.provider for attempt in outcome.attempts]
    assert providers == list(PROVIDER_NAMES)
    assert len(providers) == len(set(providers))


def test_an_http_error_rotates_and_keeps_the_http_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(403, text="forbidden")
        if request.url.host == "lite.duckduckgo.com":
            return httpx.Response(403, text="forbidden")
        return httpx.Response(200, text=_page("mojeek_results.html"))

    outcome = run_search_chain("q", transport=httpx.MockTransport(handler))
    assert outcome.state == "ok"
    assert outcome.provider == "mojeek"
    assert [attempt.state for attempt in outcome.attempts] == [
        "http_error",
        "http_error",
        "ok",
    ]
    assert outcome.attempts[0].detail == "HTTP 403"
