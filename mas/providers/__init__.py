"""Model provider boundary: protocol, typed error, fault injector."""

from mas.providers.faulty import (
    CallRecord,
    Fault,
    FaultPlan,
    FaultyProvider,
    ProbabilisticPlan,
    SequencePlan,
    StubProvider,
)
from mas.providers.types import (
    Completion,
    Provider,
    ProviderError,
    ProviderErrorKind,
    ResponseSchema,
)

__all__ = [
    "CallRecord",
    "Completion",
    "Fault",
    "FaultPlan",
    "FaultyProvider",
    "ProbabilisticPlan",
    "Provider",
    "ProviderError",
    "ProviderErrorKind",
    "ResponseSchema",
    "SequencePlan",
    "StubProvider",
]
