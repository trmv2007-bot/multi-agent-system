"""The CLI's small surface: listing, cancelling, and a table that fits."""

from __future__ import annotations

from pathlib import Path

import pytest

from mas.runtime import cli
from mas.runtime.engine import RunStore
from mas.runtime.state import RunState

RUN = "run_01M90RM4WMNRYCF223PDCRZDKG"


@pytest.fixture
def runtime_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("MAS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MAS_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setenv("MAS_LEDGER_DIR", str(tmp_path / "ledger"))
    return tmp_path


def test_runs_says_so_when_there_are_none(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["runs"]) == 0
    assert "no runs" in capsys.readouterr().out


def test_cancel_of_an_unknown_run_fails(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["cancel", "run_missing"]) == 1
    assert "no such run" in capsys.readouterr().out


def test_cancel_of_a_known_run_sets_the_flag(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with RunStore(runtime_dirs / "state") as store:
        store.create_run(RunState.new("q", mode="research", run_id=RUN))
    assert cli.main(["cancel", RUN]) == 0
    assert "next node boundary" in capsys.readouterr().out
    with RunStore(runtime_dirs / "state") as store:
        assert store.cancel_requested(RUN) is True
        assert store.cancel_by(RUN) == "cli"


def test_runs_lists_a_stored_run(runtime_dirs: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with RunStore(runtime_dirs / "state") as store:
        store.create_run(RunState.new("How did Acme grow?", mode="research", run_id=RUN))
    assert cli.main(["runs"]) == 0
    out = capsys.readouterr().out
    assert RUN in out
    assert "research" in out
    assert "running" in out


def test_resume_of_a_succeeded_run_is_refused(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with RunStore(runtime_dirs / "state") as store:
        state = RunState.new("q", mode="research", run_id=RUN)
        state.status = "succeeded"
        store.create_run(state)
    assert cli.main(["resume", RUN]) == 1
    assert "cannot resume" in capsys.readouterr().out


def test_the_table_pads_columns() -> None:
    table = cli._table(("A", "BB"), [("longer", "x"), ("y", "zzz")])
    lines = table.splitlines()
    assert set(lines[0]) >= {"A", "B"}
    assert lines[1].startswith("longer")
    assert lines[2].startswith("y")


def test_an_unknown_mode_is_rejected() -> None:
    with pytest.raises(SystemExit):
        cli.main(["run", "q", "--mode", "build"])
