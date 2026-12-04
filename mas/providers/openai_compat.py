"""Non-streaming OpenAI-compatible Chat Completions.

The hosted gateway is an OpenAI-compatible endpoint, so this adapter is the
shape every "compatible" provider is judged by: one POST, no retries, and every
failed status mapped to one of the ten taxonomy kinds.

Two behaviours matter more than the happy path:

* a 200 whose message has no content but has reasoning returns
  ``Completion(text=None, reasoning=...)`` — the supervisor calls that
  ``reasoning_only`` and repairs it, and it is never handed back as an answer;
* a 200 whose content is not the JSON the schema asked for is returned as a
  plain completion, not raised. Parsing is the supervisor's decision.

A provider that rejects ``response_format`` is asked once more without it (see
:class:`~mas.providers.base.SingleCallProvider`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

import httpx
from pydantic import SecretStr

from mas.providers.base import (
    HttpAnswer,
    SingleCallProvider,
    normalise_text_and_reasoning,
    optional_secret,
)
from mas.providers.types import Completion, ProviderError, ResponseSchema

_CHAT_PATH: Final = "/chat/completions"


class OpenAICompatProvider(SingleCallProvider):
    """An OpenAI-compatible ``/chat/completions`` endpoint."""

    name = "gateway"
    format_key = "response_format"

    def __init__(  # noqa: PLR0913 - the adapter's knobs are explicit
        self,
        *,
        base_url: str,
        api_key: SecretStr | str = "",
        default_model: str = "",
        timeout_s: float = 90.0,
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
        self._api_key = optional_secret(api_key)

    @property
    def _endpoint(self) -> str:
        return f"{self.base_url}{_CHAT_PATH}"

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        key = self._api_key.get_secret_value()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _build_body(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        response_schema: ResponseSchema | None,
        max_tokens: int | None,
        temperature: float | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model or self.default_model,
            "messages": [dict(message) for message in messages],
            "stream": False,
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if temperature is not None:
            body["temperature"] = temperature
        if response_schema is not None:
            body["response_format"] = {"type": "json_object"}
        return body

    def _parse_answer(self, answer: HttpAnswer, *, model: str) -> Completion:
        payload = self._require_payload(answer)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            return Completion(
                text=None,
                model=str(payload.get("model") or model),
                finish_reason="stop",
                raw=self._raw(answer, empty_choices=True),
            )
        choice = choices[0] if isinstance(choices[0], Mapping) else {}
        message = choice.get("message")
        message = message if isinstance(message, Mapping) else {}
        reasoning = message.get("reasoning_content")
        if reasoning is None:
            reasoning = message.get("reasoning")
        text, thinking = normalise_text_and_reasoning(message.get("content"), reasoning)
        usage = payload.get("usage")
        usage = usage if isinstance(usage, Mapping) else {}
        details = usage.get("completion_tokens_details")
        details = details if isinstance(details, Mapping) else {}
        finish_reason = choice.get("finish_reason")
        return Completion(
            text=text,
            model=str(payload.get("model") or model),
            prompt_tokens=_token_count(usage.get("prompt_tokens")),
            completion_tokens=_token_count(usage.get("completion_tokens")),
            finish_reason=str(finish_reason) if finish_reason else "stop",
            reasoning=thinking,
            raw=self._raw(
                answer,
                finish_reason=str(finish_reason) if finish_reason else "stop",
                reasoning_tokens=_token_count(details.get("reasoning_tokens")),
            ),
        )


def _token_count(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int) and value >= 0:
        return value
    return 0


def build_gateway(
    base_url: str,
    api_key: SecretStr | str,
    *,
    model: str,
    timeout_s: float = 90.0,
    client: httpx.Client | None = None,
) -> OpenAICompatProvider:
    """A gateway adapter from plain settings values."""
    return OpenAICompatProvider(
        base_url=base_url,
        api_key=api_key,
        default_model=model,
        timeout_s=timeout_s,
        client=client,
    )


__all__ = ["OpenAICompatProvider", "ProviderError", "build_gateway"]
