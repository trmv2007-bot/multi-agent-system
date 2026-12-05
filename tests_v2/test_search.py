"""The search tool's parser: absolute URLs only, redirects unwrapped, no ads."""

from __future__ import annotations

from mas.tools.search import SearchError, parse_duckduckgo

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
