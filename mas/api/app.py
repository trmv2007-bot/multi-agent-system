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
import json
import logging
import os
import re
import secrets
import shutil
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path as FilePath
from typing import Annotated, Any, Final, Literal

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
    ENV_FILE,
    RoleLink,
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
    mode: str | None = Field(default=None, pattern=r"^(research|deep|build|computer)$")
    """A run's mode; omitted means ``MAS_DEFAULTS__MODE`` (research by default)."""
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


class DefaultsPatch(BaseModel):
    """The defaults a new run starts from, or the fields to leave alone."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["research", "build", "computer"] | None = None
    max_sources: int | None = Field(default=None, ge=1, le=MAX_SOURCES_CAP)


class ConcurrencyPatch(BaseModel):
    """How many model calls may run at once."""

    model_config = ConfigDict(extra="forbid")

    default: int | None = Field(default=None, ge=1, le=64)
    per_provider: dict[str, Annotated[int, Field(ge=1, le=64)]] | None = None


class CachePatch(BaseModel):
    """The source cache's policy: reuse captures, and for how long."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    max_age_s: float | None = Field(default=None, ge=0)


class ComputerPatch(BaseModel):
    """The product switch, the deciding model and the per-run action budget."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    model: str | None = Field(default=None, min_length=1, max_length=200)
    max_actions: int | None = Field(default=None, ge=1, le=COMPUTER_MAX_ACTIONS_CAP)


class RoleLinkPatch(BaseModel):
    """One change to a role's ordered model chain; omitted fields stay."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = Field(default=None, max_length=40)
    model: str | None = Field(default=None, max_length=200)


class SettingsPatch(BaseModel):
    """``POST /settings``: the safe subset, field by field.

    Every group is optional and every field inside it is optional, so a panel
    can send only what changed and two callers cannot silently blank the rest.
    """

    model_config = ConfigDict(extra="forbid")

    defaults: DefaultsPatch | None = None
    concurrency: ConcurrencyPatch | None = None
    cache: CachePatch | None = None
    computer: ComputerPatch | None = None
    roles: dict[str, list[RoleLinkPatch]] | None = None


SETTINGS_ENV: Final[dict[str, str]] = {
    "defaults.mode": "MAS_DEFAULTS__MODE",
    "defaults.max_sources": "MAS_DEFAULTS__MAX_SOURCES",
    "concurrency.default": "MAS_CONCURRENCY__DEFAULT",
    "concurrency.per_provider": "MAS_CONCURRENCY__PER_PROVIDER",
    "cache.enabled": "MAS_CACHE__ENABLED",
    "cache.max_age_s": "MAS_CACHE__MAX_AGE_S",
    "computer.enabled": "MAS_COMPUTER__ENABLED",
    "computer.model": "MAS_COMPUTER__MODEL",
    "computer.max_actions": "MAS_COMPUTER__MAX_ACTIONS",
    "roles": "MAS_ROLES",
}
"""Every environment name that would override an editable field."""


def _environment_keys() -> set[str]:
    return {key.casefold() for key in os.environ}


def _settings_file() -> FilePath:
    """The file the panel writes: ``.env`` in the server's cwd by default.

    ``MAS_ENV_FILE`` is a deployment/test override for where that file lives;
    the CLI's own loader reads ``.env`` unless it is passed an explicit path.
    """
    return FilePath(os.environ.get("MAS_ENV_FILE") or ENV_FILE).resolve()


def _refuse_env_override(field: str) -> None:
    name = SETTINGS_ENV[field]
    if name.casefold() in _environment_keys():
        raise ApiError(
            f"{name} is set in this process's environment; the environment wins "
            "over the settings file, so unset it before changing this value here",
            kind="env_override",
            status_code=422,
        )


