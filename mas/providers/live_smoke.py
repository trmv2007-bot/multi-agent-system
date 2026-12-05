"""Prove the adapters against the real gateway and the real Ollama, once, by hand.

    python -m mas.providers.live_smoke
    python -m mas.providers.live_smoke --gateway-only
    python -m mas.providers.live_smoke --env-file ~/.capy/work/keypool.env

This is not a test and it is not in CI. It makes one real request per provider,
prints the provider, model, latency, token counts and whether the reply parsed
as the JSON that was asked for, and exits non-zero when a provider that was
asked to answer could not. It never prints the prompt and never prints the key:
the credential is read from ``~/.capy/work/keypool.env`` (or the process
environment) and only ever leaves :class:`~pydantic.SecretStr` to build the
``Authorization`` header.

A rate-limited gateway is reported as exactly that, with the kind and any
``Retry-After``, and the process exits 1 instead of pretending the adapters
work.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel

from mas.json_mode import ParseFailure, load_json
from mas.providers.types import Completion, ProviderError
from mas.settings import Settings, load_settings

DEFAULT_ENV_FILE: Path = Path.home() / ".capy" / "work" / "keypool.env"
EXIT_OK: Final = 0
EXIT_FAILED: Final = 1
EXIT_UNCONFIGURED: Final = 2
PROMPT = "Reply to this request with JSON only."


class Answer(BaseModel):
    answer: str


def _describe(name: str, completion: Completion, latency_ms: int) -> str:
    try:
        const: Any = load_json(completion.text or "", Answer)
        parsed = f"parsed=yes answer={const.data.answer[:60]!r}"
    except ParseFailure as exc:
        parsed = f"parsed=no ({exc.message})"
    return (
        f"{name:<8} model={completion.model} latency_ms={latency_ms} "
        f"prompt_tokens={completion.prompt_tokens} "
        f"completion_tokens={completion.completion_tokens} {parsed}"
    )


def _run_gateway(settings: Settings, model: str) -> int:
    key = settings.gateway.api_key.get_secret_value()
    if not key:
        print(
            f"gateway  no KEYPOOL_API_KEY found in {DEFAULT_ENV_FILE} or the "
            "environment; nothing to call"
        )
        return EXIT_UNCONFIGURED
    from mas.providers.openai_compat import OpenAICompatProvider

    provider = OpenAICompatProvider(
        base_url=settings.gateway.base_url,
        api_key=settings.gateway.api_key,
        default_model=model,
        timeout_s=min(60.0, settings.gateway.timeout_s),
    )
    started = time.perf_counter()
    try:
        completion = provider.complete(
            [{"role": "user", "content": PROMPT}], model=model, response_schema=Answer
        )
    except ProviderError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        detail = f" retry_after_s={exc.retry_after_s}" if exc.retry_after_s else ""
        print(
            f"gateway  failed after {elapsed} ms: kind={exc.kind}{detail} "
            f"status={exc.status} message={exc.message}"
        )
        if exc.kind == "rate_limit":
            print("gateway  the gateway is rate-limited right now; try again later")
        return EXIT_FAILED
    finally:
        provider.close()
    print(_describe("gateway", completion, int((time.perf_counter() - started) * 1000)))
    return EXIT_OK


def _run_ollama(settings: Settings, model: str) -> int:
    from mas.providers.ollama import OllamaProvider

    provider = OllamaProvider(
        base_url=settings.ollama.base_url,
        default_model=model,
        keep_alive=settings.ollama.keep_alive,
        num_ctx=settings.ollama.num_ctx,
        timeout_s=min(120.0, settings.ollama.timeout_s),
    )
    started = time.perf_counter()
    try:
        completion = provider.complete(
            [{"role": "user", "content": PROMPT}], model=model, response_schema=Answer
        )
    except ProviderError as exc:
        elapsed = int((time.perf_counter() - started) * 1000)
        print(
            f"ollama   failed after {elapsed} ms: kind={exc.kind} "
            f"status={exc.status} message={exc.message}"
        )
        if exc.kind == "network":
            print(
                f"ollama   nothing answered at {settings.ollama.base_url}; "
                "is the local server running?"
            )
        return EXIT_FAILED
    finally:
        provider.close()
    print(_describe("ollama", completion, int((time.perf_counter() - started) * 1000)))
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mas.providers.live_smoke",
        description="One real call per provider, with no prompt and no key printed.",
    )
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_FILE),
        help="where KEYPOOL_* lives (default: ~/.capy/work/keypool.env)",
    )
    parser.add_argument("--gateway-model", default=None)
    parser.add_argument("--ollama-model", default=None)
    parser.add_argument("--gateway-only", action="store_true")
    parser.add_argument("--ollama-only", action="store_true")
    args = parser.parse_args(argv)
    if args.gateway_only and args.ollama_only:
        parser.error("--gateway-only and --ollama-only are mutually exclusive")

    env_file = Path(args.env_file).expanduser()
    if not env_file.is_file():
        print(f"no env file at {env_file}; falling back to the process environment")
    settings = load_settings(env_file=env_file if env_file.is_file() else None)
    print(
        f"config   gateway={settings.gateway.base_url} "
        f"key={'set' if settings.gateway.api_key.get_secret_value() else 'missing'} "
        f"ollama_enabled={settings.ollama.enabled}"
    )

    statuses: list[int] = []
    if not args.ollama_only:
        statuses.append(_run_gateway(settings, args.gateway_model or settings.gateway.model))
    if not args.gateway_only:
        statuses.append(_run_ollama(settings, args.ollama_model or settings.ollama.model))
    if any(status == EXIT_FAILED for status in statuses):
        return EXIT_FAILED
    if statuses and all(status == EXIT_UNCONFIGURED for status in statuses):
        return EXIT_UNCONFIGURED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
