"""Every role's two-link chain, per role, against the faults the gateway really serves.

The round-2 audit found three empty first attempts and one question with no
answer after its retry. Q4's trace shows why: every role *configures* two
links, but the supervisor's breaker skipped the validate role's first link, and
nothing in the run said so. These cases pin both halves of the fix:

* a capacity fault on link 1 falls to link 2, for every role the graph calls;
* an exhaustion names every link, its error class and whether it was retried.

The last case reproduces the Q4 shape at graph level: link 1 is throttled for
the whole run, link 2 is healthy, and the answer still lands.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from mas.evals.runtime import (
    ScriptedProvider,
    open_stores,
    research_fixture,
    research_registry,
)
from mas.providers import Fault, FaultyProvider, StubProvider
from mas.providers.types import Completion, Messages, ProviderError, ResponseSchema
from mas.runtime.engine import Graph
from mas.runtime.research import research_context, research_nodes
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor, SupervisorError

GOOD = '{"answer": "ok"}'
ROLES = tuple(sorted(load_settings(environ={}, env_file=None).roles))


class Payload(BaseModel):
    """The reply shape every role is asked for in these cases."""

    answer: str


def _settings(role: str, *, breaker_threshold: int = 3) -> Settings:
    roles: dict[str, list[dict[str, str]]] = {
        role: [
            {"provider": "gateway", "model": "pooled-model"},
            {"provider": "backup", "model": "pooled-deepseek"},
        ]
    }
    if role != "repair":
        roles["repair"] = [{"provider": "backup", "model": "pooled-deepseek"}]
    return load_settings(
        environ={},
        env_file=None,
        gateway={"base_url": "http://gw.invalid/v1", "api_key": "", "model": "pooled-model"},
        ollama={"base_url": "http://loc.invalid", "model": "pooled-deepseek", "enabled": False},
        roles=roles,
        budgets={
            "run_deadline_s": 20,
            "attempt_timeout_s": 2,
            "max_attempts_per_link": 3,
            "max_attempts_per_run": 30,
            "backoff_base_s": 0.001,
            "backoff_jitter": 0.0,
        },
        breaker={"threshold": breaker_threshold, "cooldown_s": 60},
        concurrency={"per_provider": {"gateway": 4, "backup": 4}},
    )


class NetworkProvider:
    """A provider whose every call is a connection reset."""

    name = "gateway"

    def __init__(self) -> None:
        self.calls = 0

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
        del messages, response_schema, max_tokens, temperature, timeout_s, role, attempt
        self.calls += 1
        raise ProviderError("network", f"connection reset by peer (call {self.calls})", status=None)


class OutputLimitProvider:
    """A 200 whose content is empty, whose reasoning holds the text, and which hit the cap."""

    name = "gateway"

    def __init__(self) -> None:
        self.calls = 0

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
        del messages, response_schema, max_tokens, temperature, timeout_s, role, attempt
        self.calls += 1
        return Completion(
            text=None,
            reasoning="The user wants JSON. I should plan the fields, then emit the object.",
            model=model,
            finish_reason="length",
        )


def _gateway(shape: str) -> Any:
    if shape == "network":
        return NetworkProvider()
    if shape == "output_limit":
        return OutputLimitProvider()
    return FaultyProvider(
        inner=StubProvider(text=GOOD), plan=[Fault(kind=shape)] * 3, name="gateway"
    )


def _backup() -> FaultyProvider:
    return FaultyProvider(inner=StubProvider(text=GOOD), plan=(), name="backup")


CAPACITY_SHAPES = (
    ("rate_limit", "rate_limit"),
    ("server_error", "server_error"),
    ("timeout", "timeout"),
    ("network", "network"),
    ("output_limit", "output_limit"),
)


def test_every_default_role_configures_two_distinct_gateway_links() -> None:
    settings = load_settings(environ={}, env_file=None)
    assert ROLES == (
        "analyze",
        "classify",
        "computer",
        "extract",
        "repair",
        "research",
        "validate",
        "write",
    )
    for role in ROLES:
        chain = settings.role_chain(role)
        assert len(chain) == 2, role
        assert {link.provider for link in chain} == {"gateway"}, role
        models = [settings.model_for(link) for link in chain]
        expected = (
            ["pooled-deepseek", "pooled-model"]
            if role in {"classify", "computer", "repair", "validate"}
            else ["pooled-model", "pooled-deepseek"]
        )
        assert models == expected, role


@pytest.mark.parametrize("shape,kind", CAPACITY_SHAPES)
@pytest.mark.parametrize("role", ROLES)
def test_a_capacity_fault_on_link_one_falls_to_link_two(role: str, shape: str, kind: str) -> None:
    settings = _settings(role)
    gateway = _gateway(shape)
    backup = _backup()
    supervisor = Supervisor(settings, providers={"gateway": gateway, "backup": backup})
    result = supervisor.call(
        role,
        [{"role": "user", "content": "Return the answer as JSON."}],
        schema=Payload,
    )
    assert result.provider == "backup"
    assert result.model == "pooled-deepseek"
    assert result.text == GOOD
    assert result.links_tried == ["gateway:pooled-model", "backup:pooled-deepseek"]
    records = supervisor.call_records()
    assert len(records) == 1
    record = records[0]
    assert record.role == role
    assert record.outcome == "ok"
    first, second = record.links
    assert first.label == "gateway:pooled-model"
    assert first.kind == kind
    assert first.served is False
    assert first.skipped is False
    assert first.retried is (kind != "output_limit")
    assert second.served is True


def test_an_output_limit_spends_no_repair_call_on_the_same_link() -> None:
    settings = _settings("write")
    gateway = OutputLimitProvider()
    backup = _backup()
    supervisor = Supervisor(settings, providers={"gateway": gateway, "backup": backup})
    result = supervisor.call(
        "write", [{"role": "user", "content": "Return the answer as JSON."}], schema=Payload
    )
    assert result.provider == "backup"
    assert gateway.calls == 1
    assert len(backup.calls) == 1
    assert [record.role for record in supervisor.call_records()] == ["write"]
    assert "output_limit" in str(supervisor.call_records()[0].links[0].line())


def test_an_exhausted_role_names_every_link_its_kind_and_its_retry() -> None:
    settings = _settings("validate")
    gateway = FaultyProvider(
        inner=StubProvider(text=GOOD), plan=[Fault(kind="rate_limit")] * 3, name="gateway"
    )
    backup = FaultyProvider(
        inner=StubProvider(text=GOOD), plan=[Fault(kind="server_error")] * 3, name="backup"
    )
    supervisor = Supervisor(settings, providers={"gateway": gateway, "backup": backup})
    with pytest.raises(SupervisorError) as caught:
        supervisor.call(
            "validate", [{"role": "user", "content": "Return the answer as JSON."}], schema=Payload
        )
    error = caught.value
    assert [link.label for link in error.links] == [
        "gateway:pooled-model",
        "backup:pooled-deepseek",
    ]
    assert [link.kind for link in error.links] == ["rate_limit", "server_error"]
    assert [link.attempts for link in error.links] == [3, 3]
    assert all(link.retried for link in error.links)
    assert error.last_kind == "server_error"
    text = str(error)
    assert "gateway:pooled-model failed 3 attempt(s) (rate_limit), retried" in text
    assert "backup:pooled-deepseek failed 3 attempt(s) (server_error), retried" in text
    assert error.links_tried == ["gateway:pooled-model", "backup:pooled-deepseek"]
    records = supervisor.call_records()
    assert records[-1].outcome == "failed"
    assert records[-1].role == "validate"


def test_an_open_breaker_names_the_link_it_removed_from_the_chain() -> None:
    settings = _settings("validate", breaker_threshold=1)
    gateway = FaultyProvider(
        inner=StubProvider(text=GOOD), plan=[Fault(kind="rate_limit")] * 3, name="gateway"
    )
    backup = FaultyProvider(inner=StubProvider(text=GOOD), plan=["ok", "auth"], name="backup")
    supervisor = Supervisor(settings, providers={"gateway": gateway, "backup": backup})
    first = supervisor.call(
        "validate", [{"role": "user", "content": "Return the answer as JSON."}], schema=Payload
    )
    assert first.provider == "backup"
    with pytest.raises(SupervisorError) as caught:
        supervisor.call(
            "validate", [{"role": "user", "content": "Return the answer as JSON."}], schema=Payload
        )
    error = caught.value
    assert error.links[0].skipped is True
    assert error.links[0].attempts == 0
    assert error.links[0].kind == "rate_limit"
    assert error.links[1].kind == "auth"
    assert "gateway:pooled-model skipped (circuit open; last rate_limit)" in str(error)


class FirstLinkThrottled:
    """The Q4 shape: one model always 429s, the other answers as scripted."""

    name = "gateway"

    def __init__(self, inner: ScriptedProvider) -> None:
        self.inner = inner
        self.throttled = 0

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
        if model == "pooled-model":
            self.throttled += 1
            raise ProviderError(
                "rate_limit",
                "gateway HTTP 429 (rate_limit): All provider keys are invalid or cooling down",
            )
        return self.inner.complete(
            messages,
            model=model,
            response_schema=response_schema,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_s=timeout_s,
            role=role,
            attempt=attempt,
        )


def _graph_settings(workdir: Path) -> Settings:
    return load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": "eval-key-not-real",
            "MAS_BUDGETS__RUN_DEADLINE_S": "120",
            "MAS_BUDGETS__ATTEMPT_TIMEOUT_S": "5",
            "MAS_BUDGETS__MAX_ATTEMPTS_PER_LINK": "1",
            "MAS_BUDGETS__BACKOFF_BASE_S": "0.001",
            "MAS_BUDGETS__BACKOFF_JITTER": "0",
            "MAS_BREAKER__THRESHOLD": "2",
        },
    )


def _answers(state: RunState) -> bool:
    return state.answer is not None and bool(state.answer.text.strip())


def test_a_run_whose_first_link_is_throttled_throughout_still_answers(tmp_path: Path) -> None:
    settings = _graph_settings(tmp_path)
    provider = FirstLinkThrottled(ScriptedProvider(research_fixture()))
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=research_registry(),
            supervisor=supervisor,
        )
        final = asyncio.run(
            Graph(research_nodes(), ctx).run(RunState.new("How did Acme grow?", run_id=run_id))
        )
    assert final.status == "succeeded", final.error
    assert _answers(final), final.notes
    assert provider.throttled > 0
    assert final.model_calls, "a throttled link must be on the run's record"
    write = [record for record in final.model_calls if record.role == "write"]
    assert write, "the writer's fallback was not recorded"
    assert write[-1].links[0].label == "gateway:pooled-model"
    assert write[-1].links[0].kind == "rate_limit"
    assert any(
        link.served and link.label == "gateway:pooled-deepseek"
        for record in final.model_calls
        for link in record.links
    )
    assert any(link.skipped for record in final.model_calls for link in record.links), (
        "the breaker never removed link 1, so the skipped-link path was not exercised"
    )


def test_the_cli_status_and_account_name_the_role_with_no_link_left() -> None:
    from mas.contracts import build_event
    from mas.runtime.cli import status_line
    from mas.supervisor import CallRecord, LinkRecord, model_account_lines

    state = RunState.new("q", run_id="run_01M90RM4WMNRYCF223PDCRZDKG")
    state.status = "failed"
    state.model_calls = [
        CallRecord(
            role="validate",
            outcome="failed",
            attempts=3,
            last_kind="rate_limit",
            links=[
                LinkRecord(
                    provider="gateway",
                    model="pooled-deepseek",
                    kind="rate_limit",
                    skipped=True,
                    reason="circuit open for gateway:pooled-deepseek",
                ),
                LinkRecord(
                    provider="gateway",
                    model="pooled-model",
                    kind="rate_limit",
                    attempts=3,
                    retried=True,
                ),
            ],
        )
    ]
    assert status_line(state) == "failed (no link left for validate)"
    line = model_account_lines(state.model_calls)[0]
    assert "validate: gateway:pooled-deepseek skipped (circuit open; last rate_limit)" in line
    assert "gateway:pooled-model failed 3 attempt(s) (rate_limit), retried" in line
    assert line.endswith("no link answered")
    event = build_event(
        run_id="run_01M90RM4WMNRYCF223PDCRZDKG",
        seq=1,
        kind="run.failed",
        payload={
            "kind": "model_unavailable",
            "message": "validate: every validation failed",
            "model_calls": [record.model_dump(mode="json") for record in state.model_calls],
        },
    )
    assert event.payload.model_calls[0].links[0].skipped is True  # type: ignore[union-attr]


class AllLinksThrottled:
    """Every role after the planner loses every link with a 429."""

    name = "gateway"

    def __init__(self, inner: ScriptedProvider) -> None:
        self.inner = inner
        self.calls = 0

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
        if role == "classify":
            return self.inner.complete(
                messages,
                model=model,
                response_schema=response_schema,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout_s=timeout_s,
                role=role,
                attempt=attempt,
            )
        self.calls += 1
        raise ProviderError(
            "rate_limit",
            f"gateway HTTP 429 (rate_limit) for {model}: All provider keys are invalid or cooling down",
        )


def test_a_run_that_loses_every_link_fails_named_and_carries_the_account(
    tmp_path: Path,
) -> None:
    from mas.contracts import RunFailedEvent
    from mas.runtime.engine import RunFailed

    settings = _graph_settings(tmp_path)
    provider = AllLinksThrottled(ScriptedProvider(research_fixture()))
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=research_registry(),
            supervisor=supervisor,
        )
        with pytest.raises(RunFailed) as caught:
            asyncio.run(
                Graph(research_nodes(), ctx).run(RunState.new("How did Acme grow?", run_id=run_id))
            )
        events = list(trace.read(run_id))
    failure = caught.value
    assert failure.kind == "model_unavailable"
    state = failure.state
    assert state is not None and state.status == "failed"
    assert state.model_calls, "an empty run must carry the model account"
    assert all(record.outcome == "failed" for record in state.model_calls)
    assert any(note.startswith("models: ") for note in state.notes)
    terminal = [event for event in events if isinstance(event, RunFailedEvent)]
    assert len(terminal) == 1
    assert terminal[0].payload.kind == "model_unavailable"
    assert terminal[0].payload.model_calls
    first = terminal[0].payload.model_calls[0]
    assert first.role
    assert all(link.kind == "rate_limit" for link in first.links)
    assert all(link.retried is False for link in first.links)
