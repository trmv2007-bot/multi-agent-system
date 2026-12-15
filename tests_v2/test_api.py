"""The v2 HTTP API, entirely offline: stub provider, temporary stores, TestClient.

Every case here runs the real app, the real manager, the real engine and the
real stores. The only fake is the model, through the same ``ScriptedProvider``
the runtime evals use, so a run through ``POST /runs`` writes the trace and
ledger a CLI run writes.

The cases are the phase-4 acceptance list: create/list, ordered SSE, inclusive
``Last-Event-ID``, full replay of a finished run, appended verdict versions, a
cancel that stops further model calls, 409/404, the non-loopback token rule, no
gateway key anywhere, and a killed run reported as ``interrupted``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mas.api.app import create_app
from mas.api.cli import main as cli_main
from mas.api.config import ApiConfig, ApiConfigError
from mas.api.manager import RunManager
from mas.contracts import digest
from mas.evals.runtime import (
    SNAPSHOT_TEXT,
    URL_A,
    ScriptedProvider,
    counting_nodes,
    research_fixture,
    research_registry,
    scripted_registry,
)
from mas.ledger.models import Claim, VerdictVersion
from mas.runtime.engine import Graph, RunStore
from mas.runtime.research import research_context, research_graph
from mas.runtime.state import TERMINAL_STATUSES, RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.trace import TraceStore

GATEWAY_KEY = "sk-live-NEVER-PUBLISH-3f9a2c"
QUESTION = "How did Acme's revenue change in 2021?"
TERMINAL = set(TERMINAL_STATUSES)
STREAM_SUFFIX = "/stream"
DEFAULT_TIMEOUT_S = 20.0
TERMINAL_KINDS = {"run.finished", "run.failed", "run.cancelled"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def api_settings(workdir: Path) -> Settings:
    """Settings with every directory under ``workdir`` and a known fake key."""
    return load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": GATEWAY_KEY,
            "MAS_BUDGETS__RUN_DEADLINE_S": "60",
        },
    )


class BlockingProvider(ScriptedProvider):
    """A scripted provider that holds the first call until the test releases it."""

    def __init__(self, steps: Any, gate: threading.Event, entered: threading.Event) -> None:
        super().__init__(steps)
        self._gate = gate
        self._entered = entered

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        if not self._entered.is_set():
            self._entered.set()
            if not self._gate.wait(DEFAULT_TIMEOUT_S):  # pragma: no cover - a stuck test
                raise RuntimeError("the test never released the provider")
        return super().complete(*args, **kwargs)


@contextmanager
def api_client(  # noqa: PLR0913 - one keyword per fixture knob
    workdir: Path,
    *,
    provider: ScriptedProvider | None = None,
    provider_factory: Any = None,
    validator_factory: Any = None,
    config: ApiConfig | None = None,
    max_queued: int = 2,
    workers: int = 2,
    registry: Any = None,
) -> Iterator[tuple[TestClient, RunManager, list[ScriptedProvider]]]:
    """An app whose graph is the real research graph over a scripted model."""
    settings = api_settings(workdir)
    providers: list[ScriptedProvider] = []
    active_registry = registry if registry is not None else research_registry()

    def graph_factory(
        settings: Settings,
        *,
        trace: TraceStore,
        store: RunStore,
        run_id: str,
        max_sources: int,
    ) -> Graph:
        if provider is not None:
            chosen = provider
        elif provider_factory is not None:
            chosen = provider_factory()
        else:
            chosen = ScriptedProvider(research_fixture())
        providers.append(chosen)
        supervisor = Supervisor(settings, providers={"gateway": chosen}, trace=trace, run_id=run_id)
        return research_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            max_sources=max_sources,
            supervisor=supervisor,
            registry=active_registry,
        )

    manager = RunManager(
        settings,
        graph_factory=graph_factory,
        validator_factory=validator_factory,
        max_queued=max_queued,
        workers=workers,
    )
    app = create_app(settings=settings, config=config or ApiConfig(), manager=manager)
    with TestClient(app) as client:
        yield client, manager, providers


def start_run(client: TestClient, question: str = QUESTION) -> str:
    response = client.post("/runs", json={"question": question})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] in {"queued", "running"}
    return str(body["run_id"])


def wait_terminal(
    client: TestClient,
    run_id: str,
    wanted: set[str] = TERMINAL,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: str | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/runs/{run_id}")
        if response.status_code == 200:
            body = response.json()
            last = str(body["state"]["status"])
            if last in wanted and (last == "interrupted" or _terminal_event(client, run_id)):
                return dict(body)
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} never reached {sorted(wanted)}; last status {last}")


def _terminal_event(client: TestClient, run_id: str) -> bool:
    """True when the trace's last word is terminal.

    A run's final state row is saved, then the terminal event is appended. A
    reader that polls the state can therefore see ``succeeded`` for one save
    before the state stops changing (the extra node phase 11 adds made that
    window easy to hit, but it predates it). Waiting for the event is waiting
    for the run to finish writing, which is what "terminal" means here.
    """
    events = client.get(f"/runs/{run_id}/trace?since_seq=0").json().get("events", [])
    return bool(events) and events[-1]["kind"] in {"run.finished", "run.failed", "run.cancelled"}


def wait_manager(
    manager: RunManager, run_id: str, wanted: set[str], *, timeout: float = DEFAULT_TIMEOUT_S
) -> RunState:
    """Wait for a status, and for the terminal event when the status is terminal.

    The engine saves the final state row before it appends the terminal event
    (``_finish`` does both in that order). A reader that stops at the state can
    therefore see ``failed`` while the trace still ends on ``phase.finished``,
    which a loaded run on this PC did on 2026-12-13. Waiting for the event is
    waiting for the run to finish writing.
    """
    deadline = time.monotonic() + timeout
    last: str | None = None
    while time.monotonic() < deadline:
        state = manager.state(run_id)
        last = state.status
        if state.status in wanted:
            if state.status == "interrupted" or _manager_terminal_event(manager, run_id):
                return state
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} never reached {sorted(wanted)}; last status {last}")


def _manager_terminal_event(manager: RunManager, run_id: str) -> bool:
    events = list(manager.trace.read(run_id))
    return bool(events) and events[-1].kind in TERMINAL_KINDS


def parse_sse(body: str) -> list[dict[str, Any]]:
    """Frames as the browser sees them: id, event, parsed data, comments."""
    frames: list[dict[str, Any]] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, Any] = {"comments": []}
        for line in block.split("\n"):
            if line.startswith(":"):
                frame["comments"].append(line)
            elif line.startswith("id:"):
                frame["id"] = int(line.split(":", 1)[1].strip())
            elif line.startswith("event:"):
                frame["event"] = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                frame["data"] = json.loads(line.split(":", 1)[1].strip())
        frames.append(frame)
    return frames


def stream(client: TestClient, run_id: str, *, last_event_id: int | None = None) -> str:
    headers = {} if last_event_id is None else {"Last-Event-ID": str(last_event_id)}
    response = client.get(f"/runs/{run_id}{STREAM_SUFFIX}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return response.text


# ---------------------------------------------------------------------------
# 1. Creating and listing runs
# ---------------------------------------------------------------------------


def test_post_creates_a_run_and_the_list_shows_it(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, providers):
        run_id = start_run(client)
        body = wait_terminal(client, run_id, {"succeeded"})
        assert body["state"]["question"] == QUESTION
        assert body["state"]["mode"] == "research"

        listing = client.get("/runs").json()
        assert listing["count"] == 1
        summary = listing["runs"][0]
        assert summary["run_id"] == run_id
        assert summary["status"] == "succeeded"
        assert summary["phase"] == "finish"
        assert summary["question"] == QUESTION
        assert summary["mode"] == "research"
        assert summary["duration_ms"] >= 0
        assert summary["claims_total"] == 2
        assert summary["sources_total"] == 2
        assert summary["verdicts"]["supported"] == 2
        assert summary["verdicts"]["unvalidated"] == 0

        detail = client.get(f"/runs/{run_id}").json()
        assert detail["summary"] == summary
        assert detail["state"]["answer"]["text"]
        assert detail["state"]["claims"]
        assert len(providers) == 1

        index = client.get("/api").json()
        paths = {item["path"] for item in index["endpoints"]}
        assert {"/runs", f"/runs/{{run_id}}{STREAM_SUFFIX}", "/health"} <= paths

        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert health["provider_configured"] is True
        assert health["queue"]["depth"] == 0
        assert health["queue"]["max_queued"] == 2
        deadline = time.monotonic() + DEFAULT_TIMEOUT_S
        while (
            not health["breakers"] or health["queue"]["active_run_id"] is not None
        ) and time.monotonic() < deadline:
            time.sleep(0.05)
            health = client.get("/health").json()
        assert health["breakers"], "the run's breaker states never reached /health"
        assert health["supervisor"]["calls"] >= 1
        assert health["queue"]["active_run_id"] is None


# ---------------------------------------------------------------------------
# 2-4. The SSE stream
# ---------------------------------------------------------------------------


def test_stream_ids_are_monotonic_and_it_closes_after_the_terminal_event(
    tmp_path: Path,
) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        run_id = start_run(client)
        wait_terminal(client, run_id, {"succeeded"})
        response = client.get(f"/runs/{run_id}{STREAM_SUFFIX}")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-accel-buffering"] == "no"
        frames = parse_sse(response.text)

        assert [frame["id"] for frame in frames] == list(range(1, len(frames) + 1))
        assert all(frame["data"]["seq"] == frame["id"] for frame in frames)
        assert all(frame["data"]["kind"] == frame["event"] for frame in frames)
        assert all(frame["data"]["run_id"] == run_id for frame in frames)
        assert frames[0]["event"] == "run.started"
        assert frames[-1]["event"] == "run.finished"
        assert not any(frame["event"] in TERMINAL_KINDS for frame in frames[:-1])
        assert not any(frame["comments"] for frame in frames)


def test_last_event_id_replays_inclusively_and_sends_nothing_earlier(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        run_id = start_run(client)
        wait_terminal(client, run_id, {"succeeded"})
        full = parse_sse(stream(client, run_id))
        target = full[4]["id"]

        resumed = parse_sse(stream(client, run_id, last_event_id=target))

        assert resumed[0]["id"] == target
        assert [frame["id"] for frame in resumed] == [frame["id"] for frame in full[4:]]
        assert min(frame["id"] for frame in resumed) == target
        assert resumed[-1]["event"] == "run.finished"


def test_a_finished_run_stream_replays_everything_and_closes(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        run_id = start_run(client)
        wait_terminal(client, run_id, {"succeeded"})
        first = parse_sse(stream(client, run_id))
        second = parse_sse(stream(client, run_id))

        assert [frame["id"] for frame in first] == [frame["id"] for frame in second]
        assert first[0]["id"] == 1
        trace = client.get(f"/runs/{run_id}/trace").json()
        assert [event["seq"] for event in trace["events"]] == [frame["id"] for frame in first]
        assert trace["last_seq"] == len(first)
        assert trace["has_more"] is False
        assert trace["next_since_seq"] is None

        page = client.get(f"/runs/{run_id}/trace", params={"limit": 5}).json()
        assert page["count"] == 5
        assert [event["seq"] for event in page["events"]] == [1, 2, 3, 4, 5]
        assert page["has_more"] is True
        assert page["next_since_seq"] == 5
        following = client.get(
            f"/runs/{run_id}/trace", params={"since_seq": page["next_since_seq"], "limit": 5}
        ).json()
        assert [event["seq"] for event in following["events"]] == [6, 7, 8, 9, 10]


# ---------------------------------------------------------------------------
# 5. Claims and challenges
# ---------------------------------------------------------------------------


def _contradicting_validator(_settings: Settings, _run_id: str) -> Any:
    def validate(claim: Claim, text: str) -> VerdictVersion:
        assert claim.quote in text
        return VerdictVersion(
            claim_id=claim.claim_id,
            version=1,
            verdict="contradicted",
            reason="scripted challenge: the snapshot says the opposite",
            validator_model="scripted-validator",
            evidence_quote=claim.quote,
            evidence_offset=claim.quote_offset,
            checked_against_sha256=claim.source_sha256,
            method="model",
        )

    return validate


def test_challenge_appends_version_two_and_leaves_version_one_readable(tmp_path: Path) -> None:
    with api_client(tmp_path, validator_factory=_contradicting_validator) as (
        client,
        _manager,
        _providers,
    ):
        run_id = start_run(client)
        wait_terminal(client, run_id, {"succeeded"})

        claims = client.get(f"/runs/{run_id}/claims").json()
        assert claims["count"] == 2
        item = claims["claims"][0]
        claim_id = item["claim_id"]
        assert item["state"] == "supported"
        assert item["verdict_count"] == 1
        assert item["source_id"].startswith("s_")
        assert item["source_url"]
        assert item["quote"] and item["quote_offset"] >= 0
        assert item["cited_in_answer"] is True
        assert item["answer_span"]["marker"] == f"[{claim_id}]"

        before = client.get(f"/runs/{run_id}/claims/{claim_id}").json()
        assert [version["version"] for version in before["verdicts"]] == [1]
        version_one = before["verdicts"][0]
        assert before["evidence"]["quote"] == item["quote"]
        assert before["evidence"]["offset"] == item["quote_offset"]
        assert before["evidence"]["extracted_at"]
        assert before["evidence"]["extracted_by"]
        assert before["evidence"]["extracted_ago"] == "now"
        assert before["evidence"]["claim_reused"] is False
        assert before["source"]["url"] == item["source_url"]
        assert before["source"]["fetched_at"]
        assert before["source"]["sha256"] == item["source_sha256"]

        response = client.post(f"/runs/{run_id}/claims/{claim_id}/challenge")
        assert response.status_code == 200, response.text
        challenge = response.json()
        assert challenge["verdict"]["version"] == 2
        assert challenge["verdict"]["verdict"] == "contradicted"
        assert challenge["versions"] == 2

        after = client.get(f"/runs/{run_id}/claims/{claim_id}").json()
        assert [version["version"] for version in after["verdicts"]] == [1, 2]
        assert after["verdicts"][0] == version_one
        assert after["latest_verdict"]["version"] == 2
        assert after["claim"]["state"] == "contradicted"

        listing = client.get(f"/runs/{run_id}/claims").json()
        updated = next(claim for claim in listing["claims"] if claim["claim_id"] == claim_id)
        assert updated["state"] == "contradicted"
        assert updated["verdict_count"] == 2
        assert updated["challenged"] is True


# ---------------------------------------------------------------------------
# 6-7. Cancellation
# ---------------------------------------------------------------------------


def test_cancel_of_a_running_run_yields_run_cancelled_and_stops_model_calls(
    tmp_path: Path,
) -> None:
    gate = threading.Event()
    entered = threading.Event()
    provider = BlockingProvider(research_fixture(), gate, entered)
    with api_client(tmp_path, provider=provider) as (client, _manager, _providers):
        run_id = start_run(client)
        assert entered.wait(DEFAULT_TIMEOUT_S), "the run never reached its first model call"
        assert client.get(f"/runs/{run_id}").json()["state"]["status"] == "running"

        response = client.post(f"/runs/{run_id}/cancel")
        assert response.status_code == 202, response.text
        assert response.json()["cancel_requested"] is True

        gate.set()
        body = wait_terminal(client, run_id, {"cancelled"})
        assert body["state"]["cancel_requested"] is True
        assert len(provider.calls) == 1, "a model call was made after the cancel"

        frames = parse_sse(stream(client, run_id))
        assert frames[-1]["event"] == "run.cancelled"
        phases = [
            frame["data"]["payload"]["phase"]
            for frame in frames
            if frame["event"] == "phase.started"
        ]
        assert phases == ["plan"]
        assert not any(frame["event"] == "source.captured" for frame in frames)
        assert not any(frame["event"] == "claim.extracted" for frame in frames)


def test_cancel_of_a_finished_run_is_409_and_a_missing_run_is_404(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        run_id = start_run(client)
        wait_terminal(client, run_id, {"succeeded"})

        conflict = client.post(f"/runs/{run_id}/cancel")
        assert conflict.status_code == 409
        assert conflict.json()["error"]["kind"] == "conflict"

        bad_resume = client.get(
            f"/runs/{run_id}{STREAM_SUFFIX}", headers={"Last-Event-ID": "not-a-number"}
        )
        assert bad_resume.status_code == 400
        assert bad_resume.json()["error"]["kind"] == "invalid_last_event_id"

        unknown = "run_01M90RM4WMNRYCF223PDCRZDKG"
        for path in (
            f"/runs/{unknown}",
            f"/runs/{unknown}{STREAM_SUFFIX}",
            f"/runs/{unknown}/claims",
            f"/runs/{unknown}/trace",
        ):
            response = client.get(path)
            assert response.status_code == 404, path
            assert response.json()["error"]["kind"] == "not_found"
        assert client.post(f"/runs/{unknown}/cancel").status_code == 404
        assert client.get("/runs/" + "x" * 200).status_code == 422


# ---------------------------------------------------------------------------
# 8. Binding and the bearer token
# ---------------------------------------------------------------------------


def test_a_non_loopback_bind_without_a_token_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MAS_API_TOKEN", raising=False)
    assert cli_main(["--host", "0.0.0.0", "--port", "8766"]) == 2
    with pytest.raises(ApiConfigError):
        ApiConfig(host="0.0.0.0").validate()
    with pytest.raises(ApiConfigError):
        create_app(settings=api_settings(tmp_path), config=ApiConfig(host="0.0.0.0"))
    ApiConfig(host="127.0.0.1").validate()
    ApiConfig(host="::1").validate()


def test_a_non_loopback_bind_with_a_token_requires_the_bearer(tmp_path: Path) -> None:
    config = ApiConfig(host="0.0.0.0", token="s3cret-token")
    with api_client(tmp_path, config=config) as (client, _manager, _providers):
        health = client.get("/health")
        assert health.status_code == 200
        assert "s3cret-token" not in health.text

        anonymous = client.get("/runs")
        assert anonymous.status_code == 401
        assert anonymous.json()["error"]["kind"] == "unauthorized"
        assert anonymous.headers["www-authenticate"] == "Bearer"
        assert client.get("/runs", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get("/").status_code == 401

        allowed = {"Authorization": "Bearer s3cret-token"}
        assert client.get("/runs", headers=allowed).status_code == 200
        assert client.get("/", headers=allowed).status_code == 200
        assert client.post("/runs", json={"question": "   "}, headers=allowed).status_code == 422


def test_a_loopback_bind_with_a_token_also_requires_it(tmp_path: Path) -> None:
    with api_client(tmp_path, config=ApiConfig(token="opt-in")) as (client, _manager, _providers):
        assert client.get("/runs").status_code == 401
        assert client.get("/health").status_code == 200
        assert client.get("/runs", headers={"Authorization": "Bearer opt-in"}).status_code == 200


# ---------------------------------------------------------------------------
# 9. No key, anywhere
# ---------------------------------------------------------------------------


def test_no_response_trace_event_or_log_line_contains_the_gateway_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with api_client(tmp_path) as (client, _manager, _providers):
        run_id = start_run(client)
        wait_terminal(client, run_id, {"succeeded"})
        claims = client.get(f"/runs/{run_id}/claims").json()["claims"]
        claim_id = claims[0]["claim_id"]
        source_id = claims[0]["source_id"]
        bodies = [
            client.get("/").text,
            client.get("/health").text,
            client.get("/runs").text,
            client.get(f"/runs/{run_id}").text,
            client.get(f"/runs/{run_id}/claims").text,
            client.get(f"/runs/{run_id}/claims/{claim_id}").text,
            client.get(f"/runs/{run_id}/sources/{source_id}").text,
            client.get(f"/runs/{run_id}/trace").text,
            stream(client, run_id),
            client.post("/runs", json={"question": "   "}).text,
            client.get("/runs/nope").text,
        ]
        assert GATEWAY_KEY not in "\n".join(bodies)
        assert "fixture.test" not in client.get("/health").text
        assert client.get("/health").json()["provider_configured"] is True

        events = tmp_path / "traces" / "runs" / run_id / "events.jsonl"
        assert GATEWAY_KEY not in events.read_text(encoding="utf-8")
        ledger = tmp_path / "ledger" / "runs" / run_id / "ledger.jsonl"
        assert GATEWAY_KEY not in ledger.read_text(encoding="utf-8")
        assert GATEWAY_KEY not in caplog.text


# ---------------------------------------------------------------------------
# 10. A killed run is interrupted, not running
# ---------------------------------------------------------------------------


def _seed_run(settings: Settings, question: str, *, keep_writer: bool) -> tuple[str, TraceStore]:
    """A run whose state says running, with a writer the caller may keep alive."""
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = trace.start_run("research", digest(question))
    try:
        store.create_run(RunState.new(question, run_id=run_id))
    finally:
        store.close()
    if not keep_writer:
        trace.close()
    return run_id, trace


def test_a_run_left_running_by_a_dead_process_is_interrupted_on_startup(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    dead_id, _ = _seed_run(settings, "the dead run", keep_writer=False)
    live_id, live_trace = _seed_run(settings, "the live run", keep_writer=True)
    try:
        with api_client(tmp_path) as (client, manager, _providers):
            dead = client.get(f"/runs/{dead_id}").json()
            assert dead["state"]["status"] == "interrupted"
            assert dead["summary"]["status"] == "interrupted"
            assert dead["state"]["error"] is None
            assert any("interrupted" in note for note in dead["state"]["notes"])

            live = client.get(f"/runs/{live_id}").json()
            assert live["state"]["status"] == "running", "a live writer was marked dead"

            events = client.get(f"/runs/{dead_id}/trace").json()["events"]
            assert [event["kind"] for event in events] == ["run.started"]
            time.sleep(0.3)
            assert manager.state(dead_id).status == "interrupted"
            assert client.get(f"/runs/{dead_id}/trace").json()["last_seq"] == 1
    finally:
        live_trace.close()


def test_an_interrupted_run_resumes_only_when_asked(tmp_path: Path) -> None:
    settings = api_settings(tmp_path)
    run_id, _ = _seed_run(settings, "resume me", keep_writer=False)
    manager = RunManager(settings)
    manager.start()
    try:
        assert manager.state(run_id).status == "interrupted"
    finally:
        manager.close()

    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        supervisor = Supervisor(
            settings,
            providers={"gateway": ScriptedProvider([])},
            trace=trace,
            run_id=run_id,
        )
        context = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=scripted_registry(pages={}, results={}),
            supervisor=supervisor,
        )
        final = asyncio.run(Graph(counting_nodes(tmp_path), context).resume(run_id))
        assert final.status == "succeeded"
        ran = (tmp_path / "ran.log").read_text(encoding="utf-8").split()
        assert ran == ["node1", "node2", "node3"]
    finally:
        store.close()
        trace.close()


# ---------------------------------------------------------------------------
# Security limits and the queue
# ---------------------------------------------------------------------------


def test_validation_and_the_body_cap_are_typed_errors(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        empty = client.post("/runs", json={"question": "   "})
        assert empty.status_code == 422
        assert empty.json()["error"]["kind"] == "invalid_request"
        assert empty.json()["error"]["fields"]

        too_long = client.post("/runs", json={"question": "x" * 2_001})
        assert too_long.status_code == 422

        unknown_field = client.post("/runs", json={"question": "q", "surprise": 1})
        assert unknown_field.status_code == 422

        big = client.post("/runs", json={"question": "q", "padding": "y" * 1_100_000})
        assert big.status_code == 413
        assert big.json()["error"]["kind"] == "payload_too_large"


def test_the_queue_is_bounded_and_refuses_with_429(tmp_path: Path) -> None:
    gate = threading.Event()
    entered = threading.Event()
    provider = BlockingProvider(research_fixture(), gate, entered)
    # One worker, so the cap being tested is the waiting-run cap and not the
    # number of runs a pool can start (phase 39 made the pool two).
    with api_client(
        tmp_path, provider=provider, max_queued=1, workers=1
    ) as (client, _manager, _providers):
        first = start_run(client)
        assert entered.wait(DEFAULT_TIMEOUT_S)
        second = start_run(client)
        refused = client.post("/runs", json={"question": QUESTION})
        assert refused.status_code == 429
        assert refused.json()["error"]["kind"] == "queue_full"
        assert refused.headers["retry-after"] == "5"

        assert client.post(f"/runs/{second}/cancel").status_code == 202
        gate.set()
        wait_terminal(client, first, {"succeeded"})
        wait_terminal(client, second, {"cancelled"})


def test_the_stream_emits_heartbeat_comments_while_it_waits(tmp_path: Path) -> None:
    gate = threading.Event()
    entered = threading.Event()
    provider = BlockingProvider(research_fixture(), gate, entered)
    with api_client(tmp_path, provider=provider) as (client, manager, _providers):
        run_id = start_run(client)
        assert entered.wait(DEFAULT_TIMEOUT_S)

        async def collect() -> list[str]:
            frames: list[str] = []
            stream_iterator = manager.events(
                run_id,
                last_event_id=None,
                heartbeat_s=0.05,
                poll_s=0.01,
                terminal_grace_s=0.2,
            )
            async for frame in stream_iterator:
                frames.append(frame)
                if frame.startswith(":"):
                    break
            await stream_iterator.aclose()
            return frames

        frames = asyncio.run(collect())
        assert frames[-1] == ": keepalive\n\n"
        assert not any(line.startswith("id:") for line in frames[-1].splitlines())

        gate.set()
        wait_terminal(client, run_id, {"succeeded"})


# ---------------------------------------------------------------------------
# Live tailing, source snapshots, and a manager that survives a failed run
# ---------------------------------------------------------------------------


def test_streaming_a_just_started_run_reaches_its_terminal_event(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        run_id = start_run(client)
        frames = parse_sse(stream(client, run_id))
        assert frames[0]["id"] == 1
        assert [frame["id"] for frame in frames] == list(range(1, len(frames) + 1))
        assert frames[-1]["event"] == "run.finished"


LONG_PAGE = SNAPSHOT_TEXT + " Acme's annual report continues with more detail." * 900


def test_a_second_run_reuses_its_extraction_and_the_evidence_says_so(tmp_path: Path) -> None:
    """Same question, same page, same model: run two reads run one's extraction."""
    fixture = research_fixture()
    with api_client(tmp_path, provider_factory=lambda: ScriptedProvider(fixture)) as (
        client,
        _manager,
        _providers,
    ):
        first = start_run(client)
        wait_terminal(client, first, {"succeeded"})
        second = start_run(client)
        wait_terminal(client, second, {"succeeded"})

        summary = client.get(f"/runs/{second}").json()["summary"]
        assert summary["claims_extracted"] == 0, summary
        assert summary["claims_reused"] >= 2, summary

        listing = client.get(f"/runs/{second}/claims").json()["claims"]
        detail = client.get(f"/runs/{second}/claims/{listing[0]['claim_id']}").json()
        assert detail["claim"]["reused"] is True
        assert detail["evidence"]["claim_reused"] is True
        assert detail["evidence"]["extracted_at"] == detail["claim"]["extracted_at"]
        assert detail["evidence"]["extracted_by"] == detail["claim"]["extracted_by"]
        assert detail["evidence"]["extracted_ago"]

        first_listing = client.get(f"/runs/{first}/claims").json()["claims"]
        first_detail = client.get(f"/runs/{first}/claims/{first_listing[0]['claim_id']}").json()
        assert first_detail["claim"]["reused"] is False


