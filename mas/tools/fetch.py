"""Fetch a URL and extract the text a model is allowed to see.

A fetch in v2 has one job: turn a URL into text that can be persisted, hashed
and re-read months later. The raw HTML is never what a claim is graded
against, so the extraction happens here, once, and the result says which
extractor produced it and whether that extractor stands behind the text.

What the caller can rely on:

* **An HTTP response is never an exception.** A 404, a 500, an empty body or a
  PDF that will not parse all come back as a :class:`FetchResult` with ``status``,
  ``extractor_ok`` and ``warnings`` set. Only transport failures — a name that
  does not resolve, a refused connection, a TLS failure, a timeout — raise, as
  :class:`FetchError` with a ``kind``.
* **The body is bounded while it is read.** ``max_bytes`` is applied chunk by
  chunk, so a five-gigabyte response costs five megabytes of memory, not five
  gigabytes.
* **A challenge page is not a source.** A 200 whose body is a tiny browser
  interstitial ("Checking your browser - reCAPTCHA") comes back with
  ``challenge`` set, ``extractor_ok`` false and no text, so no caller can
  snapshot, cache or count it as evidence.
* **The guard runs before the request.** Loopback, RFC1918, link-local, CGNAT
  and cloud-metadata addresses are refused both as literals and as DNS answers,
  and every redirect hop is checked again. This application runs on a person's
  PC; it must not be usable as a probe of his own network. The check is at
  resolution time, not at connect time, so a hostile DNS server that rebinds
  between the two lookups is out of scope.

Extractor versions are part of the snapshot record: ``lxml-main-v1``,
``pypdf-v1``, ``json-v1``, ``text-v1`` and ``none-v1`` for a body that could
not be read as text at all.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import re
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cache
from typing import Any, Final, Literal, TypeAlias

import httpx
from lxml import etree
from lxml import html as lxml_html
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)
from pypdf import PdfReader

from mas.contracts import format_ts, utc_now
from mas.tools.registry import Tool

Element: TypeAlias = Any
"""lxml ships no type hints; the stubs are absent on purpose (see pyproject)."""

USER_AGENT: Final = "mas/2 research bot"

DEFAULT_MAX_BYTES: Final = 5_000_000
DEFAULT_TIMEOUT_S: Final = 20.0

HTML_EXTRACTOR: Final = "lxml-main-v1"
PDF_EXTRACTOR: Final = "pypdf-v1"
JSON_EXTRACTOR: Final = "json-v1"
TEXT_EXTRACTOR: Final = "text-v1"
NONE_EXTRACTOR: Final = "none-v1"

MAX_REDIRECTS: Final = 10

_ACCEPT: Final = (
    "text/html,application/xhtml+xml,application/json,application/pdf,text/plain;q=0.9,*/*;q=0.5"
)

FetchErrorKind = Literal[
    "invalid_url",
    "blocked_address",
    "dns",
    "connection",
    "tls",
    "timeout",
    "too_many_redirects",
    "transport",
]

FETCH_ERROR_KINDS: Final[tuple[FetchErrorKind, ...]] = (
    "invalid_url",
    "blocked_address",
    "dns",
    "connection",
    "tls",
    "timeout",
    "too_many_redirects",
    "transport",
)


class FetchError(Exception):
    """A fetch that produced no HTTP response at all.

    ``kind`` separates the cases a caller can act on: a blocked address is the
    guard refusing, ``dns``/``connection``/``tls`` are the network, ``timeout``
    is the clock. A response with any status is a :class:`FetchResult` instead.
    """

    def __init__(self, kind: FetchErrorKind, message: str, *, url: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.url = url


class FetchInput(BaseModel):
    """The payload the ``fetch`` tool accepts."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1)
    max_bytes: int = Field(default=DEFAULT_MAX_BYTES, ge=1)
    timeout_s: float = Field(default=DEFAULT_TIMEOUT_S, gt=0)
    allow_private: bool = False


