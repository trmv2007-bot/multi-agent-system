"""One retry-free request shape for the HTTP adapters.

The adapters are deliberately dumb: build a body, send it once, map the status
to the error taxonomy, and return a :class:`Completion` for anything the
gateway answers with 200 — including the unusable 200s that carry empty
content, reasoning only, or broken JSON. Retrying, backoff, fallback and repair
belong to :mod:`mas.supervisor`; nothing in this module sleeps or loops.

The one exception is protocol negotiation: a provider that rejects
``response_format`` gets the same request once more without it. That is not a
retry of a failed call, it is a different, weaker request.

The API key lives in a :class:`~pydantic.SecretStr` and only leaves it to build
the ``Authorization`` header. No error message, event or repr in this module
contains it.
"""

from __future__ import annotations

import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Final

import httpx
from pydantic import SecretStr

from mas.json_mode import render_schema_instruction
from mas.providers.types import (
    Completion,
    Messages,
    ProviderError,
    ProviderErrorKind,
    ResponseSchema,
)

USER_AGENT: Final = "mas/2"
REQUEST_ID_HEADERS: Final = (
    "x-request-id",
    "request-id",
    "x-amzn-requestid",
    "cf-ray",
    "x-correlation-id",
)
_CONTEXT_OVERFLOW: Final = (
    "context length",
    "context_length",
    "maximum context",
    "context window",
    "too many tokens",
    "reduce the length",
    "prompt is too long",
    "input is too long",
    "exceeds the maximum",
)
_MIN_SECOND_CALL_S: Final = 0.05
_STATUS_OK_MIN: Final = 200
_STATUS_OK_MAX: Final = 300
_STATUS_BAD_REQUEST: Final = 400
_STATUS_UNAUTHORIZED: Final = 401
_STATUS_FORBIDDEN: Final = 403
_STATUS_REQUEST_TIMEOUT: Final = 408
_STATUS_PAYLOAD_TOO_LARGE: Final = 413
_STATUS_NOT_FOUND: Final = 404
_STATUS_UNPROCESSABLE: Final = 422
_STATUS_TOO_MANY_REQUESTS: Final = 429


@dataclass(frozen=True)
class HttpAnswer:
    """One HTTP response, already decoded as far as it could be."""

    status_code: int
    headers: Mapping[str, str] = field(default_factory=dict)
    payload: Mapping[str, Any] | None = None
    text: str = ""


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse ``Retry-After`` as delta-seconds or as an HTTP-date."""
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    reference = now if now is not None else datetime.now(timezone.utc)
    return max(0.0, (moment - reference).total_seconds())


def request_id(headers: Mapping[str, str]) -> str | None:
    """The provider's request id, if it published one, for debugging."""
    lowered = {key.lower(): value for key, value in headers.items()}
    for name in REQUEST_ID_HEADERS:
        value = lowered.get(name)
        if value:
            return value
    return None


def looks_like_context_overflow(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _CONTEXT_OVERFLOW)


def format_rejected(answer: HttpAnswer, endpoint_error: ProviderError | None = None) -> bool:
    """A provider that refuses ``response_format`` is worth one weaker request."""
    if answer.status_code not in (_STATUS_BAD_REQUEST, _STATUS_UNPROCESSABLE):
        return False
    return endpoint_error is None or endpoint_error.kind != "context_overflow"


def with_schema_instruction(
    messages: Messages, schema: ResponseSchema
) -> list[dict[str, Any]]:
    """Put the schema instruction in a system message, keeping the user turns."""
    instruction = render_schema_instruction(schema)
    copied = [dict(message) for message in messages]
    if copied and copied[0].get("role") == "system":
        first = dict(copied[0])
        existing = str(first.get("content", ""))
        first["content"] = f"{existing}\n\n{instruction}".strip()
        return [first, *copied[1:]]
    return [{"role": "system", "content": instruction}, *copied]


def flatten_content(content: Any) -> str | None:
    """OpenAI content is a string, null, or a list of typed parts."""
    if content is None:
        return None
    if isinstance(content, str):
        return content
    if isinstance(content, Sequence) and not isinstance(content, (bytes, bytearray)):
        parts = [
            str(part.get("text", ""))
            for part in content
            if isinstance(part, Mapping) and part.get("type") in (None, "text")
        ]
        return "".join(parts)
    return None


def normalise_text_and_reasoning(
    content: Any, reasoning: Any
) -> tuple[str | None, str | None]:
    """Separate an answer from a reasoning channel, as the gateway does.

    Empty content with populated reasoning is ``text=None``: a real response
    the supervisor classifies as ``reasoning_only``, not an empty answer.
    """
    text = flatten_content(content)
    thinking = reasoning if isinstance(reasoning, str) and reasoning.strip() else None
    if thinking is not None and (text is None or not text.strip()):
        return None, thinking
    return text, thinking


