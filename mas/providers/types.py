"""The provider boundary: one protocol, one completion, one typed error.

Every model call in v2 goes through :class:`Provider`. Phase 1 adds the real
gateway and Ollama adapters; ``FaultyProvider`` in :mod:`mas.providers.faulty`
is a real provider that injects the failure modes those adapters must survive.

The error taxonomy is fixed here so the supervisor and the trace agree:

* availability faults — ``rate_limit``, ``timeout``, ``network``,
  ``server_error`` — are worth retrying and carry ``retry_after_s`` when the
  provider supplied one;
* quality faults — ``empty``, ``reasoning_only``, ``invalid_json``,
  ``truncated`` — are returned completions the supervisor must classify and
  repair, not exceptions raised by an adapter;
* ``context_overflow`` and ``auth`` are terminal for the current provider.

An adapter raises :class:`ProviderError` for availability and terminal faults.
It returns a :class:`Completion` for quality faults, exactly as the real
gateway does: a 200 with empty content, reasoning and no answer, or broken
JSON.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

ProviderName = str
Message = Mapping[str, Any]
Messages = Sequence[Message]
ResponseSchema = type[BaseModel] | Mapping[str, Any]

ProviderErrorKind = Literal[
    "rate_limit",
    "timeout",
    "empty",
    "reasoning_only",
    "invalid_json",
    "truncated",
    "context_overflow",
    "auth",
    "server_error",
    "network",
]

PROVIDER_ERROR_KINDS: Final[tuple[ProviderErrorKind, ...]] = (
    "rate_limit",
    "timeout",
    "empty",
    "reasoning_only",
    "invalid_json",
    "truncated",
    "context_overflow",
    "auth",
    "server_error",
    "network",
)

TRANSIENT_ERROR_KINDS: Final[frozenset[str]] = frozenset(
    {"rate_limit", "timeout", "network", "server_error"}
)
"""Faults a retry can fix. Quality faults are repaired, not retried blindly."""

QUALITY_ERROR_KINDS: Final[frozenset[str]] = frozenset(
    {"empty", "reasoning_only", "invalid_json", "truncated"}
)


class Completion(BaseModel):
    """One model answer, normalised across providers.

    ``text`` is ``None`` for a reasoning-only response: the gateway returned a
    populated reasoning channel and no content. That is not an empty answer and
    the supervisor must not treat it as one.
    """

    model_config = ConfigDict(extra="forbid")

    text: str | None
    model: str
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    finish_reason: str = "stop"
    reasoning: str | None = None
    raw: Mapping[str, Any] | None = None


class ProviderError(Exception):
    """A typed provider failure. ``kind`` is the stable, queryable field."""

    def __init__(
        self,
        kind: ProviderErrorKind,
        message: str,
        *,
        retry_after_s: float | None = None,
        status: int | None = None,
        raw: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retry_after_s = retry_after_s
        self.status = status
        self.raw = raw

    @property
    def transient(self) -> bool:
        return self.kind in TRANSIENT_ERROR_KINDS

    def __repr__(self) -> str:
        return f"ProviderError(kind={self.kind!r}, message={self.message!r})"


@runtime_checkable
class Provider(Protocol):
    """The only way v2 talks to a model."""

    name: str

    def complete(  # noqa: PLR0913 - the boundary is deliberately explicit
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
        """Answer ``messages``. Raise :class:`ProviderError` on failure.

        ``role`` and ``attempt`` are optional provenance the supervisor passes
        along. A real adapter ignores them; a recorded provider uses them to
        match an answer to the call that produced it.
        """
        ...