class FetchResult(BaseModel):
    """What one fetch produced: the response, its text, and how sure it is.

    ``text`` is exactly the string a later phase persists and grades against.
    ``body_sha256`` fingerprints the bytes the response body held (after
    truncation, if any) and is not the address of ``text``: the snapshot store
    hashes the text it stores separately.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    final_url: str
    status: int
    content_type: str
    fetched_at: datetime
    body_sha256: str
    text: str
    text_chars: int = 0
    extractor_version: str
    extractor_ok: bool
    warnings: tuple[str, ...] = ()
    challenge: bool = False
    """True when the body is a browser challenge interstitial, not the document.

    A challenge page answers 200 with a tiny body, so status and extraction
    alone cannot refuse it. When this is set ``extractor_ok`` is false and
    ``text`` is empty: there is no document to grade, and a caller must not
    snapshot, cache or count it as a source. ``body_sha256`` is still the real
    hash, so two URLs that served the same interstitial still compare equal.
    """
    title: str = ""
    """The document's own declared title, when the format carries one.

    Additive to the phase-2a shape: a snapshot taken before this field existed
    reads as ``""``, and a caller that wants a short name for the capture falls
    back to its URL. It is never derived from the text - page chrome is not a
    title, and a guessed one would be a small lie on an evidence panel.
    """

    @field_validator("fetched_at")
    @classmethod
    def _require_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("fetched_at must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_serializer("fetched_at")
    def _serialize_fetched_at(self, value: datetime) -> str:
        return format_ts(value)

    @model_validator(mode="after")
    def _consistent(self) -> FetchResult:
        if self.text_chars != len(self.text):
            raise ValueError(f"text_chars is {self.text_chars} but len(text) is {len(self.text)}")
        return self


# ---------------------------------------------------------------------------
# URL parsing and the SSRF guard
# ---------------------------------------------------------------------------

_BLOCKED_HOSTNAMES: Final[frozenset[str]] = frozenset(
    {"metadata.google.internal", "metadata", "instance-data"}
)

_EXTRA_BLOCKED_NETWORKS: Final[tuple[ipaddress.IPv4Network, ...]] = (
    ipaddress.IPv4Network("100.64.0.0/10"),  # carrier-grade NAT / shared space
    ipaddress.IPv4Network("192.0.0.0/24"),  # IETF protocol assignments
    ipaddress.IPv4Network("198.18.0.0/15"),  # benchmarking
)

IpAddress: TypeAlias = ipaddress.IPv4Address | ipaddress.IPv6Address


def _parse_url(url: str) -> httpx.URL:
    raw = url.strip()
    if not raw:
        raise FetchError("invalid_url", "the url is empty")
    try:
        parsed = httpx.URL(raw)
    except (httpx.InvalidURL, ValueError) as exc:
        raise FetchError("invalid_url", f"{url!r} is not a valid URL: {exc}", url=url) from exc
    if parsed.scheme not in {"http", "https"}:
        raise FetchError(
            "invalid_url",
            f"{url!r} uses scheme {parsed.scheme!r}; only http and https are fetched",
            url=url,
        )
    if not parsed.host:
        raise FetchError("invalid_url", f"{url!r} names no host", url=url)
    return parsed


def _literal_address(host: str) -> IpAddress | None:
    try:
        return ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None


def _is_private_address(address: IpAddress) -> bool:
    """True for anything a PC on a home network can reach but the internet cannot."""
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        return _is_private_address(mapped)
    return any(address in network for network in _EXTRA_BLOCKED_NETWORKS)


def _refuse_if_private(address: IpAddress, url: httpx.URL) -> None:
    if _is_private_address(address):
        raise FetchError(
            "blocked_address",
            f"{url}: {address} is a private, loopback or metadata address; "
            "pass allow_private=True to fetch it",
            url=str(url),
        )


def _guard_target(url: httpx.URL, *, allow_private: bool) -> None:
    """Refuse an address the guard considers local, before any request is made."""
    if allow_private:
        return
    host = url.host or ""
    if host.lower() in _BLOCKED_HOSTNAMES:
        raise FetchError(
            "blocked_address",
            f"{url}: {host!r} is a cloud metadata name and is never fetched",
            url=str(url),
        )
    literal = _literal_address(host)
    if literal is not None:
        _refuse_if_private(literal, url)
        return
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise FetchError("dns", f"{url}: could not resolve {host!r}: {exc}", url=str(url)) from exc
    for info in infos:
        address = _literal_address(str(info[4][0]))
        if address is not None:
            _refuse_if_private(address, url)


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def _caused_by(exc: BaseException, kind: type[BaseException]) -> bool:
    current: BaseException | None = exc
    for _ in range(6):
        if current is None:
            return False
        if isinstance(current, kind):
            return True
        current = current.__cause__ or current.__context__
    return False


def _transport_error(exc: httpx.HTTPError, url: str) -> FetchError:
    detail = f"{type(exc).__name__}: {exc}"
    kind: FetchErrorKind = "transport"
    message = detail
    if isinstance(exc, httpx.TimeoutException):
        kind = "timeout"
    elif _caused_by(exc, ssl.SSLError):
        kind, message = "tls", f"TLS failure: {detail}"
    elif _caused_by(exc, socket.gaierror):
        kind, message = "dns", f"could not resolve the host name: {detail}"
    elif isinstance(exc, httpx.ConnectError):
        kind, message = "connection", f"could not connect: {detail}"
    elif isinstance(exc, httpx.TooManyRedirects):
        kind = "too_many_redirects"
    elif isinstance(exc, (httpx.UnsupportedProtocol, httpx.InvalidURL)):
        kind = "invalid_url"
    return FetchError(kind, f"{url}: {message}", url=url)


@cache
def _ssl_context() -> ssl.SSLContext:
    """One TLS context per process.

    Building it loads httpx's CA bundle and the machine's certificate store,
    which costs about a second on Windows. A fetch loop must not pay that per
    call, so the context is built once and reused; it is immutable afterwards
    and safe to share between connections.
    """
    return httpx.create_ssl_context()


def _read_body(
    response: httpx.Response, *, max_bytes: int, timeout_s: float
) -> tuple[bytes, list[str]]:
    """Read at most ``max_bytes`` from a streaming response, then stop reading."""
    chunks: list[bytes] = []
    warnings: list[str] = []
    total = 0
    deadline = time.monotonic() + timeout_s
    for chunk in response.iter_bytes():
        if not chunk:
            continue
        remaining = max_bytes - total
        if len(chunk) > remaining:
            chunks.append(chunk[:remaining])
            total = max_bytes
            warnings.append(f"body truncated at max_bytes={max_bytes}; later bytes were not read")
            break
        chunks.append(chunk)
        total += len(chunk)
        if time.monotonic() > deadline:
            raise FetchError(
                "timeout",
                f"{response.url}: the body did not finish within {timeout_s}s",
                url=str(response.url),
            )
    return b"".join(chunks), warnings


def _download(
    target: httpx.URL, *, max_bytes: int, timeout_s: float, allow_private: bool
) -> tuple[bytes, int, str, str, list[str]]:
    """GET ``target``, following redirects by hand so each hop is guarded."""
    current = target
    try:
        with httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(timeout_s),
            verify=_ssl_context(),
            headers={"User-Agent": USER_AGENT, "Accept": _ACCEPT},
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                with client.stream("GET", current) as response:
                    location = response.headers.get("location")
                    if response.is_redirect and location:
                        current = _parse_url(str(current.join(location)))
                        _guard_target(current, allow_private=allow_private)
                        continue
                    body, warnings = _read_body(response, max_bytes=max_bytes, timeout_s=timeout_s)
                    return (
                        body,
                        response.status_code,
                        str(response.url),
                        response.headers.get("content-type", ""),
                        warnings,
                    )
    except httpx.HTTPError as exc:
        raise _transport_error(exc, str(current)) from exc
    raise FetchError(
        "too_many_redirects",
        f"{target}: more than {MAX_REDIRECTS} redirects",
        url=str(target),
    )


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

ExtractionKind = Literal["html", "pdf", "json", "text", "binary"]

_HTML_TYPES: Final[frozenset[str]] = frozenset(
    {"text/html", "application/xhtml+xml", "application/vnd.wap.xhtml+xml"}
)
_PDF_TYPES: Final[frozenset[str]] = frozenset({"application/pdf", "application/x-pdf"})
_JSON_TYPES: Final[frozenset[str]] = frozenset({"application/json", "text/json"})
_GENERIC_TYPES: Final[frozenset[str]] = frozenset(
    {
        "",
        "application/octet-stream",
        "binary/octet-stream",
        "application/unknown",
        "unknown/unknown",
    }
)

_DROP_TAGS: Final[tuple[str, ...]] = (
    "script",
    "style",
    "noscript",
    "svg",
    "iframe",
    "nav",
    "footer",
    "aside",
    "form",
)

_BLOCK_TAGS: Final[frozenset[str]] = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
    }
)

_WHITESPACE: Final = re.compile(r"\s+")
_SNIFF_BYTES: Final = 2048

CHALLENGE_MAX_CHARS: Final = 512
"""A challenge interstitial is tiny; a real page this short is possible but rare."""

_CHALLENGE_MARKERS: Final[tuple[str, ...]] = (
    "checking your browser",
    "recaptcha",
    "just a moment",
    "enable javascript and cookies to continue",
    "attention required",
    "verify you are human",
    "are you a robot",
    "cf-browser-verification",
    "ddos protection by",
    "access to this page has been denied",
    "unusual traffic from your computer network",
)
"""Phrases a challenge interstitial uses. Matched against title plus body."""


def is_challenge_text(text: str, title: str = "") -> bool:
    """True for a browser challenge interstitial, never for a small real page.

    The rule is deliberately conjunctive: a tiny body **and** a phrase a
    challenge page uses. Size alone would refuse a genuine short page (a
    status line, a one-paragraph abstract), and a phrase alone would refuse an
    article *about* CAPTCHAs. The reCAPTCHA interstitial round 3 captured was
    both: 132 bytes, titled "Checking your browser - reCAPTCHA". The fetch
    layer uses this to refuse the capture, and the cache uses it to refuse to
    reuse one taken by an older build.
    """
    if len(text) > CHALLENGE_MAX_CHARS:
        return False
    haystack = f"{title}\n{text}".casefold()
    return any(marker in haystack for marker in _CHALLENGE_MARKERS)


@dataclass(frozen=True)
class _Extraction:
    text: str
    extractor_version: str
    extractor_ok: bool
    warnings: tuple[str, ...] = ()
    title: str = ""


def _media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def _charset(content_type: str) -> str:
    for part in content_type.split(";")[1:]:
        name, _, value = part.partition("=")
        if name.strip().lower() == "charset":
            charset = value.strip().strip('"').strip("'")
            if charset:
                return charset
    return "utf-8"


def _decode(body: bytes, encoding: str) -> str:
    try:
        return body.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return body.decode("utf-8", errors="replace")


def _collapse(raw: str) -> str:
    """One line of text: entities decoded, every whitespace run a single space."""
    return _WHITESPACE.sub(" ", raw).strip()


def _classify(media: str, body: bytes) -> ExtractionKind:
    if media in _HTML_TYPES:
        return "html"
    if media in _PDF_TYPES:
        return "pdf"
    if media in _JSON_TYPES or media.endswith("+json"):
        return "json"
    if media.startswith("text/"):
        return "text"
    if media in _GENERIC_TYPES:
        return _sniff(body)
    return "binary"


def _sniff(body: bytes) -> ExtractionKind:
    head = body[:_SNIFF_BYTES].lstrip(b"\xef\xbb\xbf").lstrip().lower()
    if head.startswith(b"<!doctype html") or b"<html" in head:
        return "html"
    if body.startswith(b"%PDF-"):
        return "pdf"
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        return "binary"
    return "text"


def _drop(element: Element) -> None:
    if element.getparent() is None:
        return
    drop_tree = getattr(element, "drop_tree", None)
    if callable(drop_tree):
        drop_tree()  # keeps the tail text, unlike parent.remove()
    else:  # pragma: no cover - lxml.html always provides drop_tree
        element.getparent().remove(element)


def _row_text(row: Element) -> str:
    """One table row as one line: its cells joined, never split into paragraphs.

    A cell is a block element, so the generic walk puts the value and the year
    on separate lines and a validator reading a window cannot see them
    together. The row is the unit a table actually asserts, so it is rendered
    as one.
    """
    cells: list[str] = []
    for cell in row:
        tag = cell.tag if isinstance(cell.tag, str) else ""
        if tag not in {"td", "th"}:
            continue
        text = _collapse(" ".join(cell.itertext()))
        if text:
            cells.append(text)
    return " | ".join(cells)


def _flatten(root: Element) -> str:  # noqa: C901 - the table-row branch is the 11th
    """Turn a subtree into paragraphs: one block element, one paragraph."""
    paragraphs: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        text = _collapse("".join(buffer))
        buffer.clear()
        if text:
            paragraphs.append(text)

    def walk(element: Element) -> None:
        tag = element.tag if isinstance(element.tag, str) else ""
        if tag == "tr":
            flush()
            row = _row_text(element)
            if row:
                paragraphs.append(row)
            if element.tail:
                buffer.append(element.tail)
            return
        block = tag in _BLOCK_TAGS
        if block:
            flush()
        if element.text:
            buffer.append(element.text)
        for child in element:
            walk(child)
        if block:
            flush()
        if element.tail:
            buffer.append(element.tail)

    walk(root)
    flush()
    return "\n\n".join(paragraphs)


def _main_root(doc: Element) -> Element:
    for xpath in ("//article", "//main"):
        found = doc.xpath(xpath)
        if found:
            return found[0]
    body = doc.find(".//body")
    return body if body is not None else doc


def _document_title(doc: Element) -> str:
    """The page's own ``<title>``, collapsed and bounded. Never guessed."""
    try:
        raw = doc.findtext(".//title") or ""
    except (AttributeError, etree.LxmlError):  # pragma: no cover - defensive
        return ""
    return _collapse(raw)[:300]


