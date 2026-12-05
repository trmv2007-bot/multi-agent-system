"""The supervisor: deadlines, retries, fallback, breaker, repair, concurrency."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from pydantic import BaseModel

from mas.providers import Fault, FaultyProvider, StubProvider
from mas.providers.types import Completion, Messages, ResponseSchema
from mas.settings import Settings, load_settings
from mas.supervisor import (
    RunBudget,
    Supervisor,
    SupervisorError,
    SupervisorResult,
)
from mas.trace import TraceStore

GOOD = '{"answer": "ok"}'
BACKUP_GOOD = '{"answer": "deepseek"}'


class Payload(BaseModel):
    answer: str


def _settings(
    *,
    roles: Mapping[str, list[dict[str, Any]]] | None = None,
    budgets: Mapping[str, Any] | None = None,
    breaker: Mapping[str, Any] | None = None,
    concurrency: Mapping[str, Any] | None = None,
    gateway: Mapping[str, Any] | None = None,
) -> Settings:
    return load_settings(
        environ={},
        env_file=None,
        gateway=gateway
        or {"base_url": "http://gw.invalid/v1", "api_key": "", "model": "pooled-model"},
        ollama={"base_url": "http://loc.invalid", "model": "pooled-deepseek", "enabled": False},
        roles=dict(
            roles
            or {
                "write": [
                    {"provider": "gateway", "model": "pooled-model"},
                    {"provider": "backup", "model": "pooled-deepseek"},
                ],
                "repair": [{"provider": "backup", "model": "pooled-deepseek"}],
            }
        ),
        budgets=dict(
            budgets
            or {
                "run_deadline_s": 10,
                "attempt_timeout_s": 2,
                "max_attempts_per_link": 3,
                "max_attempts_per_run": 20,
                "backoff_base_s": 0.01,
            }
        ),
        breaker=dict(breaker or {"threshold": 3, "cooldown_s": 60}),
        concurrency=dict(concurrency or {"per_provider": {"gateway": 4, "backup": 1}}),
    )


def _faulty(
    plan: Sequence[Fault | Mapping[str, Any] | str | None] = (),
    *,
    name: str,
    text: str = GOOD,
) -> FaultyProvider:
    steps = [Fault(**dict(step)) if isinstance(step, Mapping) else step for step in plan]
    return FaultyProvider(inner=StubProvider(text=text), plan=steps, name=name)


def _supervisor(
    settings: Settings,
    *,
    gateway_plan: Sequence[Fault | Mapping[str, Any] | str | None] = (),
    backup_plan: Sequence[Fault | Mapping[str, Any] | str | None] = (),
    gateway_text: str = GOOD,
    backup_text: str = BACKUP_GOOD,
    **kwargs: Any,
) -> tuple[Supervisor, FaultyProvider, FaultyProvider]:
    gateway = _faulty(gateway_plan, name="gateway", text=gateway_text)
    backup = _faulty(backup_plan, name="backup", text=backup_text)
    supervisor = Supervisor(
        settings, providers={"gateway": gateway, "backup": backup}, **kwargs
    )
    return supervisor, gateway, backup


def _call(supervisor: Supervisor, *, budget: RunBudget | None = None) -> SupervisorResult:
    return supervisor.call(
        "write",
        [{"role": "user", "content": "Return the answer as JSON."}],
        schema=Payload,
        budget=budget,
    )


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class CountingProvider:
    """A stand-in for the second gateway model that records concurrency."""

    name = "backup"

    def __init__(self, text: str = BACKUP_GOOD, delay_s: float = 0.05) -> None:
        self.text = text
        self.delay_s = delay_s
        self.active = 0
        self.peak = 0
        self.calls = 0
        self._lock = threading.Lock()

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
        with self._lock:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay_s)
        finally:
            with self._lock:
                self.active -= 1
        return Completion(text=self.text, model=model, prompt_tokens=3, completion_tokens=3)


def test_retry_then_success_stays_on_one_link(tmp_path: Any) -> None:
    settings = _settings()
    with TraceStore(tmp_path / "trace") as store:
        run_id = store.start_run("test")
        supervisor, gateway, backup = _supervisor(
            settings, gateway_plan=["rate_limit"], trace=store, run_id=run_id
        )
        result = _call(supervisor)
        summary = store.summarize(run_id)
        events = [event.kind for event in store.read(run_id)]
    assert result.outcome == "ok"
    assert result.provider == "gateway"
    assert result.attempts == 2
    assert result.data == {"answer": "ok"}
    assert len(gateway.calls) == 2
    assert backup.calls == []
    assert events.count("model.retry") == 1
    assert events.count("model.response") == 1
    assert "model.failure" not in events
    assert summary.seq_gaps == 0
    assert summary.status == "running"


def test_a_retry_never_waits_past_the_deadline() -> None:
    settings = _settings(
        roles={"write": [{"provider": "gateway", "model": "pooled-model"}], "repair": [{"provider": "backup", "model": "pooled-deepseek"}]},
        budgets={
            "run_deadline_s": 1.0,
            "attempt_timeout_s": 1.0,
            "max_attempts_per_link": 3,
            "max_attempts_per_run": 10,
            "backoff_base_s": 0.5,
        },
    )
    supervisor, _, _ = _supervisor(
        settings,
        gateway_plan=[
            Fault(kind="rate_limit", retry_after_s=3600),
            Fault(kind="rate_limit", retry_after_s=3600),
            Fault(kind="rate_limit", retry_after_s=3600),
        ],
    )
    started = time.perf_counter()
    with pytest.raises(SupervisorError) as caught:
        _call(supervisor)
    elapsed = time.perf_counter() - started
    assert caught.value.last_kind == "rate_limit"
    # The deadline stops the third attempt: sleeping another 0.5 s would run past it.
    assert caught.value.attempts == 2
    assert elapsed < 1.6, f"waited {elapsed:.2f}s against a 1s deadline"


def test_retry_after_caps_the_backoff() -> None:
    settings = _settings(
        roles={"write": [{"provider": "gateway", "model": "pooled-model"}], "repair": [{"provider": "backup", "model": "pooled-deepseek"}]},
        budgets={
            "run_deadline_s": 10,
            "attempt_timeout_s": 5,
            "max_attempts_per_link": 2,
            "max_attempts_per_run": 10,
            "backoff_base_s": 5.0,
        },
    )
    with TraceStore_accessor() as (store, run_id):
        supervisor, _, _ = _supervisor(
            settings,
            gateway_plan=[Fault(kind="rate_limit", retry_after_s=0.01)],
            trace=store,
            run_id=run_id,
        )
        started = time.perf_counter()
        result = _call(supervisor)
        elapsed = time.perf_counter() - started
        retries = [
            event for event in store.read(run_id) if event.kind == "model.retry"
        ]
    assert result.outcome == "ok"
    assert elapsed < 1.5
    assert len(retries) == 1
    assert retries[0].payload.delay_ms <= 100  # type: ignore[union-attr]


def test_auth_is_called_once_then_the_next_link_answers() -> None:
    supervisor, gateway, backup = _supervisor(_settings(), gateway_plan=["auth"], backup_plan=["ok"])
    result = _call(supervisor)
    assert result.provider == "backup"
    assert result.links_tried == ["gateway:pooled-model", "backup:pooled-deepseek"]
    assert len(gateway.calls) == 1
    assert len(backup.calls) == 1
    assert supervisor.health().retries == 0


def test_context_overflow_is_terminal_for_the_link() -> None:
    with TraceStore_accessor() as (store, run_id):
        supervisor, gateway, _ = _supervisor(
            _settings(),
            gateway_plan=["context_overflow"],
            trace=store,
            run_id=run_id,
        )
        result = _call(supervisor)
        failures = [
            event for event in store.read(run_id) if event.kind == "model.failure"
        ]
    assert result.provider == "backup"
    assert len(gateway.calls) == 1
    assert failures[0].payload.kind == "context_overflow"  # type: ignore[union-attr]
    assert failures[0].payload.fell_back_to == "backup"  # type: ignore[union-attr]
    assert failures[0].payload.attempts == 1  # type: ignore[union-attr]


def test_bad_json_is_repaired_once_on_the_repair_role() -> None:
    with TraceStore_accessor() as (store, run_id):
        supervisor, gateway, backup = _supervisor(
            _settings(),
            gateway_plan=[Fault(kind="malformed_json")],
            backup_plan=["ok"],
            trace=store,
            run_id=run_id,
        )
        result = _call(supervisor)
        requests = [event for event in store.read(run_id) if event.kind == "model.request"]
    assert result.outcome == "repaired"
    assert result.repair_attempts == 1
    assert result.provider == "backup"
    assert result.data == {"answer": "deepseek"}
    assert len(gateway.calls) == 1
    assert len(backup.calls) == 1
    assert [event.payload.role for event in requests] == ["write", "repair"]  # type: ignore[union-attr]


def test_a_failed_repair_is_a_typed_failure_not_an_answer() -> None:
    settings = _settings(
        roles={
            "write": [{"provider": "gateway", "model": "pooled-model"}],
            "repair": [{"provider": "backup", "model": "pooled-deepseek"}],
        }
    )
    supervisor, gateway, backup = _supervisor(
        settings, gateway_plan=[Fault(kind="malformed_json")], backup_plan=["empty"]
    )
    with pytest.raises(SupervisorError) as caught:
        _call(supervisor)
    assert caught.value.last_kind == "invalid_json"
    assert caught.value.attempts == 2
    assert caught.value.links_tried == ["gateway:pooled-model"]
    assert len(gateway.calls) == 1
    assert len(backup.calls) == 1


def test_reasoning_only_is_never_returned_as_the_answer() -> None:
    supervisor, gateway, backup = _supervisor(
        _settings(),
        gateway_plan=[{"kind": "reasoning_only", "reasoning": "I should plan the fields."}],
        backup_plan=["reasoning_only", "ok"],
    )
    result = _call(supervisor)
    assert result.text == BACKUP_GOOD
    assert "plan the fields" not in result.text
    assert result.provider == "backup"
    assert len(gateway.calls) == 1
    assert len(backup.calls) == 2


class LengthProvider:
    """A provider whose reply hit the output limit."""

    name = "gateway"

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
        return Completion(text='{"answer": "x', model=model, finish_reason="length")


def test_a_length_finish_reason_is_a_quality_fault() -> None:
    settings = _settings(
        roles={
            "write": [{"provider": "gateway", "model": "pooled-model"}],
            "repair": [{"provider": "backup", "model": "pooled-deepseek"}],
        }
    )
    supervisor = Supervisor(
        settings,
        providers={"gateway": LengthProvider(), "backup": _faulty(["empty"], name="backup")},
    )
    with pytest.raises(SupervisorError) as caught:
        _call(supervisor)
    assert caught.value.last_kind == "truncated"


def test_a_quality_fault_does_not_retry_the_same_link() -> None:
    supervisor, gateway, _ = _supervisor(
        _settings(),
        gateway_plan=[Fault(kind="malformed_json"), Fault(kind="malformed_json")],
    )
    result = _call(supervisor)
    assert result.outcome == "repaired"
    assert len(gateway.calls) == 1


def test_three_transient_failures_open_the_breaker_and_skip_it() -> None:
    supervisor, gateway, backup = _supervisor(
        _settings(breaker={"threshold": 3, "cooldown_s": 60}),
        gateway_plan=["rate_limit", "rate_limit", "rate_limit", "ok"],
        backup_plan=["ok", "ok"],
    )
    first = _call(supervisor)
    assert first.provider == "backup"
    assert len(gateway.calls) == 3
    second = _call(supervisor)
    assert second.provider == "backup"
    assert len(gateway.calls) == 3
    health = supervisor.health()
    assert health.skipped_open == 1
    assert any(link.provider == "gateway" for link in health.links)
    assert next(link for link in health.links if link.provider == "gateway").state == "open"
    assert next(link for link in health.links if link.provider == "gateway").opens == 1
    assert len(backup.calls) == 2


def test_a_half_open_probe_closes_the_breaker() -> None:
    clock = FakeClock()
    supervisor, gateway, _ = _supervisor(
        _settings(
            breaker={"threshold": 2, "cooldown_s": 30},
            budgets={
                "run_deadline_s": 10,
                "attempt_timeout_s": 5,
                "max_attempts_per_link": 2,
                "max_attempts_per_run": 20,
                "backoff_base_s": 0.01,
            },
        ),
        gateway_plan=["rate_limit", "rate_limit", "ok"],
        backup_plan=["ok", "ok", "ok"],
        clock=clock,
    )
    assert _call(supervisor).provider == "backup"
    assert len(gateway.calls) == 2
    assert next(link for link in supervisor.health().links if link.provider == "gateway").state == "open"
    clock.advance(31)
    assert next(link for link in supervisor.health().links if link.provider == "gateway").state == "half_open"
    probe = _call(supervisor)
    assert probe.provider == "gateway"
    assert len(gateway.calls) == 3
    assert next(link for link in supervisor.health().links if link.provider == "gateway").state == "closed"


def test_quality_faults_never_open_the_breaker() -> None:
    supervisor, gateway, _ = _supervisor(
        _settings(breaker={"threshold": 2, "cooldown_s": 60}),
        gateway_plan=[
            Fault(kind="malformed_json"),
            Fault(kind="malformed_json"),
        ],
        backup_plan=["empty", "ok", "empty", "ok"],
    )
    for _ in range(2):
        assert _call(supervisor).provider == "backup"
    assert len(gateway.calls) == 2
    assert next(link for link in supervisor.health().links if link.provider == "gateway").state == "closed"


def test_the_attempt_budget_is_shared_across_calls() -> None:
    settings = _settings(
        budgets={
            "run_deadline_s": 10,
            "attempt_timeout_s": 5,
            "max_attempts_per_link": 3,
            "max_attempts_per_run": 1,
            "backoff_base_s": 0.01,
        }
    )
    supervisor, gateway, _ = _supervisor(settings, gateway_plan=["rate_limit", "rate_limit"])
    budget = RunBudget.from_settings(settings.budgets)
    with pytest.raises(SupervisorError) as first:
        _call(supervisor, budget=budget)
    assert "budget" in first.value.reason
    with pytest.raises(SupervisorError) as second:
        _call(supervisor, budget=budget)
    assert second.value.attempts == 0
    assert len(gateway.calls) == 1


def test_the_wall_clock_stays_under_the_deadline_with_slow_faults() -> None:
    settings = _settings(
        budgets={
            "run_deadline_s": 1.0,
            "attempt_timeout_s": 0.2,
            "max_attempts_per_link": 3,
            "max_attempts_per_run": 10,
            "backoff_base_s": 0.05,
            "backoff_jitter": 0,
        }
    )
    supervisor, _, _ = _supervisor(
        settings,
        gateway_plan=[Fault(kind="slow", delay_ms=5000)] * 4,
        backup_plan=[Fault(kind="slow", delay_ms=5000)] * 4,
    )
    started = time.perf_counter()
    with pytest.raises(SupervisorError) as caught:
        _call(supervisor)
    elapsed = time.perf_counter() - started
    assert caught.value.last_kind == "timeout"
    assert elapsed < 1.6, f"ran {elapsed:.2f}s against a 1s deadline"


def test_a_zero_deadline_fails_before_any_provider_call() -> None:
    supervisor, gateway, backup = _supervisor(_settings())
    budget = RunBudget(deadline_s=0.001, attempt_timeout_s=1)
    with pytest.raises(SupervisorError) as caught:
        _call(supervisor, budget=budget)
    assert caught.value.attempts == 0
    assert caught.value.last_kind == "timeout"
    assert gateway.calls == []
    assert backup.calls == []


def test_a_provider_sized_at_one_serialises_calls() -> None:
    settings = _settings(
        roles={"write": [{"provider": "backup", "model": "pooled-deepseek"}], "repair": [{"provider": "backup", "model": "pooled-deepseek"}]},
        concurrency={"per_provider": {"backup": 1}},
        budgets={
            "run_deadline_s": 10,
            "attempt_timeout_s": 5,
            "max_attempts_per_link": 1,
            "max_attempts_per_run": 20,
            "backoff_base_s": 0.01,
        },
    )
    provider = CountingProvider()
    supervisor = Supervisor(settings, providers={"backup": provider})
    results: list[SupervisorResult] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(_call(supervisor))
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert len(results) == 4
    assert provider.peak == 1, "a slot of one must serialise calls"
    assert provider.calls == 4


def test_health_counts_what_happened() -> None:
    supervisor, _, _ = _supervisor(_settings(), gateway_plan=["rate_limit"])
    _call(supervisor)
    health = supervisor.health()
    assert health.calls == 1
    assert health.attempts == 2
    assert health.retries == 1
    assert health.responses == 1
    assert health.failures == 0
    assert health.prompt_tokens > 0
    assert health.completion_tokens > 0


def test_a_disabled_provider_is_refused_loudly() -> None:
    settings = _settings(
        roles={"write": [{"provider": "ollama", "model": "loc-1"}], "repair": [{"provider": "ollama", "model": "loc-1"}]}
    )
    supervisor = Supervisor(settings)
    with pytest.raises(ValueError, match="disabled"):
        _call(supervisor)


def test_failed_calls_still_count_in_health() -> None:
    settings = _settings(
        roles={"write": [{"provider": "gateway", "model": "pooled-model"}], "repair": [{"provider": "backup", "model": "pooled-deepseek"}]}
    )
    supervisor, _, _ = _supervisor(settings, gateway_plan=["auth"])
    with pytest.raises(SupervisorError):
        _call(supervisor)
    health = supervisor.health()
    assert health.calls == 1
    assert health.failures == 1


def test_cost_is_estimated_from_configured_prices() -> None:
    settings = _settings(
        gateway={
            "base_url": "http://gw.invalid/v1",
            "api_key": "",
            "model": "pooled-model",
            "cost_per_1k_input": 1.0,
            "cost_per_1k_output": 2.0,
        },
        roles={"write": [{"provider": "gateway", "model": "pooled-model"}], "repair": [{"provider": "backup", "model": "pooled-deepseek"}]},
    )
    supervisor, _, _ = _supervisor(settings)
    result = _call(supervisor)
    assert result.cost_usd is not None
    assert result.cost_usd > 0
    assert supervisor.health().cost_usd == pytest.approx(result.cost_usd)


def test_the_trace_of_a_failed_call_records_the_failure_not_a_response() -> None:
    settings = _settings(
        roles={"write": [{"provider": "gateway", "model": "pooled-model"}], "repair": [{"provider": "backup", "model": "pooled-deepseek"}]}
    )
    with TraceStore_accessor() as (store, run_id):
        supervisor, _, _ = _supervisor(
            settings, gateway_plan=["auth"], trace=store, run_id=run_id
        )
        with pytest.raises(SupervisorError):
            _call(supervisor)
        events = list(store.read(run_id))
        summary = store.summarize(run_id)
    kinds = [event.kind for event in events]
    assert kinds == ["run.started", "model.request", "model.failure"]
    assert summary.responses == 0
    assert summary.failures_by_kind == {"auth": 1}
    payload = json.loads(events[2].to_json_line())["payload"]
    assert payload["kind"] == "auth"
    assert payload["fell_back_to"] is None


class TraceStore_accessor:
    """A tiny context manager yielding a store and a run id."""

    def __init__(self, base: str | None = None) -> None:
        self._base = base

    def __enter__(self) -> tuple[TraceStore, str]:
        import tempfile
        from pathlib import Path

        self._tmp = tempfile.TemporaryDirectory()
        self._store = TraceStore(Path(self._tmp.name) / "trace")
        self._run_id = self._store.start_run("test")
        return self._store, self._run_id

    def __exit__(self, *exc_info: object) -> None:
        self._store.close()
        self._tmp.cleanup()
