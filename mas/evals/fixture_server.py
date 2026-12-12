"""A loopback HTTP fixture server: every fetch test and eval runs offline.

One stdlib :class:`~http.server.ThreadingHTTPServer` bound to ``127.0.0.1`` on
an ephemeral port, serving a fixed set of routes. Nothing here can reach the
internet and nothing here listens on any interface a network could reach.

The context manager closes the listening socket and joins the serving thread,
so a failing test cannot leave a listener behind; handlers run on daemon
threads, so a route that is still sleeping does not hold the shutdown up.

The PDF routes are built here too: :func:`make_pdf` writes a one-page PDF by
hand (no writer dependency, no binary fixture in the repository) and
:func:`make_encrypted_pdf` uses pypdf to produce a file that only a password
can open.
"""

from __future__ import annotations

import io
import json
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Final, cast

BIG_BODY_BYTES: Final = 2 * 1024 * 1024
SLOW_DELAY_S: Final = 2.0

HTML_PAGE: Final = b"""<!doctype html>
<html>
  <head>
    <title>Budget report</title>
    <style>.hidden { display: none } /* STYLE_RULE */</style>
    <script>window.__tracker = "SCRIPT_BODY"; alert("SCRIPT_BODY");</script>
  </head>
  <body>
    <nav><a href="/elsewhere">NAV_LINK</a></nav>
    <main>
      <article>
        <h1>Committee approves the budget</h1>
        <p>The committee approved the budget on Tuesday after a long debate.</p>
        <p>A second paragraph carries the number: 42 million.</p>
      </article>
      <aside>ASIDE_NOISE</aside>
    </main>
    <footer>FOOTER_NOISE</footer>
    <form action="/q"><input name="q"><button>FORM_NOISE</button></form>
    <noscript>NOSCRIPT_NOISE</noscript>
  </body>
</html>
"""

ENTITIES_PAGE: Final = b"""<html><body>
<p>Tom &amp; Jerry &mdash; a &quot;classic&quot;.</p>
<p>N&nbsp;B&nbsp;S&nbsp;P</p>
<p>First   paragraph   with    spaces.</p>
<p>Second paragraph.</p>
</body></html>
"""

JSON_BODY: Final = b'{"name": "alpha", "count": 3, "nested": {"ok": true}, "items": [1, 2]}'

CHALLENGE_PAGE: Final = b"""<html>
  <head><title>Checking your browser - reCAPTCHA</title></head>
  <body><p>This process is automatic. Your browser will redirect shortly.</p></body>
</html>
"""

TINY_PAGE: Final = b"<html><body><p>Acme reported 42 million in 2024.</p></body></html>"

TABLE_PAGE: Final = b"""<html><body>
<table>
  <tr><th>Country</th><th>Metric</th><th>Value</th><th>Year</th></tr>
  <tr><td>Japan</td><td>Nominal GDP</td><td>$4.03T</td><td>( 2024 )</td></tr>
</table>
</body></html>
"""

NOT_FOUND_PAGE: Final = (
    b"<!doctype html><html><body><h1>Not Found</h1><p>gone fishing</p></body></html>"
)

PDF_TEXT: Final = "Hello PDF from the fixture"

