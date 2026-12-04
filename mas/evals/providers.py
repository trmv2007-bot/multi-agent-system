"""The ``providers`` eval suite: scripted faults in, honest outcomes out.

Every case runs offline against :class:`~mas.providers.faulty.FaultyProvider`
and a real :class:`~mas.supervisor.Supervisor` writing to a real
:class:`~mas.trace.TraceStore`. Nothing here touches the network.

A case describes the role's chain, a plan of faults per provider and the budget
a caller would pass; the runner returns a JSON document the harness checks:
what each call returned, which provider it came from, how many provider calls
happened, and the trace events the supervisor wrote.

Case spec keys:

* ``role`` (default ``write``), ``prompt``, ``schema`` (``null`` for free text)
* ``chains`` mapping a role to an ordered list of provider names
* ``providers`` mapping a name to ``{"model": ..., "text": ..., "plan": [...]}``
  where a plan entry is a fault kind or ``{"kind": ..., "retry_after_s": ...}``
* ``budget`` (``deadline_s``, ``attempt_timeout_s``, ``max_attempts_per_link``,
  ``max_attempts_per_run``, ``backoff_base_s``, ``backoff_jitter``)
* ``breaker`` (``threshold``, ``cooldown_s``), ``concurrency``
* ``calls``: how many identical supervisor calls to make with one shared budget
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from mas.contracts import digest
from mas.providers import Fault, FaultyProvider, StubProvider
from mas.settings import load_settings
from mas.supervisor import RunBudget, Supervisor, SupervisorError
from mas.trace import TraceStore

DEFAULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}
DEFAULT_CHAINS: dict[str, list[str]] = {"write": ["gateway", "local"], "repair": ["local"]}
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


def _fault(step: Any) -> Fault | str | None:
    if isinstance(step, str) or step is None:
        return step
    if isinstance(step, Mapping):
        return Fault(**dict(step))
    raise TypeError(f"a plan entry must be a kind or a fault object, got {step!r}")


def _settings(spec: Mapping[str, Any]) -> Any:
    providers = spec.get("providers") or {}
    chains = spec.get("chains") or DEFAULT_CHAINS
    roles = {
        role: [
            {
                "provider": provider,
                "model": (providers.get(provider) or {}).get("model", f"{provider}-model"),
            }
            for provider in links
        ]
        for role, links in chains.items()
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
    breaker = dict(spec.get("breaker") or {})
    concurrency = dict(spec.get("concurrency") or {})
    return load_settings(
        environ={},
        env_file=None,
        gateway={"base_url": "http://gateway.invalid/v1", "api_key": "", "model": "gw-1"},
        ollama={"base_url": "http://ollama.invalid", "model": "loc-1"},
        budgets=budget,
        breaker=breaker,
        concurrency=concurrency,
        roles=roles,
    )


def _providers(spec: Mapping[str, Any]) -> dict[str, FaultyProvider]:
    built: dict[str, FaultyProvider] = {}
    for name, config in (spec.get("providers") or {}).items():
        text = str(config.get("text", f'{{"answer": "{name} answer"}}'))
        plan = [_fault(step) for step in config.get("plan") or []]
        built[name] = FaultyProvider(inner=StubProvider(text=text), plan=plan, name=name)
    return built


def _call_document(
    *,
    status: str,
    wall_ms: int,
    provider_calls: dict[str, int],
    faults_served: list[str | None],
    result: Any = None,
    error: SupervisorError | None = None,
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "status": status,
        "wall_ms": wall_ms,
        "provider_calls": provider_calls,
        "faults_served": faults_served,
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
            {
                key: payload.get(key)
                for key in _EVENT_FIELDS
                if key != "kind" and key in payload
            }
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
    providers = _providers(spec)
    role = str(spec.get("role", "write"))
    prompt = str(spec.get("prompt", "Return the answer as JSON."))
    schema = spec["schema"] if "schema" in spec else DEFAULT_SCHEMA
    calls = int(spec.get("calls", 1))
    started = time.perf_counter()
    store = TraceStore(workdir / "trace")
    run_id = store.start_run("eval-providers", digest(prompt))
    supervisor = Supervisor(settings, providers=providers, trace=store, run_id=run_id)
    budget = RunBudget.from_settings(settings.budgets)
    results: list[dict[str, Any]] = []
    try:
        for _ in range(calls):
            before = {name: len(provider.calls) for name, provider in providers.items()}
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
                        status="failed",
                        wall_ms=_elapsed_ms(call_started),
                        provider_calls=_deltas(providers, before),
                        faults_served=_faults(providers, before),
                        error=exc,
                    )
                )
            else:
                results.append(
                    _call_document(
                        status="ok",
                        wall_ms=_elapsed_ms(call_started),
                        provider_calls=_deltas(providers, before),
                        faults_served=_faults(providers, before),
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
    return {
        "status": "ok" if all(item["status"] == "ok" for item in results) else "failed",
        "calls": results,
        "provider_calls": {name: len(provider.calls) for name, provider in providers.items()},
        "faults_served": [
            record.fault for provider in providers.values() for record in provider.calls
        ],
        "trace": _trace_document(events, summary),
        "health": health.model_dump(),
        "health_by_provider": {link.provider: link.state for link in health.links},
        "run_status": summary.status,
        "run_id": run_id,
        "wall_ms": _elapsed_ms(started),
    }


def _deltas(providers: Mapping[str, FaultyProvider], before: Mapping[str, int]) -> dict[str, int]:
    return {name: len(provider.calls) - before[name] for name, provider in providers.items()}


def _faults(providers: Mapping[str, FaultyProvider], before: Mapping[str, int]) -> list[str | None]:
    served: list[str | None] = []
    for name, provider in providers.items():
        served.extend(record.fault for record in provider.calls[before[name] :])
    return served


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))
