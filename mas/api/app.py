"""The v2 HTTP API: runs, claims, evidence, trace and the SSE stream.

The contract is ``docs/CONTRACTS.md``; this module implements it rather than
inventing a second shape. Everything a browser sees is read from the run's own
state, its trace and its ledger - the API never keeps a parallel copy of a run's
history that could drift from what the CLI wrote.

Three surfaces are deliberately different from the rest:

* ``GET /`` is the phase-5 dashboard: one HTML page and its static assets, with
  no build step. ``GET /api`` is the JSON index that used to live at ``/``, so
  the endpoint map is still readable without the page.
* ``GET /runs/{run_id}/stream`` is Server-Sent Events (contract §6): one frame
  per trace event, ``id:`` is the event ``seq``, ``event:`` is the kind, and
  ``data:`` is the complete event object. It closes after the terminal event.
* ``GET /health`` is the only route that answers without a token when one is
  configured. It reports a boolean ``provider_configured`` and never the key,
  the base URL's credentials or a token.

Local-first security is the default: bind loopback, no CORS, a 1 MB body cap
and typed errors instead of stack traces. A non-loopback bind is refused unless
``MAS_API_TOKEN`` is set, and then every route except ``/health`` requires
``Authorization: Bearer <token>``.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path as FilePath
from typing import Annotated, Any, Final

from fastapi import APIRouter, FastAPI, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mas import __version__
from mas.api.config import ApiConfig
from mas.api.errors import ApiError, ManagerClosedError, error_body
from mas.api.manager import DEFAULT_MAX_QUEUED, RunManager
from mas.api.sse import parse_last_event_id
from mas.dashboard import STATIC_DIR
from mas.runtime.computer import COMPUTER_NOT_ALLOWED_MESSAGE
from mas.runtime.research import (
    DEEP_MODE,
    DEEP_SOURCE_CEILING,
    DEFAULT_MAX_SOURCES,
    SourceCapError,
    resolve_source_cap,
)
from mas.settings import (
    COMPUTER_DEFAULT_MAX_ACTIONS,
    COMPUTER_MAX_ACTIONS_CAP,
    Settings,
    load_settings,
)
from mas.voice import VoiceUnavailable, synthesize, transcribe

log = logging.getLogger("mas.api")

DASHBOARD_DIR: Final[FilePath] = STATIC_DIR
"""The phase-5 page and its assets: plain files, served as they sit on disk."""

RUN_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
CRLF: Final = chr(13) + chr(10)
CAPTURE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.png$"
CLAIM_ID_PATTERN = r"^c_[0-9A-HJKMNP-TV-Z]{26}$"
SOURCE_ID_PATTERN = r"^s_[0-9A-HJKMNP-TV-Z]{26}$"
QUESTION_MAX_CHARS = 2_000
BRIEF_MAX_CHARS = 4_000
MAX_SOURCES_CAP = 10
MAX_QUESTION_FIELD = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=QUESTION_MAX_CHARS)
]
MAX_BRIEF_FIELD = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=BRIEF_MAX_CHARS)
]
RunId = Annotated[str, Path(pattern=RUN_ID_PATTERN)]
CaptureName = Annotated[str, Path(pattern=CAPTURE_PATTERN)]
ClaimId = Annotated[str, Path(pattern=CLAIM_ID_PATTERN)]
SourceId = Annotated[str, Path(pattern=SOURCE_ID_PATTERN)]


class SubmitRunRequest(BaseModel):
    """``POST /runs``: a question for research, a brief for a build, a task for a computer run.

    The three fields are separate on purpose. A build's brief is not a question
    and is allowed to be longer; a computer task is not a question either. A run
    that could put one into another's field would make ``GET /runs`` rows lie
    about what a run was asked for. ``allow_computer`` is the explicit
    permission: mode ``computer`` without it is a 403 with a typed body.
    """

    model_config = ConfigDict(extra="forbid")

    question: MAX_QUESTION_FIELD | None = None
    brief: MAX_BRIEF_FIELD | None = None
    task: MAX_QUESTION_FIELD | None = None
    mode: str = Field(default="research", pattern=r"^(research|deep|build|computer)$")
    max_sources: int | None = Field(default=None, ge=1)
    """How many pages the run may capture.

    Absent means the mode's own default: four for a research run, the configured
    deep cap for a deep one. No ceiling is set here: the mode is what decides
    the cap, so the cap is checked where the mode is known, and a refusal names
    the ceiling it crossed rather than repeating a field's own bound.
    """
    allow_computer: bool = False
    max_actions: int = Field(
        default=COMPUTER_DEFAULT_MAX_ACTIONS, ge=1, le=COMPUTER_MAX_ACTIONS_CAP
    )
    fresh: bool = False
    """Bypass the source cache for this research run (phase 15).

    Every page is fetched from the network even when the ledger captured it
    inside the freshness window. Recorded on the run, so the trace and the state
    both say why the run fetched pages the cache already had.
    """
    follow_up_of: str | None = Field(default=None, pattern=RUN_ID_PATTERN)
    """The research run whose captured evidence this question stands on (phase 32).

    The new run inherits the parent's captures that still answer the new
    question's terms and are inside the cache policy; it never inherits the
    parent's claims. Refused with 422 when the parent is missing, of another
    mode, still running, or combined with ``fresh``.
    """


class SpeakRequest(BaseModel):
    """``POST /voice/speak``: the text to read aloud."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=4_000)