CHAT_COMPLETION: Final = json.dumps(
    {
        "id": "chatcmpl-fixture",
        "object": "chat.completion",
        "created": 0,
        "model": "fixture-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }
).encode("utf-8")
"""The one Chat Completions answer the fixture serves (phase 13).

It exists so the three gateway base-URL shapes can be checked against a real
socket: the path the request reaches is the fact under test, not a helper's
string. The body is the smallest completion the adapter parses.
"""


def make_pdf(text: str) -> bytes:
    """A one-page PDF whose content stream holds ``text``.

    Written by hand because pypdf can read a PDF but not author text into one,
    and a checked-in binary fixture would be opaque in review.
    """
    content = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


def make_encrypted_pdf(password: str = "hunter2") -> bytes:
    """A PDF that no reader can open without ``password``."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt(password)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def make_broken_pdf() -> bytes:
    return b"%PDF-1.4\nthis is not a pdf body\n"


@dataclass(frozen=True)
class Route:
    """One path the fixture server answers."""

    status: int
    content_type: str
    body: bytes
    delay_s: float = 0.0
    headers: tuple[tuple[str, str], ...] = ()


class _FixtureServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    routes: dict[str, Route]
    posts: list[str]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mas-fixture/1"
    # Windows loopback plus Nagle adds ~150 ms per response; the fixtures exist
    # to measure the client, not the kernel's small-write timer.
    disable_nagle_algorithm = True

    def do_GET(self) -> None:
        server = cast(_FixtureServer, self.server)
        route = server.routes.get(self.path.split("?", 1)[0])
        if route is None:
            route = Route(404, "text/plain", b"no such fixture route")
        if route.delay_s:
            time.sleep(route.delay_s)
        try:
            self.send_response(route.status)
            self.send_header("Content-Type", route.content_type)
            self.send_header("Content-Length", str(len(route.body)))
            for name, value in route.headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(route.body)
        except OSError:
            # A client that stopped reading mid-body (the byte-cap case) closes
            # the socket under us; that is the fixture working as intended.
            self.close_connection = True

    def do_POST(self) -> None:
        server = cast(_FixtureServer, self.server)
        server.posts.append(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        path = self.path.split("?", 1)[0]
        if path == "/v1/chat/completions":
            status, content_type, body = 200, "application/json", CHAT_COMPLETION
        else:
            status, content_type, body = 404, "text/plain", b"no such fixture route"
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:  # pragma: no cover - a client that stopped reading
            self.close_connection = True

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except ConnectionError:
            # The client walked away from a keep-alive connection, which is what
            # the byte-cap case does on purpose. Not a fixture failure.
            self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:
        """Silence the per-request logging; the eval output is the report."""

    def log_error(self, format: str, *args: Any) -> None:
        """Same: a refused write is not a fixture failure."""


class FixtureServer:
    """A running fixture server. Use it as a context manager."""

    def __init__(self) -> None:
        self._server = _FixtureServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="mas-fixture", daemon=True
        )
        self._server.routes = self._routes()
        self._server.posts = []
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def posted_paths(self) -> list[str]:
        """Every path a POST reached, in order (phase 13's request-path check)."""
        return list(self._server.posts)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)

    def __enter__(self) -> FixtureServer:  # noqa: PYI034 - Self is Python 3.11+
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _routes(self) -> dict[str, Route]:
        big = b"0123456789abcdef" * (BIG_BODY_BYTES // 16)
        return {
            "/html": Route(200, "text/html; charset=utf-8", HTML_PAGE),
            "/html-octet": Route(200, "application/octet-stream", HTML_PAGE),
            "/entities": Route(200, "text/html; charset=utf-8", ENTITIES_PAGE),
            "/challenge": Route(200, "text/html; charset=utf-8", CHALLENGE_PAGE),
            "/tiny": Route(200, "text/html; charset=utf-8", TINY_PAGE),
            "/table": Route(200, "text/html; charset=utf-8", TABLE_PAGE),
            "/json": Route(200, "application/json", JSON_BODY),
            "/ok": Route(200, "text/plain; charset=utf-8", b"ok"),
            "/slow": Route(200, "text/plain; charset=utf-8", b"slow but fine", SLOW_DELAY_S),
            "/big": Route(200, "text/plain; charset=utf-8", big),
            "/missing": Route(404, "text/html; charset=utf-8", NOT_FOUND_PAGE),
            "/broken": Route(500, "text/html; charset=utf-8", NOT_FOUND_PAGE),
            "/binary": Route(200, "image/png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64),
            "/pdf": Route(200, "application/pdf", make_pdf(PDF_TEXT)),
            "/pdf-encrypted": Route(200, "application/pdf", make_encrypted_pdf()),
            "/pdf-broken": Route(200, "application/pdf", make_broken_pdf()),
            "/redirect": Route(302, "text/plain", b"", headers=(("Location", self.url("/ok")),)),
        }
