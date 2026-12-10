"""Web search as a registry tool: one query in, ranked URLs out.

The research graph must not reach the network directly — every effect goes
through :class:`~mas.tools.registry.Registry` so the trace has a ``tool.call``
and the phase-7 permission UI has one seam to gate. This module is the search
half of that seam.

**A chain, not a provider.** DuckDuckGo's HTML endpoint is the first choice
because it needs no key and no SDK, and its result page is parsed exactly as it
always was. It is also the provider that challenges this machine most often: a
plain ``GET`` answers ``202`` with an anomaly page, while the same query sent as
a **form POST** usually returns results. A challenge is sticky by address, so
retrying DuckDuckGo in the same run is wasted work. The tool therefore falls
through to the ``lite`` endpoint (different markup, same host) and then to
Mojeek (an independent index and an independent address), and stops at the first
provider that returns a result page. On a challenge, an empty parse or an HTTP
error the chain rotates immediately; a provider is never tried twice in one
chain pass.

**Blocked is not empty.** A valid page that says it found nothing is
``no_results``. A chain in which every provider was challenged, errored or
returned an unusable page is ``search_unavailable`` with the attempt list that
proves it. The two are different states and the run records them differently:
"the search was blocked" is never written as "the question has no answer".
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from lxml import html as lxml_html
from pydantic import BaseModel, ConfigDict, Field

from mas.tools.provider_health import ProviderDeferral, ProviderHealthStore
from mas.tools.registry import Tool

PROVIDER_DUCKDUCKGO_HTML: Final = "duckduckgo-html"
PROVIDER_DUCKDUCKGO_LITE: Final = "duckduckgo-lite"
PROVIDER_MOJEEK: Final = "mojeek"
SEARCH_PROVIDER: Final = PROVIDER_DUCKDUCKGO_HTML
"""The provider a result is attributed to when a caller does not name one."""

DUCKDUCKGO_HTML: Final = "https://html.duckduckgo.com/html/"
DUCKDUCKGO_LITE: Final = "https://lite.duckduckgo.com/lite/"
MOJEEK: Final = "https://www.mojeek.com/search"

# DuckDuckGo answers a browser user agent and challenges a bot one. The fetch
# tool keeps the descriptive agent; search has to look like what it is talking
# to.
USER_AGENT: Final = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

DEFAULT_MAX_RESULTS: Final = 6
DEFAULT_TIMEOUT_S: Final = 20.0
DEFAULT_PROBE_QUERY: Final = "US federal funds rate"
"""The doctor's probe: a short, stable query every one of these engines indexes."""
MAX_RESULTS_LIMIT: Final = 20
HTTP_ERROR_THRESHOLD: Final = 400
DETAIL_LIMIT: Final = 300

SearchState = Literal["ok", "no_results", "search_unavailable"]
"""What one chain pass amounts to.

``ok`` is a result set from a named provider. ``no_results`` is a provider's
valid page that reports zero results: the search happened. ``search_unavailable``
is every provider refusing or failing: the search did not happen, and the run
must say so instead of calling it an empty answer.
"""

AttemptState = Literal["ok", "no_results", "challenged", "empty", "http_error", "error"]

_NO_RESULTS_MARKERS: Final = (
    "No results.",
    "result--no-result",
    "No results found",
    "No results for",
    "There are no results",
)
_DUCKDUCKGO_CHALLENGE_MARKERS: Final = (
    "anomaly-modal",
    "Unfortunately, bots use DuckDuckGo too.",
)
_MOJEEK_CHALLENGE_MARKERS: Final = ("captcha-wrap", "altcha.js")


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


class SearchAttempt(BaseModel):
    """One provider's try at one query, including why it did not serve.

    A chain result carries every attempt, not just the one that succeeded, so a
    trace reader can say "DuckDuckGo challenged, Mojeek served" without guessing
    from the answer's silence.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    state: AttemptState
    detail: str = ""
    status: int = 0
    latency_ms: int = 0


class SearchOutcome(BaseModel):
    """What one query returned, with the provider named for the record.

    ``provider`` is the one that served the result set (or the valid empty
    page); it is empty only when every provider failed. ``state`` says which of
    the three facts this is, and ``attempts`` is the audit of how it was reached.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str
    provider: str = SEARCH_PROVIDER
    status: int = 200
    results: tuple[SearchHit, ...] = ()
    latency_ms: int = 0
    state: SearchState = "ok"
    attempts: tuple[SearchAttempt, ...] = ()
    rotated: bool = False
    deferred: tuple[ProviderDeferral, ...] = ()
    """Providers tried last because they challenged inside their cooldown.

    Recorded per outcome so the run state and the trace can say the chain's
    order was not arbitrary: each entry names the provider and the cooldown it
    is inside. Empty when the memory is off, has nothing to say, or every
    provider is healthy.
    """


