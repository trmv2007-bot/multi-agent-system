"""The tool registry: the one seam through which a run touches the world.

Everything a run does beyond writing its own trace goes through
:class:`Registry`: reading a page, writing a file, calling a service. The
registry is where that stops being an ordinary function call.

* The payload is validated against the tool's pydantic input model before
  anything runs, so a tool never receives a shape its author did not declare.
* A :class:`Permissions` policy decides whether the effect is allowed at all.
  The default policy allows ``read`` and refuses ``write`` and ``external``
  until a caller supplies a policy: phase 7 drives that from the UI.
* The call is bounded by the tool's ``timeout_s``. A callable that outlives it
  is abandoned, not cancelled, and the caller gets a typed timeout.
* The trace gets ``tool.call`` immediately before the callable runs and
  ``tool.result`` immediately after. ``args_digest`` is the SHA-256 of the
  canonical arguments and never the arguments themselves: they can hold a page
  body, a credential or a person's file path.
* Every failure comes back as a :class:`ToolError` with a ``kind``. A tool's
  own bug never escapes as a bare traceback.

Two invariants a trace reader can rely on:

* ``tool.call`` is written only when the callable is about to run, so a denied
  or invalid call leaves the trace untouched;
* every ``tool.call`` is followed by exactly one ``tool.result``, with
  ``ok=False`` and ``bytes=0`` when the call timed out or failed.

A tool is called as ``fn(**validated.model_dump())``: one keyword argument per
field of its input model. An async callable is awaited on a private event loop
inside the worker thread, so the timeout holds for both kinds.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ValidationError

from mas.contracts import digest

ToolEffect = Literal["read", "write", "external"]
"""What a call does to the world: read it, change it locally, or change it elsewhere."""

ToolErrorKind = Literal["invalid_input", "timeout", "denied", "failed"]

EFFECTS: Final[tuple[ToolEffect, ...]] = ("read", "write", "external")

ERROR_KINDS: Final[tuple[ToolErrorKind, ...]] = (
    "invalid_input",
    "timeout",
    "denied",
    "failed",
)
"""The whole failure taxonomy of a tool call."""

ToolCallable = Callable[..., Any] | Callable[..., Awaitable[Any]]


class ToolError(Exception):
    """A tool call that produced no result.

    ``kind`` is the taxonomy value a caller branches on; ``tool`` names the tool
    and ``detail`` carries the underlying message. ``invalid_input`` and
    ``denied`` are raised before the callable runs, ``timeout`` and ``failed``
    after it started.
    """

    def __init__(
        self,
        kind: ToolErrorKind,
        message: str,
        *,
        tool: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.tool = tool
        self.detail = detail


class UnknownToolError(ToolError):
    """No tool with that name is registered."""

    def __init__(self, name: str) -> None:
        super().__init__(
            "invalid_input",
            f"no tool named {name!r} is registered",
            tool=name,
            detail=f"no tool named {name!r} is registered",
        )
        self.name = name


class ToolInputError(ToolError):
    """The payload does not match the tool's input model."""

    def __init__(self, tool: str, detail: str) -> None:
        super().__init__(
            "invalid_input",
            f"{tool}: invalid input ({detail})",
            tool=tool,
            detail=detail,
        )


class ToolDeniedError(ToolError):
    """The permissions policy refused the call before it ran."""

    def __init__(self, tool: str, effect: ToolEffect, *, reason: str | None = None) -> None:
        message = reason or (
            f"tool {tool!r} has effect {effect!r}, which the current permissions "
            "policy does not allow"
        )
        super().__init__(
            "denied",
            message,
            tool=tool,
            detail=reason or f"effect {effect!r} is not allowed",
        )
        self.effect = effect


class ToolTimeoutError(ToolError):
    """The callable did not return inside the tool's timeout."""

    def __init__(self, tool: str, timeout_s: float) -> None:
        super().__init__(
            "timeout",
            f"tool {tool!r} did not finish within {timeout_s}s",
            tool=tool,
            detail=f"{timeout_s}s",
        )
        self.timeout_s = timeout_s


