"""A real provider that injects the failures the gateway actually produces.

``FaultyProvider`` wraps another :class:`~mas.providers.types.Provider` and
serves either its answer or a scripted fault. Nothing is mocked: tests and
evals call ``complete`` exactly as production code will, and every served call
lands in :attr:`FaultyProvider.calls` so a test can assert what was attempted.

Two plan modes:

* :class:`SequencePlan` — a deterministic list, one entry per call. ``"ok"`` or
  ``None`` serves the wrapped provider's answer.
* :class:`ProbabilisticPlan` — an explicit seed, a fault rate and a set of
  kinds, so a flaky provider is reproducible run to run.

Faults that are HTTP errors raise :class:`ProviderError`. Faults that the real
gateway produces as a 200 with unusable content (empty, reasoning-only, broken
or truncated JSON) return a :class:`Completion`, because that is what the
supervisor will actually have to detect and repair.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from mas.providers.types import (
    Completion,
    Messages,
    Provider,
    ProviderError,
    ProviderErrorKind,
    ResponseSchema,
)

FaultKind = Literal[
    "rate_limit",
    "timeout",
    "empty",
    "reasoning_only",
    "malformed_json",
    "truncated_json",
    "server_error",
    "auth",
    "not_found",
    "context_overflow",
    "slow",
]

FAULT_KINDS: Final[tuple[FaultKind, ...]] = (
    "rate_limit",
    "timeout",
    "empty",
    "reasoning_only",
    "malformed_json",
    "truncated_json",
    "server_error",
    "auth",
    "not_found",
    "context_overflow",
    "slow",
)

DEFAULT_MALFORMED_JSON: Final = '{"answer": "value", "claims": [}'
DEFAULT_TRUNCATED_JSON: Final = '{"answer": "value", "claims": ['
DEFAULT_REASONING: Final = (
    "The caller wants a JSON answer. I should plan the fields, check the schema, "
    "and then emit the object."
)


class Fault(BaseModel):
    """One scripted failure. Only ``kind`` is required; the rest override defaults."""

    model_config = ConfigDict(frozen=True)

    kind: FaultKind
    retry_after_s: float | None = None
    delay_ms: int | None = None
    message: str | None = None
    body: str | None = None
    reasoning: str | None = None


@runtime_checkable
class FaultPlan(Protocol):
    """What a plan must provide. Both built-in plans are deterministic."""

    def fault_for(self, call_index: int) -> Fault | None: ...

    def reset(self) -> None: ...


class SequencePlan:
    """Serve ``steps[call_index - 1]``; once exhausted, behave normally."""

    def __init__(self, steps: Sequence[Fault | str | None] = ()) -> None:
        self._steps: list[Fault | None] = [_coerce_fault(step) for step in steps]

    @property
    def steps(self) -> tuple[Fault | None, ...]:
        return tuple(self._steps)

    def fault_for(self, call_index: int) -> Fault | None:
        index = call_index - 1
        if 0 <= index < len(self._steps):
            return self._steps[index]
        return None

    def reset(self) -> None:
        return


class ProbabilisticPlan:
    """Fault with probability ``rate``, choosing uniformly from ``kinds``.

    Same seed and same call order means the same faults, every run.
    """

    def __init__(
        self,
        kinds: Sequence[FaultKind] = ("rate_limit", "timeout", "empty"),
        *,
        rate: float = 0.3,
        seed: int,
    ) -> None:
        if not 0.0 <= rate <= 1.0:
            raise ValueError("rate must be between 0 and 1")
        if not kinds:
            raise ValueError("kinds must not be empty")
        for kind in kinds:
            if kind not in FAULT_KINDS:
                raise ValueError(f"unknown fault kind: {kind!r}")
        self._kinds = tuple(kinds)
        self._rate = rate
        self._seed = seed
        self._rng = random.Random(seed)

    def fault_for(self, call_index: int) -> Fault | None:
        if self._rng.random() >= self._rate:
            return None
        return Fault(kind=self._rng.choice(self._kinds))

    def reset(self) -> None:
        self._rng = random.Random(self._seed)


def _coerce_fault(value: Fault | str | None) -> Fault | None:
    if value is None or value == "ok":
        return None
    if isinstance(value, Fault):
        return value
    if value not in FAULT_KINDS:
        raise ValueError(f"unknown fault kind: {value!r}")
    return Fault(kind=value)


class StubProvider:
    """A deterministic provider with no network and no model.

    ``FaultyProvider`` falls back to it, which keeps ``FaultyProvider()``
    usable in a test or an eval with no fixture at all.
    """

    name = "stub"

    def __init__(self, text: str = "stub completion") -> None:
        self.text = text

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
        prompt_chars = sum(len(str(message.get("content", ""))) for message in messages)
        return Completion(
            text=self.text,
            model=model,
            prompt_tokens=_estimate_tokens(prompt_chars),
            completion_tokens=_estimate_tokens(len(self.text)),
            finish_reason="stop",
            raw={"provider": "stub", "has_schema": response_schema is not None},
        )


class CallRecord(BaseModel):
    """What one ``complete`` call attempted and what came back."""

    index: int
    model: str
    fault: FaultKind | None = None
    outcome: Literal["pending", "ok", "error"] = "pending"
    error_kind: ProviderErrorKind | None = None
    status: int | None = None
    retry_after_s: float | None = None
    text: str | None = None
    reasoning: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_ms: int = 0
    has_schema: bool = False
    messages: list[dict[str, Any]] = Field(default_factory=list)


@dataclass(frozen=True)
class _ErrorSpec:
    kind: ProviderErrorKind
    status: int | None
    message: str


_ERROR_SPECS: Final[dict[str, _ErrorSpec]] = {
    "rate_limit": _ErrorSpec("rate_limit", 429, "429 Too Many Requests"),
    "timeout": _ErrorSpec("timeout", None, "request timed out"),
    "server_error": _ErrorSpec("server_error", 500, "500 Internal Server Error"),
    "auth": _ErrorSpec("auth", 401, "401 Unauthorized: invalid API key"),
    "not_found": _ErrorSpec("auth", 404, "404 Not Found: the model does not exist"),
    "context_overflow": _ErrorSpec(
        "context_overflow",
        400,
        "This model's maximum context length is 8192 tokens, however you "
        "requested 9000 tokens. Please reduce the length of the messages.",
    ),
}


def _estimate_tokens(chars: int) -> int:
    return max(1, chars // 4)


@dataclass(frozen=True)
class _Request:
    messages: Messages
    model: str
    response_schema: ResponseSchema | None
    max_tokens: int | None
    temperature: float | None
    timeout_s: float | None

    def call_inner(self, inner: Provider) -> Completion:
        return inner.complete(
            self.messages,
            model=self.model,
            response_schema=self.response_schema,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            timeout_s=self.timeout_s,
        )

    def prompt_tokens(self) -> int:
        chars = sum(len(str(message.get("content", ""))) for message in self.messages)
        return _estimate_tokens(chars)


class FaultyProvider:
    """A provider that serves a scripted fault instead of the model's answer."""

    def __init__(
        self,
        inner: Provider | None = None,
        plan: FaultPlan | Sequence[Fault | str | None] | None = None,
        *,
        name: str = "faulty",
    ) -> None:
        self.name = name
        self.inner: Provider = inner if inner is not None else StubProvider()
        self.plan: FaultPlan = _coerce_plan(plan)
        self.calls: list[CallRecord] = []
        self._mutex = threading.Lock()
        self._next_index = 1

    def reset(self) -> None:
        """Forget recorded calls and restart the plan from its first step."""
        with self._mutex:
            self.calls.clear()
            self._next_index = 1
        self.plan.reset()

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
        request = _Request(
            messages=messages,
            model=model,
            response_schema=response_schema,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_s=timeout_s,
        )
        with self._mutex:
            index = self._next_index
            self._next_index += 1
            fault = self.plan.fault_for(index)
            record = CallRecord(
                index=index,
                model=model,
                fault=fault.kind if fault is not None else None,
                has_schema=response_schema is not None,
                messages=[dict(message) for message in messages],
            )
            self.calls.append(record)
        started = time.perf_counter()
        try:
            completion = self._serve(fault, request)
        except ProviderError as exc:
            record.outcome = "error"
            record.error_kind = exc.kind
            record.status = exc.status
            record.retry_after_s = exc.retry_after_s
            record.elapsed_ms = _elapsed_ms(started)
            raise
        record.outcome = "ok"
        record.text = completion.text
        record.reasoning = completion.reasoning
        record.prompt_tokens = completion.prompt_tokens
        record.completion_tokens = completion.completion_tokens
        record.elapsed_ms = _elapsed_ms(started)
        return completion

    def _serve(self, fault: Fault | None, request: _Request) -> Completion:
        if fault is None:
            return request.call_inner(self.inner)
        kind = fault.kind
        if kind == "slow":
            return self._serve_slow(fault, request)
        if kind in _ERROR_SPECS:
            spec = _ERROR_SPECS[kind]
            raise ProviderError(
                spec.kind,
                fault.message or spec.message,
                retry_after_s=fault.retry_after_s if kind == "rate_limit" else None,
                status=spec.status,
                raw={"fault": kind},
            )
        if kind == "empty":
            return self._content_completion(fault.body if fault.body is not None else "", fault, request)
        if kind == "reasoning_only":
            return Completion(
                text=None,
                model=request.model,
                prompt_tokens=request.prompt_tokens(),
                completion_tokens=0,
                finish_reason="stop",
                reasoning=fault.reasoning or DEFAULT_REASONING,
                raw={"fault": kind},
            )
        default = (
            DEFAULT_MALFORMED_JSON if kind == "malformed_json" else DEFAULT_TRUNCATED_JSON
        )
        return self._content_completion(
            fault.body if fault.body is not None else default, fault, request
        )

    def _serve_slow(self, fault: Fault, request: _Request) -> Completion:
        delay_s = (fault.delay_ms if fault.delay_ms is not None else 100) / 1000.0
        if request.timeout_s is not None and delay_s > request.timeout_s:
            time.sleep(request.timeout_s)
            raise ProviderError(
                "timeout",
                f"provider did not answer within timeout_s={request.timeout_s}",
                raw={"fault": fault.kind, "delay_ms": fault.delay_ms},
            )
        time.sleep(delay_s)
        return request.call_inner(self.inner)

    def _content_completion(self, body: str, fault: Fault, request: _Request) -> Completion:
        return Completion(
            text=body,
            model=request.model,
            prompt_tokens=request.prompt_tokens(),
            completion_tokens=_estimate_tokens(len(body)),
            finish_reason="stop",
            raw={"fault": fault.kind},
        )


def _coerce_plan(
    plan: FaultPlan | Sequence[Fault | str | None] | None,
) -> FaultPlan:
    if plan is None:
        return SequencePlan(())
    if isinstance(plan, FaultPlan):
        return plan
    if isinstance(plan, str) or not isinstance(plan, Sequence):
        raise TypeError(
            "plan must be a FaultPlan or a sequence of Fault/kind strings, "
            f"got {type(plan).__name__}"
        )
    return SequencePlan(plan)


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))