@dataclass(frozen=True)
class Provider:
    """One search endpoint and the three functions that make it a provider.

    ``fetch`` performs the request the endpoint expects; ``parse`` extracts hits
    with that endpoint's markup; ``challenge_markers`` are the strings whose
    presence on an unusable page means the engine refused us rather than found
    nothing.
    """

    name: str
    endpoint: str
    method: Literal["GET", "POST"]
    parse: Callable[[str, int], list[SearchHit]]
    challenge_markers: tuple[str, ...]

    def request(self, client: httpx.Client, query: str, timeout_s: float) -> httpx.Response:
        if self.method == "POST":
            return client.post(self.endpoint, data={"q": query}, timeout=timeout_s)
        return client.get(self.endpoint, params={"q": query}, timeout=timeout_s)

    def challenged(self, page: str) -> bool:
        return any(marker in page for marker in self.challenge_markers)


def search(
    query: str,
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    transport: httpx.BaseTransport | None = None,
    health: ProviderHealthStore | None = None,
) -> SearchOutcome:
    """Run the provider chain once for ``query``.

    ``transport`` is a test seam: the real tool never passes one, and a
    transport keeps every fixture-backed test offline. ``health`` is the chain's
    memory across runs (phase 20); without it the order is the phase-18 order
    and nothing is written. An empty query is the only input error; an
    unavailable search is a returned outcome, not an exception, because the run
    has to record the reasons the providers gave.
    """
    return run_search_chain(
        query,
        max_results=max_results,
        timeout_s=timeout_s,
        transport=transport,
        health=health,
    )


def run_search_chain(
    query: str,
    *,
    max_results: int = DEFAULT_MAX_RESULTS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    transport: httpx.BaseTransport | None = None,
    health: ProviderHealthStore | None = None,
) -> SearchOutcome:
    """Try each provider once, in order, and stop at the first that answers.

    With ``health``, a provider that challenged inside its cooldown goes to the
    back of the same chain — it is still tried, and still the provider a run
    with one healthy address left needs — and the pass's attempts are folded
    into the memory before the outcome is returned.
    """
    query = query.strip()
    if not query:
        raise SearchError("an empty query cannot be searched")
    chain, deferred = (PROVIDER_CHAIN, ()) if health is None else health.order(PROVIDER_CHAIN)
    started = time.perf_counter()
    attempts: list[SearchAttempt] = []
    last_status = 0
    outcome: SearchOutcome | None = None
    with _client(timeout_s, transport) as client:
        for provider in chain:
            attempt, hits = _attempt_provider(
                provider, client, query, timeout_s=timeout_s, max_results=max_results
            )
            attempts.append(attempt)
            last_status = attempt.status or last_status
            if attempt.state == "ok":
                outcome = _outcome(
                    query,
                    provider=provider.name,
                    status=attempt.status,
                    results=hits,
                    state="ok",
                    attempts=attempts,
                    started=started,
                    deferred=deferred,
                )
                break
            if attempt.state == "no_results":
                outcome = _outcome(
                    query,
                    provider=provider.name,
                    status=attempt.status,
                    results=(),
                    state="no_results",
                    attempts=attempts,
                    started=started,
                    deferred=deferred,
                )
                break
    if outcome is None:
        outcome = _outcome(
            query,
            provider="",
            status=last_status,
            results=(),
            state="search_unavailable",
            attempts=attempts,
            started=started,
            deferred=deferred,
        )
    if health is not None:
        health.record(outcome.attempts)
    return outcome