class SingleCallProvider(ABC):
    """A provider that makes exactly one request per :meth:`complete` call."""

    name: str = "provider"
    format_key: str = "response_format"

    def __init__(
        self,
        *,
        base_url: str,
        default_model: str = "",
        timeout_s: float = 90.0,
        user_agent: str = USER_AGENT,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.default_model = default_model
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self._client = client
        self._owns_client = client is None
        self._client_lock = threading.Lock()

    # -- public boundary ---------------------------------------------------

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol
        self,
        messages: Messages,
        *,
        model: str,
        response_schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        role: str | None = None,
        attempt: int | None = None,
    ) -> Completion:
        """Answer once. Raise :class:`ProviderError`; never retry a failure."""
        prepared = (
            with_schema_instruction(messages, response_schema)
            if response_schema is not None
            else [dict(message) for message in messages]
        )
        body = self._build_body(
            prepared,
            model=model,
            response_schema=response_schema,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        budget_s = self.timeout_s if timeout_s is None else timeout_s
        started = time.perf_counter()
        answer = self._post(body, timeout_s=budget_s)
        endpoint_error = self._http_error(answer)
        if response_schema is not None and format_rejected(answer, endpoint_error):
            elapsed = time.perf_counter() - started
            remaining = budget_s - elapsed
            if remaining <= _MIN_SECOND_CALL_S:
                raise ProviderError(
                    "timeout",
                    f"no time left to retry without {self.format_key} within "
                    f"{budget_s:.1f}s",
                )
            body = {key: value for key, value in body.items() if key != self.format_key}
            answer = self._post(body, timeout_s=remaining)
            endpoint_error = self._http_error(answer)
        if endpoint_error is not None:
            raise endpoint_error
        return self._parse_answer(answer, model=model)

    def close(self) -> None:
        client = self._client
        self._client = None
        if client is not None and self._owns_client:
            client.close()

    # -- HTTP --------------------------------------------------------------

    @property
    @abstractmethod
    def _endpoint(self) -> str:
        """The absolute URL this adapter posts to."""

    @abstractmethod
    def _build_body(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        response_schema: ResponseSchema | None,
        max_tokens: int | None,
        temperature: float | None,
    ) -> dict[str, Any]:
        """The JSON body for one request."""

    @abstractmethod
    def _parse_answer(self, answer: HttpAnswer, *, model: str) -> Completion:
        """Turn a 200 into a completion, including the unusable ones."""

    def _headers(self) -> dict[str, str]:
        return {"User-Agent": self.user_agent}

    def _client_or_create(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    timeout=httpx.Timeout(self.timeout_s),
                    follow_redirects=False,
                )
                self._owns_client = True
            return self._client

    def _post(self, body: Mapping[str, Any], *, timeout_s: float) -> HttpAnswer:
        client = self._client_or_create()
        try:
            response = client.post(
                self._endpoint,
                json=dict(body),
                headers=self._headers(),
                timeout=httpx.Timeout(max(_MIN_SECOND_CALL_S, timeout_s)),
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                "timeout", f"{self.name} did not answer within {timeout_s:.1f}s"
            ) from exc
        except httpx.TransportError as exc:
            raise ProviderError(
                "network", f"{self.name} transport error: {type(exc).__name__}"
            ) from exc
        payload: Mapping[str, Any] | None = None
        try:
            decoded = response.json()
        except ValueError:
            decoded = None
        if isinstance(decoded, Mapping):
            payload = decoded
        return HttpAnswer(
            status_code=response.status_code,
            headers=dict(response.headers),
            payload=payload,
            text=response.text,
        )

    # -- error mapping -----------------------------------------------------

    def _http_error(self, answer: HttpAnswer) -> ProviderError | None:
        status = answer.status_code
        if _STATUS_OK_MIN <= status < _STATUS_OK_MAX:
            if answer.payload is not None and "error" in answer.payload:
                return ProviderError(
                    "server_error",
                    f"{self.name} answered 200 with an error body",
                    status=status,
                    raw={"provider": self.name, "status": status},
                )
            return None
        kind = self._kind_for_status(status, answer.text)
        return ProviderError(
            kind,
            self._error_message(kind, status, answer),
            retry_after_s=(
                parse_retry_after(answer.headers.get("retry-after"))
                if kind == "rate_limit"
                else None
            ),
            status=status,
            raw={
                "provider": self.name,
                "status": status,
                "request_id": request_id(answer.headers),
            },
        )

    def _kind_for_status(  # noqa: PLR0911 - one return per status class
        self, status: int, text: str
    ) -> ProviderErrorKind:
        if status == _STATUS_TOO_MANY_REQUESTS:
            return "rate_limit"
        if status in (_STATUS_UNAUTHORIZED, _STATUS_FORBIDDEN):
            return "auth"
        if status == _STATUS_NOT_FOUND:
            # A model id the gateway does not serve is terminal for the link:
            # retrying the same unknown model can only waste the budget.
            return "auth"
        if status == _STATUS_REQUEST_TIMEOUT:
            return "timeout"
        if status == _STATUS_PAYLOAD_TOO_LARGE:
            return "context_overflow"
        if status == _STATUS_BAD_REQUEST and looks_like_context_overflow(text):
            return "context_overflow"
        return "server_error"

    def _error_message(self, kind: str, status: int, answer: HttpAnswer) -> str:
        detail = ""
        if answer.payload is not None:
            error = answer.payload.get("error")
            if isinstance(error, Mapping):
                detail = str(error.get("message", ""))
            elif error:
                detail = str(error)
        if not detail:
            detail = answer.text.strip()[:200]
        suffix = f": {detail}" if detail else ""
        return f"{self.name} HTTP {status} ({kind}){suffix}"

    # -- parsing helpers ---------------------------------------------------

    def _require_payload(self, answer: HttpAnswer) -> Mapping[str, Any]:
        if answer.payload is None:
            raise ProviderError(
                "server_error",
                f"{self.name} answered {answer.status_code} without a JSON body",
                status=answer.status_code,
                raw={"provider": self.name, "status": answer.status_code},
            )
        return answer.payload

    def _raw(self, answer: HttpAnswer, **extra: Any) -> dict[str, Any]:
        raw: dict[str, Any] = {
            "provider": self.name,
            "status": answer.status_code,
            "request_id": request_id(answer.headers),
        }
        raw.update(extra)
        return raw

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(name={self.name!r}, base_url={self.base_url!r}, "
            f"default_model={self.default_model!r})"
        )


def optional_secret(value: SecretStr | str) -> SecretStr:
    return value if isinstance(value, SecretStr) else SecretStr(value)
