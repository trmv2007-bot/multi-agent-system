"""The computer API: permission, the audit, captures, and voice 501s.

Everything here runs against the real app with ``MAS_PROVIDER=stub``: the
engine, trace and registry are real, the model is scripted and the desktop is
:class:`~mas.tools.computer.FakeBackend` (stub mode selects it). No test in this
file touches the real mouse.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.runtime.state import TERMINAL_STATUSES
from mas.settings import Settings, load_settings

TASK = "Save the draft and open the report"
WAIT_S = 30.0


def stub_settings(workdir: Path) -> Settings:
    return load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_COMPUTER__CAPTURE_DIR": str(workdir / "captures"),
            "MAS_COMPUTER__SETTLE_MS": "0",
            "MAS_STUB__DELAY_S": "0",
            "MAS_BUDGETS__RUN_DEADLINE_S": "60",
        },
    )


@contextmanager
def stub_client(workdir: Path) -> Iterator[TestClient]:
    app = create_app(settings=stub_settings(workdir), config=ApiConfig(host="127.0.0.1"))
    with TestClient(app) as client:
        yield client
    app.state.manager.close()


def wait_terminal(client: TestClient, run_id: str) -> dict:
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        detail = client.get(f"/runs/{run_id}").json()
        if detail["state"]["status"] in TERMINAL_STATUSES:
            return detail
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish in {WAIT_S}s")


def start_computer(client: TestClient, **extra: object) -> str:
    body = {"mode": "computer", "task": TASK, "allow_computer": True, **extra}
    response = client.post("/runs", json=body)
    assert response.status_code == 202, response.text
    return str(response.json()["run_id"])


def test_a_computer_run_without_permission_is_403(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        response = client.post("/runs", json={"mode": "computer", "task": TASK})
        assert response.status_code == 403
        error = response.json()["error"]
        assert error["kind"] == "computer_not_allowed"
        assert "allow_computer" in error["message"]
        assert client.get("/runs").json()["count"] == 0


def test_a_computer_run_needs_a_task_and_rejects_a_question(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        missing = client.post("/runs", json={"mode": "computer", "allow_computer": True})
        assert missing.status_code == 422
        wrong = client.post(
            "/runs",
            json={"mode": "computer", "question": TASK, "allow_computer": True},
        )
        assert wrong.status_code == 422


def test_allow_computer_is_refused_on_a_research_run(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        response = client.post("/runs", json={"question": "what?", "allow_computer": True})
        assert response.status_code == 422


def test_the_run_records_the_permission_and_its_actions(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        run_id = start_computer(client, max_actions=6)
        detail = wait_terminal(client, run_id)
        state = detail["state"]
        assert state["mode"] == "computer"
        assert state["allow_computer"] is True
        assert state["status"] == "succeeded"
        assert state["computer_stop_reason"] == "done"
        assert state["computer_actions"] == 4

        audit = client.get(f"/runs/{run_id}/actions").json()
        assert audit["allowed"] is True
        assert [row["index"] for row in audit["actions"]] == [1, 2, 3, 4]
        assert [row["outcome"] for row in audit["actions"]] == ["ok"] * 4
        assert [row["action"] for row in audit["actions"]] == [
            "mouse.click",
            "mouse.click",
            "keyboard.type",
            "keyboard.key",
        ]
        for row in audit["actions"]:
            assert row["requested_seq"] < row["completed_seq"]
        assert audit["budget"] == {"max": 6, "used": 4, "remaining": 2}
        assert audit["models"] == [
            {"role": "computer", "provider": "stub", "model": "stub-scripted", "calls": 3}
        ]
        assert audit["stop_reason"] == "done"
        assert audit["done"] is True
        assert len(audit["captures"]) == 3

        started = client.get(f"/runs/{run_id}/trace?since_seq=0&limit=500").json()
        first = started["events"][0]
        assert first["payload"]["allow_computer"] is True


def test_captures_are_served_by_recorded_name_only(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        run_id = start_computer(client)
        wait_terminal(client, run_id)
        audit = client.get(f"/runs/{run_id}/actions").json()
        name = audit["captures"][-1]["name"]
        response = client.get(f"/runs/{run_id}/captures/{name}")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(b"\x89PNG")
        missing = client.get(f"/runs/{run_id}/captures/capture-9999.png")
        assert missing.status_code == 404
        traversal = client.get(f"/runs/{run_id}/captures/..png")
        assert traversal.status_code in (400, 404, 422)


def test_a_research_run_has_no_actions_and_no_captures(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        response = client.post("/runs", json={"question": "what?", "max_sources": 2})
        assert response.status_code == 202
        run_id = str(response.json()["run_id"])
        wait_terminal(client, run_id)
        audit = client.get(f"/runs/{run_id}/actions").json()
        assert audit["actions"] == []
        assert audit["captures"] == []
        assert client.get(f"/runs/{run_id}/captures/capture-0001.png").status_code == 404


def test_the_voice_endpoints_are_501_without_the_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mas.voice

    def missing(name: str) -> object:
        raise ImportError(f"{name} is not installed")

    monkeypatch.setattr(mas.voice, "_import", missing)
    with stub_client(tmp_path) as client:
        audio = client.post(
            "/voice/transcribe",
            files={"audio": ("speech.webm", b"fake audio", "audio/webm")},
        )
        assert audio.status_code == 501, audio.text
        assert audio.json()["error"]["kind"] == "voice_unavailable"
        assert "voice" in audio.json()["error"]["message"].lower()

        speak = client.post("/voice/speak", json={"text": "hello"})
        assert speak.status_code == 501, speak.text
        assert speak.json()["error"]["kind"] == "voice_unavailable"

        # The app still works: the extra is optional, not a startup dependency.
        assert client.get("/health").status_code == 200


def test_an_unusable_clip_is_a_422_not_a_claim_that_voice_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad upload is a request problem, not "this server cannot do speech"."""
    import mas.api.app as app_module
    from mas.voice import VoiceUnavailable

    async def refusing(audio: bytes, filename: str = "", *, settings: object = None) -> str:
        raise VoiceUnavailable("input", "the clip could not be decoded as audio (InvalidDataError)")

    monkeypatch.setattr(app_module, "transcribe", refusing)
    with stub_client(tmp_path) as client:
        response = client.post(
            "/voice/transcribe",
            files={"audio": ("junk.webm", b"not audio", "audio/webm")},
        )
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["kind"] == "invalid_request"
    assert "could not be decoded" in error["message"]


def test_the_api_index_names_the_computer_and_voice_routes(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        paths = {item["path"] for item in client.get("/api").json()["endpoints"]}
        assert "/runs/{run_id}/actions" in paths
        assert "/runs/{run_id}/captures/{name}" in paths
        assert "/voice/transcribe" in paths
        assert "/voice/speak" in paths


def test_the_default_action_budget_is_forty(tmp_path: Path) -> None:
    """The default is the measured one, and it reaches the API and the run."""
    with stub_client(tmp_path) as client:
        run_id = start_computer(client)
        wait_terminal(client, run_id)
        audit = client.get(f"/runs/{run_id}/actions").json()
        assert audit["budget"] == {"max": 40, "used": 4, "remaining": 36}
        detail = client.get(f"/runs/{run_id}").json()
        assert detail["state"]["computer_max_actions"] == 40