class ProviderProbe(BaseModel):
    """One provider's answer to a probe query, without the rotation.

    The doctor needs to know about *each* endpoint, including the ones the chain
    would never reach because an earlier provider served. It is the same request,
    parse and challenge test as the chain step, reported per provider.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    state: AttemptState
    detail: str = ""
    status: int = 0
    latency_ms: int = 0
    results: int = 0

    def line(self) -> str:
        """One provider, in the words a person reads in the doctor table."""
        text = f"{self.provider} {self.state}"
        if self.state == "ok":
            text += f" ({self.results} result(s))"
        elif self.detail:
            text += f" ({self.detail})"
        return text


def probe_provider(
    provider: Provider,
    query: str = DEFAULT_PROBE_QUERY,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_results: int = DEFAULT_MAX_RESULTS,
    transport: httpx.BaseTransport | None = None,
) -> ProviderProbe:
    """Send one probe query to one provider and report what it answered."""
    query = query.strip()
    if not query:
        raise SearchError("an empty query cannot be searched")
    with _client(timeout_s, transport) as client:
        attempt, hits = _attempt_provider(
            provider, client, query, timeout_s=timeout_s, max_results=max_results
        )
    return ProviderProbe(
        provider=provider.name,
        state=attempt.state,
        detail=attempt.detail,
        status=attempt.status,
        latency_ms=attempt.latency_ms,
        results=len(hits),
    )


def probe_chain(
    query: str = DEFAULT_PROBE_QUERY,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_results: int = DEFAULT_MAX_RESULTS,
    transport: httpx.BaseTransport | None = None,
) -> tuple[ProviderProbe, ...]:
    """Probe every provider in the chain, in the order the chain tries them."""
    return tuple(
        probe_provider(
            provider,
            query,
            timeout_s=timeout_s,
            max_results=max_results,
            transport=transport,
        )
        for provider in PROVIDER_CHAIN
    )


def _client(timeout_s: float, transport: httpx.BaseTransport | None) -> httpx.Client:
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html"}
    return httpx.Client(
        timeout=timeout_s,
        follow_redirects=True,
        headers=headers,
        transport=transport,
    )


def _attempt_provider(
    provider: Provider,
    client: httpx.Client,
    query: str,
    *,
    timeout_s: float,
    max_results: int,
) -> tuple[SearchAttempt, tuple[SearchHit, ...]]:
    """One provider's try: the attempt it earned, and its hits when it served.

    This is the chain's single step and the doctor's probe, in one place, so the
    two cannot disagree about what "challenged" means.
    """
    started = time.perf_counter()
    try:
        response = provider.request(client, query, timeout_s)
    except httpx.HTTPError as exc:
        return (
            SearchAttempt(
                provider=provider.name,
                state="error",
                detail=_detail(f"{type(exc).__name__}: {exc}"),
                latency_ms=_elapsed_ms(started),
            ),
            (),
        )
    status = response.status_code
    page = response.text
    if status >= HTTP_ERROR_THRESHOLD:
        return (
            SearchAttempt(
                provider=provider.name,
                state="http_error",
                detail=f"HTTP {status}",
                status=status,
                latency_ms=_elapsed_ms(started),
            ),
            (),
        )
    try:
        hits = provider.parse(page, max_results)
    except SearchError as exc:
        return (
            SearchAttempt(
                provider=provider.name,
                state="error",
                detail=_detail(str(exc)),
                status=status,
                latency_ms=_elapsed_ms(started),
            ),
            (),
        )
    if hits:
        return (
            SearchAttempt(
                provider=provider.name,
                state="ok",
                detail=f"{len(hits)} result(s)",
                status=status,
                latency_ms=_elapsed_ms(started),
            ),
            tuple(hits),
        )
    if provider.challenged(page):
        state: AttemptState = "challenged"
        detail = "the page was a challenge page"
    elif _reports_no_results(page):
        state = "no_results"
        detail = "the page reported no results"
    else:
        state = "empty"
        detail = "the page held no result links"
    return (
        SearchAttempt(
            provider=provider.name,
            state=state,
            detail=detail,
            status=status,
            latency_ms=_elapsed_ms(started),
        ),
        (),
    )


def _outcome(  # noqa: PLR0913 - the outcome's fields are explicit
    query: str,
    *,
    provider: str,
    status: int,
    results: tuple[SearchHit, ...],
    state: SearchState,
    attempts: list[SearchAttempt],
    started: float,
    deferred: tuple[ProviderDeferral, ...] = (),
) -> SearchOutcome:
    return SearchOutcome(
        query=query,
        provider=provider,
        status=status,
        results=results,
        latency_ms=_elapsed_ms(started),
        state=state,
        attempts=tuple(attempts),
        rotated=len({attempt.provider for attempt in attempts}) > 1,
        deferred=deferred,
    )


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


def _detail(text: str) -> str:
    return " ".join(text.split())[:DETAIL_LIMIT]


def _reports_no_results(page: str) -> bool:
    lowered = page.lower()
    return any(marker.lower() in lowered for marker in _NO_RESULTS_MARKERS)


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


def parse_mojeek(page: str, limit: int = DEFAULT_MAX_RESULTS) -> list[SearchHit]:
    """Extract results from a Mojeek results page.

    The organic list is ``ul.results-standard``; each row puts the destination
    in ``h2 a`` (direct, not wrapped in a redirect) and its preview in ``p.s``.
    Clustered sub-results share the row shape and are kept, because the engine
    ranked them. Rows with no title link are infoboxes or spelling suggestions,
    not results.
    """
    if limit < 1:
        return []
    document = _document(page)
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for item in document.xpath(
        "//ul[contains(concat(' ', normalize-space(@class), ' '), ' results-standard ')]/li"
    ):
        anchors = item.xpath(".//h2//a[@href]") or item.xpath(".//a[@href][@class='title']")
        if not anchors:
            continue
        anchor = anchors[0]
        url = _absolute(anchor.get("href") or "")
        if url is None or url in seen:
            continue
        title = " ".join(anchor.text_content().split())
        if not title:
            continue
        seen.add(url)
        snippet_nodes = item.xpath(
            ".//p[contains(concat(' ', normalize-space(@class), ' '), ' s ')]"
        )
        snippet = " ".join(snippet_nodes[0].text_content().split()) if snippet_nodes else ""
        hits.append(SearchHit(title=title, url=url, snippet=snippet))
        if len(hits) >= limit:
            break
    return hits


PROVIDER_CHAIN: Final[tuple[Provider, ...]] = (
    Provider(
        name=PROVIDER_DUCKDUCKGO_HTML,
        endpoint=DUCKDUCKGO_HTML,
        method="POST",
        parse=parse_duckduckgo,
        challenge_markers=_DUCKDUCKGO_CHALLENGE_MARKERS,
    ),
    Provider(
        name=PROVIDER_DUCKDUCKGO_LITE,
        endpoint=DUCKDUCKGO_LITE,
        method="GET",
        parse=parse_duckduckgo_lite,
        challenge_markers=_DUCKDUCKGO_CHALLENGE_MARKERS,
    ),
    Provider(
        name=PROVIDER_MOJEEK,
        endpoint=MOJEEK,
        method="GET",
        parse=parse_mojeek,
        challenge_markers=_MOJEEK_CHALLENGE_MARKERS,
    ),
)
PROVIDER_NAMES: Final = tuple(provider.name for provider in PROVIDER_CHAIN)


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
    """An absolute http(s) URL from a DuckDuckGo result link, or ``None``."""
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


def _absolute(href: str) -> str | None:
    """An absolute http(s) URL from a Mojeek result link, or ``None``."""
    raw = (href or "").strip()
    if not raw:
        return None
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = urljoin("https://www.mojeek.com/", raw)
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.netloc.endswith("mojeek.com") and parsed.path.startswith(
        ("/url", "/search", "/preferences")
    ):
        target = parse_qs(parsed.query).get("url")
        if target:
            raw = target[0]
            parsed = urlparse(raw)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                return None
        else:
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
    timeout_s=70.0,
)


def search_tool(health: ProviderHealthStore | None = None) -> Tool:
    """The registry tool, wired to one run's provider memory when given one.

    Without a store this is :data:`SEARCH_TOOL` itself, unchanged: a script, a
    test and the stub registry keep the phase-18 chain with no file and no
    ordering. With a store the tool has the same input model, effect and
    timeout, and the only difference is which provider is tried first.
    """
    if health is None:
        return SEARCH_TOOL

    def run(
        query: str,
        *,
        max_results: int = DEFAULT_MAX_RESULTS,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> SearchOutcome:
        return run_search_chain(
            query, max_results=max_results, timeout_s=timeout_s, health=health
        )

    return Tool(
        name=SEARCH_TOOL.name,
        fn=run,
        description=SEARCH_TOOL.description,
        input_model=SearchInput,
        effect=SEARCH_TOOL.effect,
        timeout_s=SEARCH_TOOL.timeout_s,
    )


__all__ = [
    "DEFAULT_PROBE_QUERY",
    "DUCKDUCKGO_HTML",
    "DUCKDUCKGO_LITE",
    "MOJEEK",
    "PROVIDER_CHAIN",
    "PROVIDER_DUCKDUCKGO_HTML",
    "PROVIDER_DUCKDUCKGO_LITE",
    "PROVIDER_MOJEEK",
    "PROVIDER_NAMES",
    "SEARCH_PROVIDER",
    "SEARCH_TOOL",
    "Provider",
    "ProviderProbe",
    "SearchAttempt",
    "SearchError",
    "SearchHit",
    "SearchInput",
    "SearchOutcome",
    "SearchState",
    "parse_duckduckgo",
    "parse_duckduckgo_lite",
    "parse_mojeek",
    "probe_chain",
    "probe_provider",
    "run_search_chain",
    "search",
]