class SaveRunRequest(BaseModel):
    """``POST /runs/{run_id}/save``: the name to file one finished answer under.

    An absent body or an empty title means "use the question", so the dashboard
    can star an answer without inventing a name for it.
    """

    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="", max_length=200)


class _BodyTooLarge(Exception):
    """Internal: the request body crossed the cap while being read."""


def _source_cap(payload: SubmitRunRequest, settings: Settings) -> int:
    """The cap this request starts with, or the 422 that says why it cannot.

    Research keeps the cap it has always had; a deep run may ask for anything up
    to the hard ceiling. A cap the mode does not allow is refused rather than
    clamped, so a client that asked for 150 sources is not told a 100-source run
    is the run it asked for.
    """
    if payload.mode == DEEP_MODE:
        try:
            return resolve_source_cap(
                DEEP_MODE,
                payload.max_sources,
                default_sources=settings.deep.default_sources,
            )
        except SourceCapError as exc:
            raise ApiError(str(exc), kind="invalid_request", status_code=422) from exc
    cap = DEFAULT_MAX_SOURCES if payload.max_sources is None else payload.max_sources
    if cap > MAX_SOURCES_CAP:
        raise ApiError(
            f"a research run captures at most {MAX_SOURCES_CAP} sources; deep mode is "
            f"the mode that goes as far as {DEEP_SOURCE_CEILING}",
            kind="invalid_request",
            status_code=422,
        )
    return cap


def _error_response(
    status_code: int,
    kind: str,
    message: str,
    *,
    fields: list[dict[str, Any]] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        error_body(kind, message, fields=fields),
        status_code=status_code,
        headers=dict(headers) if headers else None,
    )


