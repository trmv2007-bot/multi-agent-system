"""Trace store: seq guarantees, one writer, torn-tail recovery, summarize."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from mas.contracts import EMPTY_DIGEST, ModelResponseEvent, RunStartedEvent
from mas.trace import (
    EVENTS_FILENAME,
    RunNotFoundError,
    TraceError,
    TraceLockedError,
    TraceStore,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[TraceStore]:
    trace = TraceStore(tmp_path / "trace")
    try:
        yield trace
    finally:
        trace.close()


def _progress(label: str = "working") -> dict[str, object]:
    return {"phase": "smoke", "done": 1, "total": 2, "label": label}


def _request(attempt: int) -> dict[str, object]:
    return {
        "role": "writer",
        "provider": "faulty",
        "model": "stub-1",
        "attempt": attempt,
        "prompt_tokens_est": 7,
    }


def _response() -> dict[str, object]:
    return {
        "role": "writer",
        "provider": "faulty",
        "model": "stub-1",
        "attempt": 2,
        "latency_ms": 5,
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "cost_usd": 0.001,
        "outcome": "ok",
    }


def _events_path(store: TraceStore, run_id: str) -> Path:
    return store.base / "runs" / run_id / EVENTS_FILENAME


def test_start_run_writes_run_started_first(store: TraceStore) -> None:
    run_id = store.start_run("pipeline", "digest-abc")
    assert run_id.startswith("run_")
    assert (store.base / "runs" / run_id).is_dir()
    events = list(store.read(run_id))
    assert len(events) == 1
    first = events[0]
    assert isinstance(first, RunStartedEvent)
    assert first.seq == 1
    assert first.payload.mode == "pipeline"
    assert first.payload.input_digest == "digest-abc"
    assert store.last_seq(run_id) == 1


def test_start_run_defaults_to_the_empty_digest(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    event = next(iter(store.read(run_id)))
    assert isinstance(event, RunStartedEvent)
    assert event.payload.input_digest == EMPTY_DIGEST


def test_append_assigns_gap_free_seq(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    for _ in range(10):
        store.append(run_id, "progress", _progress())
    events = list(store.read(run_id))
    assert [event.seq for event in events] == list(range(1, 12))
    assert store.last_seq(run_id) == 11


def test_every_append_is_on_disk_before_it_returns(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    store.append(run_id, "answer.delta", {"text": "hi"})
    lines = _events_path(store, run_id).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["kind"] == "answer.delta"


def test_read_since_seq(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    for _ in range(4):
        store.append(run_id, "progress", _progress())
    assert [event.seq for event in store.read(run_id, since_seq=3)] == [4, 5]
    assert [event.seq for event in store.read(run_id, since_seq=99)] == []


def test_read_returns_typed_events(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    store.append(run_id, "model.request", _request(1))
    store.append(run_id, "model.response", _response())
    events = list(store.read(run_id))
    assert isinstance(events[2], ModelResponseEvent)
    assert events[2].payload.outcome == "ok"


def test_index_has_one_row_per_event(store: TraceStore, tmp_path: Path) -> None:
    run_id = store.start_run("smoke")
    store.append(run_id, "progress", _progress())
    store.append(run_id, "answer.delta", {"text": "x"})
    connection = sqlite3.connect(tmp_path / "trace" / "index.db")
    try:
        rows = connection.execute(
            "SELECT seq, kind FROM events WHERE run_id = ? ORDER BY seq", (run_id,)
        ).fetchall()
    finally:
        connection.close()
    assert rows == [(1, "run.started"), (2, "progress"), (3, "answer.delta")]


def test_index_can_be_rebuilt_from_the_trace(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    for _ in range(3):
        store.append(run_id, "progress", _progress())
    indexed = store.rebuild_index(run_id)
    assert indexed == 4
    assert store.rebuild_index() == 4


def test_second_writer_in_the_same_process_is_refused(tmp_path: Path) -> None:
    base = tmp_path / "trace"
    first = TraceStore(base)
    second = TraceStore(base)
    try:
        run_id = first.start_run("smoke")
        with pytest.raises(TraceLockedError):
            second.append(run_id, "progress", _progress())
        first.close_run(run_id)
        event = second.append(run_id, "progress", _progress())
        assert event.seq == 2
    finally:
        first.close()
        second.close()


def test_second_writer_in_another_process_is_refused(tmp_path: Path) -> None:
    base = tmp_path / "trace"
    store = TraceStore(base)
    try:
        run_id = store.start_run("smoke")
        script = textwrap.dedent(
            f"""
            import sys
            sys.path.insert(0, {str(ROOT)!r})
            from mas.trace import TraceStore, TraceLockedError

            store = TraceStore({str(base)!r})
            try:
                store.append(
                    {run_id!r},
                    "progress",
                    {{"phase": "x", "done": 1, "total": 1, "label": "x"}},
                )
            except TraceLockedError:
                store.close()
                sys.exit(42)
            store.close()
            sys.exit(0)
            """
        )
        refused = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert refused.returncode == 42, refused.stderr
        store.close_run(run_id)
        accepted = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert accepted.returncode == 0, accepted.stderr
        assert store.last_seq(run_id) == 2
    finally:
        store.close()


def test_torn_final_line_reads_back_complete_events(tmp_path: Path) -> None:
    base = tmp_path / "trace"
    store = TraceStore(base)
    run_id = store.start_run("smoke")
    for _ in range(50):
        store.append(run_id, "progress", _progress())
    store.close()
    path = base / "runs" / run_id / EVENTS_FILENAME
    path.write_bytes(path.read_bytes()[:-12])

    reopened = TraceStore(base)
    try:
        events = list(reopened.read(run_id))
        assert len(events) == 50
        assert reopened.last_seq(run_id) == 50
        resumed = reopened.append(run_id, "progress", _progress("resumed"))
        assert resumed.seq == 51
        assert len(list(reopened.read(run_id))) == 51
    finally:
        reopened.close()


def test_truncated_file_never_raises(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    for _ in range(100):
        store.append(run_id, "progress", _progress())
    path = _events_path(store, run_id)
    raw = path.read_bytes()
    path.write_bytes(raw[: len(raw) // 3])
    events = list(store.read(run_id))
    assert 0 < len(events) < 101
    assert store.last_seq(run_id) == events[-1].seq


def test_garbage_line_ends_the_read_and_is_repaired_before_append(tmp_path: Path) -> None:
    base = tmp_path / "trace"
    store = TraceStore(base)
    run_id = store.start_run("smoke")
    for _ in range(5):
        store.append(run_id, "progress", _progress())
    store.close()
    path = base / "runs" / run_id / EVENTS_FILENAME
    with path.open("ab") as handle:
        handle.write(b"this is not json\n")

    reopened = TraceStore(base)
    try:
        assert len(list(reopened.read(run_id))) == 6
        resumed = reopened.append(run_id, "progress", _progress("after garbage"))
        assert resumed.seq == 7
        assert [event.seq for event in reopened.read(run_id)] == list(range(1, 8))
    finally:
        reopened.close()


def test_empty_trace_file_reads_as_empty(tmp_path: Path) -> None:
    base = tmp_path / "trace"
    store = TraceStore(base)
    run_id = store.start_run("smoke")
    store.close()
    _events_path_in(base, run_id).write_bytes(b"")
    reopened = TraceStore(base)
    try:
        assert list(reopened.read(run_id)) == []
        assert reopened.last_seq(run_id) == 0
    finally:
        reopened.close()


def _events_path_in(base: Path, run_id: str) -> Path:
    return base / "runs" / run_id / EVENTS_FILENAME


def test_missing_run_raises(store: TraceStore) -> None:
    missing = "run_01M90RM4WMNRYCF223PDCRZDKG"
    with pytest.raises(RunNotFoundError):
        list(store.read(missing))
    with pytest.raises(RunNotFoundError):
        store.last_seq(missing)
    with pytest.raises(RunNotFoundError):
        store.append(missing, "progress", _progress())


def test_invalid_run_id_is_rejected(store: TraceStore) -> None:
    with pytest.raises(TraceError):
        list(store.read("../escape"))
    with pytest.raises(TraceError):
        store.append("run/escape", "progress", _progress())


def test_list_runs_newest_first_and_limited(store: TraceStore) -> None:
    first = store.start_run("one")
    store.append(first, "run.finished", {"status": "ok", "duration_ms": 5, "cost_usd": None})
    time.sleep(0.02)
    second = store.start_run("two")
    time.sleep(0.02)
    third = store.start_run("three")
    listed = store.list_runs(limit=2)
    assert [info.run_id for info in listed] == [third, second]
    assert listed[0].events == 1
    everything = store.list_runs(limit=10)
    assert [info.run_id for info in everything] == [third, second, first]
    assert everything[2].status == "ok"


def test_summarize_counts_attempts_retries_failures_tokens_and_cost(
    store: TraceStore,
) -> None:
    run_id = store.start_run("smoke")
    store.append(run_id, "model.request", _request(1))
    store.append(
        run_id,
        "model.retry",
        {
            "role": "writer",
            "provider": "faulty",
            "model": "stub-1",
            "attempt": 1,
            "kind": "rate_limit",
            "delay_ms": 250,
        },
    )
    store.append(run_id, "model.request", _request(2))
    store.append(run_id, "model.response", _response())
    store.append(run_id, "model.request", _request(3))
    store.append(
        run_id,
        "model.failure",
        {
            "role": "writer",
            "provider": "faulty",
            "model": "stub-1",
            "kind": "empty",
            "attempts": 3,
            "fell_back_to": None,
        },
    )
    store.append(run_id, "run.failed", {"kind": "empty", "message": "no content"})

    summary = store.summarize(run_id)
    assert summary.attempts == 3
    assert summary.responses == 1
    assert summary.retries_by_kind == {"rate_limit": 1}
    assert summary.failures_by_kind == {"empty": 1}
    assert summary.prompt_tokens == 10
    assert summary.completion_tokens == 5
    assert summary.total_tokens == 15
    assert summary.cost_usd == 0.001
    assert summary.status == "failed"
    assert summary.seq_gaps == 0
    assert summary.events == 8
    assert summary.wall_ms >= 0


def test_summarize_reports_the_finished_status_and_cost(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    store.append(run_id, "model.response", _response())
    store.append(
        run_id, "run.finished", {"status": "ok", "duration_ms": 42, "cost_usd": 0.002}
    )
    summary = store.summarize(run_id)
    assert summary.status == "ok"
    assert summary.reported_duration_ms == 42
    assert summary.reported_cost_usd == 0.002
    assert summary.cost_usd == 0.001


def test_summarize_detects_a_gap(store: TraceStore) -> None:
    run_id = store.start_run("smoke")
    for _ in range(4):
        store.append(run_id, "progress", _progress())
    path = _events_path(store, run_id)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    path.write_text("".join(lines[:3] + lines[4:]), encoding="utf-8")
    summary = store.summarize(run_id)
    assert summary.events == 4
    assert summary.seq_gaps == 1


def test_crash_recovery_1000_events_truncated_mid_line(tmp_path: Path) -> None:
    base = tmp_path / "trace"
    store = TraceStore(base)
    run_id = store.start_run("crash")
    for index in range(1, 1000):
        store.append(run_id, "progress", _progress(f"step {index}"))
    assert store.last_seq(run_id) == 1000
    store.close()

    path = base / "runs" / run_id / EVENTS_FILENAME
    raw = path.read_bytes()
    path.write_bytes(raw[:-10])

    reopened = TraceStore(base)
    try:
        events = list(reopened.read(run_id))
        assert len(events) == 999
        assert reopened.last_seq(run_id) == 999
        assert events[-1].seq == 999
        resumed = reopened.append(run_id, "progress", _progress("resumed"))
        assert resumed.seq == 1000
        assert len(list(reopened.read(run_id))) == 1000
    finally:
        reopened.close()
