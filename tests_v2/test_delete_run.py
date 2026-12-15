"""Deleting a run: its own records go, shared captures stay (phase 37).

The API's delete is one request with three stores: the SQLite state row (and
its node history and saved name), the run's trace directory and its ledger
file. This module proves the three are gone together, that a live run is
refused rather than half-deleted, and that a captured page a ledger could cite
is untouched - so the only deleter of a capture remains ``mas cache prune``.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.ledger.snapshots import SnapshotStore
from mas.settings import Settings, load_settings

QUESTION = "How did Acme grow in 2021?"
TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}
TERMINAL_EVENTS = {"run.finished", "run.failed", "run.cancelled"}
WAIT_S = 60.0


def api_settings(workdir: Path) -> Settings:
    return load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_BUDGETS__RUN_DEADLINE_S": "60",
        },
    )


@contextmanager
def client(workdir: Path) -> Iterator[tuple[TestClient, Settings]]:
    settings = api_settings(workdir)
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    with TestClient(app) as test:
        yield test, settings


def await_run(test: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        detail = test.get(f"/runs/{run_id}").json()
        if detail["summary"]["status"] in TERMINAL:
            events = test.get(f"/runs/{run_id}/trace").json()["events"]
            if events and events[-1]["kind"] in TERMINAL_EVENTS:
                return detail
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish")


def start_run(test: TestClient) -> str:
    response = test.post("/runs", json={"question": QUESTION})
    assert response.status_code == 202, response.text
    return str(response.json()["run_id"])


def test_delete_removes_the_state_row_trace_and_ledger_and_keeps_captures(
    tmp_path: Path,
) -> None:
    with client(tmp_path) as (test, settings):
        run_id = start_run(test)
        await_run(test, run_id)
        sources = test.get(f"/runs/{run_id}/sources").json()["sources"]
        captured = [source["sha256"] for source in sources if source["sha256"]]
        assert captured, "the scripted run captured at least one page"

        saved = test.post(f"/runs/{run_id}/save", json={"title": "a named answer"})
        assert saved.status_code == 200, saved.text

        response = test.delete(f"/runs/{run_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["deleted"] is True
        assert body["saved"] is True
        assert body["trace_events"] > 0
        assert body["ledger_lines"] > 0

        assert test.get(f"/runs/{run_id}").status_code == 404
        assert test.get("/runs").json()["count"] == 0
        assert test.get("/saved").json()["count"] == 0
        assert not (settings.trace_dir / "runs" / run_id).exists()
        assert not (settings.ledger_dir / "runs" / run_id).exists()

        # The captured object is shared evidence: another run's ledger may cite
        # it, and pruning it is mas cache prune's decision, not a run delete's.
        snapshots = SnapshotStore(settings.ledger_dir)
        assert snapshots.get(captured[0]), "the captured page survives the delete"

        assert test.delete(f"/runs/{run_id}").status_code == 404


def test_delete_a_live_run_is_refused_then_works_after_stop(tmp_path: Path) -> None:
    with client(tmp_path) as (test, _):
        run_id = start_run(test)
        refused = test.delete(f"/runs/{run_id}")
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["kind"] == "run_active"
        assert "can be deleted once it has stopped" in refused.json()["error"]["message"]
        assert test.get(f"/runs/{run_id}").status_code == 200

        await_run(test, run_id)
        accepted = test.delete(f"/runs/{run_id}")
        assert accepted.status_code == 200, accepted.text
        assert test.get(f"/runs/{run_id}").status_code == 404


def test_delete_refuses_an_id_that_never_existed(tmp_path: Path) -> None:
    with client(tmp_path) as (test, _):
        response = test.delete("/runs/run_does_not_exist")
        assert response.status_code == 404
        assert response.json()["error"]["kind"] == "not_found"


def test_the_delete_route_is_in_the_api_index(tmp_path: Path) -> None:
    with client(tmp_path) as (test, _):
        paths = {(item["method"], item["path"]) for item in test.get("/api").json()["endpoints"]}
        assert ("DELETE", "/runs/{run_id}") in paths
