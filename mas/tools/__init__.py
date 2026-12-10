"""The tool seam for v2: a registry, a permissions policy, search and fetch.

A run builds one :class:`~mas.tools.registry.Registry`, registers the tools it
means to allow and passes a :class:`~mas.tools.registry.Permissions` policy.
:func:`default_registry` is the built-in set: ``search`` and ``fetch``, both
classified ``external``, so the default policy refuses them until the run grants
it explicitly.
"""

from __future__ import annotations

from mas.tools.computer import (
    ActionResult,
    ComputerBackend,
    ComputerSession,
    FakeBackend,
    PyAutoGuiBackend,
    WindowInfo,
    computer_registry,
    resolve_backend,
)
from mas.tools.fetch import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_S,
    FETCH_TOOL,
    FetchError,
    FetchErrorKind,
    FetchInput,
    FetchResult,
    fetch,
)
from mas.tools.provider_health import (
    ProviderDeferral,
    ProviderHealth,
    ProviderHealthStore,
)
from mas.tools.registry import (
    DefaultPermissions,
    Permissions,
    Registry,
    Tool,
    ToolDeniedError,
    ToolEffect,
    ToolError,
    ToolErrorKind,
    ToolFailedError,
    ToolInputError,
    ToolTimeoutError,
    TraceSink,
    UnknownToolError,
    emit_event,
)
from mas.tools.search import (
    PROVIDER_NAMES,
    SEARCH_TOOL,
    SearchAttempt,
    SearchError,
    SearchHit,
    SearchInput,
    SearchOutcome,
    search,
    search_tool,
)

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TIMEOUT_S",
    "FETCH_TOOL",
    "PROVIDER_NAMES",
    "SEARCH_TOOL",
    "ActionResult",
    "ComputerBackend",
    "ComputerSession",
    "DefaultPermissions",
    "FakeBackend",
    "FetchError",
    "FetchErrorKind",
    "FetchInput",
    "FetchResult",
    "Permissions",
    "ProviderDeferral",
    "ProviderHealth",
    "ProviderHealthStore",
    "PyAutoGuiBackend",
    "Registry",
    "SearchAttempt",
    "SearchError",
    "SearchHit",
    "SearchInput",
    "SearchOutcome",
    "Tool",
    "ToolDeniedError",
    "ToolEffect",
    "ToolError",
    "ToolErrorKind",
    "ToolFailedError",
    "ToolInputError",
    "ToolTimeoutError",
    "TraceSink",
    "UnknownToolError",
    "WindowInfo",
    "computer_registry",
    "default_registry",
    "emit_event",
    "fetch",
    "resolve_backend",
    "search",
    "search_tool",
]


def default_registry(
    *,
    permissions: Permissions | None = None,
    health: ProviderHealthStore | None = None,
) -> Registry:
    """A registry holding the built-in tools: ``search`` and ``fetch``.

    ``health`` is the run's provider memory: with one, the search tool tries a
    provider that challenged inside its cooldown last (never skips it) and
    records each pass's outcome; without one the tool is the phase-18 chain
    exactly, which is what every offline test and script gets.
    """
    registry = Registry(permissions=permissions)
    registry.register(search_tool(health))
    registry.register(FETCH_TOOL)
    return registry