def _extract_html(body: bytes) -> _Extraction:
    try:
        doc = lxml_html.fromstring(body)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError) as exc:
        return _Extraction("", HTML_EXTRACTOR, False, (f"html parse failed: {exc}",))
    title = _document_title(doc)
    for tag in _DROP_TAGS:
        for element in list(doc.iter(tag)):
            _drop(element)
    text = _flatten(_main_root(doc))
    warnings: tuple[str, ...] = ()
    if not text:
        warnings = ("no text extracted from the html",)
    return _Extraction(text, HTML_EXTRACTOR, True, warnings, title)


def _clean_lines(raw: str) -> str:
    lines = (_collapse(line) for line in raw.splitlines())
    return "\n".join(line for line in lines if line)


def _extract_pdf(body: bytes) -> _Extraction:
    try:
        reader = PdfReader(io.BytesIO(body))
    except Exception as exc:  # a broken pdf is data, not a crash
        return _Extraction(
            "", PDF_EXTRACTOR, False, (f"pdf parse failed: {type(exc).__name__}: {exc}",)
        )
    if reader.is_encrypted:
        try:
            unlocked = bool(reader.decrypt(""))
        except Exception:
            unlocked = False
        if not unlocked:
            return _Extraction("", PDF_EXTRACTOR, False, ("pdf is encrypted and needs a password",))
    try:
        page_count = len(reader.pages)
    except Exception as exc:
        return _Extraction(
            "", PDF_EXTRACTOR, False, (f"pdf page tree is unreadable: {type(exc).__name__}",)
        )
    warnings: list[str] = []
    pages: list[str] = []
    for index in range(page_count):
        try:
            pages.append(_clean_lines(reader.pages[index].extract_text() or ""))
        except Exception as exc:
            warnings.append(f"page {index + 1}: text extraction failed: {type(exc).__name__}")
            pages.append("")
    text = "\n\n".join(page for page in pages if page)
    if not text:
        warnings.append("pdf has no extractable text; it may be a scan")
        return _Extraction("", PDF_EXTRACTOR, False, tuple(warnings))
    return _Extraction(text, PDF_EXTRACTOR, True, tuple(warnings))


