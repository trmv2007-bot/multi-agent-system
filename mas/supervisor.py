"""The supervisor: every model call, with a deadline, a retry policy and a floor.

A caller asks for a role and gets an answer or a typed failure. In between, the
supervisor decides which link answers, how many attempts one link gets, when to
fall back, when to repair and when to give up. It is the only place in v2 that
sleeps, retries or gives up.

The rules, in one place:

* **One deadline for the whole run.** :class:`RunBudget` carries a wall clock
  and an attempt budget shared by every call, retry, fallback link and repair.
  ``remaining_s()`` is the only clock the retry policy reads; no sleep and no
  request timeout may outlast it.
* **A later phase can hold part of the clock.** :meth:`RunBudget.hold` takes a
  slice out of reach of the calls running now, so a phase that has not started
  yet is not starved by a slow one before it. ``remaining_s()`` reports what the
  running calls may spend; ``gross_remaining_s()`` is the run's own clock, and
  :meth:`RunBudget.release_hold` gives the slice back when its phase starts. The
  hold is the only reason the two differ.
* **Transient faults retry the same link.** ``rate_limit``, ``timeout``,
  ``network`` and ``server_error`` back off 0.5 s doubling with 0-25 % jitter,
  capped at the provider's ``Retry-After`` and at what is left of the deadline.
* **Terminal faults move on.** ``auth`` and ``context_overflow`` are called
  once per link, then the next link is tried.
* **Quality faults are repaired once.** ``empty``, ``reasoning_only``,
  ``invalid_json`` and ``truncated`` are not availability problems: the
  supervisor spends one call on the ``repair`` role (local first) with the
  original prompt, the parse error and the schema. If that fails, the link is
  exhausted and the chain falls back; if the last link fails, the call fails.
* **The breaker counts only availability.** Three consecutive transient
  failures open a ``(provider, model)`` link for a cooldown; one half-open probe
  closes it again. Bad JSON never trips it.
* **A failure is never an answer.** No placeholder, no empty string, no partial
  answer: :class:`SupervisorError` carries the role, the attempts made, the last
  kind and the links tried.
* **A response is replayable.** Every ``model.response`` carries the SHA-256 of
  the reply text (stored once under ``<trace_dir>/objects/``) and of the prompt
  that produced it, so a later replay can hand the same answer to the same call
  instead of rolling the dice again.

Callers get a run budget from ``settings.budgets.to_budget()`` (one per run,
passed to every call) and a supervisor from :func:`supervisor_for`, optionally
bound to a trace run.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas import blobs
from mas.json_mode import ParseFailure, load_json, render_schema_instruction
from mas.providers.types import (
    TRANSIENT_ERROR_KINDS,
    Completion,
    Messages,
    Provider,
    ProviderError,
    ResponseSchema,
)
from mas.settings import BudgetSettings, RoleLink, Settings
from mas.trace import TraceStore

Role = Literal["research", "analyze", "write", "validate", "repair", "classify"]
ROLES: Final[tuple[Role, ...]] = (
    "research",
    "analyze",
    "write",
    "validate",
    "repair",
    "classify",
)
REPAIR_ROLE: Final = "repair"

_MIN_ATTEMPT_S: Final = 0.05
_EXCERPT_CHARS: Final = 1200
_TRUNCATED_FINISH_REASONS: Final[frozenset[str]] = frozenset({"length", "max_tokens"})


class LinkRecord(BaseModel):
    """One link of one role's chain, as this run experienced it.

    A link that answered on its first attempt is recorded with an empty
    ``kind``. A link that failed and fell back keeps the kind it failed with.
    A link whose circuit was open before the call was made is ``skipped`` with
    zero attempts and the kind the breaker last saw; that distinction is the
    one the Q4 audit needed and could not see: a chain reduced to one link
    looked exactly like a chain that was never configured with two.
    """

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    kind: str = ""
    attempts: int = Field(default=0, ge=0)
    retried: bool = False
    skipped: bool = False
    served: bool = False
    reason: str = ""

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"

    def line(self) -> str:
        """One line a person can read without the trace."""
        if self.skipped:
            return f"{self.label} skipped (circuit open; last {self.kind or 'unknown'})"
        if self.served:
            if self.kind:
                return f"{self.label} answered on attempt {self.attempts} after {self.kind}"
            return f"{self.label} answered"
        if self.attempts == 0:
            return f"{self.label} not attempted ({self.kind or 'unknown'})"
        retried = ", retried" if self.retried else ""
        return f"{self.label} failed {self.attempts} attempt(s) ({self.kind or 'unknown'}){retried}"


class CallRecord(BaseModel):
    """One model call that did not go cleanly, with every link it touched."""

    model_config = ConfigDict(extra="forbid")

    role: str
    outcome: Literal["ok", "repaired", "failed"]
    attempts: int = Field(default=0, ge=0)
    last_kind: str = ""
    links: list[LinkRecord] = Field(default_factory=list)

    def line(self) -> str:
        detail = (
            "; ".join(link.line() for link in self.links) if self.links else "no link was tried"
        )
        tail = {
            "failed": " — no link answered",
            "repaired": " — repaired",
            "ok": "",
        }[self.outcome]
        return f"{self.role}: {detail}{tail}"


def model_account_lines(records: Sequence[CallRecord]) -> list[str]:
    """The account as one line per distinct call, identical calls counted once.

    Seven concurrent validations that all failed on the same two links are one
    fact about the run, not seven: print it once with the count.
    """
    groups: dict[str, tuple[CallRecord, int]] = {}
    for record in records:
        key = record.model_dump_json()
        existing = groups.get(key)
        groups[key] = (record, (existing[1] + 1) if existing else 1)
    lines: list[str] = []
    for record, count in groups.values():
        line = record.line()
        if count > 1:
            line += f" (x{count})"
        lines.append(line)
    return lines


class BudgetExhausted(Exception):
    """The shared attempt budget is gone."""


class SupervisorError(Exception):
    """Every link in the role's chain failed, or the deadline ran out.

    This is the only failure type a caller has to handle. It never wraps a
    partial answer: if a supervisor call raises, no answer exists.
    """

    def __init__(  # noqa: PLR0913 - one constructor for every part of the account
        self,
        role: str,
        *,
        attempts: int,
        last_kind: str,
        links_tried: Sequence[str],
        links: Sequence[LinkRecord] | None = None,
        reason: str = "",
    ) -> None:
        self.links = list(links or [])
        account = "; ".join(link.line() for link in self.links)
        if account:
            head = f"role {role!r} exhausted after {attempts} attempt(s): {account}"
        else:
            head = (
                f"role {role!r} exhausted after {attempts} attempt(s) on "
                f"{', '.join(links_tried) or 'no link'}"
            )
        detail = f"; last kind {last_kind}" if last_kind else ""
        if reason:
            detail += f": {reason}"
        super().__init__(f"{head}{detail}")
        self.role = role
        self.attempts = attempts
        self.last_kind = last_kind
        self.links_tried = list(links_tried)
        self.reason = reason

    def __repr__(self) -> str:
        return (
            f"SupervisorError(role={self.role!r}, attempts={self.attempts}, "
            f"last_kind={self.last_kind!r})"
        )


@dataclass
class RunBudget:
    """The wall clock and attempt budget one run shares across every call."""

    deadline_s: float = 600.0
    attempt_timeout_s: float = 90.0
    max_attempts_per_link: int = 3
    max_attempts_per_run: int = 24
    backoff_base_s: float = 0.5
    backoff_jitter: float = 0.25
    clock: Callable[[], float] = time.monotonic
    # Set by the runtime when a run is cancelled: the supervisor asks before it
    # spends an attempt or waits out a backoff, so a cancel is not queued behind
    # a retry storm. A node already inside a provider call finishes that call.
    stop_check: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    started_at: float = field(init=False)
    attempts_used: int = field(default=0, init=False)
    held_s: float = field(default=0.0, init=False)
    """Seconds the running calls may not spend, held for a later phase."""
    hold_taken_at: float = field(default=0.0, init=False)
    """The clock reading when the hold was taken, or 0 when none is held."""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.started_at = self.clock()

    @classmethod
    def from_settings(cls, settings: BudgetSettings) -> RunBudget:
        return cls(
            deadline_s=settings.run_deadline_s,
            attempt_timeout_s=settings.attempt_timeout_s,
            max_attempts_per_link=settings.max_attempts_per_link,
            max_attempts_per_run=settings.max_attempts_per_run,
            backoff_base_s=settings.backoff_base_s,
            backoff_jitter=settings.backoff_jitter,
        )

    # -- clock -------------------------------------------------------------

    def gross_remaining_s(self) -> float:
        """Seconds left on the run's own clock, before any hold."""
        return max(0.0, self.started_at + self.deadline_s - self.clock())

    def remaining_s(self) -> float:
        """Seconds the calls running now may spend. The single source of truth.

        This is the run's clock less any slice held for a later phase. Every
        retry, backoff and attempt timeout reads it, so a call that is running
        cannot start or wait into the held slice. The held phase reads
        :meth:`gross_remaining_s` once the hold is released.
        """
        return max(0.0, self.gross_remaining_s() - self.held_s)

    def hold(self, seconds: float) -> float:
        """Take up to ``seconds`` of the remaining clock out of reach.

        Returns what was actually held: zero when the clock is already spent,
        otherwise the request clamped to what is left. A second hold replaces
        the first rather than adding to it; the runtime takes it once per run.
        """
        gross = self.gross_remaining_s()
        with self._lock:
            self.held_s = max(0.0, min(seconds, gross))
            self.hold_taken_at = self.clock() if self.held_s else 0.0
            return self.held_s

    def release_hold(self) -> float:
        """Give the held seconds back to the run; returns what was held."""
        with self._lock:
            held = self.held_s
            self.held_s = 0.0
            self.hold_taken_at = 0.0
            return held

    def expired(self) -> bool:
        return self.remaining_s() <= _MIN_ATTEMPT_S

    def elapsed_s(self) -> float:
        return max(0.0, self.clock() - self.started_at)

    def stopped(self) -> bool:
        """True when the owning run was cancelled and no new attempt should start."""
        return bool(self.stop_check is not None and self.stop_check())

    # -- attempts ----------------------------------------------------------

    def attempts_left(self) -> int:
        with self._lock:
            return max(0, self.max_attempts_per_run - self.attempts_used)

    def take_attempt(self) -> None:
        with self._lock:
            if self.attempts_used >= self.max_attempts_per_run:
                raise BudgetExhausted(f"run attempt budget of {self.max_attempts_per_run} is spent")
            self.attempts_used += 1

    # -- waiting -----------------------------------------------------------

    def next_timeout_s(self) -> float:
        """The timeout for one attempt: never longer than the deadline."""
        return max(0.0, min(self.attempt_timeout_s, self.remaining_s()))

    def backoff_s(
        self,
        attempt: int,
        retry_after_s: float | None,
        rng: random.Random | None = None,
    ) -> float:
        """0.5 s doubling with 0-25 % jitter, capped by Retry-After and the deadline."""
        source = rng if rng is not None else random
        base: float = self.backoff_base_s * float(2 ** max(0, attempt - 1))
        draw: float = float(source.random())
        jitter = 1.0 + (draw * self.backoff_jitter if self.backoff_jitter else 0.0)
        delay: float = base * jitter
        cap = self.remaining_s()
        if retry_after_s is not None:
            cap = min(cap, max(0.0, retry_after_s))
        return max(0.0, min(delay, cap))

    def sleep(self, seconds: float) -> float:
        """Sleep no longer than the deadline allows. Returns the time slept."""
        allowed = min(max(0.0, seconds), self.remaining_s())
        if self.stopped():
            return 0.0
        if allowed > 0:
            time.sleep(allowed)
        return allowed


