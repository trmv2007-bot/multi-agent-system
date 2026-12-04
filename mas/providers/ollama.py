"""Local Ollama ``/api/chat``.

Ollama has no auth and no rate limit; a refused connection is a ``network``
fault, a read timeout is ``timeout``, and everything else maps like the hosted
gateway. It is not retried here: retry and fallback are the supervisor's job.

Thinking models return their chain of thought in ``message.thinking``. As with
the gateway, content plus thinking is an answer; thinking alone is
``text=None`` and the supervisor classifies it as ``reasoning_only``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

import httpx

from mas.providers.base import (
    _STATUS_BAD_REQUEST,
    _STATUS_FORBIDDEN,
    _STATUS_PAYLOAD_TOO_LARGE,
    _STATUS_REQUEST_TIMEOUT,
    _STATUS_TOO_MANY_REQUESTS,
    _STATUS_UNAUTHORIZED,
    HttpAnswer,
    SingleCallProvider,
    normalise_text_and_reasoning,
)
from mas.providers.types import (
    Completion,
    ProviderError,
    ProviderErrorKind,
    ResponseSchema,
)

_CHAT_PATH: Final = "/api/chat"


def _count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int) and value >= 0:
        return value
    return 0


class OllamaProvider(SingleCallProvider):
    """A local ``/api/chat`` endpoint, optionally pinned to a context size."""

    name = "ollama"
    format_key = "format"

    def __init__(  # noqa: PLR0913 - the adapter's knobs are explicit
        self,
        *,
        base_url: str,
        default_model: str = "",
        keep_alive: str = "5m",
        num_ctx: int = 8192,
        timeout_s: float = 120.0,
        user_agent: str = "mas/2",
        client: httpx.Client | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            default_model=default_model,
            timeout_s=timeout_s,
            user_agent=user_agent,
            client=client,
        )
        self.keep_alive = keep_alive
        self.num_ctx = num_ctx

    @property
    def _endpoint(self) -> str:
        return f"{self.base_url}{_CHAT_PATH}"

    def _build_body(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        response_schema: ResponseSchema | None,
        max_tokens: int | None,
        temperature: float | None,
    ) -> dict[str, Any]:
        options: dict[str, Any] = {"num_ctx": self.num_ctx}
        if max_tokens is not None:
            options["num_predict"] = max_tokens
        if temperature is not None:
            options["temperature"] = temperature
        body: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": [dict(message) for message in messages],
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": options,
        }
        if response_schema is not None:
            body["format"] = "json"
        return body

    def _parse_answer(self, answer: HttpAnswer, *, model: str) -> Completion:
        payload = self._require_payload(answer)
        message = payload.get("message")
        message = message if isinstance(message, Mapping) else {}
        reasoning = message.get("thinking")
        if reasoning is None:
            reasoning = message.get("reasoning")
        text, thinking = normalise_text_and_reasoning(message.get("content"), reasoning)
        done_reason = payload.get("done_reason")
        return Completion(
            text=text,
            model=str(payload.get("model") or model),
            prompt_tokens=_count(payload.get("prompt_eval_count")),
            completion_tokens=_count(payload.get("eval_count")),
            finish_reason=str(done_reason) if done_reason else "stop",
            reasoning=thinking,
            raw=self._raw(
                answer,
                done=bool(payload.get("done", True)),
            ),
        )

    def _kind_for_status(self, status: int, text: str) -> ProviderErrorKind:
        if status == _STATUS_TOO_MANY_REQUESTS:
            return "rate_limit"
        if status in (_STATUS_UNAUTHORIZED, _STATUS_FORBIDDEN):
            return "auth"
        if status == _STATUS_REQUEST_TIMEOUT:
            return "timeout"
        if status == _STATUS_PAYLOAD_TOO_LARGE:
            return "context_overflow"
        if status == _STATUS_BAD_REQUEST and (
            "context" in text.lower() or "too long" in text.lower() or "num_ctx" in text.lower()
        ):
            return "context_overflow"
        return "server_error"


def build_ollama(  # noqa: PLR0913 - mirrors the adapter's knobs
    base_url: str,
    *,
    model: str,
    keep_alive: str = "5m",
    num_ctx: int = 8192,
    timeout_s: float = 120.0,
    client: httpx.Client | None = None,
) -> OllamaProvider:
    """An Ollama adapter from plain settings values."""
    return OllamaProvider(
        base_url=base_url,
        default_model=model,
        keep_alive=keep_alive,
        num_ctx=num_ctx,
        timeout_s=timeout_s,
        client=client,
    )


__all__ = ["OllamaProvider", "ProviderError", "build_ollama"]
