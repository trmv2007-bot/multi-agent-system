"""Web search as a registry tool: one query in, ranked URLs out.

The research graph must not reach the network directly — every effect goes
through :class:`~mas.tools.registry.Registry` so the trace has a ``tool.call``
and the phase-7 permission UI has one seam to gate. This module is the search
half of that seam.

DuckDuckGo's HTML endpoint is used because it needs no key and no SDK. It is
pickier than its docs suggest: a plain ``GET`` of ``html.duckduckgo.com/html/``
answers ``202`` with a challenge page from a residential IP, while the same
query sent as a **form POST** returns the results page. So the tool posts, and
falls back to the ``lite`` endpoint (different markup) when the post yields no
result links. If both pages are challenge pages the tool raises
:class:`SearchError`; "the search engine refused us" and "nothing was found" are
different facts, and the gather node records them differently.
"""

from __future__ import annotations

import time
from typing import Any, Final
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from lxml import html as lxml_html
from pydantic import BaseModel, ConfigDict, Field

from mas.tools.registry import Tool

SEARCH_PROVIDER: Final = "duckduckgo"
DUCKDUCKGO_HTML: Final = "https://html.duckduckgo.com/html/"
DUCKDUCKGO_LITE: Final = "https://lite.duckduckgo.com/lite/"

# DuckDuckGo answers a browser user agent and challenges a bot one. The fetch
# tool keeps the descriptive agent; search has to look like what it is talking
# to.
USER_AGENT: Final = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

DEFAULT_MAX_RESULTS: Final = 6
DEFAULT_TIMEOUT_S: Final = 20.0
MAX_RESULTS_LIMIT: Final = 20
HTTP_ERROR_THRESHOLD: Final = 400

_NO_RESULTS_MARKERS: Final = ("No results.", "result--no-result", "No results found")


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
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html"}
    with httpx.Client(timeout=timeout_s, follow_redirects=True, headers=headers) as client:
        try:
            response = client.post(DUCKDUCKGO_HTML, data={"q": query})
        except httpx.HTTPError as exc:
            raise SearchError(
                f"the search request failed: {type(exc).__name__}: {exc}"
            ) from exc
        status = response.status_code
        page = response.text
        hits = parse_duckduckgo(page, max_results)
        if not hits:
            lite = _try_lite(client, query, max_results, timeout_s)
            if lite:
                hits = lite
    elapsed = max(0, int((time.perf_counter() - started) * 1000))
    if hits:
        return SearchOutcome(query=query, status=status, results=tuple(hits), latency_ms=elapsed)
    if any(marker in page for marker in _NO_RESULTS_MARKERS):
        return SearchOutcome(query=query, status=status, results=(), latency_ms=elapsed)
    raise SearchError(
        f"the search endpoint returned a page with no result links for {query!r} "
        "(a challenge page, not an empty result set)"
    )


def _try_lite(
    client: httpx.Client, query: str, max_results: int, timeout_s: float
) -> list[SearchHit]:
    try:
        response = client.get(
            DUCKDUCKGO_LITE, params={"q": query}, timeout=timeout_s
        )
    except httpx.HTTPError:
        return []
    if response.status_code >= HTTP_ERROR_THRESHOLD:
        return []
    return parse_duckduckgo_lite(response.text, max_results)


def parse_duckduckgo(page: str, limit: int = DEFAULT_MAX_RESULTS) -> list[SearchHit]:
    """Extract up to ``limit`` organic results from a DuckDuckGo HTML results page."""
    if limit < 1:
        return []
    document = _document(page)
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for anchor in document.xpath(
        "//a[contains(concat(' ', normalize-space(@class), ' '), ' result__a ')]"
    ):
        url = _unwrap(anchor.get("href") or "")
        if url is None or url in seen or _inside_ad(anchor):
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


def parse_duckduckgo_lite(page: str, limit: int = DEFAULT_MAX_RESULTS) -> list[SearchHit]:
    """Extract results from the ``lite`` endpoint, whose markup differs."""
    if limit < 1:
        return []
    document = _document(page)
    hits: list[SearchHit] = []
    seen: set[str] = set()
    snippets = document.xpath(
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' result-snippet ')]"
    )
    for index, anchor in enumerate(
        document.xpath(
            "//a[contains(concat(' ', normalize-space(@class), ' '), ' result-link ')]"
        )
    ):
        url = _unwrap(anchor.get("href") or "")
        if url is None or url in seen:
            continue
        seen.add(url)
        snippet = " ".join(snippets[index].text_content().split()) if index < len(snippets) else ""
        hits.append(
            SearchHit(
                title=" ".join(anchor.text_content().split()),
                url=url,
                snippet=snippet,
            )
        )
        if len(hits) >= limit:
            break
    return hits


def _document(page: str) -> Any:
    try:
        return lxml_html.fromstring(page)
    except (ValueError, TypeError) as exc:  # lxml raises ParserError, a ValueError
        raise SearchError(f"the search page could not be parsed: {exc}") from exc


def _inside_ad(anchor: object) -> bool:
    node = anchor
    for _ in range(4):
        if node is None:
            return False
        classes = (node.get("class") or "").split()  # type: ignore[attr-defined]
        if "result--ad" in classes:
            return True
        node = node.getparent()  # type: ignore[attr-defined]
    return False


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
    "DUCKDUCKGO_LITE",
    "SEARCH_PROVIDER",
    "SEARCH_TOOL",
    "SearchError",
    "SearchHit",
    "SearchInput",
    "SearchOutcome",
    "parse_duckduckgo",
    "parse_duckduckgo_lite",
    "search",
]
