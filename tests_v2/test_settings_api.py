"""The settings panel's round trip (phase 37).

The API writes the fields it owns to the same ``.env`` the CLI's
``load_settings`` reads, applies the new values to the manager at once, and
refuses a value whose environment variable is set - because the process
environment wins over the file by design. Every change here is made against a
temporary file and a temporary store; no live ``.env`` is read or written.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.settings import Settings, load_settings


def api_settings(workdir: Path) -> Settings:
    return load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
        },
    )


@contextmanager
def client(workdir: Path) -> Iterator[TestClient]:
    settings = api_settings(workdir)
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    with TestClient(app) as test:
        yield test


def test_settings_round_trip_through_the_file_the_cli_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    monkeypatch.setenv("MAS_ENV_FILE", str(env_file))
    with client(tmp_path) as test:
        current = test.get("/settings")
        assert current.status_code == 200
        assert current.json()["env_file"] == str(env_file.resolve())

        body = {
            "defaults": {"mode": "build", "max_sources": 6},
            "concurrency": {"default": 2, "per_provider": {"gateway": 2}},
            "cache": {"enabled": False, "max_age_s": 0},
            "computer": {
                "enabled": False,
                "max_actions": 4,
                "model": "pooled-deepseek",
            },
            "roles": {
                "write": [
                    {"provider": "gateway", "model": "pooled-model"},
                    {"provider": "gateway", "model": "pooled-deepseek"},
                ]
            },
        }
        written = test.post("/settings", json=body)
        assert written.status_code == 200, written.text
        saved = written.json()["saved"]
        assert "MAS_DEFAULTS__MODE" in saved
        assert "MAS_CACHE__ENABLED" in saved
        assert "MAS_ROLES" in saved

        effective = written.json()["settings"]
        assert effective["defaults"] == {"mode": "build", "max_sources": 6}
        assert effective["cache"]["enabled"] is False
        assert effective["computer"]["enabled"] is False
        assert effective["computer"]["max_actions"] == 4
        assert effective["computer"]["model"] == "pooled-deepseek"
        assert effective["concurrency"]["default"] == 2
        assert effective["roles"]["write"][1]["model"] == "pooled-deepseek"

        # The CLI process is a separate process in life: prove the same file
        # through the same loader it uses, with no environment of its own.
        cli = load_settings(env_file=env_file, environ={})
        assert cli.defaults.mode == "build"
        assert cli.defaults.max_sources == 6
        assert cli.cache.enabled is False
        assert cli.cache.max_age_s == 0
        assert cli.concurrency.default == 2
        assert cli.concurrency.per_provider["gateway"] == 2
        assert cli.computer.enabled is False
        assert cli.computer.max_actions == 4
        assert cli.computer.model == "pooled-deepseek"
        assert cli.roles["write"][1].model == "pooled-deepseek"

        # A RESTART sees the file without the API having to remember anything.
        again = test.get("/settings").json()
        assert again["defaults"]["mode"] == "build"
        assert again["cache"]["enabled"] is False


def test_environment_wins_and_the_panel_says_which_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAS_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setenv("MAS_CACHE__ENABLED", "true")
    settings = load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(tmp_path / "traces"),
            "MAS_LEDGER_DIR": str(tmp_path / "ledger"),
            "MAS_STATE_DIR": str(tmp_path / "state"),
            "MAS_CACHE__ENABLED": "true",
        },
    )
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    with TestClient(app) as test:
        shown = test.get("/settings").json()
        assert shown["cache"]["enabled"] is True
        assert "MAS_CACHE__ENABLED" in shown["environment"]

        refused = test.post("/settings", json={"cache": {"enabled": False}})
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["kind"] == "env_override"
        assert "MAS_CACHE__ENABLED" in refused.json()["error"]["message"]

        # A different field in the same group may still be written.
        allowed = test.post("/settings", json={"cache": {"max_age_s": 60}})
        assert allowed.status_code == 200, allowed.text
        assert "MAS_CACHE__MAX_AGE_S" in allowed.json()["saved"]


def test_a_bad_value_is_a_sentence_and_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    monkeypatch.setenv("MAS_ENV_FILE", str(env_file))
    with client(tmp_path) as test:
        response = test.post("/settings", json={"defaults": {"max_sources": 99}})
        assert response.status_code == 422
        error = response.json()["error"]
        assert error["kind"] == "invalid_request"
        assert "less than or equal to 10" in error["message"]
        assert not env_file.exists()

        unknown = test.post("/settings", json={"roles": {"invented": [{"provider": "gateway"}]}})
        assert unknown.status_code == 422
        assert "unknown role" in unknown.json()["error"]["message"]

        empty = test.post("/settings", json={"roles": {"write": []}})
        assert empty.status_code == 422
        assert "at least one" in empty.json()["error"]["message"]


def test_default_mode_and_source_cap_reach_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAS_ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.delenv("MAS_DEFAULTS__MODE", raising=False)
    monkeypatch.delenv("MAS_DEFAULTS__MAX_SOURCES", raising=False)
    with client(tmp_path) as test:
        written = test.post(
            "/settings",
            json={"defaults": {"mode": "research", "max_sources": 2}},
        )
        assert written.status_code == 200, written.text
        manager = test.app.state.manager
        seen: dict[str, object] = {}
        original = manager.submit

        def recording(question: str, **kwargs: object) -> object:
            seen.update(kwargs)
            return original(question, **kwargs)

        manager.submit = recording  # type: ignore[method-assign]
        response = test.post("/runs", json={"question": "How did Acme grow?"})
        assert response.status_code == 202, response.text
        # No mode and no max_sources in the body: the defaults decide, before
        # the run's own state or the worker sees anything.
        assert seen["mode"] == "research"
        assert seen["max_sources"] == 2
        run_id = response.json()["run_id"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            detail = test.get(f"/runs/{run_id}").json()
            if detail["summary"]["status"] in {
                "succeeded",
                "failed",
                "cancelled",
                "interrupted",
            }:
                break
            time.sleep(0.05)
        detail = test.get(f"/runs/{run_id}").json()
        assert detail["state"]["mode"] == "research"


def test_the_writer_preserves_unmanaged_bytes_and_never_echoes_the_secret(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = b"fake-credential-value-1234567890"
    crlf = bytes((13, 10))
    lines = [
        b"# Rishi's live credentials",
        b"KEYPOOL_API_KEY='" + secret + b"'",
        b"KEYPOOL_EXTRA='a quoted secret may span",
        b"MAS_CACHE__ENABLED=inside-the-secret",
        b"more than one line'",
        b"",
        b"MAS_GATEWAY__BASE_URL='http://127.0.0.1:8787/v1'",
        b"MAS_CACHE__MAX_AGE_S='1234'",
        b"KEYPOOL_BASE_URL='http://127.0.0.1:8787/v1'",
        b"KEYPOOL_MODEL='pooled-model'",
        b"UNQUOTED_NOTE=it's fine unquoted",
        b"# an unrelated comment stays here",
        b"MAS_OLLAMA_ENABLED='false'",
    ]
    original = crlf.join(lines) + crlf
    env_file = tmp_path / ".env"
    env_file.write_bytes(original)
    monkeypatch.setenv("MAS_ENV_FILE", str(env_file))

    caplog.set_level(logging.DEBUG)
    with client(tmp_path) as test:
        response = test.post(
            "/settings",
            json={"cache": {"enabled": False, "max_age_s": 600}},
        )
        shown = test.get("/settings")

    assert response.status_code == 200, response.text
    # The managed line changed; the missing managed key was appended with the
    # file's own CRLF style. Every other byte is the original's.
    expected = (
        original.replace(b"MAS_CACHE__MAX_AGE_S='1234'", b"MAS_CACHE__MAX_AGE_S='600'")
        + b"MAS_CACHE__ENABLED='false'"
        + crlf
    )
    assert env_file.read_bytes() == expected

    # The secret line and every unrelated line are byte-for-byte untouched.
    updated = env_file.read_bytes()
    assert b"KEYPOOL_API_KEY='" + secret + b"'" in updated
    assert b"MAS_CACHE__ENABLED=inside-the-secret" in updated
    for line in original.split(crlf):
        if line.startswith(b"MAS_CACHE__MAX_AGE_S="):
            continue
        assert line in updated.split(crlf)

    # Nothing the API answered or logged carries the secret or the raw file.
    for text in (response.text, shown.text, caplog.text):
        assert secret.decode() not in text
        assert "KEYPOOL_API_KEY" not in text
        assert "Rishi's live credentials" not in text


def test_the_writer_refuses_a_path_it_cannot_update_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "not-a-file"
    target.mkdir()
    monkeypatch.setenv("MAS_ENV_FILE", str(target))
    with client(tmp_path) as test:
        response = test.post("/settings", json={"cache": {"enabled": False}})
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["kind"] == "settings_write_refused"
    assert "not a regular file" in error["message"]
