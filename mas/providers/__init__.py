"""Model provider boundary: protocol, typed error, fault injector, replay."""

from mas.providers.faulty import (
    CallRecord,
    Fault,
    FaultPlan,
    FaultyProvider,
    ProbabilisticPlan,
    SequencePlan,
    StubProvider,
)
from mas.providers.recorded import (
    RecordedProvider,
    RecordedResponse,
    ReplayExhausted,
    recorded_from_trace,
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
    "RecordedProvider",
    "RecordedResponse",
    "ReplayExhausted",
    "ResponseSchema",
    "SequencePlan",
    "StubProvider",
    "recorded_from_trace",
]
