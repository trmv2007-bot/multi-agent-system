"""The Ollama adapter: local request shape, thinking channel, error taxonomy."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from mas.providers.ollama import OllamaProvider
from mas.providers.types import ProviderError

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


class Payload(BaseModel):
    answer: str


def _provider(handler: Any, **kwargs: Any) -> OllamaProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OllamaProvider(
        base_url="http://127.0.0.1:11434",
        default_model="loc-1",
        keep_alive="10m",
        num_ctx=4096,
        timeout_s=5,
        client=client,
        **kwargs,
    )


def _reply(content: str | None, **overrides: Any) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    message.update(overrides.pop("message", {}))
    payload: dict[str, Any] = {
        "model": "loc-1",
        "message": message,
        "done": True,
        "done_reason": overrides.pop("done_reason", "stop"),
        "prompt_eval_count": overrides.pop("prompt_eval_count", 9),
        "eval_count": overrides.pop("eval_count", 5),
    }
    payload.update(overrides)
    return httpx.Response(200, json=payload)


def test_the_request_shape_is_local_and_non_streaming() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _reply("hello")

    completion = _provider(handler).complete(
        [{"role": "user", "content": "hi"}],
        model="loc-1",
        response_schema=Payload,
        temperature=0.2,
        max_tokens=64,
    )
    assert completion.text == "hello"
    request = seen[0]
    assert str(request.url) == "http://127.0.0.1:11434/api/chat"
    assert "authorization" not in request.headers
    body = json.loads(request.content)
    assert body["model"] == "loc-1"
    assert body["stream"] is False
    assert body["format"] == "json"
    assert body["keep_alive"] == "10m"
    assert body["options"]["num_ctx"] == 4096
    assert body["options"]["temperature"] == 0.2
    assert body["options"]["num_predict"] == 64
    assert body["messages"][0]["role"] == "system"


def test_no_schema_means_no_json_format() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _reply("hello")

    _provider(handler).complete([{"role": "user", "content": "hi"}], model="loc-1")
    body = json.loads(seen[0].content)
    assert "format" not in body
    assert "temperature" not in body["options"]


def test_thinking_is_separated_from_the_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _reply("", message={"thinking": "Let me plan the fields."})

    completion = _provider(handler).complete([{"role": "user", "content": "hi"}], model="loc-1")
    assert completion.text is None
    assert completion.reasoning == "Let me plan the fields."


def test_tokens_and_finish_reason_are_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _reply("ok", prompt_eval_count=12, eval_count=3, done_reason="stop")

    completion = _provider(handler).complete([{"role": "user", "content": "hi"}], model="loc-1")
    assert completion.prompt_tokens == 12
    assert completion.completion_tokens == 3
    assert completion.finish_reason == "stop"
    assert completion.raw is not None
    assert completion.raw["provider"] == "ollama"


def test_a_refused_connection_is_network() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete([{"role": "user", "content": "hi"}], model="loc-1")
    assert caught.value.kind == "network"


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (400, "the prompt is too long for this context", "context_overflow"),
        (400, "invalid options", "server_error"),
        (404, "model 'nope' not found", "auth"),
        (429, "busy", "rate_limit"),
        (500, "boom", "server_error"),
    ],
)
def test_ollama_errors_map_to_the_taxonomy(status: int, body: str, kind: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": body})

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete([{"role": "user", "content": "hi"}], model="loc-1")
    assert caught.value.kind == kind


def test_a_broken_json_reply_is_returned_not_raised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _reply("{'answer': 1,}")

    completion = _provider(handler).complete(
        [{"role": "user", "content": "hi"}], model="loc-1", response_schema=Payload
    )
    assert completion.text == "{'answer': 1,}"


def test_an_error_body_with_status_200_is_a_server_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": "the model crashed"})

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete([{"role": "user", "content": "hi"}], model="loc-1")
    assert caught.value.kind == "server_error"