def _extract_json(body: bytes, encoding: str) -> _Extraction:
    raw = _decode(body, encoding)
    try:
        value = json.loads(raw)
    except ValueError as exc:
        return _Extraction(raw, JSON_EXTRACTOR, False, (f"json parse failed: {exc}",))
    return _Extraction(json.dumps(value, indent=2, ensure_ascii=False), JSON_EXTRACTOR, True)


def _extract(body: bytes, content_type: str) -> _Extraction:
    media = _media_type(content_type)
    kind = _classify(media, body)
    if kind == "html":
        return _extract_html(body)
    if kind == "pdf":
        return _extract_pdf(body)
    if kind == "json":
        return _extract_json(body, _charset(content_type))
    if kind == "text":
        return _Extraction(_decode(body, _charset(content_type)), TEXT_EXTRACTOR, True)
    return _Extraction(
        "",
        NONE_EXTRACTOR,
        False,
        (f"unsupported content type {media or 'none'!r}; the body was not extracted",),
    )


# ---------------------------------------------------------------------------
# The call
# ---------------------------------------------------------------------------


def fetch(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    allow_private: bool = False,
) -> FetchResult:
    """Fetch ``url`` and return its extracted text.

    Raises :class:`FetchError` for a transport failure or a refused address;
    every HTTP response, whatever its status, comes back as a
    :class:`FetchResult`.
    """
    if max_bytes < 1:
        raise ValueError(f"max_bytes must be at least 1, got {max_bytes}")
    if timeout_s <= 0:
        raise ValueError(f"timeout_s must be positive, got {timeout_s}")
    target = _parse_url(url)
    _guard_target(target, allow_private=allow_private)
    body, status, final_url, content_type, warnings = _download(
        target, max_bytes=max_bytes, timeout_s=timeout_s, allow_private=allow_private
    )
    extraction = _extract(body, content_type)
    all_warnings = tuple(warnings) + extraction.warnings
    challenge = is_challenge_text(extraction.text, extraction.title)
    if challenge:
        all_warnings += (
            "browser challenge page ("
            f"{extraction.title or 'no title'}): the body is an interstitial, not the "
            "document; the capture was refused",
        )
        extraction = _Extraction("", extraction.extractor_version, False, (), extraction.title)
    return FetchResult(
        url=url,
        final_url=final_url,
        status=status,
        content_type=content_type,
        fetched_at=utc_now(),
        body_sha256=hashlib.sha256(body).hexdigest(),
        text=extraction.text,
        text_chars=len(extraction.text),
        extractor_version=extraction.extractor_version,
        extractor_ok=extraction.extractor_ok,
        warnings=all_warnings,
        challenge=challenge,
        title=extraction.title,
    )


FETCH_TOOL = Tool(
    name="fetch",
    fn=fetch,
    description=(
        "Fetch a URL and extract its text. Returns status, final URL, the extracted "
        "text and an extractor version so the text can be snapshotted and re-checked."
    ),
    input_model=FetchInput,
    effect="external",
    # Above the default 20 s request timeout: the httpx timeout should fire
    # first and produce a typed FetchError, and this is the backstop if it does not.
    timeout_s=25.0,
)
