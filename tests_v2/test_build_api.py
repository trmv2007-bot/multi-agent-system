"""The build additions to the HTTP API: files, the artifact, and cancellation.

The app, manager, engine and stores are real. ``MAS_PROVIDER=stub`` scripts the
model and the web, so every case runs offline.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.runtime.build import build_workspace
from mas.runtime.state import TERMINAL_STATUSES
from mas.settings import Settings, load_settings

WAIT_S = 30.0
BRIEF = "Write a docs page about the build runtime. [review]"


def api_settings(workdir: Path, **extra: str) -> Settings:
    environ = {
        "MAS_PROVIDER": "stub",
        "MAS_TRACE_DIR": str(workdir / "traces"),
        "MAS_LEDGER_DIR": str(workdir / "ledger"),
        "MAS_STATE_DIR": str(workdir / "state"),
        "MAS_BUILD_DIR": str(workdir / "builds"),
        "MAS_BUDGETS__RUN_DEADLINE_S": "60",
        **extra,
    }
    return load_settings(env_file=None, environ=environ)


@contextmanager
def client_for(workdir: Path, **extra: str) -> Iterator[TestClient]:
    app = create_app(settings=api_settings(workdir, **extra), config=ApiConfig(host="127.0.0.1"))
    with TestClient(app) as client:
        yield client


def wait_status(client: TestClient, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        body = client.get(f"/runs/{run_id}").json()
        if body["summary"]["status"] in TERMINAL_STATUSES:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} never reached a terminal state")


def start_build(client: TestClient, brief: str = BRIEF) -> str:
    response = client.post("/runs", json={"mode": "build", "brief": brief})
    assert response.status_code == 202, response.text
    return str(response.json()["run_id"])


def test_a_build_is_accepted_and_its_files_are_served(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        run_id = start_build(client)
        detail = wait_status(client, run_id)
        assert detail["summary"]["status"] == "succeeded"
        assert detail["state"]["mode"] == "build"
        assert detail["state"]["build_title"]
        assert [section["status"] for section in detail["state"]["build_sections"]] == [
            "drafted",
            "fixed",
            "drafted",
        ]
        listing = client.get(f"/runs/{run_id}/files").json()
        paths = [item["path"] for item in listing["files"]]
        assert listing["page"] == "page.html"
        assert "page.html" in paths
        assert sum(1 for path in paths if path.startswith("sections/")) == 3
        assert listing["count"] == len(paths)

        page = client.get(f"/runs/{run_id}/files/page.html")
        assert page.status_code == 200
        assert page.json()["text"].startswith("<!doctype html>")
        assert page.json()["bytes"] == len(page.json()["text"].encode("utf-8"))

        fragment = client.get(f"/runs/{run_id}/files/sections/details.html")
        assert fragment.status_code == 200
        assert "Details" in fragment.json()["text"]


def test_the_artifact_has_a_csp_and_no_script(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        run_id = start_build(client)
        wait_status(client, run_id)
        response = client.get(f"/runs/{run_id}/artifacts/page.html")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        csp = response.headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "script-src" not in csp
        assert response.headers["x-content-type-options"] == "nosniff"
        assert "<script" not in response.text.lower()


def test_file_reads_refuse_traversal_missing_and_non_text(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        run_id = start_build(client)
        detail = wait_status(client, run_id)
        assert detail["summary"]["status"] == "succeeded"
        traversal = client.get(f"/runs/{run_id}/files/..%2f..%2fsecret.txt")
        assert traversal.status_code in {400, 404}
        assert "error" in traversal.json()
        missing = client.get(f"/runs/{run_id}/files/sections/nope.html")
        assert missing.status_code == 404
        assert missing.json()["error"]["kind"] == "not_found"

        workspace = build_workspace(api_settings(tmp_path), run_id)
        (workspace / "sections" / "binary.bin").write_bytes(b"\xff\xfe\x00")
        binary = client.get(f"/runs/{run_id}/files/sections/binary.bin")
        assert binary.status_code == 415
        assert binary.json()["error"]["kind"] == "unsupported_media_type"

        (workspace / "sections" / "large.html").write_text("x" * 1_000_001, encoding="utf-8")
        large = client.get(f"/runs/{run_id}/files/sections/large.html")
        assert large.status_code == 413
        assert large.json()["error"]["kind"] == "file_too_large"


def test_a_research_run_has_no_build_workspace(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        response = client.post("/runs", json={"question": "How did Acme grow?"})
        assert response.status_code == 202
        run_id = str(response.json()["run_id"])
        assert client.get(f"/runs/{run_id}/files").status_code == 404
        assert client.get(f"/runs/{run_id}/files/page.html").status_code == 404
        assert client.get(f"/runs/{run_id}/artifacts/page.html").status_code == 404


def test_submit_validates_brief_and_question(tmp_path: Path) -> None:
    with client_for(tmp_path) as client:
        assert client.post("/runs", json={"mode": "build"}).status_code == 422
        assert client.post("/runs", json={"mode": "build", "brief": ""}).status_code == 422
        assert client.post("/runs", json={"question": "q", "brief": "b"}).status_code == 422
        assert client.post("/runs", json={}).status_code == 422
        # A build may spell its brief as the question, because both become the
        # run's visible question; the explicit field is preferred.
        response = client.post("/runs", json={"mode": "build", "question": "a small page"})
        assert response.status_code == 202
        run_id = str(response.json()["run_id"])
        body = wait_status(client, run_id)
        assert body["state"]["question"] == "a small page"


def test_one_build_can_be_cancelled_without_touching_another(tmp_path: Path) -> None:
    with client_for(tmp_path, MAS_STUB__DELAY_S="0.2") as client:
        first = start_build(client, "Write the first long page. [review]")
        deadline = time.monotonic() + WAIT_S
        while time.monotonic() < deadline:
            if client.get("/health").json()["queue"]["active_run_id"] == first:
                break
            time.sleep(0.02)
        second = start_build(client, "Write the second long page. [review]")
        cancelled = client.post(f"/runs/{second}/cancel")
        assert cancelled.status_code == 202
        second_body = wait_status(client, second)
        first_body = wait_status(client, first)
        assert second_body["summary"]["status"] == "cancelled", (
            second_body["summary"]["phase"],
            second_body["summary"]["error"],
        )
        assert first_body["summary"]["status"] == "succeeded", first_body["summary"]
        kinds = [event["kind"] for event in client.get(f"/runs/{second}/trace").json()["events"]]
        assert "run.cancelled" in kinds
        assert "run.finished" not in kinds
        assert client.get(f"/runs/{first}/files").status_code == 200
        never_ran = client.get(f"/runs/{second}/files")
        assert never_ran.status_code == 200
        assert never_ran.json()["count"] == 0
