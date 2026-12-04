"""The explicit context every agent function takes, and the shared parse helper.

There is no module-level supervisor, no "current run" and no hidden model call.
An agent function receives everything it may use, so a test can hand it a
scripted supervisor and a temporary ledger and get a real record back.

``budget`` is part of the context because the supervisor's contract is *one
budget per run*: a call without it silently gets a fresh deadline, which is the
opposite of what a run wants. Phase 3 builds one ``RunBudget`` and passes the
same object here for every claim.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel

from mas.ledger.store import LedgerStore
from mas.providers.types import Messages, ResponseSchema
from mas.settings import Settings
from mas.supervisor import RunBudget, SupervisorResult
from mas.tools.registry import TraceSink

PayloadT = TypeVar("PayloadT", bound=BaseModel)


@runtime_checkable
class SupervisorLike(Protocol):
    """The part of :class:`mas.supervisor.Supervisor` an agent uses.

    Typed as a protocol so a test or an eval can script answers without
    pretending to be a supervisor, and so an agent cannot reach past this
    surface to retry, sleep or change the chain.
    """

    def call(  # noqa: PLR0913 - mirrors the supervisor's call surface
        self,
        role: str,
        messages: Messages,
        *,
        schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: RunBudget | None = None,
    ) -> SupervisorResult: ...


@dataclass(frozen=True, kw_only=True)
class AgentContext:
    """Everything an agent function is allowed to touch."""

    supervisor: SupervisorLike
    settings: Settings
    trace: TraceSink | None = None
    run_id: str | None = None
    ledger: LedgerStore | None = None
    budget: RunBudget | None = None


class AgentError(Exception):
    """An agent function was called without the wiring its records require."""


def require_run_id(ctx: AgentContext) -> str:
    """The run id, or a typed error.

    A claim without a run is a record nobody can find later, so the record is not
    built. This is a wiring bug in the caller, not a model failure.
    """
    if not ctx.run_id:
        raise AgentError("an agent context needs a run_id before a claim can be recorded")
    return ctx.run_id


def typed_payload(result: SupervisorResult, model: type[PayloadT]) -> PayloadT:
    """The supervisor's answer as ``model``.

    The supervisor already validated the reply against the schema it was given
    (``result.parsed``); ``result.data`` and ``result.text`` are the fallbacks a
    stubbed supervisor or an older result may use. Validation errors propagate:
    a reply that does not fit the schema is a real failure, not a silent empty
    answer.
    """
    parsed = result.parsed
    if isinstance(parsed, model):
        return parsed
    if result.data is not None:
        return model.model_validate(result.data)
    return model.model_validate_json(result.text)
