"""The CLI's small surface: listing, cancelling, and a table that fits."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mas.runtime import cli
from mas.runtime.completeness import CompletenessReport, PeriodFlag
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


def test_the_run_report_separates_extracted_and_reused_claims() -> None:
    state = RunState.new("q", mode="research", run_id=RUN)
    state.counters.claims_extracted = 4
    state.counters.claims_reused = 7
    state.counters.claims_rejected = 1
    rows = dict(cli._report_rows(state, {"supported": 3}))
    assert rows["claims"] == "4 extracted, 7 reused, 1 rejected"


def test_the_completeness_row_names_period_flags() -> None:
    state = RunState.new("q", mode="research", run_id=RUN)
    state.completeness = CompletenessReport(
        period_flags=[
            PeriodFlag(
                claim_id="c_01M90RM4WMNRYCF223PDCRZDGZ",
                sentence_index=1,
                kind="claim_period_unquoted",
                periods=["2024-12"],
                claim_text="Acme grew in December 2024.",
                quote="Acme grew.",
            )
        ]
    )
    rows = dict(cli._report_rows(state, {}))
    assert rows["completeness"] == "1 period flag(s)"


def test_an_unknown_mode_is_rejected() -> None:
    with pytest.raises(SystemExit):
        cli.main(["run", "q", "--mode", "team"])


def test_a_computer_run_refuses_without_the_flag(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["run", "save the draft", "--mode", "computer"]) == 2
    out = capsys.readouterr().out
    assert "--allow-computer" in out
    # Nothing was created: no trace, no state row.
    store = RunStore(runtime_dirs / "state")
    try:
        assert store.list_runs() == []
    finally:
        store.close()


def test_resume_refuses_a_computer_run(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = RunStore(runtime_dirs / "state")
    try:
        state = RunState.new("save the draft", mode="computer", run_id=RUN)
        state.allow_computer = True
        store.create_run(state)
    finally:
        store.close()
    assert cli.main(["resume", RUN]) == 1
    out = capsys.readouterr().out
    assert "cannot resume" in out
    assert "computer run" in out


# ---------------------------------------------------------------------------
# Phase 15: `mas cache stats` and `mas cache prune`, and the run header.
# ---------------------------------------------------------------------------


def _captured(ledger: Path, text: str, *, days: int) -> str:
    """One capture, aged, written through the real store."""
    from datetime import timedelta

    from mas.contracts import utc_now
    from mas.ledger.snapshots import SnapshotStore
    from mas.tools.fetch import FetchResult

    body = text.encode("utf-8")
    result = FetchResult(
        url="https://fixture.test/acme",
        final_url="https://fixture.test/acme",
        status=200,
        content_type="text/plain",
        fetched_at=utc_now() - timedelta(days=days),
        body_sha256=__import__("hashlib").sha256(body).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=True,
    )
    return SnapshotStore(ledger).put(result).sha256


def test_cache_stats_reports_the_store(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sha256 = _captured(runtime_dirs / "ledger", "an old capture", days=10)
    assert cli.main(["cache", "stats"]) == 0
    out = capsys.readouterr().out
    assert "objects" in out
    assert "1 (16 B text" in out or "1 (" in out
    assert "captures of 1 URL" in out
    assert sha256[:8] not in out  # the table is counts, not addresses


def test_cache_prune_is_a_dry_run_until_yes(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mas.ledger.snapshots import SnapshotStore

    sha256 = _captured(runtime_dirs / "ledger", "an old capture", days=40)
    text_path = SnapshotStore(runtime_dirs / "ledger").text_path(sha256)

    assert cli.main(["cache", "prune", "--older-than", "30"]) == 0
    out = capsys.readouterr().out
    assert "would delete 1 object(s)" in out
    assert "dry run" in out
    assert text_path.is_file()

    assert cli.main(["cache", "prune", "--older-than", "30", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "deleted 1 object(s)" in out
    assert "0 object(s) remain" in out
    assert not text_path.exists()


def test_cache_prune_says_what_it_kept_for_a_claim(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mas.ledger.snapshots import SnapshotStore

    sha256 = _captured(runtime_dirs / "ledger", "an old capture a claim cites", days=40)
    ledger_path = runtime_dirs / "ledger" / "runs" / "run_x" / "ledger.jsonl"
    _write_claim(ledger_path, sha256)

    assert cli.main(["cache", "prune", "--older-than", "30", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "kept 1 object(s) a claim in a ledger cites" in out
    assert "deleted 0 object(s)" in out
    assert SnapshotStore(runtime_dirs / "ledger").text_path(sha256).is_file()


def test_cache_prune_refuses_two_answers(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["cache", "prune", "--older-than", "30", "--yes", "--dry-run"]) == 2
    assert "pick one" in capsys.readouterr().out


def _active_run(runtime_dirs: Path, status: str = "running") -> str:
    with RunStore(runtime_dirs / "state") as store:
        state = RunState.new("a question", mode="research", run_id=RUN)
        state.status = status
        store.create_run(state)
    return RUN


@pytest.mark.parametrize("status", ["running", "queued"])
def test_cache_prune_refuses_while_a_run_is_active(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    from mas.ledger.snapshots import SnapshotStore

    sha256 = _captured(runtime_dirs / "ledger", "an old capture a live run may reuse", days=40)
    text_path = SnapshotStore(runtime_dirs / "ledger").text_path(sha256)
    _active_run(runtime_dirs, status)

    assert cli.main(["cache", "prune", "--older-than", "30", "--yes"]) == 1
    out = capsys.readouterr().out
    assert "prune refused" in out
    assert RUN in out
    assert "still active" in out
    assert text_path.is_file(), "a refused prune deleted nothing"


def test_cache_prune_dry_run_is_allowed_while_a_run_is_active(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mas.ledger.snapshots import SnapshotStore

    sha256 = _captured(runtime_dirs / "ledger", "an old capture a live run may reuse", days=40)
    text_path = SnapshotStore(runtime_dirs / "ledger").text_path(sha256)
    _active_run(runtime_dirs)

    assert cli.main(["cache", "prune", "--older-than", "30", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would delete 1 object(s)" in out
    assert "dry run" in out
    assert text_path.is_file()


def test_cache_prune_force_overrides_a_live_run(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from mas.ledger.snapshots import SnapshotStore

    sha256 = _captured(runtime_dirs / "ledger", "an old capture a live run may reuse", days=40)
    text_path = SnapshotStore(runtime_dirs / "ledger").text_path(sha256)
    _active_run(runtime_dirs)

    assert cli.main(["cache", "prune", "--older-than", "30", "--yes", "--force"]) == 0
    out = capsys.readouterr().out
    assert "deleted 1 object(s)" in out
    assert not text_path.exists(), "--force is the deliberate override"


def _write_claim(path: Path, sha256: str) -> None:
    from mas.jsonl import append_json_line

    append_json_line(
        path,
        json.dumps(
            {
                "record": "claim",
                "claim": {
                    "claim_id": "c_x",
                    "run_id": "run_x",
                    "source_id": "s_x",
                    "source_sha256": sha256,
                    "text": "a claim",
                    "quote": "a claim",
                    "quote_offset": 0,
                    "extracted_by": "m",
                },
            }
        ),
    )


def test_the_run_header_says_the_cache_is_on(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that cannot reach a gateway still prints its cache decision first."""
    monkeypatch.setenv("MAS_PROVIDER", "stub")
    monkeypatch.setenv("MAS_BUDGETS__RUN_DEADLINE_S", "1")
    code = cli.main(["run", "How did Acme grow?", "--max-sources", "1"])
    out = capsys.readouterr().out
    assert "cache    on, reuse a capture younger than 7 days" in out
    assert code in (0, 1)
