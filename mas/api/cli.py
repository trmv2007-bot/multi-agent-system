"""``mas-api``: serve the v2 API on this PC.

The defaults are the safe ones: loopback, port 8766 (the v1 dashboard used 8765,
so both can run while v2 lands), and no token because nothing off this machine
can connect. Asking for a non-loopback host is refused unless ``MAS_API_TOKEN``
is set - see :mod:`mas.api.config` for why that is a hard rule rather than a
warning.

``--reload`` is a development convenience and is refused on a non-loopback host:
the reloader restarts the server process, and a reloadable public surface is a
worse idea than a wedged one.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from mas.api.config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    TOKEN_ENV,
    ApiConfig,
    ApiConfigError,
    is_loopback,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mas-api",
        description="Serve the v2 research runtime's HTTP API and event stream.",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"bind address (default {DEFAULT_HOST}; a non-loopback host needs {TOKEN_ENV})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"TCP port (default {DEFAULT_PORT})",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="restart on source changes (development only, loopback only)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        config = ApiConfig.from_env(host=str(args.host), port=int(args.port))
        config.validate()
        if args.reload and not is_loopback(config.host):
            raise ApiConfigError(
                f"--reload is a development option and is refused on {config.host!r}; "
                f"bind {DEFAULT_HOST} to use it"
            )
    except ApiConfigError as exc:
        print(f"mas-api: {exc}", file=sys.stderr)
        return 2
    return _serve(config, reload=bool(args.reload))


def _serve(config: ApiConfig, *, reload: bool) -> int:
    # Imported here so `mas-api --host 0.0.0.0` can refuse before uvicorn exists.
    import uvicorn

    protection = "token required" if config.token else "loopback only"
    print(f"mas-api: http://{config.host}:{config.port} ({protection})")
    uvicorn.run(
        "mas.api.app:create_app",
        factory=True,
        host=config.host,
        port=config.port,
        reload=reload,
        log_level="info",
        # An open dashboard stream is an open connection; a person stopping the
        # server should not wait for a browser tab to close first.
        timeout_graceful_shutdown=5,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - the console script is the entry
    raise SystemExit(main())