def _settings_view(settings: Settings) -> dict[str, Any]:
    """The effective settings a panel may show, and never a key."""
    keys = _environment_keys()
    return {
        "env_file": str(_settings_file()),
        "environment": sorted(name for name in SETTINGS_ENV.values() if name.casefold() in keys),
        "provider": settings.provider,
        "gateway": {
            "base_url": settings.gateway.base_url,
            "model": settings.gateway.model,
            "configured": bool(settings.gateway.api_key.get_secret_value().strip()),
        },
        "defaults": {
            "mode": settings.defaults.mode,
            "max_sources": settings.defaults.max_sources,
        },
        "concurrency": {
            "default": settings.concurrency.default,
            "per_provider": dict(settings.concurrency.per_provider),
        },
        "cache": {
            "enabled": settings.cache.enabled,
            "max_age_s": settings.cache.max_age_s,
        },
        "computer": {
            "enabled": settings.computer.enabled,
            "model": settings.computer.model,
            "max_actions": settings.computer.max_actions,
            "backend": settings.computer.backend,
        },
        "roles": {
            role: [{"provider": link.provider, "model": link.model or ""} for link in links]
            for role, links in settings.roles.items()
        },
    }


def _env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _apply_settings(  # noqa: C901, PLR0912, PLR0915 - one block per settings group
    settings: Settings, patch: SettingsPatch
) -> tuple[Settings, dict[str, str]]:
    """Validate one patch against the schema and return the new settings and
    the ``.env`` keys to write. A bad value is a sentence, not a 500."""
    changes: dict[str, Any] = {}
    values: dict[str, str] = {}

    if patch.defaults is not None:
        default_updates: dict[str, Any] = {}
        if patch.defaults.mode is not None:
            _refuse_env_override("defaults.mode")
            default_updates["mode"] = patch.defaults.mode
            values["MAS_DEFAULTS__MODE"] = patch.defaults.mode
        if patch.defaults.max_sources is not None:
            _refuse_env_override("defaults.max_sources")
            default_updates["max_sources"] = patch.defaults.max_sources
            values["MAS_DEFAULTS__MAX_SOURCES"] = str(patch.defaults.max_sources)
        if default_updates:
            changes["defaults"] = settings.defaults.model_copy(update=default_updates)

    if patch.concurrency is not None:
        concurrency_updates: dict[str, Any] = {}
        per_provider = dict(settings.concurrency.per_provider)
        if patch.concurrency.default is not None:
            _refuse_env_override("concurrency.default")
            concurrency_updates["default"] = patch.concurrency.default
            values["MAS_CONCURRENCY__DEFAULT"] = str(patch.concurrency.default)
        if patch.concurrency.per_provider is not None:
            _refuse_env_override("concurrency.per_provider")
            per_provider.update(patch.concurrency.per_provider)
            values["MAS_CONCURRENCY__PER_PROVIDER"] = _env_value(per_provider)
        if patch.concurrency.per_provider is not None or concurrency_updates:
            concurrency_updates["per_provider"] = per_provider
            changes["concurrency"] = settings.concurrency.model_copy(update=concurrency_updates)

    if patch.cache is not None:
        cache_updates: dict[str, Any] = {}
        if patch.cache.enabled is not None:
            _refuse_env_override("cache.enabled")
            cache_updates["enabled"] = patch.cache.enabled
            values["MAS_CACHE__ENABLED"] = _env_value(patch.cache.enabled)
        if patch.cache.max_age_s is not None:
            _refuse_env_override("cache.max_age_s")
            cache_updates["max_age_s"] = patch.cache.max_age_s
            values["MAS_CACHE__MAX_AGE_S"] = _env_value(patch.cache.max_age_s)
        if cache_updates:
            changes["cache"] = settings.cache.model_copy(update=cache_updates)

    if patch.computer is not None:
        computer_updates: dict[str, Any] = {}
        if patch.computer.enabled is not None:
            _refuse_env_override("computer.enabled")
            computer_updates["enabled"] = patch.computer.enabled
            values["MAS_COMPUTER__ENABLED"] = _env_value(patch.computer.enabled)
        if patch.computer.max_actions is not None:
            _refuse_env_override("computer.max_actions")
            computer_updates["max_actions"] = patch.computer.max_actions
            values["MAS_COMPUTER__MAX_ACTIONS"] = str(patch.computer.max_actions)
        if patch.computer.model is not None:
            _refuse_env_override("computer.model")
            computer_updates["model"] = patch.computer.model
            values["MAS_COMPUTER__MODEL"] = patch.computer.model
        if computer_updates:
            changes["computer"] = settings.computer.model_copy(update=computer_updates)

    if patch.roles is not None:
        _refuse_env_override("roles")
        roles = dict(settings.roles)
        for role, links in patch.roles.items():
            if role not in settings.roles:
                known = ", ".join(sorted(settings.roles))
                raise ApiError(
                    f"unknown role {role!r}; the settings schema names: {known}",
                    kind="invalid_request",
                    status_code=422,
                )
            if not links:
                raise ApiError(
                    f"role {role!r} would have no model link; send at least one",
                    kind="invalid_request",
                    status_code=422,
                )
            chain: list[RoleLink] = []
            for index, link in enumerate(links):
                existing = (
                    settings.roles[role][index] if index < len(settings.roles[role]) else None
                )
                provider = link.provider or (existing.provider if existing else "")
                if not provider:
                    raise ApiError(
                        f"role {role!r} link {index + 1} names no provider",
                        kind="invalid_request",
                        status_code=422,
                    )
                chain.append(RoleLink(provider=provider, model=(link.model or None)))
            roles[role] = chain
        changes["roles"] = roles
        values["MAS_ROLES"] = _env_value(
            {
                role: [{"provider": link.provider, "model": link.model} for link in chain]
                for role, chain in roles.items()
            }
        )

    return settings.model_copy(update=changes), values


