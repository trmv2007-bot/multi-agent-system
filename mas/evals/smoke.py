"""Phase-0 smoke runners: prove the harness, trace store and fault injector agree.

The loop in ``_drive`` is deliberately a stand-in for the phase-1 provider
supervisor. It classifies a transient error, appends ``model.retry``, records a
successful call as ``model.response`` and a quality fault as ``model.failure``.
When the real supervisor lands, its runner replaces this one; the harness and
its checks do not change.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mas.contracts import digest
from mas.providers import FaultyProvider, ProviderError, SequencePlan
from mas.trace import TraceStore

TRANSIENT_KINDS = frozenset({"rate_limit", "timeout", "server_error", "network"})


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def _drive(
    store: TraceStore,
    run_id: str,
    provider: FaultyProvider,
    spec: Mapping[str, Any],
    started: float,
) -> dict[str, Any]:
    model = str(spec.get("model", "stub-1"))
    prompt = str(spec.get("prompt", "Say hello."))
    messages = [{"role": "user", "content": prompt}]
    max_attempts = int(spec.get("max_attempts", 3))
    for attempt in range(1, max_attempts + 1):
        store.append(
            run_id,
            "model.request",
            {
                "role": "writer",
                "provider": provider.name,
                "model": model,
                "attempt": attempt,
                "prompt_tokens_est": _estimate_tokens(prompt),
            },
        )
        call_started = time.perf_counter()
        try:
            completion = provider.complete(
                messages, model=model, response_schema={"type": "object"}
            )
        except ProviderError as exc:
            if exc.kind in TRANSIENT_KINDS and attempt < max_attempts:
                store.append(
                    run_id,
                    "model.retry",
                    {
                        "role": "writer",
                        "provider": provider.name,
                        "model": model,
                        "attempt": attempt,
                        "kind": exc.kind,
                        "delay_ms": 0,
                    },
                )
                continue
            store.append(
                run_id,
                "model.failure",
                {
                    "role": "writer",
                    "provider": provider.name,
                    "model": model,
                    "kind": exc.kind,
                    "attempts": attempt,
                    "fell_back_to": None,
                },
            )
            return {"status": "failed", "failure": exc.kind, "attempts": attempt}
        if completion.text is None and completion.reasoning:
            kind = "reasoning_only"
        elif not completion.text:
            kind = "empty"
        else:
            store.append(
                run_id,
                "model.response",
                {
                    "role": "writer",
                    "provider": provider.name,
                    "model": model,
                    "attempt": attempt,
                    "latency_ms": _elapsed_ms(call_started),
                    "prompt_tokens": completion.prompt_tokens,
                    "completion_tokens": completion.completion_tokens,
                    "cost_usd": None,
                    "outcome": "ok",
                },
            )
            return {"status": "ok", "failure": None, "attempts": attempt}
        store.append(
            run_id,
            "model.failure",
            {
                "role": "writer",
                "provider": provider.name,
                "model": model,
                "kind": kind,
                "attempts": attempt,
                "fell_back_to": None,
            },
        )
        return {"status": "failed", "failure": kind, "attempts": attempt}
    raise RuntimeError("drive loop exhausted without a terminal event")


def _document(
    store: TraceStore,
    run_id: str,
    provider: FaultyProvider,
    outcome: Mapping[str, Any],
) -> dict[str, Any]:
    events = list(store.read(run_id))
    summary = store.summarize(run_id)
    return {
        "run_id": run_id,
        "status": outcome["status"],
        "failure": outcome["failure"],
        "attempts": outcome["attempts"],
        "event_kinds": [event.kind for event in events],
        "events": [event.model_dump(mode="json") for event in events],
        "summary": summary.model_dump(mode="json"),
        "calls": [record.model_dump(mode="json") for record in provider.calls],
        "faults_served": [record.fault for record in provider.calls],
    }


def run_faulty_sequence(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Drive a scripted fault sequence through a real trace."""
    started = time.perf_counter()
    provider = FaultyProvider(plan=SequencePlan(spec["plan"]))
    store = TraceStore(workdir / "trace")
    try:
        run_id = store.start_run("smoke", digest(str(spec.get("prompt", ""))))
        outcome = _drive(store, run_id, provider, spec, started)
        if outcome["status"] == "ok":
            store.append(
                run_id,
                "run.finished",
                {"status": "ok", "duration_ms": _elapsed_ms(started), "cost_usd": 0.0},
            )
        else:
            store.append(
                run_id,
                "run.failed",
                {
                    "kind": str(outcome["failure"]),
                    "message": "the scripted fault sequence ended in a typed failure",
                },
            )
        return _document(store, run_id, provider, outcome)
    finally:
        store.close()


def run_torn_tail(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Write events, truncate the file mid-line, and prove the reader recovers."""
    total = int(spec.get("events", 40))
    cut_bytes = int(spec.get("cut_bytes", 9))
    store = TraceStore(workdir / "trace")
    run_id = store.start_run("smoke", digest("torn-tail"))
    for index in range(1, total + 1):
        store.append(
            run_id,
            "model.request",
            {
                "role": "writer",
                "provider": "faulty",
                "model": "stub-1",
                "attempt": index,
                "prompt_tokens_est": 1,
            },
        )
    store.close()
    events_path = workdir / "trace" / "runs" / run_id / "events.jsonl"
    raw = events_path.read_bytes()
    events_path.write_bytes(raw[:-cut_bytes])
    with TraceStore(workdir / "trace") as reopened:
        read_back = list(reopened.read(run_id))
        last_seq = reopened.last_seq(run_id)
        resumed = reopened.append(
            run_id,
            "progress",
            {"phase": "smoke", "done": total, "total": total, "label": "resumed"},
        )
        after_resume = list(reopened.read(run_id))
        summary = reopened.summarize(run_id)
    return {
        "written": total + 1,
        "read_back": len(read_back),
        "last_seq": last_seq,
        "resumed_seq": resumed.seq,
        "after_resume": len(after_resume),
        "summary_events": summary.events,
        "seq_gaps": summary.seq_gaps,
    }
