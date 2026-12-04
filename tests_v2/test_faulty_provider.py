"""FaultyProvider: every fault is served exactly as scripted and recorded."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from mas.providers import (
    Completion,
    Fault,
    FaultyProvider,
    ProbabilisticPlan,
    Provider,
    ProviderError,
    ResponseSchema,
    SequencePlan,
    StubProvider,
)
from mas.providers.faulty import DEFAULT_MALFORMED_JSON, DEFAULT_TRUNCATED_JSON

MESSAGES = [{"role": "user", "content": "Say hello."}]


class CountingProvider:
    name = "counting"

    def __init__(self) -> None:
        self.calls = 0

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        model: str,
        response_schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
    ) -> Completion:
        self.calls += 1
        return Completion(text="inner answer", model=model, prompt_tokens=3, completion_tokens=2)


def test_default_provider_serves_the_stub_without_network() -> None:
    provider = FaultyProvider()
    completion = provider.complete(MESSAGES, model="stub-1")
    assert completion.text == "stub completion"
    assert completion.prompt_tokens >= 1
    assert provider.calls[0].outcome == "ok"
    assert provider.calls[0].fault is None


def test_sequence_plan_serves_each_step_once() -> None:
    provider = FaultyProvider(plan=["rate_limit", "ok", "empty"])
    with pytest.raises(ProviderError):
        provider.complete(MESSAGES, model="m")
    second = provider.complete(MESSAGES, model="m")
    assert second.text is not None
    third = provider.complete(MESSAGES, model="m")
    assert third.text == ""
    assert [call.fault for call in provider.calls] == ["rate_limit", None, "empty"]


def test_plan_exhaustion_serves_normally() -> None:
    provider = FaultyProvider(plan=["empty"])
    assert provider.complete(MESSAGES, model="m").text == ""
    assert provider.complete(MESSAGES, model="m").text == "stub completion"


@pytest.mark.parametrize(
    "fault_kind,error_kind,status",
    [
        ("rate_limit", "rate_limit", 429),
        ("timeout", "timeout", None),
        ("server_error", "server_error", 500),
        ("auth", "auth", 401),
        ("context_overflow", "context_overflow", 400),
    ],
)
def test_error_faults_raise_a_typed_provider_error(
    fault_kind: str, error_kind: str, status: int | None
) -> None:
    provider = FaultyProvider(plan=[fault_kind])
    with pytest.raises(ProviderError) as caught:
        provider.complete(MESSAGES, model="m")
    assert caught.value.kind == error_kind
    assert caught.value.status == status
    assert caught.value.transient is (error_kind in {"rate_limit", "timeout", "server_error"})
    record = provider.calls[0]
    assert record.outcome == "error"
    assert record.error_kind == error_kind
    assert record.status == status


def test_rate_limit_carries_retry_after_when_supplied() -> None:
    provider = FaultyProvider(plan=[Fault(kind="rate_limit", retry_after_s=2.5)])
    with pytest.raises(ProviderError) as caught:
        provider.complete(MESSAGES, model="m")
    assert caught.value.retry_after_s == 2.5
    assert provider.calls[0].retry_after_s == 2.5


def test_context_overflow_message_is_recognisable() -> None:
    provider = FaultyProvider(plan=["context_overflow"])
    with pytest.raises(ProviderError) as caught:
        provider.complete(MESSAGES, model="m")
    assert "maximum context length" in caught.value.message


def test_empty_returns_blank_content() -> None:
    completion = FaultyProvider(plan=["empty"]).complete(MESSAGES, model="m")
    assert completion.text == ""
    assert completion.finish_reason == "stop"


def test_reasoning_only_has_no_text_and_a_reasoning_trace() -> None:
    completion = FaultyProvider(plan=["reasoning_only"]).complete(MESSAGES, model="m")
    assert completion.text is None
    assert completion.reasoning
    assert completion.raw is not None


def test_malformed_json_is_not_json() -> None:
    completion = FaultyProvider(plan=["malformed_json"]).complete(MESSAGES, model="m")
    assert completion.text == DEFAULT_MALFORMED_JSON
    with pytest.raises(json.JSONDecodeError):
        json.loads(completion.text or "")


def test_truncated_json_is_a_cut_prefix() -> None:
    completion = FaultyProvider(plan=["truncated_json"]).complete(MESSAGES, model="m")
    assert completion.text == DEFAULT_TRUNCATED_JSON
    assert not (completion.text or "").endswith("}")
    with pytest.raises(json.JSONDecodeError):
        json.loads(completion.text or "")


def test_a_custom_body_overrides_the_default() -> None:
    provider = FaultyProvider(plan=[Fault(kind="malformed_json", body="not json at all")])
    assert provider.complete(MESSAGES, model="m").text == "not json at all"


def test_slow_sleeps_before_serving_the_real_answer() -> None:
    provider = FaultyProvider(plan=[Fault(kind="slow", delay_ms=40)])
    started = time.perf_counter()
    completion = provider.complete(MESSAGES, model="m")
    elapsed = time.perf_counter() - started
    assert elapsed >= 0.03
    assert completion.text == "stub completion"
    assert provider.calls[0].fault == "slow"
    assert provider.calls[0].outcome == "ok"


def test_slow_past_the_timeout_raises_timeout_quickly() -> None:
    provider = FaultyProvider(plan=[Fault(kind="slow", delay_ms=2000)])
    started = time.perf_counter()
    with pytest.raises(ProviderError) as caught:
        provider.complete(MESSAGES, model="m", timeout_s=0.02)
    assert caught.value.kind == "timeout"
    assert time.perf_counter() - started < 0.5


def test_calls_record_what_was_attempted() -> None:
    provider = FaultyProvider(plan=["ok"])
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    provider.complete(MESSAGES, model="model-x", response_schema=schema, max_tokens=64)
    record = provider.calls[0]
    assert record.index == 1
    assert record.model == "model-x"
    assert record.messages == [dict(MESSAGES[0])]
    assert record.has_schema is True
    assert record.prompt_tokens >= 1
    assert record.completion_tokens >= 1
    assert record.outcome == "ok"


def test_an_error_call_is_recorded_too() -> None:
    provider = FaultyProvider(plan=["auth"])
    with pytest.raises(ProviderError):
        provider.complete(MESSAGES, model="m")
    assert len(provider.calls) == 1
    assert provider.calls[0].error_kind == "auth"


def test_reset_forgets_calls_and_replays_the_plan() -> None:
    provider = FaultyProvider(plan=["empty"])
    provider.complete(MESSAGES, model="m")
    provider.reset()
    assert provider.calls == []
    assert provider.complete(MESSAGES, model="m").text == ""
    assert provider.calls[0].index == 1


def test_probabilistic_plan_is_reproducible_for_one_seed() -> None:
    def outcomes(seed: int) -> list[str]:
        provider = FaultyProvider(
            plan=ProbabilisticPlan(kinds=("rate_limit", "empty"), rate=0.5, seed=seed)
        )
        result = []
        for _ in range(40):
            try:
                provider.complete(MESSAGES, model="m")
            except ProviderError as exc:
                result.append(exc.kind)
            else:
                result.append("ok")
        return result

    assert outcomes(7) == outcomes(7)
    assert outcomes(7) != outcomes(8)


def test_probabilistic_reset_restarts_the_seeded_sequence() -> None:
    provider = FaultyProvider(plan=ProbabilisticPlan(rate=0.5, seed=11))
    first = [call.fault for call in _record(provider, 20)]
    provider.reset()
    second = [call.fault for call in _record(provider, 20)]
    assert first == second


def _record(provider: FaultyProvider, calls: int) -> list[Any]:
    for _ in range(calls):
        try:
            provider.complete(MESSAGES, model="m")
        except ProviderError:
            pass
    return list(provider.calls)


def test_inner_provider_is_called_only_for_real_answers() -> None:
    inner = CountingProvider()
    provider = FaultyProvider(inner=inner, plan=["empty", "ok", "rate_limit", "ok"])
    provider.complete(MESSAGES, model="m")
    provider.complete(MESSAGES, model="m")
    with pytest.raises(ProviderError):
        provider.complete(MESSAGES, model="m")
    provider.complete(MESSAGES, model="m")
    assert inner.calls == 2


def test_both_providers_satisfy_the_protocol() -> None:
    assert isinstance(FaultyProvider(), Provider)
    assert isinstance(StubProvider(), Provider)


def test_invalid_plans_are_rejected() -> None:
    with pytest.raises(TypeError):
        FaultyProvider(plan="rate_limit")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        FaultyProvider(plan=["not_a_fault"])  # type: ignore[list-item]


def test_probabilistic_plan_validates_its_arguments() -> None:
    with pytest.raises(ValueError):
        ProbabilisticPlan(rate=1.5, seed=1)
    with pytest.raises(ValueError):
        ProbabilisticPlan(kinds=(), seed=1)


def test_sequence_plan_exposes_its_steps() -> None:
    plan = SequencePlan(["ok", Fault(kind="timeout")])
    assert plan.steps[0] is None
    assert plan.steps[1] is not None
    assert plan.fault_for(2) is not None
    assert plan.fault_for(3) is None