class TokenAuthMiddleware:
    """Require ``Authorization: Bearer <token>`` on every route but ``/health``."""

    def __init__(self, app: ASGIApp, *, token: str) -> None:
        self.app = app
        self._token = token
        self._exempt = frozenset({"/health"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") in self._exempt:
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, value = raw.partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(value.strip(), self._token):
            response = _error_response(
                401,
                "unauthorized",
                "this API requires a bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class BodyLimitMiddleware:
    """Refuse a request body above ``max_bytes`` even without a Content-Length."""

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self._max = max_bytes

    async def __call__(  # noqa: C901 - one linear read of the ASGI stream
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                if int(declared) > self._max:
                    await self._refuse(scope, receive, send)
                    return
            except ValueError:
                await self._refuse(scope, receive, send)
                return
        received = 0
        started = False

        async def counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max:
                    raise _BodyTooLarge
            return message

        async def tracked(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counted, tracked)
        except _BodyTooLarge:
            if started:  # pragma: no cover - the body is read before any response
                return
            await self._refuse(scope, receive, send)

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = _error_response(
            413,
            "payload_too_large",
            f"request body exceeds the {self._max}-byte cap",
        )
        await response(scope, receive, send)


class TimeoutMiddleware:
    """Bound a request's handler time, except for the long-lived SSE stream.

    The timeout is a backstop against a wedged handler, not a latency policy:
    reads are local files. A challenge may spend minutes in a model call, so it
    gets its own, larger cap. The stream is exempt by design - it is supposed to
    stay open for the length of a run.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        default_s: float,
        overrides: Mapping[str, float] | None = None,
        exempt_suffixes: Sequence[str] = ("/stream",),
    ) -> None:
        self.app = app
        self._default = default_s
        self._overrides = dict(overrides or {})
        self._exempt = tuple(exempt_suffixes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path", ""))
        if any(path.endswith(suffix) for suffix in self._exempt):
            await self.app(scope, receive, send)
            return
        timeout = self._default
        for suffix, value in self._overrides.items():
            if path.endswith(suffix):
                timeout = value
                break
        started = False

        async def tracked(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await asyncio.wait_for(self.app(scope, receive, tracked), timeout=timeout)
        except TimeoutError:
            if started:  # pragma: no cover - a response already went out
                return
            response = _error_response(
                504,
                "timeout",
                f"the handler did not finish within {timeout:g}s",
            )
            await response(scope, receive, send)


def _manager(request: Request) -> RunManager:
    manager = getattr(request.app.state, "manager", None)
    if not isinstance(manager, RunManager):
        raise ManagerClosedError()
    return manager


def _config(request: Request) -> ApiConfig:
    config = getattr(request.app.state, "config", None)
    if not isinstance(config, ApiConfig):  # pragma: no cover - create_app always sets it
        raise ApiError("the server has no configuration", status_code=500, kind="internal")
    return config


async def _audio_part(request: Request) -> tuple[bytes, str]:
    """The first file part of a multipart request, parsed with the stdlib.

    ``python-multipart`` is a FastAPI extra, not a v2 dependency, so an
    ``UploadFile`` parameter would make this endpoint need an install step that
    pyproject does not declare. The ``email`` parser reads a normal multipart
    body (which httpx and a browser both produce), and a body that is not
    multipart gets a typed 415 instead of a stack trace.
    """
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise ApiError(
            'send the audio as multipart/form-data in a field named "audio"',
            kind="invalid_request",
            status_code=415,
        )
    body = await request.body()
    if not body:
        raise ApiError("no audio received", kind="invalid_request", status_code=422)
    head = ("Content-Type: " + content_type + CRLF + "MIME-Version: 1.0" + CRLF + CRLF).encode(
        "latin-1"
    )
    try:
        message = BytesParser(policy=policy.default).parsebytes(head + body)
    except Exception as exc:
        raise ApiError(
            "the multipart body could not be read", kind="invalid_request", status_code=422
        ) from exc
    if not message.is_multipart():
        raise ApiError("the body is not multipart", kind="invalid_request", status_code=422)
    fallback: tuple[bytes, str] | None = None
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        decoded = part.get_payload(decode=True)
        data = decoded if isinstance(decoded, bytes) else b""
        if not data:
            continue
        filename = part.get_filename() or ""
        if filename or part.get_content_type().startswith("audio/"):
            return data, filename or "speech.webm"
        fallback = fallback or (data, "speech.webm")
    if fallback is not None:
        return fallback
    raise ApiError(
        "no audio part found in the multipart body", kind="invalid_request", status_code=422
    )


def _voice_error(exc: VoiceUnavailable) -> ApiError:
    """Map a voice refusal to the honest status: bad input is not "unavailable".

    ``VoiceUnavailable`` covers two different things. A missing optional extra
    (or a SAPI failure) means speech cannot run here, and is a 501 with
    ``voice_unavailable``. An unusable upload - undecodable audio, no words, too
    long - is a request problem on a working service, and is a 422 instead of
    claiming the feature does not exist.
    """
    if exc.kind == "input":
        return ApiError(exc.message, kind="invalid_request", status_code=422)
    return ApiError(exc.message, kind="voice_unavailable", status_code=501)


def _routes() -> APIRouter:  # noqa: C901, PLR0915 - one route per endpoint, no branching
    router = APIRouter()

    @router.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        """The phase-5 page. One file, no build step, no network at runtime."""
        page = DASHBOARD_DIR / "index.html"
        return FileResponse(
            page,
            media_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/api")
    async def index() -> dict[str, Any]:
        """The API's own map, for a caller that does not want the page."""
        return {
            "name": "mas-api",
            "version": __version__,
            "dashboard": "/",
            "endpoints": [
                {"method": "GET", "path": "/", "description": "the dashboard page"},
                {"method": "GET", "path": "/api", "description": "this index"},
                {"method": "GET", "path": "/health", "description": "version, breakers, queue"},
                {"method": "POST", "path": "/runs", "description": "start a run"},
                {"method": "GET", "path": "/runs", "description": "list runs"},
                {"method": "GET", "path": "/runs/{run_id}", "description": "one run"},
                {"method": "GET", "path": "/saved", "description": "saved answers, newest first"},
                {
                    "method": "POST",
                    "path": "/runs/{run_id}/save",
                    "description": "name a finished answer",
                },
                {
                    "method": "DELETE",
                    "path": "/runs/{run_id}/save",
                    "description": "forget a saved answer's name",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/export.html",
                    "description": "one answer as one self-contained HTML file",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/stream",
                    "description": "SSE; Last-Event-ID replays inclusively",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/claims",
                    "description": "claims with latest verdicts",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/claims/{claim_id}",
                    "description": "one claim and every verdict version",
                },
                {
                    "method": "POST",
                    "path": "/runs/{run_id}/claims/{claim_id}/challenge",
                    "description": "append a verdict version",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/sources",
                    "description": "every source, with its analysis state",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/sources/{source_id}",
                    "description": "snapshot metadata and text",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/trace",
                    "description": "events, 500 per page, cursor by seq",
                },
                {
                    "method": "POST",
                    "path": "/runs/{run_id}/cancel",
                    "description": "ask a run to stop",
                },
                {
                    "method": "POST",
                    "path": "/runs/{run_id}/resume",
                    "description": "continue a failed or interrupted run from where it stopped",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/files",
                    "description": "a build's generated files",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/files/{path}",
                    "description": "one build file, UTF-8 text, size-capped",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/artifacts/page.html",
                    "description": "the built page, for a sandboxed preview",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/actions",
                    "description": "a computer run's action audit, captures and budget",
                },
                {
                    "method": "GET",
                    "path": "/runs/{run_id}/captures/{name}",
                    "description": "one PNG a computer run captured",
                },
                {
                    "method": "POST",
                    "path": "/voice/transcribe",
                    "description": "multipart audio to text (501 without the voice extra)",
                },
                {
                    "method": "POST",
                    "path": "/voice/speak",
                    "description": "text to WAV (501 without the voice extra)",
                },
            ],
        }

    @router.get("/health")
    async def health(request: Request) -> Any:
        return _manager(request).health()

    @router.post("/runs", status_code=202)
    async def create_run(  # noqa: C901 - one branch per mode, like the routes above
        payload: SubmitRunRequest, request: Request
    ) -> dict[str, Any]:
        manager = _manager(request)
        if payload.fresh and payload.mode not in {"research", DEEP_MODE}:
            raise ApiError(
                "fresh applies to a research run: it is the run that fetches pages",
                kind="invalid_request",
                status_code=422,
            )
        if payload.follow_up_of and payload.mode != "research":
            raise ApiError(
                "follow_up_of applies to a research run: it is the run whose captured "
                "evidence the new question stands on",
                kind="invalid_request",
                status_code=422,
            )
        if payload.follow_up_of and payload.fresh:
            raise ApiError(
                "a follow-up cannot bypass the cache: follow_up_of reuses its parent's "
                "captures only while the cache policy allows it, so fresh cannot be set",
                kind="invalid_request",
                status_code=422,
            )
        cap = _source_cap(payload, manager.settings)
        if payload.mode == "computer":
            if payload.question is not None or payload.brief is not None:
                raise ApiError(
                    "a computer run takes a task, not a question or a brief",
                    kind="invalid_request",
                    status_code=422,
                )
            task = (payload.task or "").strip()
            if not task:
                raise ApiError(
                    'a computer run needs a task: send {"mode": "computer", "task": ...}',
                    kind="invalid_request",
                    status_code=422,
                )
            if not payload.allow_computer:
                raise ApiError(
                    COMPUTER_NOT_ALLOWED_MESSAGE,
                    kind="computer_not_allowed",
                    status_code=403,
                )
            submission = await asyncio.to_thread(
                manager.submit,
                task,
                mode="computer",
                allow_computer=True,
                max_actions=payload.max_actions,
            )
            return {"run_id": submission.run_id, "status": submission.status}
        if payload.allow_computer or payload.task is not None:
            raise ApiError(
                "allow_computer and task are only used by a computer run",
                kind="invalid_request",
                status_code=422,
            )
        if payload.mode == "build":
            brief = (payload.brief or payload.question or "").strip()
            if not brief:
                raise ApiError(
                    'a build run needs a brief: send {"mode": "build", "brief": ...}',
                    kind="invalid_request",
                    status_code=422,
                )
            submission = await asyncio.to_thread(
                manager.submit,
                brief,
                mode="build",
                brief=brief,
                max_sources=cap,
            )
            return {"run_id": submission.run_id, "status": submission.status}
        if payload.brief is not None:
            raise ApiError(
                "a brief is only used by a build run; a research run takes a question",
                kind="invalid_request",
                status_code=422,
            )
        if not payload.question:
            raise ApiError(
                "a research run needs a question",
                kind="invalid_request",
                status_code=422,
            )
        submission = await asyncio.to_thread(
            manager.submit,
            payload.question,
            mode=payload.mode,
            max_sources=cap,
            fresh=payload.fresh,
            follow_up_of=payload.follow_up_of or "",
        )
        return {"run_id": submission.run_id, "status": submission.status}

    @router.get("/runs")
    async def list_runs(
        request: Request, limit: int = Query(default=50, ge=1, le=200)
    ) -> dict[str, Any]:
        runs = _manager(request).list_runs(limit)
        return {"runs": [run.model_dump(mode="json") for run in runs], "count": len(runs)}

    @router.get("/runs/{run_id}")
    async def run_detail(request: Request, run_id: RunId) -> dict[str, Any]:
        return _manager(request).detail(run_id)

    @router.get("/saved")
    async def list_saved(request: Request) -> dict[str, Any]:
        """Every named answer, newest save first, in the same shape ``GET /runs`` uses."""
        return _manager(request).saved()

    @router.post("/runs/{run_id}/save")
    async def save_run(
        request: Request, run_id: RunId, payload: SaveRunRequest | None = None
    ) -> dict[str, Any]:
        """Name a finished research answer. Metadata only: nothing about the run changes."""
        title = payload.title if payload is not None else ""
        return _manager(request).save(run_id, title)

    @router.delete("/runs/{run_id}/save")
    async def forget_run(request: Request, run_id: RunId) -> dict[str, Any]:
        """Forget the name. The answer and its evidence stay exactly as they were."""
        return _manager(request).unsave(run_id)

    @router.get("/runs/{run_id}/export.html")
    async def export_run(request: Request, run_id: RunId) -> Response:
        """One answer as one file: the question, the answer, every cited quote and source.

        Served as a download because it is meant to be a file: no script, no font,
        no network, and the CSP repeats the document's own promise that there is
        nothing for it to fetch.
        """
        document = _manager(request).export_document(run_id)
        return Response(
            content=document.html.encode("utf-8"),
            media_type="text/html; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{document.filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    @router.get("/runs/{run_id}/files")
    async def build_files(request: Request, run_id: RunId) -> dict[str, Any]:
        return _manager(request).files(run_id)

    @router.get("/runs/{run_id}/files/{file_path:path}")
    async def build_file(request: Request, run_id: RunId, file_path: str) -> dict[str, Any]:
        return _manager(request).file(run_id, file_path)

    @router.get("/runs/{run_id}/artifacts/page.html")
    async def build_page(request: Request, run_id: RunId) -> FileResponse:
        """The built page, previewed in a sandboxed iframe and downloadable.

        No scripts and no remote fetches: the CSP is the second wall behind the
        iframe's sandbox, and the page itself is generated without either.
        """
        page = _manager(request).artifact_page(run_id)
        return FileResponse(
            page,
            media_type="text/html",
            headers={
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
                    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
                ),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @router.get("/runs/{run_id}/actions")
    async def run_actions(request: Request, run_id: RunId) -> dict[str, Any]:
        """The action audit: requested/completed pairs, captures and the budget."""
        return _manager(request).actions(run_id)

    @router.get("/runs/{run_id}/captures/{capture_name}")
    async def run_capture(
        request: Request, run_id: RunId, capture_name: CaptureName
    ) -> FileResponse:
        """One PNG the run captured, served by name after the trace proves it."""
        path = _manager(request).capture(run_id, capture_name)
        return FileResponse(
            path,
            media_type="image/png",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/voice/transcribe")
    async def voice_transcribe(request: Request) -> dict[str, Any]:
        """Multipart audio in, text out. 501 when the optional extra is absent."""
        audio, filename = await _audio_part(request)
        settings = _manager(request).settings
        try:
            text = await transcribe(audio, filename, settings=settings)
        except VoiceUnavailable as exc:
            raise _voice_error(exc) from exc
        return {"text": text, "chars": len(text), "filename": filename}

    @router.post("/voice/speak")
    async def voice_speak(payload: SpeakRequest, request: Request) -> Response:
        """Text in, WAV out. 501 when the optional extra is absent."""
        settings = _manager(request).settings
        try:
            data = await asyncio.to_thread(synthesize, payload.text, settings=settings)
        except VoiceUnavailable as exc:
            raise _voice_error(exc) from exc
        return Response(
            content=data,
            media_type="audio/wav",
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/runs/{run_id}/stream")
    async def stream_run(request: Request, run_id: RunId) -> StreamingResponse:
        manager = _manager(request)
        try:
            last_event_id = parse_last_event_id(request.headers.get("last-event-id"))
        except ValueError as exc:
            raise ApiError(str(exc), kind="invalid_last_event_id") from exc
        config = _config(request)
        frames = manager.events(
            run_id,
            last_event_id=last_event_id,
            heartbeat_s=config.heartbeat_s,
            poll_s=config.poll_s,
            terminal_grace_s=config.terminal_grace_s,
        )
        return StreamingResponse(
            frames,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get("/runs/{run_id}/conflicts")
    async def run_conflicts(request: Request, run_id: RunId) -> dict[str, Any]:
        """The disagreement groups this run detected, with both sides and sources."""
        return _manager(request).conflicts(run_id)

    @router.get("/runs/{run_id}/claims")
    async def list_claims(request: Request, run_id: RunId) -> dict[str, Any]:
        return _manager(request).claims(run_id)

    @router.get("/runs/{run_id}/claims/{claim_id}")
    async def claim_detail(request: Request, run_id: RunId, claim_id: ClaimId) -> dict[str, Any]:
        return _manager(request).claim(run_id, claim_id)

    @router.post("/runs/{run_id}/claims/{claim_id}/challenge")
    async def challenge_claim(request: Request, run_id: RunId, claim_id: ClaimId) -> dict[str, Any]:
        manager = _manager(request)
        return await asyncio.to_thread(manager.challenge, run_id, claim_id)

    @router.get("/runs/{run_id}/sources")
    async def run_sources(request: Request, run_id: RunId) -> dict[str, Any]:
        """Every source with its capture and analysis state (phase 13)."""
        return _manager(request).sources(run_id)

    @router.get("/runs/{run_id}/sources/{source_id}")
    async def source_snapshot(
        request: Request,
        run_id: RunId,
        source_id: SourceId,
        full: bool = Query(default=False),
    ) -> dict[str, Any]:
        return _manager(request).source(run_id, source_id, full=full)

    @router.get("/runs/{run_id}/trace")
    async def run_trace(
        request: Request,
        run_id: RunId,
        since_seq: int = Query(default=0, ge=0),
        limit: int = Query(default=500, ge=1, le=500),
    ) -> dict[str, Any]:
        return _manager(request).trace_page(run_id, since_seq=since_seq, limit=limit)

    @router.post("/runs/{run_id}/cancel", status_code=202)
    async def cancel_run(request: Request, run_id: RunId) -> dict[str, Any]:
        status = _manager(request).cancel(run_id)
        return {"run_id": run_id, "status": status, "cancel_requested": True}

    @router.post("/runs/{run_id}/resume", status_code=202)
    async def resume_run(request: Request, run_id: RunId) -> dict[str, Any]:
        """Continue a failed or interrupted run from its first unfinished node.

        The run keeps its captures, its ledger and its trace. 202 says the run is
        queued for a worker, not that it is running; 409 comes with the sentence
        that says why this run cannot be resumed.
        """
        submission = await asyncio.to_thread(_manager(request).resume, run_id)
        return {"run_id": submission.run_id, "status": submission.status}

    return router


def create_app(  # noqa: C901 - the wiring is deliberately visible in one place
    *,
    settings: Settings | None = None,
    config: ApiConfig | None = None,
    manager: RunManager | None = None,
) -> FastAPI:
    """Build the app. Tests pass their own settings, config and manager."""
    resolved_settings = settings or load_settings()
    resolved_config = config or ApiConfig.from_env()
    resolved_config.validate()
    resolved_manager = manager or RunManager(resolved_settings, max_queued=DEFAULT_MAX_QUEUED)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        resolved_manager.start()
        try:
            yield
        finally:
            resolved_manager.close()

    app = FastAPI(
        title="mas-api",
        version=__version__,
        description="The v2 research runtime's read/write API and event stream.",
        lifespan=lifespan,
    )
    app.state.settings = resolved_manager.settings
    app.state.config = resolved_config
    app.state.manager = resolved_manager

    app.add_middleware(
        TimeoutMiddleware,
        default_s=resolved_config.default_timeout_s,
        overrides={
            "/challenge": resolved_config.challenge_timeout_s,
            "/voice/transcribe": resolved_config.voice_timeout_s,
            "/voice/speak": resolved_config.voice_timeout_s,
        },
    )
    app.add_middleware(BodyLimitMiddleware, max_bytes=resolved_config.max_body_bytes)
    if resolved_config.token:
        app.add_middleware(TokenAuthMiddleware, token=resolved_config.token)
    if resolved_config.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(resolved_config.cors_origins),
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
            max_age=600,
        )

    app.include_router(_routes())
    # check_dir=False keeps a missing asset directory a 404 rather than a failed
    # startup: the API is useful without the page, and a packaged install that
    # dropped the assets should say so per request, not refuse to serve runs.
    app.mount(
        "/static",
        StaticFiles(directory=str(DASHBOARD_DIR), check_dir=False),
        name="static",
    )

    async def handle_api_error(request: Request, exc: Exception) -> JSONResponse:
        if not isinstance(exc, ApiError):  # pragma: no cover - typed by registration
            raise exc
        return _error_response(
            exc.status_code,
            exc.kind,
            exc.message,
            fields=exc.fields,
            headers=exc.headers,
        )

    async def handle_validation_error(_: Request, exc: Exception) -> JSONResponse:
        fields: list[dict[str, Any]] = []
        if isinstance(exc, RequestValidationError):
            for error in exc.errors():
                location = ".".join(str(part) for part in error.get("loc", ()))
                fields.append({"loc": location, "message": str(error.get("msg", "invalid"))})
        message = fields[0]["message"] if fields else "the request is not valid"
        return _error_response(422, "invalid_request", message, fields=fields)

    async def handle_http_error(_: Request, exc: Exception) -> JSONResponse:
        detail = getattr(exc, "detail", None)
        status_code = int(getattr(exc, "status_code", 500))
        if not isinstance(detail, str):  # pragma: no cover - FastAPI details are strings
            detail = "request failed"
        kinds = {404: "not_found", 405: "method_not_allowed", 401: "unauthorized"}
        return _error_response(status_code, kinds.get(status_code, "http_error"), detail)

    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        # The traceback stays in this process's log; the client gets a typed body.
        log.error(
            "unhandled error on %s %s: %s",
            request.method,
            request.url.path,
            type(exc).__name__,
            exc_info=exc,
        )
        return _error_response(500, "internal", "internal error")

    app.add_exception_handler(ApiError, handle_api_error)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(StarletteHTTPException, handle_http_error)
    app.add_exception_handler(Exception, handle_unexpected_error)
    return app


__all__ = [
    "BodyLimitMiddleware",
    "TimeoutMiddleware",
    "TokenAuthMiddleware",
    "create_app",
]
