"""The tool seam for v2: a registry, a permissions policy and the fetch tool.

A run builds one :class:`~mas.tools.registry.Registry`, registers the tools it
means to allow and passes a :class:`~mas.tools.registry.Permissions` policy.
:func:`default_registry` is the built-in set: ``fetch`` only, classified
``external``, so the default policy refuses it until the run grants it.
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

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_TIMEOUT_S",
    "FETCH_TOOL",
    "DefaultPermissions",
    "FetchError",
    "FetchErrorKind",
    "FetchInput",
    "FetchResult",
    "Permissions",
    "Registry",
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
]


def default_registry(*, permissions: Permissions | None = None) -> Registry:
    """A registry holding the built-in tools, which today is just ``fetch``."""
    registry = Registry(permissions=permissions)
    registry.register(FETCH_TOOL)
    return registry
