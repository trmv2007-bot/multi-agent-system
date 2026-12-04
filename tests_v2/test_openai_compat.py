"""The OpenAI-compatible adapter: mapping, unusable 200s and no retries."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from mas.providers.openai_compat import OpenAICompatProvider
from mas.providers.types import ProviderError

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


class Payload(BaseModel):
    answer: str


def _provider(handler: Any, **kwargs: Any) -> OpenAICompatProvider:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return OpenAICompatProvider(
        base_url="https://gateway.example/v1",
        api_key="sk-test-key-123456",
        default_model="gw-1",
        timeout_s=5,
        client=client,
        **kwargs,
    )


def _answer(content: Any, **overrides: Any) -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    message.update(overrides.pop("message", {}))
    payload: dict[str, Any] = {
        "model": "gw-1",
        "choices": [{"message": message, "finish_reason": overrides.pop("finish_reason", "stop")}],
        "usage": overrides.pop("usage", {"prompt_tokens": 11, "completion_tokens": 7}),
    }
    payload.update(overrides)
    return httpx.Response(200, json=payload)


def test_the_request_is_one_non_streaming_chat_completion() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer("hello")

    completion = _provider(handler).complete(
        [{"role": "user", "content": "say hello"}], model="gw-1"
    )
    assert completion.text == "hello"
    request = seen[0]
    assert str(request.url) == "https://gateway.example/v1/chat/completions"
    assert request.headers["user-agent"] == "mas/2"
    assert request.headers["authorization"] == "Bearer sk-test-key-123456"
    body = json.loads(request.content)
    assert body["model"] == "gw-1"
    assert body["stream"] is False
    assert body["messages"] == [{"role": "user", "content": "say hello"}]
    assert "response_format" not in body


def test_a_schema_adds_json_mode_and_an_instruction() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer('{"answer": "x"}')

    _provider(handler).complete(
        [{"role": "user", "content": "answer"}], model="gw-1", response_schema=Payload
    )
    body = json.loads(seen[0].content)
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0]["role"] == "system"
    assert '"answer": string' in body["messages"][0]["content"]


def test_an_existing_system_message_is_extended_not_replaced() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer("{}")

    _provider(handler).complete(
        [{"role": "system", "content": "be terse"}, {"role": "user", "content": "go"}],
        model="gw-1",
        response_schema=Payload,
    )
    messages = json.loads(seen[0].content)["messages"]
    assert messages[0]["role"] == "system"
    assert messages[0]["content"].startswith("be terse")
    assert '"answer": string' in messages[0]["content"]
    assert messages[1] == {"role": "user", "content": "go"}


def test_429_maps_to_rate_limit_with_retry_after_seconds() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": "7"}, text="slow down")

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert caught.value.kind == "rate_limit"
    assert caught.value.retry_after_s == 7.0
    assert caught.value.status == 429
    assert caught.value.transient is True


def test_429_parses_an_http_date_retry_after() -> None:
    moment = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90), usegmt=True)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"retry-after": moment})

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert caught.value.retry_after_s is not None
    assert 80 <= caught.value.retry_after_s <= 120


@pytest.mark.parametrize(
    ("status", "body", "kind", "transient"),
    [
        (401, "no key", "auth", False),
        (404, "model 'pooled-particle' not found", "auth", False),
        (403, "forbidden", "auth", False),
        (400, "maximum context length is 8192 tokens", "context_overflow", False),
        (400, "bad request body", "server_error", True),
        (413, "too large", "context_overflow", False),
        (500, "boom", "server_error", True),
        (503, "unavailable", "server_error", True),
        (408, "request timeout", "timeout", True),
    ],
)
def test_http_statuses_map_to_the_taxonomy(
    status: int, body: str, kind: str, transient: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body)

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert caught.value.kind == kind
    assert caught.value.transient is transient


def test_a_read_timeout_is_a_timeout_and_a_refusal_is_network() -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    with pytest.raises(ProviderError) as caught:
        _provider(timeout_handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert caught.value.kind == "timeout"

    def refused_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderError) as caught:
        _provider(refused_handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert caught.value.kind == "network"


def test_empty_content_with_reasoning_returns_text_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _answer("", message={"reasoning_content": "I should think about this."})

    completion = _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert completion.text is None
    assert completion.reasoning == "I should think about this."


def test_empty_content_without_reasoning_returns_an_empty_string() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _answer("")

    completion = _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert completion.text == ""
    assert completion.reasoning is None


def test_null_content_without_reasoning_is_text_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _answer(None)

    completion = _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert completion.text is None


def test_broken_json_is_returned_not_raised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _answer('{"answer": "x", "claims": [}')

    completion = _provider(handler).complete(
        [{"role": "user", "content": "x"}], model="gw-1", response_schema=Payload
    )
    assert completion.text == '{"answer": "x", "claims": [}'


def test_a_length_finish_reason_is_preserved() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _answer('{"answer": "x', finish_reason="length")

    completion = _provider(handler).complete(
        [{"role": "user", "content": "x"}], model="gw-1", response_schema=Payload
    )
    assert completion.finish_reason == "length"


def test_a_rejected_response_format_is_retried_once_without_it() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "response_format" in body:
            return httpx.Response(400, text="response_format is not supported")
        return _answer('{"answer": "x"}')

    completion = _provider(handler).complete(
        [{"role": "user", "content": "x"}], model="gw-1", response_schema=Payload
    )
    assert completion.text == '{"answer": "x"}'
    assert len(bodies) == 2
    assert "response_format" in bodies[0]
    assert "response_format" not in bodies[1]


def test_a_context_overflow_does_not_retry_without_the_format() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, text="maximum context length exceeded")

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete(
            [{"role": "user", "content": "x"}], model="gw-1", response_schema=Payload
        )
    assert caught.value.kind == "context_overflow"
    assert calls == 1


def test_a_429_is_never_retried_by_the_adapter() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, text="slow down")

    with pytest.raises(ProviderError):
        _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert calls == 1


def test_a_request_id_is_recorded_when_the_gateway_publishes_one() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        response = _answer("hello")
        response.headers["x-request-id"] = "req-42"
        return response

    completion = _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert completion.raw is not None
    assert completion.raw["request_id"] == "req-42"
    assert completion.raw["provider"] == "gateway"


def test_usage_tokens_are_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _answer("hello", usage={"prompt_tokens": 11, "completion_tokens": 7})

    completion = _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert completion.prompt_tokens == 11
    assert completion.completion_tokens == 7


def test_a_non_json_200_is_a_server_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(ProviderError) as caught:
        _provider(handler).complete([{"role": "user", "content": "x"}], model="gw-1")
    assert caught.value.kind == "server_error"


def test_the_adapter_repr_never_contains_the_key() -> None:
    provider = _provider(lambda request: _answer("x"))
    assert "sk-test-key-123456" not in repr(provider)
    provider.close()