@dataclass
class _Progress:
    """What the chain has done so far, so an exhaustion can be honest."""

    attempts: int = 0
    repairs: int = 0
    links_tried: list[str] = field(default_factory=list)
    links: list[LinkRecord] = field(default_factory=list)
    last_kind: str = "timeout"
    last_reason: str = "no attempt was made"


@dataclass(frozen=True)
class _Call:
    """Everything one supervisor call needs, so helpers stay narrow."""

    role: str
    messages: list[dict[str, Any]]
    schema: ResponseSchema | None
    max_tokens: int | None
    temperature: float | None
    budget: RunBudget
    allow_repair: bool
    started: float


@dataclass(frozen=True)
class _Classification:
    kind: str | None
    message: str = ""
    parsed: Any = None
    data: Any = None
    repairs: tuple[str, ...] = ()
    capacity: bool = False
    """A 200 that spent the output budget on reasoning instead of an answer.

    It is a capacity failure, not a repairable prose fault: asking another
    model to re-emit the same request is the next link's job, and a repair call
    on a model that just exhausted its output budget only spends the deadline.
    """


class SupervisorResult(BaseModel):
    """One supervisor call that produced an answer."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    role: str
    text: str
    provider: str
    model: str
    attempts: int = Field(ge=1)
    outcome: Literal["ok", "repaired"]
    latency_ms: int = Field(ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = None
    links_tried: list[str] = Field(default_factory=list)
    repair_attempts: int = Field(default=0, ge=0)
    deterministic_repairs: list[str] = Field(default_factory=list)
    finish_reason: str = "stop"
    reasoning: str | None = None
    data: Any = None
    parsed: Any = Field(default=None, exclude=True)


class LinkHealth(BaseModel):
    """The breaker and skip counters for one ``(provider, model)`` link."""

    provider: str
    model: str
    state: Literal["closed", "open", "half_open"]
    consecutive_failures: int
    opens: int
    skipped_open: int


class HealthReport(BaseModel):
    """``Supervisor.health()``: breaker states and what the supervisor has done."""

    links: list[LinkHealth] = Field(default_factory=list)
    calls: int = 0
    attempts: int = 0
    responses: int = 0
    retries: int = 0
    failures: int = 0
    repairs: int = 0
    skipped_open: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0


class _CircuitBreaker:
    """Three consecutive transient failures open it; one probe closes it."""

    def __init__(self, threshold: int, cooldown_s: float, clock: Callable[[], float]) -> None:
        self._threshold = threshold
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._probing = False
        self._opens = 0
        self._skipped = 0
        self.last_kind = "server_error"

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            if self._probing:
                self._skipped += 1
                return False
            if self._clock() - self._opened_at >= self._cooldown_s:
                self._probing = True
                return True
            self._skipped += 1
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._probing = False

    def record_failure(self, kind: str) -> None:
        with self._lock:
            self.last_kind = kind
            if self._probing:
                self._open()
                return
            self._failures += 1
            if self._failures >= self._threshold:
                self._open()

    def release(self) -> None:
        """A terminal failure says nothing about availability; free the probe."""
        with self._lock:
            self._probing = False

    def _open(self) -> None:
        self._opened_at = self._clock()
        self._probing = False
        self._failures = self._threshold
        self._opens += 1

    def snapshot(self) -> tuple[str, int, int, int]:
        with self._lock:
            if self._opened_at is None:
                state = "closed"
            elif self._probing or self._clock() - self._opened_at >= self._cooldown_s:
                state = "half_open"
            else:
                state = "open"
            return state, self._failures, self._opens, self._skipped


class _Metrics:
    """Process-wide counters for :meth:`Supervisor.health`."""

    calls: int
    attempts: int
    responses: int
    retries: int
    failures: int
    repairs: int
    skipped_open: int
    prompt_tokens: int
    completion_tokens: int

    _FIELDS: Final = (
        "calls",
        "attempts",
        "responses",
        "retries",
        "failures",
        "repairs",
        "skipped_open",
        "prompt_tokens",
        "completion_tokens",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        for name in self._FIELDS:
            setattr(self, name, 0)
        self.cost_usd = 0.0

    def bump(self, name: str, amount: int = 1) -> None:
        with self._lock:
            setattr(self, name, int(getattr(self, name)) + amount)

    def tokens(self, prompt: int, completion: int, cost: float | None) -> None:
        with self._lock:
            self.prompt_tokens += prompt
            self.completion_tokens += completion
            if cost is not None:
                self.cost_usd += cost

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {name: int(getattr(self, name)) for name in self._FIELDS} | {
                "cost_usd": self.cost_usd
            }


@dataclass
class _Answer:
    completion: Completion
    text: str
    link: RoleLink
    model: str
    attempts: int
    outcome: Literal["ok", "repaired"]
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float | None
    links_tried: list[str]
    repair_attempts: int = 0
    deterministic_repairs: tuple[str, ...] = ()
    data: Any = None
    parsed: Any = None


class _ChainExhausted(Exception):
    """Internal: stop the chain now, with an honest kind if there is one."""

    def __init__(self, reason: str, *, kind: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.kind = kind


class Supervisor:
    """One entry point for every model call in a run."""

    def __init__(  # noqa: PLR0913 - the wiring is deliberately explicit
        self,
        settings: Settings,
        *,
        providers: Mapping[str, Provider] | None = None,
        trace: TraceStore | None = None,
        run_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self._settings = settings
        self._providers: dict[str, Provider] = dict(providers or {})
        self._owned: set[str] = set()
        self._providers_lock = threading.Lock()
        self._trace = trace
        self._run_id = run_id
        self._clock = clock
        self._rng = rng if rng is not None else random.Random()
        self._breakers: dict[tuple[str, str], _CircuitBreaker] = {}
        self._breakers_lock = threading.Lock()
        self._semaphores: dict[str, threading.BoundedSemaphore] = {}
        self._semaphores_lock = threading.Lock()
        self._metrics = _Metrics()
        self._calls: list[CallRecord] = []
        self._calls_lock = threading.Lock()

    # -- public API --------------------------------------------------------

    def new_budget(self) -> RunBudget:
        """A fresh budget for one call. Share one across a run instead."""
        return RunBudget.from_settings(self._settings.budgets)

    def call(  # noqa: PLR0913 - the call surface is deliberately explicit
        self,
        role: str,
        messages: Messages,
        *,
        schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: RunBudget | None = None,
    ) -> SupervisorResult:
        """Answer ``messages`` as ``role``, or raise :class:`SupervisorError`."""
        self._settings.role_chain(role)  # a typo fails before an attempt is spent
        call = _Call(
            role=role,
            messages=[dict(message) for message in messages],
            schema=schema,
            max_tokens=max_tokens,
            temperature=temperature,
            budget=budget if budget is not None else self.new_budget(),
            allow_repair=True,
            started=self._clock(),
        )
        progress = _Progress()
        try:
            answer = self._run_chain(call, progress=progress)
        except SupervisorError as exc:
            self._record_call(role, "failed", progress, last_kind=exc.last_kind)
            raise
        else:
            self._record_call(
                role,
                answer.outcome,
                progress,
                last_kind=progress.last_kind if any(link.kind for link in progress.links) else "",
            )
        finally:
            self._metrics.bump("calls")
        return SupervisorResult(
            role=role,
            text=answer.text,
            provider=answer.link.provider,
            model=answer.model,
            attempts=answer.attempts,
            outcome=answer.outcome,
            latency_ms=answer.latency_ms,
            prompt_tokens=answer.prompt_tokens,
            completion_tokens=answer.completion_tokens,
            cost_usd=answer.cost_usd,
            links_tried=answer.links_tried,
            repair_attempts=answer.repair_attempts,
            deterministic_repairs=list(answer.deterministic_repairs),
            finish_reason=answer.completion.finish_reason,
            reasoning=answer.completion.reasoning,
            data=answer.data,
            parsed=answer.parsed,
        )

    def health(self) -> HealthReport:
        """Breaker states and counters, safe to log or render."""
        links: list[LinkHealth] = []
        for (provider, model), breaker in sorted(self._breakers.items()):
            state, failures, opens, skipped = breaker.snapshot()
            links.append(
                LinkHealth(
                    provider=provider,
                    model=model,
                    state=state,  # type: ignore[arg-type]
                    consecutive_failures=failures,
                    opens=opens,
                    skipped_open=skipped,
                )
            )
        return HealthReport(links=links, **self._metrics.snapshot())

    def call_records(self) -> list[CallRecord]:
        """Every call that did not go cleanly, in the order it happened.

        A call whose first link answered first time is not a fact the run needs
        to carry; a retry, a skip, a fallback and an exhaustion are. The runtime
        copies this onto the run state so the summary, the finish note and the
        terminal trace event all say the same thing.
        """
        with self._calls_lock:
            return [record.model_copy(deep=True) for record in self._calls]

    def _record_call(
        self,
        role: str,
        outcome: Literal["ok", "repaired", "failed"],
        progress: _Progress,
        *,
        last_kind: str = "",
    ) -> None:
        interesting = outcome == "failed" or any(
            link.kind or link.skipped or not link.served for link in progress.links
        )
        if not interesting:
            return
        record = CallRecord(
            role=role,
            outcome=outcome,
            attempts=progress.attempts,
            last_kind=last_kind,
            links=[link.model_copy() for link in progress.links],
        )
        with self._calls_lock:
            self._calls.append(record)

    def close(self) -> None:
        """Close the providers this supervisor built for itself."""
        with self._providers_lock:
            for name in list(self._owned):
                provider = self._providers.pop(name, None)
                closer = getattr(provider, "close", None)
                if callable(closer):
                    closer()
            self._owned.clear()

    def __enter__(self) -> Supervisor:  # noqa: PYI034 - Self is Python 3.11+
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- the chain ---------------------------------------------------------

    def _run_chain(self, call: _Call, *, progress: _Progress | None = None) -> _Answer:
        chain = self._settings.role_chain(call.role)
        state = progress if progress is not None else _Progress()
        for index, link in enumerate(chain):
            next_link = chain[index + 1] if index + 1 < len(chain) else None
            try:
                answer = self._run_link(
                    call,
                    link,
                    next_label=self._fallback_label(link, next_link),
                    progress=state,
                )
            except _ChainExhausted as exc:
                raise SupervisorError(
                    call.role,
                    attempts=state.attempts,
                    last_kind=exc.kind or state.last_kind,
                    links_tried=state.links_tried,
                    links=state.links,
                    reason=exc.reason,
                ) from None
            if answer is not None:
                answer.latency_ms = _elapsed_ms(call.started, self._clock)
                answer.attempts = state.attempts
                answer.links_tried = list(dict.fromkeys([*state.links_tried, *answer.links_tried]))
                return answer
        raise SupervisorError(
            call.role,
            attempts=state.attempts,
            last_kind=state.last_kind,
            links_tried=state.links_tried,
            links=state.links,
            reason=state.last_reason,
        )

    def _run_link(  # noqa: PLR0915 - one branch per outcome the chain can produce
        self,
        call: _Call,
        link: RoleLink,
        *,
        next_label: str | None,
        progress: _Progress,
    ) -> _Answer | None:
        model = self._settings.model_for(link)
        breaker = self._breaker_for(link.provider, model)
        record = LinkRecord(provider=link.provider, model=model)
        progress.links.append(record)
        if not breaker.allow():
            self._metrics.bump("skipped_open")
            record.skipped = True
            record.kind = breaker.last_kind
            record.reason = f"circuit open for {record.label}"
            self._emit_skip(
                call,
                link,
                model,
                kind=record.kind,
                reason=record.reason,
                next_provider=next_label,
            )
            progress.last_kind = breaker.last_kind
            progress.last_reason = record.reason
            return None
        progress.links_tried.append(record.label)
        for attempt in range(1, call.budget.max_attempts_per_link + 1):
            call_started = self._clock()
            try:
                completion = self._attempt(call, link, model, attempt=attempt, progress=progress)
            except _ChainExhausted as exc:
                record.kind = exc.kind or "timeout"
                record.reason = exc.reason
                raise
            except ProviderError as exc:
                record.kind = exc.kind
                record.attempts = attempt
                record.retried = attempt > 1
                record.reason = exc.message
                retry_in = self._after_failure(
                    call,
                    link,
                    model,
                    attempt=attempt,
                    error=exc,
                    next_provider=next_label,
                    breaker=breaker,
                    progress=progress,
                )
                if retry_in is None:
                    return None
                call.budget.sleep(retry_in)
                continue
            latency_ms = _elapsed_ms(call_started, self._clock)
            record.attempts = attempt
            record.retried = attempt > 1
            breaker.record_success()
            classification = self._classify(completion, call.schema)
            if classification.kind is None:
                record.served = True
                return self._accept(
                    call,
                    link,
                    model,
                    attempt=attempt,
                    completion=completion,
                    classification=classification,
                    latency_ms=latency_ms,
                )
            record.kind = classification.kind
            record.reason = classification.message
            repaired = None
            if not classification.capacity and call.allow_repair and progress.repairs == 0:
                repaired = self._repair(
                    call, classification=classification, completion=completion, progress=progress
                )
            if repaired is not None:
                self._emit_repaired_response(
                    call,
                    link,
                    model,
                    attempt=attempt,
                    completion=completion,
                    latency_ms=latency_ms,
                )
                repaired.repair_attempts = 1
                repaired.outcome = "repaired"
                repaired.prompt_tokens += completion.prompt_tokens
                repaired.completion_tokens += completion.completion_tokens
                repaired.cost_usd = _add_cost(
                    repaired.cost_usd, self._cost(link.provider, completion)
                )
                return repaired
            self._emit_failure(
                call,
                link,
                model,
                kind=classification.kind,
                attempts=attempt,
                next_provider=next_label,
            )
            progress.last_kind = classification.kind
            progress.last_reason = classification.message
            return None
        return None

    # -- one attempt -------------------------------------------------------

    def _attempt(
        self,
        call: _Call,
        link: RoleLink,
        model: str,
        *,
        attempt: int,
        progress: _Progress,
    ) -> Completion:
        semaphore = self._semaphore_for(link.provider)
        remaining = call.budget.remaining_s()
        if remaining <= _MIN_ATTEMPT_S:
            raise _ChainExhausted("run deadline exhausted", kind="timeout")
        if not semaphore.acquire(timeout=remaining):
            raise _ChainExhausted(
                f"no {link.provider} slot inside the remaining deadline", kind="timeout"
            )
        try:
            remaining = call.budget.remaining_s()
            if remaining <= _MIN_ATTEMPT_S:
                raise _ChainExhausted("run deadline exhausted", kind="timeout")
            if call.budget.stopped():
                raise _ChainExhausted("the run was cancelled", kind="cancelled") from None
            try:
                call.budget.take_attempt()
            except BudgetExhausted as exc:
                raise _ChainExhausted(str(exc), kind=None) from None
            progress.attempts += 1
            self._metrics.bump("attempts")
            self._emit(
                "model.request",
                {
                    "role": call.role,
                    "provider": link.provider,
                    "model": model,
                    "attempt": attempt,
                    "prompt_tokens_est": _estimate_tokens(call.messages),
                },
            )
            timeout_s = max(_MIN_ATTEMPT_S, min(call.budget.next_timeout_s(), remaining))
            return self._provider(link.provider).complete(
                call.messages,
                model=model,
                response_schema=call.schema,
                max_tokens=call.max_tokens,
                temperature=call.temperature,
                timeout_s=timeout_s,
                role=call.role,
                attempt=attempt,
            )
        finally:
            semaphore.release()

    def _after_failure(  # noqa: PLR0913 - the call surface is deliberately explicit
        self,
        call: _Call,
        link: RoleLink,
        model: str,
        *,
        attempt: int,
        error: ProviderError,
        next_provider: str | None,
        breaker: _CircuitBreaker,
        progress: _Progress,
    ) -> float | None:
        if error.kind not in TRANSIENT_ERROR_KINDS:
            breaker.release()
            self._emit_failure(
                call,
                link,
                model,
                kind=error.kind,
                attempts=attempt,
                next_provider=next_provider,
            )
            progress.last_kind = error.kind
            progress.last_reason = error.message
            return None
        breaker.record_failure(error.kind)
        if attempt < call.budget.max_attempts_per_link:
            delay = call.budget.backoff_s(attempt, error.retry_after_s, self._rng)
            if call.budget.remaining_s() > delay + _MIN_ATTEMPT_S:
                self._emit(
                    "model.retry",
                    {
                        "role": call.role,
                        "provider": link.provider,
                        "model": model,
                        "attempt": attempt,
                        "kind": error.kind,
                        "delay_ms": round(delay * 1000),
                    },
                )
                self._metrics.bump("retries")
                progress.last_kind = error.kind
                progress.last_reason = error.message
                return delay
        self._emit_failure(
            call,
            link,
            model,
            kind=error.kind,
            attempts=attempt,
            next_provider=next_provider,
        )
        progress.last_kind = error.kind
        progress.last_reason = error.message
        return None

    # -- accept, repair, classify -----------------------------------------

    def _accept(  # noqa: PLR0913 - the call surface is deliberately explicit
        self,
        call: _Call,
        link: RoleLink,
        model: str,
        *,
        attempt: int,
        completion: Completion,
        classification: _Classification,
        latency_ms: int,
    ) -> _Answer:
        text = completion.text
        if text is None:  # pragma: no cover - _classify rejects this first
            raise _ChainExhausted("the provider returned no text", kind="empty")
        answer = _Answer(
            completion=completion,
            text=text,
            link=link,
            model=model,
            attempts=attempt,
            outcome="ok",
            latency_ms=latency_ms,
            prompt_tokens=completion.prompt_tokens,
            completion_tokens=completion.completion_tokens,
            cost_usd=self._cost(link.provider, completion),
            links_tried=[],
            deterministic_repairs=classification.repairs,
            data=classification.data,
            parsed=classification.parsed,
        )
        self._emit_response(call, link, model, attempt=attempt, answer=answer)
        return answer

    def _repair(
        self,
        call: _Call,
        *,
        classification: _Classification,
        completion: Completion,
        progress: _Progress,
    ) -> _Answer | None:
        repair_call = _Call(
            role=REPAIR_ROLE,
            messages=_repair_messages(
                call.messages,
                classification=classification,
                previous_text=completion.text,
                schema=call.schema,
            ),
            schema=call.schema,
            max_tokens=call.max_tokens,
            temperature=call.temperature,
            budget=call.budget,
            allow_repair=False,
            started=self._clock(),
        )
        progress.repairs += 1
        inner = _Progress()
        try:
            answer = self._run_chain(repair_call, progress=inner)
        except SupervisorError as exc:
            progress.attempts += inner.attempts
            self._record_call(REPAIR_ROLE, "failed", inner, last_kind=exc.last_kind)
            return None
        progress.attempts += inner.attempts
        self._record_call(REPAIR_ROLE, answer.outcome, inner)
        self._metrics.bump("repairs")
        return answer

    def _classify(  # noqa: PLR0911 - one return per quality fault
        self, completion: Completion, schema: ResponseSchema | None
    ) -> _Classification:
        if completion.finish_reason in _TRUNCATED_FINISH_REASONS:
            if completion.text is None and completion.reasoning:
                return _Classification(
                    "output_limit",
                    "the reply hit the output limit and returned reasoning only",
                    capacity=True,
                )
            return _Classification(
                "truncated", "the reply was cut off at the provider's output limit"
            )
        text = completion.text
        if text is None:
            if completion.reasoning:
                return _Classification(
                    "reasoning_only", "the reply contained reasoning but no answer text"
                )
            return _Classification("empty", "the reply was empty")
        if not text.strip():
            return _Classification("empty", "the reply was empty")
        if schema is None:
            return _Classification(None)
        try:
            parsed = load_json(text, schema)
        except ParseFailure as exc:
            return _Classification(
                "invalid_json",
                f"the reply was not valid JSON: {exc.message}",
                repairs=exc.repairs,
            )
        return _Classification(
            None,
            parsed=parsed.data,
            data=parsed.data.model_dump(mode="json"),
            repairs=parsed.repairs,
        )

    # -- providers, breakers, slots ---------------------------------------

    def _fallback_label(self, link: RoleLink, next_link: RoleLink | None) -> str | None:
        """Where a failure is about to go.

        A bare provider name when the chain changes provider, which is what
        the contract asks for. When the next link is the same provider and a
        different model, the model is named too, or the trace would say it
        fell back from the gateway to the gateway.
        """
        if next_link is None:
            return None
        if next_link.provider != link.provider:
            return next_link.provider
        return f"{next_link.provider}:{self._settings.model_for(next_link)}"

    def _provider(self, name: str) -> Provider:
        with self._providers_lock:
            provider = self._providers.get(name)
            if provider is not None:
                return provider
            provider = self._build_provider(name)
            self._providers[name] = provider
            self._owned.add(name)
            return provider

    def _build_provider(self, name: str) -> Provider:
        if name == "gateway":
            from mas.providers.openai_compat import OpenAICompatProvider

            gateway = self._settings.gateway
            return OpenAICompatProvider(
                base_url=gateway.base_url,
                api_key=gateway.api_key,
                default_model=gateway.model,
                timeout_s=gateway.timeout_s,
            )
        if name == "stub":
            from mas.providers.stub import stub_provider

            return stub_provider(self._settings.stub)
        if name == "ollama":
            from mas.providers.ollama import OllamaProvider

            ollama = self._settings.ollama
            if not ollama.enabled:
                raise ValueError(
                    "the ollama provider is disabled (MAS_OLLAMA_ENABLED=false); "
                    "inject one or enable it explicitly"
                )
            return OllamaProvider(
                base_url=ollama.base_url,
                default_model=ollama.model,
                keep_alive=ollama.keep_alive,
                num_ctx=ollama.num_ctx,
                timeout_s=ollama.timeout_s,
            )
        raise ValueError(
            f"no provider named {name!r}; pass one in providers= or add it to settings"
        )

    def _semaphore_for(self, provider: str) -> threading.BoundedSemaphore:
        with self._semaphores_lock:
            semaphore = self._semaphores.get(provider)
            if semaphore is None:
                semaphore = threading.BoundedSemaphore(
                    self._settings.concurrency.for_provider(provider)
                )
                self._semaphores[provider] = semaphore
            return semaphore

    def _breaker_for(self, provider: str, model: str) -> _CircuitBreaker:
        with self._breakers_lock:
            breaker = self._breakers.get((provider, model))
            if breaker is None:
                breaker = _CircuitBreaker(
                    self._settings.breaker.threshold,
                    self._settings.breaker.cooldown_s,
                    self._clock,
                )
                self._breakers[(provider, model)] = breaker
            return breaker

    # -- trace and cost ----------------------------------------------------

    def _emit(self, kind: str, payload: Mapping[str, Any]) -> None:
        if self._trace is None or self._run_id is None:
            return
        self._trace.append(self._run_id, kind, payload)

    def _record_text(self, text: str | None) -> str | None:
        """Store the reply text once and return its address.

        A trace that cannot hold the blob still gets a valid response event; it
        just loses replay for that answer, which is better than losing an answer
        that a provider already returned.
        """
        if not text or self._trace is None:
            return None
        try:
            return blobs.put(self._trace_base(), text)
        except OSError:
            return None

    def _trace_base(self) -> Path:
        base = getattr(self._trace, "base", None)
        return Path(base) if base is not None else Path(self._settings.trace_dir)

    def _emit_response(
        self,
        call: _Call,
        link: RoleLink,
        model: str,
        *,
        attempt: int,
        answer: _Answer,
    ) -> None:
        self._metrics.bump("responses")
        self._metrics.tokens(answer.prompt_tokens, answer.completion_tokens, answer.cost_usd)
        self._emit(
            "model.response",
            {
                "role": call.role,
                "provider": link.provider,
                "model": model,
                "attempt": attempt,
                "latency_ms": answer.latency_ms,
                "prompt_tokens": answer.prompt_tokens,
                "completion_tokens": answer.completion_tokens,
                "cost_usd": answer.cost_usd,
                "outcome": answer.outcome,
                "text_sha256": self._record_text(answer.text),
                "prompt_sha256": blobs.messages_digest(call.messages),
            },
        )

    def _emit_repaired_response(  # noqa: PLR0913 - the call surface is deliberately explicit
        self,
        call: _Call,
        link: RoleLink,
        model: str,
        *,
        attempt: int,
        completion: Completion,
        latency_ms: int,
    ) -> None:
        """Record the attempt that needed repair, with its own tokens and cost."""
        cost = self._cost(link.provider, completion)
        self._metrics.bump("responses")
        self._metrics.tokens(completion.prompt_tokens, completion.completion_tokens, cost)
        self._emit(
            "model.response",
            {
                "role": call.role,
                "provider": link.provider,
                "model": model,
                "attempt": attempt,
                "latency_ms": latency_ms,
                "prompt_tokens": completion.prompt_tokens,
                "completion_tokens": completion.completion_tokens,
                "cost_usd": cost,
                "outcome": "repaired",
                "text_sha256": self._record_text(completion.text),
                "prompt_sha256": blobs.messages_digest(call.messages),
            },
        )

    def _emit_skip(  # noqa: PLR0913 - the event carries one field per fact
        self,
        call: _Call,
        link: RoleLink,
        model: str,
        *,
        kind: str,
        reason: str,
        next_provider: str | None,
    ) -> None:
        """Record a link the breaker removed from this call's chain.

        Without this event a two-link chain reduced to one by an open breaker
        left no trace at all: the Q4 failure said "3 attempts on
        gateway:pooled-model" and nothing said its first link had been skipped.
        """
        self._emit(
            "model.skip",
            {
                "role": call.role,
                "provider": link.provider,
                "model": model,
                "kind": kind,
                "reason": reason,
                "fell_back_to": next_provider,
            },
        )

    def _emit_failure(  # noqa: PLR0913 - the call surface is deliberately explicit
        self,
        call: _Call,
        link: RoleLink,
        model: str,
        *,
        kind: str,
        attempts: int,
        next_provider: str | None,
    ) -> None:
        self._metrics.bump("failures")
        self._emit(
            "model.failure",
            {
                "role": call.role,
                "provider": link.provider,
                "model": model,
                "kind": kind,
                "attempts": max(1, attempts),
                "fell_back_to": next_provider,
            },
        )

    def _cost(self, provider: str, completion: Completion) -> float | None:
        price_in, price_out = self._settings.provider_price(provider)
        if price_in is None or price_out is None:
            return None
        return (
            completion.prompt_tokens / 1000.0 * price_in
            + completion.completion_tokens / 1000.0 * price_out
        )


def _add_cost(left: float | None, right: float | None) -> float | None:
    if left is None and right is None:
        return None
    return (left or 0.0) + (right or 0.0)


def _repair_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    classification: _Classification,
    previous_text: str | None,
    schema: ResponseSchema | None,
) -> list[dict[str, Any]]:
    lines = [
        "Your previous reply could not be used.",
        f"Problem: {classification.message or classification.kind or 'unusable reply'}.",
    ]
    excerpt = (previous_text or "").strip()
    if excerpt:
        if len(excerpt) > _EXCERPT_CHARS:
            excerpt = excerpt[:_EXCERPT_CHARS] + "..."
        lines.append(f"Previous reply, for reference only:\n{excerpt}")
    if schema is not None:
        lines.append(render_schema_instruction(schema))
    lines.append("Answer the original request again, following the format exactly.")
    return [
        *[dict(message) for message in messages],
        {"role": "user", "content": "\n\n".join(lines)},
    ]


def _estimate_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    characters = sum(len(str(message.get("content", ""))) for message in messages)
    return max(1, characters // 4)


def _elapsed_ms(started: float, clock: Callable[[], float]) -> int:
    return max(0, int((clock() - started) * 1000))


def supervisor_for(
    settings: Settings | None = None,
    *,
    providers: Mapping[str, Provider] | None = None,
    trace: TraceStore | None = None,
    run_id: str | None = None,
) -> Supervisor:
    """Build a supervisor from settings, optionally bound to a trace run."""
    from mas.settings import load_settings

    return Supervisor(
        settings if settings is not None else load_settings(),
        providers=providers,
        trace=trace,
        run_id=run_id,
    )


def new_run_budget(settings: Settings | None = None) -> RunBudget:
    """One budget per run: pass the same object to every supervisor call."""
    from mas.settings import load_settings

    return RunBudget.from_settings((settings or load_settings()).budgets)


__all__ = [
    "REPAIR_ROLE",
    "ROLES",
    "BudgetExhausted",
    "CallRecord",
    "HealthReport",
    "LinkHealth",
    "LinkRecord",
    "Role",
    "RunBudget",
    "Supervisor",
    "SupervisorError",
    "SupervisorResult",
    "model_account_lines",
    "new_run_budget",
    "supervisor_for",
]