def test_source_text_is_truncated_by_default_and_full_on_request(tmp_path: Path) -> None:
    registry = scripted_registry(pages={URL_A: LONG_PAGE}, results={"acme revenue 2021": [URL_A]})
    provider = ScriptedProvider(research_fixture(include_second_source=False))
    with api_client(tmp_path, provider=provider, registry=registry) as (
        client,
        _manager,
        _providers,
    ):
        run_id = start_run(client)
        wait_terminal(client, run_id, {"succeeded"})
        item = client.get(f"/runs/{run_id}/claims").json()["claims"][0]

        preview = client.get(f"/runs/{run_id}/sources/{item['source_id']}").json()
        assert preview["source"]["url"] == URL_A
        assert preview["source"]["sha256"] == item["source_sha256"]
        assert preview["total_chars"] == len(LONG_PAGE)
        assert preview["text_chars"] == 20_000
        assert preview["truncated"] is True
        assert len(preview["text"]) == 20_000

        full = client.get(
            f"/runs/{run_id}/sources/{item['source_id']}", params={"full": True}
        ).json()
        assert full["truncated"] is False
        assert full["text_chars"] == full["total_chars"] == len(LONG_PAGE)
        assert full["text"] == LONG_PAGE


class _BoomNode:
    """A node that raises, so the manager has to record a failure it did not cause."""

    name = "boom"

    async def run(self, state: RunState, ctx: Any) -> Any:
        raise RuntimeError("scripted node failure")