_SETTINGS_WRITE_LOCK: Final = threading.Lock()
"""One writer at a time, so two panels cannot interleave two whole-file writes."""

_ENV_LINE: Final = re.compile(rb"^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*")
_ENV_COMMENT: Final = ord("#")
_ENV_EQUAL: Final = ord("=")
_ENV_BACKSLASH: Final = ord("\\")
_ENV_QUOTES: Final = frozenset({ord("'"), ord('"')})


def _quoted_spans(  # noqa: C901, PLR0912, PLR0915 - one scanner, one pass
    data: bytes,
) -> list[tuple[int, int]]:
    """Byte ranges of quoted values, including values that span several lines.

    The scan follows python-dotenv's own shape: a quote opens a value only at
    the first non-space byte after ``=`` (or around a quoted key), ``\\``
    escapes the next byte, and an unterminated quote is refused. A comment, or
    an apostrophe inside an unquoted value, is not a quote.
    """
    spans: list[tuple[int, int]] = []
    index = 0
    length = len(data)
    while index < length:
        while index < length and data[index] in b" \t":
            index += 1
        if index >= length:
            break
        if data[index] in b"\r\n":
            index += 1
            continue
        if data[index] == _ENV_COMMENT:
            while index < length and data[index] not in b"\r\n":
                index += 1
            continue
        if (
            data[index : index + 6] == b"export"
            and index + 6 < length
            and data[index + 6] in b" \t"
        ):
            index += 6
            while index < length and data[index] in b" \t":
                index += 1
        if index < length and data[index] in _ENV_QUOTES:  # quoted key
            quote = data[index]
            index += 1
            while index < length and data[index] != quote:
                index += 1
            if index >= length:
                raise ApiError(
                    "the settings file has an unterminated quoted key; refusing to rewrite it",
                    kind="settings_write_refused",
                    status_code=500,
                )
            index += 1
        else:
            while index < length and data[index] not in b"=#\r\n":
                index += 1
        while index < length and data[index] in b" \t":
            index += 1
        if index >= length or data[index] != _ENV_EQUAL:  # no "=": a malformed line
            while index < length and data[index] not in b"\r\n":
                index += 1
            continue
        index += 1
        while index < length and data[index] in b" \t":
            index += 1
        if index < length and data[index] in _ENV_QUOTES:  # quoted value
            quote = data[index]
            start = index
            index += 1
            closed = False
            while index < length:
                byte = data[index]
                if byte == _ENV_BACKSLASH:  # escapes the next byte, even a newline
                    index += 2
                    continue
                if byte == quote:
                    index += 1
                    closed = True
                    break
                index += 1
            if not closed:
                raise ApiError(
                    "the settings file has an unterminated quoted value; refusing to rewrite it",
                    kind="settings_write_refused",
                    status_code=500,
                )
            spans.append((start, index))
        while index < length and data[index] not in b"\r\n":
            index += 1
    return spans


