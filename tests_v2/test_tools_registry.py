"""The tool registry: validation, permission, timeout, typed failure, event order."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field

from mas.tools import (
    DefaultPermissions,
    Registry,
    Tool,
    ToolDeniedError,
    ToolError,
    ToolFailedError,
    ToolInputError,
    ToolTimeoutError,
    UnknownToolError,
)
from mas.trace import TraceStore


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    count: int = Field(default=1, ge=1)


def _echo(query: str, count: int = 1) -> str:
    return f"read {count} notes"


def _tool(
    name: str = "read_note",
    *,
    effect: str = "read",
    timeout_s: float = 2.0,
    fn: Any = None,
) -> Tool:
    return Tool(
        name=name,
        fn=fn or _echo,
        description="a test tool",
        input_model=Query,
        effect=effect,  # type: ignore[arg-type]
        timeout_s=timeout_s,
    )


def _run(tmp_path: Path) -> tuple[TraceStore, str]:
    store = TraceStore(tmp_path / "trace")
    return store, store.start_run("test-tools")


def _kinds(store: TraceStore, run_id: str) -> list[str]:
    return [event.kind for event in store.read(run_id)]


def test_an_invalid_payload_is_typed_and_writes_no_event(tmp_path: Path) -> None:
    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool())
    try:
        with pytest.raises(ToolInputError) as info:
            registry.call("read_note", {"query": ""}, trace=store, run_id=run_id)
        assert info.value.kind == "invalid_input"
        assert info.value.tool == "read_note"
        assert "query" in str(info.value)
        assert _kinds(store, run_id) == ["run.started"]
    finally:
        store.close()


def test_an_unknown_field_is_invalid_input_not_ignored() -> None:
    registry = Registry()
    registry.register(_tool())
    with pytest.raises(ToolInputError):
        registry.call("read_note", {"query": "x", "surprise": True})


def test_a_denied_write_tool_is_typed_and_writes_no_event(tmp_path: Path) -> None:
    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool(name="write_note", effect="write"))
    try:
        with pytest.raises(ToolDeniedError) as info:
            registry.call("write_note", {"query": "x"}, trace=store, run_id=run_id)
        assert info.value.kind == "denied"
        assert info.value.effect == "write"
        assert _kinds(store, run_id) == ["run.started"]
    finally:
        store.close()


def test_denial_is_decided_before_validation(tmp_path: Path) -> None:
    """A refused tool must not reveal which payload shapes it would accept."""
    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool(name="write_note", effect="write"))
    try:
        with pytest.raises(ToolDeniedError):
            registry.call("write_note", {"query": ""}, trace=store, run_id=run_id)
    finally:
        store.close()


def test_an_allowed_call_emits_call_then_result(tmp_path: Path) -> None:
    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool())
    try:
        value = registry.call("read_note", {"query": "x", "count": 3}, trace=store, run_id=run_id)
        assert value == "read 3 notes"
        events = list(store.read(run_id))
        assert [event.kind for event in events] == ["run.started", "tool.call", "tool.result"]
        call, result = events[1], events[2]
        assert call.payload.tool == "read_note"
        assert call.payload.effect == "read"
        assert len(call.payload.args_digest) == 64
        int(call.payload.args_digest, 16)
        assert result.payload.ok is True
        assert result.payload.bytes >= len("read 3 notes")
    finally:
        store.close()


def test_the_arguments_never_reach_the_trace_and_the_digest_is_stable(tmp_path: Path) -> None:
    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool())
    secret = "SECRET-QUERY-TEXT"
    try:
        registry.call("read_note", {"query": secret}, trace=store, run_id=run_id)
        registry.call("read_note", {"query": secret}, trace=store, run_id=run_id)
        events = list(store.read(run_id))
        digests = [event.payload.args_digest for event in events if event.kind == "tool.call"]
        assert len(digests) == 2
        assert digests[0] == digests[1]
        assert digests[0] != secret
        raw = (store.runs_dir / run_id / "events.jsonl").read_text(encoding="utf-8")
        assert secret not in raw
    finally:
        store.close()


def test_a_slow_tool_times_out_with_a_typed_error_and_a_failed_result(tmp_path: Path) -> None:
    def slow(query: str, count: int = 1) -> str:
        time.sleep(1.0)
        return "late"

    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool(fn=slow, timeout_s=0.1))
    try:
        started = time.perf_counter()
        with pytest.raises(ToolTimeoutError) as info:
            registry.call("read_note", {"query": "x"}, trace=store, run_id=run_id)
        elapsed = time.perf_counter() - started
        assert info.value.kind == "timeout"
        assert elapsed < 0.9
        events = list(store.read(run_id))
        assert [event.kind for event in events] == ["run.started", "tool.call", "tool.result"]
        assert events[-1].payload.ok is False
        assert events[-1].payload.bytes == 0
    finally:
        store.close()


def test_a_tool_exception_becomes_a_typed_failure(tmp_path: Path) -> None:
    def boom(query: str, count: int = 1) -> str:
        raise ZeroDivisionError("division by zero")

    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool(fn=boom))
    try:
        with pytest.raises(ToolFailedError) as info:
            registry.call("read_note", {"query": "x"}, trace=store, run_id=run_id)
        assert isinstance(info.value, ToolError)
        assert info.value.kind == "failed"
        assert info.value.original_type == "ZeroDivisionError"
        assert isinstance(info.value.__cause__, ZeroDivisionError)
        events = list(store.read(run_id))
        assert [event.kind for event in events] == ["run.started", "tool.call", "tool.result"]
        assert events[-1].payload.ok is False
    finally:
        store.close()


def test_a_tool_error_raised_inside_keeps_its_kind(tmp_path: Path) -> None:
    raised = ToolError("timeout", "from inside the tool")

    def inner(query: str, count: int = 1) -> str:
        raise raised

    registry = Registry()
    registry.register(_tool(fn=inner))
    with pytest.raises(ToolError) as info:
        registry.call("read_note", {"query": "x"})
    assert info.value is raised
    assert info.value.kind == "timeout"


def test_an_async_tool_is_awaited() -> None:
    async def greet(query: str, count: int = 1) -> str:
        await asyncio.sleep(0)
        return f"hi {query}"

    registry = Registry()
    registry.register(_tool(fn=greet))
    assert registry.call("read_note", {"query": "ada"}) == "hi ada"


def test_a_policy_can_allow_an_effect_the_default_refuses() -> None:
    registry = Registry()
    registry.register(_tool(name="write_note", effect="write"))
    with pytest.raises(ToolDeniedError):
        registry.call("write_note", {"query": "x"})
    policy = DefaultPermissions(allowed_effects=frozenset({"read", "write"}))
    assert registry.call("write_note", {"query": "x"}, permissions=policy) == "read 1 notes"


def test_the_registry_default_policy_can_be_set_at_construction() -> None:
    permissive = DefaultPermissions(allowed_effects=frozenset({"read", "write", "external"}))
    registry = Registry(permissions=permissive)
    registry.register(_tool(name="write_note", effect="write"))
    assert registry.call("write_note", {"query": "x"}) == "read 1 notes"


def test_an_external_tool_is_refused_by_default() -> None:
    registry = Registry()
    registry.register(_tool(name="net", effect="external"))
    with pytest.raises(ToolDeniedError) as info:
        registry.call("net", {"query": "x"})
    assert info.value.kind == "denied"


def test_an_unknown_tool_is_invalid_input() -> None:
    with pytest.raises(UnknownToolError) as info:
        Registry().call("nope", {})
    assert info.value.kind == "invalid_input"
    assert info.value.name == "nope"


def test_a_call_without_a_trace_still_runs() -> None:
    registry = Registry()
    registry.register(_tool())
    assert registry.call("read_note", {"query": "x"}) == "read 1 notes"


def test_a_call_with_a_trace_but_no_run_id_writes_nothing(tmp_path: Path) -> None:
    store, run_id = _run(tmp_path)
    registry = Registry()
    registry.register(_tool())
    try:
        registry.call("read_note", {"query": "x"}, trace=store)
        assert _kinds(store, run_id) == ["run.started"]
    finally:
        store.close()


def test_names_are_listed_in_registration_order() -> None:
    registry = Registry()
    registry.register(_tool(name="b"))
    registry.register(_tool(name="a"))
    assert registry.names() == ("b", "a")
    assert "a" in registry
    assert "zzz" not in registry
    assert len(registry) == 2


def test_registering_the_same_name_twice_is_refused() -> None:
    registry = Registry()
    registry.register(_tool())
    with pytest.raises(ValueError):
        registry.register(_tool())


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": ""},
        {"effect": "admin"},
        {"timeout_s": 0},
        {"timeout_s": -1},
        {"input_model": dict},
    ],
)
def test_a_malformed_tool_is_refused(kwargs: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "name": "t",
        "fn": _echo,
        "description": "d",
        "input_model": Query,
    }
    base.update(kwargs)
    with pytest.raises(ValueError):
        Tool(**base)


def test_an_input_model_that_allows_extra_fields_is_refused() -> None:
    class Lax(BaseModel):
        query: str

    with pytest.raises(ValueError) as info:
        Tool(name="lax", fn=_echo, description="d", input_model=Lax, effect="read")
    assert "extra='forbid'" in str(info.value)


def test_a_tool_must_be_callable() -> None:
    with pytest.raises(ValueError):
        Tool(name="t", fn="not callable", description="d", input_model=Query, effect="read")


def test_the_payload_can_be_a_model_instance() -> None:
    registry = Registry()
    registry.register(_tool())
    assert registry.call("read_note", Query(query="x", count=2)) == "read 2 notes"
