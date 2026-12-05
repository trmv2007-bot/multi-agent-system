"""Web search as a registry tool: one query in, ranked URLs out.

The research graph must not reach the network directly — every effect goes
through :class:`~mas.tools.registry.Registry` so the trace has a ``tool.call``
and the phase-7 permission UI has one seam to gate. This module is the search
half of that seam.

DuckDuckGo's HTML endpoint is used because it needs no key and no SDK: one GET,
one page of results, parsed with lxml (already a v2 dependency). The parser
returns only absolute http(s) URLs, unwraps DuckDuckGo's redirect links, and
never returns an advertisement link. A page that cannot be read, or a response
that is not a results page, raises :class:`SearchError` rather than pretending
the query had no results: "the search failed" and "nothing was found" are
different facts, and the research node records them differently.
"""

from __future__ import annotations

import time
from typing import Final
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from lxml import html as lxml_html
from pydantic import BaseModel, ConfigDict, Field

from mas.tools.registry import Tool

SEARCH_PROVIDER: Final = "duckduckgo"
DUCKDUCKGO_HTML: Final = "https://html.duckduckgo.com/html/"
USER_AGENT: Final = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) mas/2 research bot"

DEFAULT_MAX_RESULTS: Final = 6
DEFAULT_TIMEOUT_S: Final = 20.0
MAX_RESULTS_LIMIT: Final = 20
HTTP_ERROR_THRESHOLD: Final = 400


class SearchError(Exception):
    """The search endpoint answered, but not with a results page."""


class SearchInput(BaseModel):
    """The payload the ``search`` tool accepts."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=400)
    max_results: int = Field(default=DEFAULT_MAX_RESULTS, ge=1, le=MAX_RESULTS_LIMIT)
    timeout_s: float = Field(default=DEFAULT_TIMEOUT_S, gt=0)


class SearchHit(BaseModel):
    """One result: where it points and why the engine ranked it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    url: str
    snippet: str = ""


class SearchOutcome(BaseModel):
    """What one search returned, with the provider named for the record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str
    provider: str = SEARCH_PROVIDER
    status: int = 200
    results: tuple[SearchHit, ...] = ()
    latency_ms: int = 0


def search(
    query: str,
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> SearchOutcome:
    """Run one search and return ranked hits; raise :class:`SearchError` on failure."""
    query = query.strip()
    if not query:
        raise SearchError("an empty query cannot be searched")
    started = time.perf_counter()
    try:
        with httpx.Client(
            timeout=timeout_s,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
        ) as client:
            response = client.get(DUCKDUCKGO_HTML, params={"q": query})
    except httpx.HTTPError as exc:
        raise SearchError(f"the search request failed: {type(exc).__name__}: {exc}") from exc
    if response.status_code >= HTTP_ERROR_THRESHOLD:
        raise SearchError(
            f"the search endpoint answered HTTP {response.status_code} for {query!r}"
        )
    results = parse_duckduckgo(response.text, max_results)
    return SearchOutcome(
        query=query,
        status=response.status_code,
        results=tuple(results),
        latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
    )


def parse_duckduckgo(page: str, limit: int = DEFAULT_MAX_RESULTS) -> list[SearchHit]:
    """Extract up to ``limit`` organic results from a DuckDuckGo results page."""
    if limit < 1:
        return []
    try:
        document = lxml_html.fromstring(page)
    except (ValueError, TypeError) as exc:  # lxml raises ParserError, a ValueError
        raise SearchError(f"the search page could not be parsed: {exc}") from exc
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for anchor in document.xpath(
        "//a[contains(concat(' ', normalize-space(@class), ' '), ' result__a ')]"
    ):
        href = anchor.get("href") or ""
        url = _unwrap(href)
        if url is None or url in seen:
            continue
        container = anchor
        for _ in range(4):
            if container is None:
                break
            classes = (container.get("class") or "").split()
            if "result--ad" in classes:
                url = None
                break
            container = container.getparent()
        if url is None:
            continue
        seen.add(url)
        hits.append(
            SearchHit(
                title=" ".join(anchor.text_content().split()),
                url=url,
                snippet=_snippet_for(anchor),
            )
        )
        if len(hits) >= limit:
            break
    return hits


def _snippet_for(anchor: object) -> str:
    """The snippet that belongs to this result, when the page has one."""
    parent = getattr(anchor, "getparent", lambda: None)()
    for _ in range(6):
        if parent is None:
            return ""
        for node in parent.xpath(
            ".//*[contains(concat(' ', normalize-space(@class), ' '), ' result__snippet ')]"
        ):
            text = " ".join(node.text_content().split())
            if text:
                return text
        parent = parent.getparent()
    return ""


def _unwrap(href: str) -> str | None:
    """An absolute http(s) URL from a result link, or ``None`` for anything else."""
    raw = (href or "").strip()
    if not raw:
        return None
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = urljoin(DUCKDUCKGO_HTML, raw)
    parsed = urlparse(raw)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        target = parse_qs(parsed.query).get("uddg")
        if not target:
            return None
        raw = target[0]
        parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith(("/y.js", "/l/")):
        return None
    return raw


SEARCH_TOOL = Tool(
    name="search",
    fn=search,
    description=(
        "Search the web for one query. Returns ranked titles, absolute URLs and "
        "snippets; the caller fetches the pages it trusts. External effect."
    ),
    input_model=SearchInput,
    effect="external",
    timeout_s=25.0,
)


__all__ = [
    "DUCKDUCKGO_HTML",
    "SEARCH_PROVIDER",
    "SEARCH_TOOL",
    "SearchError",
    "SearchHit",
    "SearchInput",
    "SearchOutcome",
    "parse_duckduckgo",
    "search",
]