def _dotenv_quoted(value: str) -> bytes:
    """One value in the quoting python-dotenv's own parser decodes.

    Single quotes are literal apart from ``\\`` and ``\'``; refusing a line
    break keeps one setting on one line, which is what makes the byte-level
    replacement below safe.
    """
    if "\n" in value or "\r" in value:
        raise ApiError(
            "a settings value cannot contain a line break",
            kind="invalid_request",
            status_code=422,
        )
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'".encode()


def _set_env_line(data: bytes, name: str, value: str) -> bytes:
    """Set one key in a ``.env`` byte string, touching only that key's lines.

    Every other line - comments, blank lines, ordering, quoting and every
    secret the settings panel does not manage - is copied byte for byte. The
    existing line's own prefix (indentation, ``export``, spacing around ``=``)
    and its line ending are kept; a missing key is appended with the file's
    existing newline style. Duplicate occurrences of the same managed key all
    get the new value, because every one of them is that key.
    """
    wanted = name.encode("ascii")
    spans = _quoted_spans(data)
    seen = False
    offset = 0
    out: list[bytes] = []
    for piece in data.splitlines(keepends=True):
        body = piece
        ending = b""
        for candidate in (b"\r\n", b"\n", b"\r"):
            if body.endswith(candidate):
                ending = candidate
                body = body[: -len(candidate)]
                break
        match = _ENV_LINE.match(body)
        at = offset + (match.start() if match is not None else 0)
        protected = any(left <= at < right for left, right in spans)
        if match is not None and not protected and match.group(1) == wanted:
            body = body[: match.end()] + _dotenv_quoted(value)
            seen = True
        out.append(body + ending)
        offset += len(piece)
    if seen:
        return b"".join(out)
    if not data:
        return wanted + b"=" + _dotenv_quoted(value) + b"\n"
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    if not data.endswith((b"\n", b"\r")):
        out[-1] = out[-1] + newline
    out.append(wanted + b"=" + _dotenv_quoted(value) + newline)
    return b"".join(out)