def test_a_run_whose_node_raises_is_failed_and_the_manager_keeps_working(
    tmp_path: Path,
) -> None:
    settings = api_settings(tmp_path)
    built = {"count": 0}

    def graph_factory(
        settings: Settings,
        *,
        trace: TraceStore,
        store: RunStore,
        run_id: str,
        max_sources: int,
    ) -> Graph:
        built["count"] += 1
        supervisor = Supervisor(
            settings,
            providers={"gateway": ScriptedProvider([])},
            trace=trace,
            run_id=run_id,
        )
        if built["count"] == 1:
            context = research_context(
                settings,
                trace=trace,
                store=store,
                run_id=run_id,
                registry=scripted_registry(pages={}, results={}),
                supervisor=supervisor,
            )
            return Graph([_BoomNode()], context)
        provider = ScriptedProvider(research_fixture())
        return research_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            max_sources=max_sources,
            supervisor=Supervisor(
                settings, providers={"gateway": provider}, trace=trace, run_id=run_id
            ),
            registry=research_registry(),
        )

    manager = RunManager(settings, graph_factory=graph_factory)
    manager.start()
    try:
        first = manager.submit("boom").run_id
        state = wait_manager(manager, first, {"failed"})
        assert "scripted node failure" in (state.error or "")
        summary = manager.summary(state)
        assert summary.status == "failed"
        assert summary.claims_total == 0
        events = [json.loads(event.to_json_line()) for event in manager.trace.read(first)]
        assert events[-1]["kind"] == "run.failed"
        assert events[-1]["payload"]["kind"] == "RuntimeError"

        second = manager.submit(QUESTION).run_id
        wait_manager(manager, second, {"succeeded"})
        assert manager.state(second).status == "succeeded"
    finally:
        manager.close()


