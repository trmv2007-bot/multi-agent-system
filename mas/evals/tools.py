"""The ``tools`` eval suite: fetch, extract, snapshot, and the registry gate.

Every case runs offline. A fetch case talks to a stdlib HTTP server on an
ephemeral loopback port (:mod:`mas.evals.fixture_server`), which is the only
"network" here; the snapshot case captures what that server served; the
registry cases never leave the process.

A fetch case returns the :class:`~mas.tools.fetch.FetchResult` as a JSON
document plus a few derived flags, and a transport failure as
``{"ok": false, "error_kind": ...}``, so a check can assert on the typed kind
rather than on a message.

Case spec keys:

* ``path`` — the fixture route to fetch (default ``/html``)
* ``max_bytes``, ``timeout_s``, ``allow_private`` — passed to ``fetch``
* snapshot cases read ``path``; registry cases read nothing
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

from mas.contracts import digest
from mas.evals.fixture_server import FixtureServer
from mas.ledger.snapshots import SnapshotCorruptError, SnapshotNotFoundError, SnapshotStore
from mas.tools import (
    DEFAULT_MAX_BYTES,
    DEFAULT_TIMEOUT_S,
    DefaultPermissions,
    FetchError,
    Registry,
    Tool,
    ToolError,
    fetch,
)
from mas.trace import TraceStore

METADATA_URL: Final = "http://169.254.169.254/latest/meta-data/"
METADATA_HOSTNAME_URL: Final = "http://metadata.google.internal/computeMetadata/v1/"
SLOW_NOTE_S: Final = 2.0
SLOW_TOOL_TIMEOUT_S: Final = 0.2


class _NoteInput(BaseModel):
    """The payload the registry cases use: one string a trace must not hold."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    count: int = Field(default=1, ge=1)


def _read_note(query: str, count: int) -> str:
    return f"read {count} notes"


def _write_note(query: str, count: int) -> str:
    return f"wrote {count} notes"


def _slow_note(query: str, count: int) -> str:
    time.sleep(SLOW_NOTE_S)
    return "late"


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