def _write_settings_file(path: FilePath, values: Mapping[str, str]) -> None:
    """Rewrite only the keys in ``values`` in the file the CLI reads.

    The file is read and written as bytes so unrelated lines keep their exact
    spelling and line endings. A symlink or a non-file is refused instead of
    replaced: the settings panel must not turn a link into a new file. Nothing
    read here - a secret included - ever reaches a response, a log line or an
    error body; an error names the path, not its contents.
    """
    with _SETTINGS_WRITE_LOCK:
        if path.is_symlink():
            raise ApiError(
                f"the settings file {path} is a symlink; refusing to rewrite it",
                kind="settings_write_refused",
                status_code=500,
            )
        if path.exists() and not path.is_file():
            raise ApiError(
                f"the settings file {path} is not a regular file; refusing to rewrite it",
                kind="settings_write_refused",
                status_code=500,
            )
        try:
            data = path.read_bytes() if path.is_file() else b""
        except OSError as exc:
            raise ApiError(
                f"the settings file {path} could not be read: {exc}",
                kind="settings_write_refused",
                status_code=500,
            ) from exc
        for name, value in values.items():
            data = _set_env_line(data, name, value)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_bytes(data)
            if path.is_file():
                shutil.copymode(path, temporary)
            temporary.replace(path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise ApiError(
                f"the settings file {path} could not be updated: {exc}",
                kind="settings_write_refused",
                status_code=500,
            ) from exc


class _BodyTooLarge(Exception):
    """Internal: the request body crossed the cap while being read."""


def _source_cap(
    mode: str,
    requested: int | None,
    settings: Settings,
    *,
    research_default: int = DEFAULT_MAX_SOURCES,
) -> int:
    """The cap this request starts with, or the 422 that says why it cannot.

    Research keeps the cap it has always had, except that a caller with no
    explicit number inherits ``MAS_DEFAULTS__MAX_SOURCES``; a deep run may ask
    for anything up to the hard ceiling and defaults to its own configured
    number. A cap the mode does not allow is refused rather than clamped, so a
    client that asked for 150 sources is not told a 100-source run is the run
    it asked for.
    """
    if mode == DEEP_MODE:
        try:
            return resolve_source_cap(
                DEEP_MODE,
                requested,
                default_sources=settings.deep.default_sources,
            )
        except SourceCapError as exc:
            raise ApiError(str(exc), kind="invalid_request", status_code=422) from exc
    cap = research_default if requested is None else requested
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
                {
                    "method": "DELETE",
                    "path": "/runs/{run_id}",
                    "description": "remove a run's state row, trace and ledger",
                },
                {"method": "GET", "path": "/saved", "description": "saved answers, newest first"},
                {
                    "method": "GET",
                    "path": "/settings",
                    "description": "effective settings, file path and environment overrides",
                },
                {
                    "method": "POST",
                    "path": "/settings",
                    "description": "persist safe settings and apply them to the next run",
                },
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
    async def create_run(  # noqa: C901, PLR0912 - one branch per mode, like the routes above
        payload: SubmitRunRequest, request: Request
    ) -> dict[str, Any]:
        manager = _manager(request)
        settings = manager.settings
        mode = payload.mode or settings.defaults.mode
        cap = _source_cap(
            mode,
            payload.max_sources,
            settings,
            research_default=settings.defaults.max_sources,
        )
        if payload.fresh and mode not in {"research", DEEP_MODE}:
            raise ApiError(
                "fresh applies to a research run: it is the run that fetches pages",
                kind="invalid_request",
                status_code=422,
            )
        if payload.follow_up_of and mode != "research":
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
        if mode == "computer":
            if not settings.computer.enabled:
                raise ApiError(
                    "computer use is off in settings (MAS_COMPUTER__ENABLED=false); "
                    "turn it on before starting a computer run",
                    kind="computer_disabled",
                    status_code=403,
                )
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
        if mode == "build":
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
            mode=mode,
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

    @router.delete("/runs/{run_id}")
    async def delete_run(request: Request, run_id: RunId) -> dict[str, Any]:
        """Remove one run's own records: state row, trace and ledger.

        A live run is a 409: the worker is still appending. Captured pages and
        snapshots stay on disk, because another run's ledger may cite them;
        ``mas cache prune`` is the only deleter of a captured object.
        """
        return await asyncio.to_thread(_manager(request).delete, run_id)

    @router.get("/settings")
    async def read_settings(request: Request) -> dict[str, Any]:
        """The effective settings, where they live, and which came from the environment."""
        return _settings_view(_manager(request).settings)

    @router.post("/settings")
    async def write_settings(payload: SettingsPatch, request: Request) -> dict[str, Any]:
        """Persist the changed fields to the file the CLI reads and apply them now.

        The environment still wins: a field whose ``MAS_*`` name is set in the
        process environment is refused with one sentence and the file is not
        touched. A bad value is a 422 from the schema, never a 500.
        """
        manager = _manager(request)
        updated, values = _apply_settings(manager.settings, payload)
        path = _settings_file()
        if values:
            try:
                _write_settings_file(path, values)
            except OSError as exc:
                raise ApiError(
                    f"the settings file {path} could not be written: {exc}",
                    kind="settings_write_failed",
                    status_code=500,
                ) from exc
        manager.settings = updated
        request.app.state.settings = updated
        return {
            "saved": sorted(values),
            "env_file": str(path),
            "settings": _settings_view(updated),
        }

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
