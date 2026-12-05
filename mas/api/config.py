"""Where the API binds, who may talk to it, and how much it will read.

This module is deliberately separate from :mod:`mas.settings` (the run's
settings): the API's address and credentials are properties of the *server*,
not of a research run, and a test that builds an app must be able to hand it a
host and a token without writing an environment.

The one rule that is not a preference: **a non-loopback bind requires a token**.
This server reads a personal PC's run history and can start a run that spends
gateway credit. Loopback is the default because that is the only address where
the operating system already stops other machines from connecting. Asking for
``0.0.0.0`` is a decision to expose the API, and an unauthenticated exposure is
refused at startup rather than warned about.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

DEFAULT_HOST: Final[str] = "127.0.0.1"
DEFAULT_PORT: Final[int] = 8766
"""Distinct from the v1 dashboard's 8765 so both can run while v2 lands."""

DEFAULT_MAX_BODY_BYTES: Final[int] = 1_048_576
MAX_PORT: Final[int] = 65_535
TOKEN_ENV: Final[str] = "MAS_API_TOKEN"
CORS_ENV: Final[str] = "MAS_API_CORS_ORIGINS"
MAX_BODY_ENV: Final[str] = "MAS_API_MAX_BODY_BYTES"


class ApiConfigError(Exception):
    """The requested server configuration is unsafe or unusable."""


def is_loopback(host: str) -> bool:
    """True for an address only this machine can reach.

    ``localhost`` is treated as loopback because that is what it resolves to on
    every platform this ships on. A hostname is not assumed loopback: resolving
    it here would make the bind depend on DNS, and the safe default for an
    unknown name is "requires a token".
    """
    name = host.strip().lower().rstrip(".")
    if not name:
        return False
    if name == "localhost":
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return address.is_loopback


def _split_origins(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _positive_int(raw: str, *, name: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ApiConfigError(f"{name} must be a whole number, got {raw!r}") from exc
    if value < 1:
        raise ApiConfigError(f"{name} must be at least 1, got {value}")
    return value


@dataclass(frozen=True)
class ApiConfig:
    """One server's bind, credentials and streaming parameters."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token: str | None = None
    cors_origins: tuple[str, ...] = ()
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    default_timeout_s: float = 30.0
    challenge_timeout_s: float = 300.0
    voice_timeout_s: float = 600.0
    """A first whisper load can take minutes; the endpoint is not a read."""
    heartbeat_s: float = 15.0
    poll_s: float = 0.2
    terminal_grace_s: float = 2.0

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        host: str | None = None,
        port: int | None = None,
    ) -> ApiConfig:
        """Build a config from the environment, with flags taking precedence."""
        env = os.environ if environ is None else environ
        token = (env.get(TOKEN_ENV) or "").strip() or None
        origins = _split_origins(env.get(CORS_ENV) or "")
        raw_body = env.get(MAX_BODY_ENV)
        return cls(
            host=(host or DEFAULT_HOST).strip(),
            port=port if port is not None else DEFAULT_PORT,
            token=token,
            cors_origins=origins,
            max_body_bytes=(
                DEFAULT_MAX_BODY_BYTES
                if not raw_body
                else _positive_int(raw_body, name=MAX_BODY_ENV)
            ),
        )

    @property
    def auth_required(self) -> bool:
        """A token is enforced whenever one is configured, on any interface."""
        return bool(self.token)

    @property
    def exposed(self) -> bool:
        """True when the bind is reachable from another machine."""
        return not is_loopback(self.host)

    def validate(self) -> None:
        """Refuse a configuration that would expose an unauthenticated API."""
        if not self.host:
            raise ApiConfigError("a bind host is required")
        if not 0 <= self.port <= MAX_PORT:
            raise ApiConfigError(f"port must be between 0 and {MAX_PORT}, got {self.port}")
        if self.max_body_bytes < 1:
            raise ApiConfigError("the request body cap must be at least 1 byte")
        if self.exposed and not self.token:
            raise ApiConfigError(
                f"refusing to bind {self.host!r} without {TOKEN_ENV}: a non-loopback host "
                "is reachable from other machines, and this API can read run history and "
                "start a run that spends gateway credit. Set the token or bind "
                f"{DEFAULT_HOST}."
            )
        if self.token is not None and not self.token:
            raise ApiConfigError(f"{TOKEN_ENV} is set but empty")


__all__ = [
    "CORS_ENV",
    "DEFAULT_HOST",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_PORT",
    "MAX_BODY_ENV",
    "MAX_PORT",
    "TOKEN_ENV",
    "ApiConfig",
    "ApiConfigError",
    "is_loopback",
]
