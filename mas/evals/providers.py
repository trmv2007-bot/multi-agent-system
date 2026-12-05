"""The ``providers`` eval suite: scripted faults in, honest outcomes out.

Every case runs offline against :class:`~mas.providers.faulty.FaultyProvider`
and a real :class:`~mas.supervisor.Supervisor` writing to a real
:class:`~mas.trace.TraceStore`. Nothing here touches the network.

The product route is the hosted gateway only, so a case scripts one provider
(``gateway``) with several models: ``pooled-model`` and ``pooled-deepseek`` are
two links of the same gateway chain, exactly as the default settings wire them.
Each model gets its own :class:`FaultyProvider` behind a router, so a case can
say "the big model returns 429 twice, the fast one answers".

Case spec keys:

* ``role`` (default ``write``), ``prompt``, ``schema`` (``null`` for free text)
* ``chains`` mapping a role to links, each a provider name or
  ``{"provider": ..., "model": ...}``
* ``providers`` mapping a provider name to either
  ``{"model": ..., "text": ..., "plan": [...]}`` or
  ``{"models": {"<model>": {"text": ..., "plan": [...]}}}``
* ``budget`` (``deadline_s``, ``attempt_timeout_s``, ``max_attempts_per_link``,
  ``max_attempts_per_run``, ``backoff_base_s``, ``backoff_jitter``)
* ``breaker`` (``threshold``, ``cooldown_s``), ``concurrency``
* ``calls``: how many identical supervisor calls to make with one shared budget
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from mas.contracts import digest
from mas.providers import Fault, FaultyProvider, StubProvider
from mas.providers.types import Completion, Messages, Provider, ProviderError, ResponseSchema
from mas.settings import load_settings
from mas.supervisor import RunBudget, Supervisor, SupervisorError
from mas.trace import TraceStore

DEFAULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}
DEFAULT_CHAINS: dict[str, list[dict[str, str]]] = {
    "write": [
        {"provider": "gateway", "model": "pooled-model"},
        {"provider": "gateway", "model": "pooled-deepseek"},
    ],
    "repair": [{"provider": "gateway", "model": "pooled-deepseek"}],
}
_EVENT_FIELDS = (
    "role",
    "provider",
    "model",
    "attempt",
    "kind",
    "delay_ms",
    "fell_back_to",
    "outcome",
    "attempts",
    "latency_ms",
    "prompt_tokens",
    "completion_tokens",
)


@dataclass(frozen=True)
class _Route:
    provider: str
    model: str
    faulty: FaultyProvider


@dataclass(frozen=True)
class _Snapshot:
    provider_calls: dict[str, int] = field(default_factory=dict)
    model_calls: dict[str, int] = field(default_factory=dict)
    faults: list[str | None] = field(default_factory=list)


class _ModelRouter:
    """One provider name that routes a call by the model the link names."""

    def __init__(self, name: str, routes: Mapping[str, FaultyProvider]) -> None:
        self.name = name
        self.routes = dict(routes)

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol
        self,
        messages: Messages,
        *,
        model: str,
        response_schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        role: str | None = None,
        attempt: int | None = None,
    ) -> Completion:
        route = self.routes.get(model)
        if route is None:
            raise ProviderError(
                "auth",
                f"{self.name} does not serve model {model!r} (404)",
                status=404,
            )
        return route.complete(
            messages,
            model=model,
            response_schema=response_schema,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout_s=timeout_s,
            role=role,
            attempt=attempt,
        )


def _fault(step: Any) -> Fault | str | None:
    if isinstance(step, str) or step is None:
        return step
    if isinstance(step, Mapping):
        return Fault(**dict(step))
    raise TypeError(f"a plan entry must be a kind or a fault object, got {step!r}")


def _link(value: Any, providers: Mapping[str, Any]) -> dict[str, str]:
    if isinstance(value, str):
        config = providers.get(value) or {}
        model = config.get("model") or next(iter(config.get("models") or {"model": None}))
        return {"provider": value, "model": str(model)}
    if isinstance(value, Mapping):
        return {"provider": str(value["provider"]), "model": str(value["model"])}
    raise TypeError(f"a chain link must be a provider name or a mapping, got {value!r}")


def _settings(spec: Mapping[str, Any]) -> Any:
    providers = spec.get("providers") or {}
    raw_chains = spec.get("chains") or DEFAULT_CHAINS
    roles = {
        role: [_link(link, providers) for link in links]
        for role, links in raw_chains.items()
    }
    budget_spec = dict(spec.get("budget") or {})
    budget = {
        "run_deadline_s": budget_spec.get("deadline_s"),
        "attempt_timeout_s": budget_spec.get("attempt_timeout_s"),
        "max_attempts_per_link": budget_spec.get("max_attempts_per_link"),
        "max_attempts_per_run": budget_spec.get("max_attempts_per_run"),
        "backoff_base_s": budget_spec.get("backoff_base_s"),
        "backoff_jitter": budget_spec.get("backoff_jitter"),
    }
    budget = {key: value for key, value in budget.items() if value is not None}
    return load_settings(
        environ={},
        env_file=None,
        gateway={"base_url": "http://gateway.invalid/v1", "api_key": "", "model": "pooled-model"},
        ollama={"base_url": "http://ollama.invalid", "model": "loc-1", "enabled": False},
        budgets=budget,
        breaker=dict(spec.get("breaker") or {}),
        concurrency=dict(spec.get("concurrency") or {}),
        roles=roles,
    )


def _build_providers(
    spec: Mapping[str, Any],
) -> tuple[dict[str, Provider], list[_Route]]:
    registry: dict[str, Provider] = {}
    routes: list[_Route] = []
    seen_models: set[str] = set()
    for name, config in (spec.get("providers") or {}).items():
        per_model = config.get("models")
        if per_model:
            route_map: dict[str, FaultyProvider] = {}
            for model, model_config in per_model.items():
                faulty = _faulty(f"{name}:{model}", model_config, seen_models)
                route_map[model] = faulty
                routes.append(_Route(provider=name, model=model, faulty=faulty))
        else:
            model = str(config.get("model", f"{name}-model"))
            faulty = _faulty(name, config, seen_models)
            route_map = {model: faulty}
            routes.append(_Route(provider=name, model=model, faulty=faulty))
        registry[name] = _ModelRouter(name, route_map)
    return registry, routes


def _faulty(label: str, config: Mapping[str, Any], seen_models: set[str]) -> FaultyProvider:
    model = config.get("model")
    if model is not None:
        if str(model) in seen_models:
            raise ValueError(f"model {model!r} is scripted twice; model names must be unique")
        seen_models.add(str(model))
    text = str(config.get("text", '{"answer": "gateway answer"}'))
    plan = [_fault(step) for step in config.get("plan") or []]
    return FaultyProvider(inner=StubProvider(text=text), plan=plan, name=label)


def _snapshot(routes: list[_Route], before: Mapping[str, int] | None = None) -> _Snapshot:
    base = before or {}
    provider_calls: dict[str, int] = {}
    model_calls: dict[str, int] = {}
    faults: list[str | None] = []
    for route in routes:
        start = base.get(route.model, 0)
        fresh = route.faulty.calls[start:]
        model_calls[route.model] = len(fresh)
        provider_calls[route.provider] = provider_calls.get(route.provider, 0) + len(fresh)
        faults.extend(record.fault for record in fresh)
    return _Snapshot(provider_calls=provider_calls, model_calls=model_calls, faults=faults)


def _call_document(
    status: str,
    wall_ms: int,
    snapshot: _Snapshot,
    *,
    result: Any = None,
    error: SupervisorError | None = None,
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "status": status,
        "wall_ms": wall_ms,
        "provider_calls": snapshot.provider_calls,
        "model_calls": snapshot.model_calls,
        "faults_served": snapshot.faults,
    }
    if result is not None:
        document.update(
            {
                "outcome": result.outcome,
                "provider": result.provider,
                "model": result.model,
                "attempts": result.attempts,
                "repair_attempts": result.repair_attempts,
                "links_tried": list(result.links_tried),
                "text": result.text,
                "data": result.data,
                "finish_reason": result.finish_reason,
            }
        )
    if error is not None:
        document["error"] = {
            "kind": error.last_kind,
            "attempts": error.attempts,
            "links_tried": list(error.links_tried),
            "reason": error.reason,
        }
    return document


def _payload_dict(event: Any) -> dict[str, Any]:
    payload = event.payload
    if isinstance(payload, BaseModel):
        return payload.model_dump()
    if isinstance(payload, Mapping):
        return dict(payload)
    return {}


def _trace_document(events: list[Any], summary: Any) -> dict[str, Any]:
    rendered: list[dict[str, Any]] = []
    for event in events:
        payload = _payload_dict(event)
        entry: dict[str, Any] = {"kind": event.kind}
        entry.update(
            {key: payload.get(key) for key in _EVENT_FIELDS if key != "kind" and key in payload}
        )
        if "kind" in payload:
            entry["failure_kind"] = payload["kind"]
        rendered.append(entry)
    requests = [item for item in rendered if item["kind"] == "model.request"]
    retries = [item for item in rendered if item["kind"] == "model.retry"]
    responses = [item for item in rendered if item["kind"] == "model.response"]
    failures = [item for item in rendered if item["kind"] == "model.failure"]
    counts = Counter(item["kind"] for item in rendered)
    for kind in ("model.request", "model.response", "model.retry", "model.failure"):
        counts.setdefault(kind, 0)
    return {
        "events": rendered,
        "requests": requests,
        "retries": retries,
        "responses": responses,
        "response_outcomes": [item.get("outcome") for item in responses],
        "failures": failures,
        "fell_backs": [item for item in failures if item.get("fell_back_to")],
        "counts": {kind.replace(".", "_"): count for kind, count in counts.items()},
        "repair_requests": sum(1 for item in requests if item.get("role") == "repair"),
        "attempts": summary.attempts,
        "responses_count": summary.responses,
        "status": summary.status,
        "seq_gaps": summary.seq_gaps,
        "cost_usd": summary.cost_usd,
    }


def run_supervisor(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run the case's calls through one supervisor and one trace run."""
    settings = _settings(spec)
    registry, routes = _build_providers(spec)
    role = str(spec.get("role", "write"))
    prompt = str(spec.get("prompt", "Return the answer as JSON."))
    schema = spec["schema"] if "schema" in spec else DEFAULT_SCHEMA
    calls = int(spec.get("calls", 1))
    started = time.perf_counter()
    store = TraceStore(workdir / "trace")
    run_id = store.start_run("eval-providers", digest(prompt))
    supervisor = Supervisor(settings, providers=registry, trace=store, run_id=run_id)
    budget = RunBudget.from_settings(settings.budgets)
    results: list[dict[str, Any]] = []
    try:
        for _ in range(calls):
            before = {route.model: len(route.faulty.calls) for route in routes}
            call_started = time.perf_counter()
            try:
                result = supervisor.call(
                    role,
                    [{"role": "user", "content": prompt}],
                    schema=schema,
                    budget=budget,
                )
            except SupervisorError as exc:
                results.append(
                    _call_document(
                        "failed",
                        _elapsed_ms(call_started),
                        _snapshot(routes, before),
                        error=exc,
                    )
                )
            else:
                results.append(
                    _call_document(
                        "ok",
                        _elapsed_ms(call_started),
                        _snapshot(routes, before),
                        result=result,
                    )
                )
        elapsed = _elapsed_ms(started)
        failures = [item for item in results if item["status"] != "ok"]
        if failures:
            store.append(
                run_id,
                "run.failed",
                {
                    "kind": str(failures[0].get("error", {}).get("kind", "supervised_failure")),
                    "message": "a supervisor call exhausted its chain",
                },
            )
        else:
            store.append(run_id, "run.finished", {"status": "ok", "duration_ms": elapsed})
        summary = store.summarize(run_id)
        events = list(store.read(run_id))
        health = supervisor.health()
    finally:
        supervisor.close()
        store.close()
    totals = _snapshot(routes)
    return {
        "status": "ok" if all(item["status"] == "ok" for item in results) else "failed",
        "calls": results,
        "provider_calls": totals.provider_calls,
        "model_calls": totals.model_calls,
        "faults_served": totals.faults,
        "trace": _trace_document(events, summary),
        "health": health.model_dump(),
        "health_by_provider": {link.provider: link.state for link in health.links},
        "health_by_model": {link.model: link.state for link in health.links},
        "run_status": summary.status,
        "run_id": run_id,
        "wall_ms": _elapsed_ms(started),
    }


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))