class ToolFailedError(ToolError):
    """The callable raised. Its exception is chained, never propagated bare."""

    def __init__(self, tool: str, cause: BaseException) -> None:
        detail = f"{type(cause).__name__}: {cause}"
        super().__init__(
            "failed",
            f"{tool}: {detail}",
            tool=tool,
            detail=detail,
        )
        self.original_type = type(cause).__name__


@runtime_checkable
class TraceSink(Protocol):
    """Anything that accepts a validated event; :class:`mas.trace.TraceStore` does."""

    def append(
        self, run_id: str, kind: str, payload: Mapping[str, Any] | None = None
    ) -> object: ...


def emit_event(
    trace: TraceSink | None,
    run_id: str | None,
    kind: str,
    payload: Mapping[str, Any],
) -> None:
    """Append one event when both a trace and a run id are wired.

    A caller without a trace still runs; it just writes no events. That is the
    same rule the phase-1 supervisor follows, so a tool can be used from a
    script that keeps no ledger.
    """
    if trace is None or run_id is None:
        return
    trace.append(run_id, kind, payload)


@runtime_checkable
class Permissions(Protocol):
    """The seam phase 7 drives from the UI: may this tool run with these args?

    ``payload`` is the raw, unvalidated payload. A policy that needs typed
    arguments can validate them itself; the default policy looks only at the
    effect class.
    """

    def allow(self, tool: Tool, payload: Mapping[str, Any]) -> bool: ...


@dataclass(frozen=True)
class DefaultPermissions:
    """Effect classes that are allowed. Only ``read`` is allowed by default."""

    allowed_effects: frozenset[ToolEffect] = frozenset({"read"})

    def allow(self, tool: Tool, payload: Mapping[str, Any]) -> bool:
        return tool.effect in self.allowed_effects


@dataclass(frozen=True)
class Tool:
    """One callable a run may invoke, with the contract around it.

    ``input_model`` is what the payload is validated against; ``fn`` receives
    one keyword argument per field of that model. ``timeout_s`` bounds the
    call, and ``effect`` is what the permissions policy decides on.
    """

    name: str
    fn: ToolCallable
    description: str
    input_model: type[BaseModel]
    effect: ToolEffect = "read"
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("a tool needs a non-empty name")
        if self.effect not in EFFECTS:
            raise ValueError(f"effect must be one of {EFFECTS}, got {self.effect!r}")
        if not self.timeout_s > 0:
            raise ValueError(f"timeout_s must be positive, got {self.timeout_s!r}")
        if not (isinstance(self.input_model, type) and issubclass(self.input_model, BaseModel)):
            raise ValueError(
                f"input_model must be a pydantic BaseModel subclass, got {self.input_model!r}"
            )
        if self.input_model.model_config.get("extra") != "forbid":
            raise ValueError(
                f"{self.name}: input_model {self.input_model.__name__} must set "
                "model_config = ConfigDict(extra='forbid'); a misspelled field has to "
                "fail instead of being silently dropped"
            )
        if not callable(self.fn):
            raise ValueError(f"fn must be callable, got {type(self.fn).__name__}")