def _json_parses(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _payload_dict(event: Any) -> dict[str, Any]:
    payload = getattr(event, "payload", None)
    if isinstance(payload, BaseModel):
        return dict(payload.model_dump())
    if isinstance(payload, Mapping):
        return dict(payload)
    return {}


def _error_kind(url: str) -> str:
    """The typed failure kind for ``url`` under the default (guarded) policy."""
    try:
        fetch(url)
    except FetchError as exc:
        return exc.kind
    return "ok"


def fetch_case(spec: Mapping[str, Any], _workdir: Path) -> Mapping[str, Any]:
    """Fetch one fixture route and report what came back, or the typed failure."""
    path = str(spec.get("path", "/html"))
    with FixtureServer() as server:
        started = time.perf_counter()
        try:
            result = fetch(
                server.url(path),
                max_bytes=int(spec.get("max_bytes", DEFAULT_MAX_BYTES)),
                timeout_s=float(spec.get("timeout_s", DEFAULT_TIMEOUT_S)),
                allow_private=bool(spec.get("allow_private", True)),
            )
        except FetchError as exc:
            return {
                "ok": False,
                "error_kind": exc.kind,
                "error_message": str(exc),
                "wall_ms": _elapsed_ms(started),
            }
        document: dict[str, Any] = dict(result.model_dump(mode="json"))
        document["ok"] = True
        document["wall_ms"] = _elapsed_ms(started)
        document["paragraph_breaks"] = result.text.count("\n\n")
        document["json_parsed"] = _json_parses(result.text)
        return document


def challenge_case(_spec: Mapping[str, Any], _workdir: Path) -> Mapping[str, Any]:
    """A challenge page is refused; a tiny genuine page is still captured.

    Both routes answer 200 with a body under the size threshold. Only the one
    whose title/body carries a challenge phrase is refused, which is the whole
    rule: small alone is not enough.
    """
    with FixtureServer() as server:
        blocked = fetch(server.url("/challenge"), allow_private=True)
        tiny = fetch(server.url("/tiny"), allow_private=True)
    return {
        "blocked_status": blocked.status,
        "blocked_challenge": blocked.challenge,
        "blocked_extractor_ok": blocked.extractor_ok,
        "blocked_chars": blocked.text_chars,
        "blocked_warning": any("challenge" in warning for warning in blocked.warnings),
        "tiny_challenge": tiny.challenge,
        "tiny_extractor_ok": tiny.extractor_ok,
        "tiny_text": tiny.text,
    }


def ssrf_case(spec: Mapping[str, Any], _workdir: Path) -> Mapping[str, Any]:
    """Prove the guard refuses the local network, and that a caller can opt in."""
    with FixtureServer() as server:
        url = server.url(str(spec.get("path", "/ok")))
        allowed = fetch(url, allow_private=True)
        return {
            "blocked_kind": _error_kind(url),
            "localhost_kind": _error_kind(server.url("/ok").replace("127.0.0.1", "localhost")),
            "metadata_kind": _error_kind(METADATA_URL),
            "metadata_hostname_kind": _error_kind(METADATA_HOSTNAME_URL),
            "allowed_status": allowed.status,
            "allowed_text": allowed.text,
            "allowed_chars": allowed.text_chars,
        }


def snapshot_case(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Capture one fetch twice and check that the object is immutable and addressed."""
    with FixtureServer() as server:
        result = fetch(server.url(str(spec.get("path", "/html"))), allow_private=True)
        trace = TraceStore(workdir / "trace")
        run_id = trace.start_run("eval-tools", digest("snapshot"))
        store = SnapshotStore(workdir / "ledger", trace=trace, run_id=run_id)
        try:
            first = store.put(result)
            modified_before = first.text_path.stat().st_mtime_ns
            recovered = store.get(first.sha256)
            second = store.put(result)
            modified_after = first.text_path.stat().st_mtime_ns
            meta = store.read_meta(first.sha256)
            events = [event.kind for event in trace.read(run_id)]
            objects = store.object_names()
            index_lines = store.index_lines()
            first.text_path.write_bytes(b"tampered object")
            try:
                store.get(first.sha256)
                corrupt_kind = "none"
            except SnapshotCorruptError:
                corrupt_kind = "corrupt"
            except SnapshotNotFoundError:
                corrupt_kind = "not_found"
        finally:
            trace.close()
    return {
        "sha_first": first.sha256,
        "sha_second": second.sha256,
        "same_sha": first.sha256 == second.sha256,
        "sha_len": len(first.sha256),
        "chars": first.chars,
        "text_matches_fetch": recovered == result.text,
        "txt_objects": len([name for name in objects if name.endswith(".txt")]),
        "meta_objects": len([name for name in objects if name.endswith(".meta.json")]),
        "objects": list(objects),
        "index_lines": index_lines,
        "rewritten": modified_before != modified_after,
        "corrupt_kind": corrupt_kind,
        "meta_extractor": meta.extractor_version,
        "meta_extractor_ok": meta.extractor_ok,
        "meta_chars": meta.text_chars,
        "captured_events": events.count("source.captured"),
        "event_kinds": events,
    }


def registry_case(_spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Deny, reject, allow, time out — and prove none of it leaks the arguments."""
    trace = TraceStore(workdir / "trace")
    run_id = trace.start_run("eval-tools", digest("registry"))
    registry = Registry()
    registry.register(
        Tool(
            name="read_note",
            fn=_read_note,
            description="read a note",
            input_model=_NoteInput,
            effect="read",
            timeout_s=2.0,
        )
    )
    registry.register(
        Tool(
            name="write_note",
            fn=_write_note,
            description="write a note",
            input_model=_NoteInput,
            effect="write",
            timeout_s=2.0,
        )
    )
    registry.register(
        Tool(
            name="slow_note",
            fn=_slow_note,
            description="read a note slowly",
            input_model=_NoteInput,
            effect="read",
            timeout_s=SLOW_TOOL_TIMEOUT_S,
        )
    )
    secret = "SECRET-QUERY-TEXT"

    def event_count() -> int:
        return len(list(trace.read(run_id)))

    def call_kind(name: str, payload: Mapping[str, Any], **kwargs: Any) -> tuple[str, int]:
        before = event_count()
        try:
            registry.call(name, payload, trace=trace, run_id=run_id, **kwargs)
            kind = "ok"
        except ToolError as exc:
            kind = exc.kind
        return kind, event_count() - before

    try:
        denied_kind, denied_events = call_kind("write_note", {"query": secret})
        invalid_kind, invalid_events = call_kind("read_note", {"query": ""})
        read_before = event_count()
        read_value = registry.call(
            "read_note", {"query": secret, "count": 2}, trace=trace, run_id=run_id
        )
        read_events = [event.kind for event in list(trace.read(run_id))[read_before:]]
        timeout_kind, timeout_events = call_kind("slow_note", {"query": secret})
        timeout_result = _payload_dict(list(trace.read(run_id))[-1])
        permissive = DefaultPermissions(allowed_effects=frozenset({"read", "write"}))
        policy_kind, _ = call_kind("write_note", {"query": secret}, permissions=permissive)
        events = list(trace.read(run_id))
        payloads = [_payload_dict(event) for event in events]
        digest_values = [payload["args_digest"] for payload in payloads if "args_digest" in payload]
        trace_text = (trace.runs_dir / run_id / "events.jsonl").read_text(encoding="utf-8")
    finally:
        trace.close()
    return {
        "denied_kind": denied_kind,
        "denied_events": denied_events,
        "invalid_kind": invalid_kind,
        "invalid_events": invalid_events,
        "read_value": read_value,
        "read_kinds": read_events,
        "timeout_kind": timeout_kind,
        "timeout_events": timeout_events,
        "timeout_ok": timeout_result.get("ok"),
        "policy_write_kind": policy_kind,
        "event_kinds": [event.kind for event in events],
        "digest_count": len(digest_values),
        "digest_len": len(digest_values[0]) if digest_values else 0,
        "secret_in_trace": secret in trace_text,
    }