def test_cors_is_off_by_default_and_narrow_when_configured(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        plain = client.get("/health", headers={"Origin": "https://evil.test"})
        assert "access-control-allow-origin" not in plain.headers
        preflight = client.options(
            "/runs",
            headers={
                "Origin": "https://evil.test",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert "access-control-allow-origin" not in preflight.headers

    allowed = ApiConfig(cors_origins=("https://app.test",))
    with api_client(tmp_path / "cors", config=allowed) as (client, _manager, _providers):
        allowed_response = client.get("/health", headers={"Origin": "https://app.test"})
        assert allowed_response.headers["access-control-allow-origin"] == "https://app.test"
        denied = client.get("/health", headers={"Origin": "https://evil.test"})
        assert "access-control-allow-origin" not in denied.headers


# ---------------------------------------------------------------------------
# 11. A run with a disagreement reports it, both sides included.
# ---------------------------------------------------------------------------


def test_conflicts_endpoint_reports_both_sides(tmp_path: Path) -> None:
    from mas.agents.writer import Answer, ConflictOutcome
    from mas.contracts import new_claim_id, new_run_id, new_source_id
    from mas.ledger.models import ConflictRecord, ConflictValue
    from mas.runtime.state import SourceRef

    with api_client(tmp_path) as (client, manager, _providers):
        _assert_conflicts_endpoint(client, manager, Answer, ConflictOutcome, ConflictRecord, ConflictValue, SourceRef, new_claim_id, new_run_id, new_source_id)


def test_conflicts_endpoint_reports_a_qualitative_contradiction(tmp_path: Path) -> None:
    from mas.agents.writer import Answer, ConflictOutcome
    from mas.contracts import new_claim_id, new_run_id, new_source_id
    from mas.ledger.models import (
        ConflictRecord,
        ConflictValue,
        QualitativeVerdict,
    )
    from mas.runtime.state import SourceRef

    with api_client(tmp_path) as (client, manager, _providers):
        resigned, stayed = new_claim_id(), new_claim_id()
        source_a, source_b = new_source_id(), new_source_id()
        quote_a = "The chief executive has resigned from the company."
        quote_b = "The chief executive remains in the job, the company said."
        state = RunState.new("Did the chief executive resign?", run_id=new_run_id())
        state.sources = [
            SourceRef(
                source_id=source_a,
                url="https://fixture.test/resigned",
                final_url="https://fixture.test/resigned",
            ),
            SourceRef(
                source_id=source_b,
                url="https://fixture.test/stayed",
                final_url="https://fixture.test/stayed",
            ),
        ]
        state.conflicts = [
            ConflictRecord(
                group_id="q_test",
                kind="qualitative_contradiction",
                subject="chief executive",
                subject_label="chief executive",
                metric="",
                period="",
                period_label="",
                unit="",
                values=[
                    ConflictValue(
                        claim_id=resigned,
                        source_id=source_a,
                        value=0.0,
                        display=quote_a,
                        text=quote_a,
                        quote=quote_a,
                    ),
                    ConflictValue(
                        claim_id=stayed,
                        source_id=source_b,
                        value=0.0,
                        display=quote_b,
                        text=quote_b,
                        quote=quote_b,
                    ),
                ],
                judgement=QualitativeVerdict(
                    pair_id="p_test",
                    label="contradicts",
                    reason="one says he left; the other says he is still in the job",
                    quote_a=quote_a,
                    quote_b=quote_b,
                    offset_a=0,
                    offset_b=0,
                ),
            )
        ]
        state.answer = Answer(
            text="The two sources disagree.",
            word_count=4,
            conflicts=[
                ConflictOutcome(
                    group_id="q_test",
                    kind="qualitative_contradiction",
                    claim_ids=[resigned, stayed],
                    values=[quote_a, quote_b],
                    source_ids=[source_a, source_b],
                    handling="presented",
                )
            ],
        )
        state.status = "succeeded"
        state.phase = "finish"
        state.conflicted = True
        state.outcome = "succeeded (conflicted)"
        manager.store.create_run(state)
        manager.store.save_state(state)

        payload = client.get(f"/runs/{state.run_id}/conflicts").json()
        assert payload["count"] == 1
        assert payload["outcome"] == "succeeded (conflicted)"
        record = payload["conflicts"][0]
        assert record["kind"] == "qualitative_contradiction"
        assert record["claim_ids"] == [resigned, stayed]
        assert record["judgement"]["label"] == "contradicts"
        assert record["judgement"]["method"] == "model"
        assert record["judgement"]["offset_a"] == 0
        assert record["values"][0]["source_url"] == "https://fixture.test/resigned"
        assert record["values"][1]["source_url"] == "https://fixture.test/stayed"

        detail = client.get(f"/runs/{state.run_id}").json()
        assert detail["summary"]["conflicts"] == 1
        assert detail["conflicts"][0]["kind"] == "qualitative_contradiction"


def _assert_conflicts_endpoint(  # noqa: PLR0913, PLR0917 - the test's inputs are explicit
    client: TestClient,
    manager: RunManager,
    Answer: Any,
    ConflictOutcome: Any,
    ConflictRecord: Any,
    ConflictValue: Any,
    SourceRef: Any,
    new_claim_id: Any,
    new_run_id: Any,
    new_source_id: Any,
) -> None:
    low, high = new_claim_id(), new_claim_id()
    source_a, source_b = new_source_id(), new_source_id()
    state = RunState.new("Which battery electric vehicle share is right?", run_id=new_run_id())
    state.sources = [
        SourceRef(source_id=source_a, url="https://fixture.test/low", final_url="https://fixture.test/low"),
        SourceRef(source_id=source_b, url="https://fixture.test/high", final_url="https://fixture.test/high"),
    ]
    state.conflicts = [
        ConflictRecord(
            group_id="g_test",
            kind="value_mismatch",
            subject="battery electric vehicle of us light duty vehicle",
            subject_label="battery electric vehicle sales of the U.S. light-duty vehicle market",
            metric="share",
            period="q2:2024",
            period_label="2Q24",
            unit="percent",
            values=[
                ConflictValue(claim_id=low, source_id=source_a, value=7.1, display="7.1%"),
                ConflictValue(claim_id=high, source_id=source_b, value=7.4, display="7.4%"),
            ],
            relative_difference=0.040541,
            tolerance=0.01,
        )
    ]
    state.answer = Answer(
        text="The sources disagree.",
        word_count=3,
        conflicts=[
            ConflictOutcome(
                group_id="g_test",
                kind="value_mismatch",
                claim_ids=[low, high],
                values=["7.1%", "7.4%"],
                source_ids=[source_a, source_b],
                handling="presented",
            )
        ],
    )
    state.status = "succeeded"
    state.phase = "finish"
    state.conflicted = True
    state.outcome = "succeeded (conflicted)"
    manager.store.create_run(state)
    manager.store.save_state(state)

    detail = client.get(f"/runs/{state.run_id}").json()
    assert detail["summary"]["conflicts"] == 1
    assert detail["summary"]["outcome"] == "succeeded (conflicted)"
    assert detail["state"]["outcome"] == "succeeded (conflicted)"
    assert detail["conflicts"][0]["values"][0]["source_url"] == "https://fixture.test/low"

    payload = client.get(f"/runs/{state.run_id}/conflicts").json()
    assert payload["count"] == 1
    assert payload["outcome"] == "succeeded (conflicted)"
    assert payload["conflicts"][0]["claim_ids"] == [low, high]
    assert payload["conflicts"][0]["values"][1]["source_url"] == "https://fixture.test/high"

    rows = client.get("/runs").json()["runs"]
    row = next(item for item in rows if item["run_id"] == state.run_id)
    assert row["conflicts"] == 1
    assert row["outcome"] == "succeeded (conflicted)"

    missing = client.get("/runs/run_does_not_exist/conflicts")
    assert missing.status_code == 404


# ---------------------------------------------------------------------------
# Phase 15: a run can refuse the cache, and only a research run has one.
# ---------------------------------------------------------------------------


def test_a_run_can_be_submitted_fresh_and_the_state_says_so(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        response = client.post("/runs", json={"question": QUESTION, "fresh": True})
        assert response.status_code == 202, response.text
        run_id = str(response.json()["run_id"])
        body = wait_terminal(client, run_id, {"succeeded"})
        assert body["state"]["fresh"] is True
        assert body["summary"]["fresh"] is True
        assert body["summary"]["sources_reused"] == 0
        events = client.get(f"/runs/{run_id}/trace?since_seq=0").json()["events"]
        assert "cache.bypassed" in {event["kind"] for event in events}


def test_a_run_submitted_without_fresh_does_not_bypass_the_cache(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        run_id = start_run(client)
        body = wait_terminal(client, run_id, {"succeeded"})
        assert body["state"]["fresh"] is False
        assert body["summary"]["fresh"] is False
        events = client.get(f"/runs/{run_id}/trace?since_seq=0").json()["events"]
        assert "cache.bypassed" not in {event["kind"] for event in events}


def test_fresh_on_a_build_is_refused_rather_than_ignored(tmp_path: Path) -> None:
    with api_client(tmp_path) as (client, _manager, _providers):
        response = client.post(
            "/runs", json={"mode": "build", "brief": "a page about Acme", "fresh": True}
        )
        assert response.status_code == 422
        assert response.json()["error"]["kind"] == "invalid_request"