class Registry:
    """A named set of tools and the policy that gates them."""

    def __init__(self, *, permissions: Permissions | None = None) -> None:
        self._tools: dict[str, Tool] = {}
        self._permissions: Permissions = permissions or DefaultPermissions()

    def register(self, tool: Tool) -> Tool:
        """Add a tool. Registering the same name twice is a programming error."""
        if tool.name in self._tools:
            raise ValueError(f"tool {tool.name!r} is already registered")
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Tool:
        tool = self._tools.get(name)
        if tool is None:
            raise UnknownToolError(name)
        return tool

    def names(self) -> tuple[str, ...]:
        """Registered names, in registration order."""
        return tuple(self._tools)

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._tools

    def call(
        self,
        name: str,
        payload: Mapping[str, Any] | BaseModel,
        *,
        trace: TraceSink | None = None,
        run_id: str | None = None,
        permissions: Permissions | None = None,
    ) -> Any:
        """Validate, authorise, run and time one tool call.

        Returns whatever the tool returned. Raises :class:`ToolError` for every
        failure, with ``kind`` saying which stage failed.
        """
        tool = self.get(name)
        policy = permissions if permissions is not None else self._permissions
        if not policy.allow(tool, payload if isinstance(payload, Mapping) else {}):
            explain = getattr(policy, "deny_reason", None)
            reason: str | None = None
            if callable(explain):
                explained = explain(tool, payload if isinstance(payload, Mapping) else {})
                reason = str(explained) if explained else None
            raise ToolDeniedError(tool.name, tool.effect, reason=reason)
        args = self._validated(tool, payload)
        emit_event(
            trace,
            run_id,
            "tool.call",
            {
                "tool": tool.name,
                "effect": tool.effect,
                "args_digest": _args_digest(args),
            },
        )
        started = time.perf_counter()
        try:
            value = _run_with_timeout(tool, args)
        except ToolError:
            emit_event(
                trace,
                run_id,
                "tool.result",
                {
                    "tool": tool.name,
                    "ok": False,
                    "duration_ms": _elapsed_ms(started),
                    "bytes": 0,
                },
            )
            raise
        except Exception as exc:
            emit_event(
                trace,
                run_id,
                "tool.result",
                {
                    "tool": tool.name,
                    "ok": False,
                    "duration_ms": _elapsed_ms(started),
                    "bytes": 0,
                },
            )
            raise ToolFailedError(tool.name, exc) from exc
        emit_event(
            trace,
            run_id,
            "tool.result",
            {
                "tool": tool.name,
                "ok": True,
                "duration_ms": _elapsed_ms(started),
                "bytes": _result_bytes(value),
            },
        )
        return value

    @staticmethod
    def _validated(tool: Tool, payload: Mapping[str, Any] | BaseModel) -> BaseModel:
        try:
            return tool.input_model.model_validate(payload)
        except ValidationError as exc:
            raise ToolInputError(tool.name, _describe_validation_error(exc)) from exc


def _describe_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors()[:3]:
        location = ".".join(str(item) for item in error["loc"]) or "payload"
        parts.append(f"{location}: {error['msg']}")
    return "; ".join(parts)


def _args_digest(args: BaseModel) -> str:
    """Fingerprint the arguments without writing them down.

    ``model_dump(mode="json")`` makes the payload canonicalisable, so the same
    call from two runs produces the same digest and the trace never holds the
    values themselves.
    """
    canonical = json.dumps(
        args.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return digest(canonical)


def _result_bytes(value: Any) -> int:
    """The size of the result as it would be serialised, for the trace."""
    if isinstance(value, BaseModel):
        return len(value.model_dump_json().encode("utf-8"))
    if isinstance(value, (bytes, bytearray)):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    try:
        rendered = json.dumps(value, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        return len(repr(value).encode("utf-8"))
    return len(rendered.encode("utf-8"))


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


async def _resolve(awaitable: Awaitable[Any]) -> Any:
    return await awaitable


def _invoke(fn: ToolCallable, args: BaseModel) -> Any:
    kwargs = args.model_dump()
    if inspect.iscoroutinefunction(fn):
        return asyncio.run(_resolve(fn(**kwargs)))
    result = fn(**kwargs)
    if inspect.isawaitable(result):
        return asyncio.run(_resolve(result))
    return result


def _run_with_timeout(tool: Tool, args: BaseModel) -> Any:
    """Run the callable in a worker thread and abandon it at the deadline.

    A sync callable cannot be interrupted portably, and a coroutine on another
    thread's loop cannot be cancelled from here, so a timeout means the caller
    stops waiting. The thread is a daemon: it cannot keep the process alive.
    """
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = _invoke(tool.fn, args)
        except BaseException as exc:  # re-raised on the caller's thread below
            box["error"] = exc

    thread = threading.Thread(target=target, name=f"mas-tool-{tool.name}", daemon=True)
    thread.start()
    thread.join(tool.timeout_s)
    if thread.is_alive():
        raise ToolTimeoutError(tool.name, tool.timeout_s)
    error = box.get("error")
    if isinstance(error, BaseException):
        raise error
    return box.get("value")
