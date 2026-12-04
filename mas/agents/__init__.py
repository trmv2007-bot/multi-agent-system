"""The v2 agents: functions over an explicit context, never over global state.

``extract_claims`` proposes claims and drops any whose quote is not in the
snapshot. ``validate_claim`` grades one claim and refuses to assert anything
without a quote it can find. Both take :class:`AgentContext` and return typed
records; neither owns a client, a budget or a model choice of its own.
"""

from mas.agents.context import AgentContext, AgentError, SupervisorLike, typed_payload
from mas.agents.extractor import (
    EXTRACT_ROLE,
    MAX_CLAIMS,
    ExtractOutcome,
    RejectedClaim,
    extract_claims,
    extraction_prompt,
)
from mas.agents.validator import (
    VALIDATE_ROLE,
    VerdictPayload,
    make_validator,
    validate_claim,
    validation_prompt,
    visible_excerpt,
)

__all__ = [
    "EXTRACT_ROLE",
    "MAX_CLAIMS",
    "VALIDATE_ROLE",
    "AgentContext",
    "AgentError",
    "ExtractOutcome",
    "RejectedClaim",
    "SupervisorLike",
    "VerdictPayload",
    "extract_claims",
    "extraction_prompt",
    "make_validator",
    "typed_payload",
    "validate_claim",
    "validation_prompt",
    "visible_excerpt",
]
