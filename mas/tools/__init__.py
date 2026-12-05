"""The tool seam for v2: a registry, a permissions policy, search and fetch.

A run builds one :class:`~mas.tools.registry.Registry`, registers the tools it
means to allow and passes a :class:`~mas.tools.registry.Permissions` policy.
:func:`default_registry` is the built-in set: ``search`` and ``fetch``, both
classified ``external``, so the default policy refuses them until the run grants
it explicitly.
"""

from __future__ import annotations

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
    SEARCH_TOOL,
    SearchError,
    SearchHit,
    SearchInput,
    SearchOutcome,
    search,
)

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TIMEOUT_S",
    "FETCH_TOOL",
    "SEARCH_TOOL",
    "DefaultPermissions",
    "FetchError",
    "FetchErrorKind",
    "FetchInput",
    "FetchResult",
    "Permissions",
    "Registry",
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
    "default_registry",
    "emit_event",
    "fetch",
    "search",
]


def default_registry(*, permissions: Permissions | None = None) -> Registry:
    """A registry holding the built-in tools: ``search`` and ``fetch``."""
    registry = Registry(permissions=permissions)
    registry.register(SEARCH_TOOL)
    registry.register(FETCH_TOOL)
    return registry
