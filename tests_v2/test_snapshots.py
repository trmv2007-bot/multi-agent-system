"""Immutable source snapshots: atomic writes, addressing, index, corruption, events."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mas.contracts import SourceCapturedEvent
from mas.ledger import (
    SnapshotCorruptError,
    SnapshotError,
    SnapshotNotFoundError,
    SnapshotStore,
)
from mas.tools import FetchResult
from mas.trace import TraceStore

TEXT = "The committee approved the budget on Tuesday."


def _result(text: str = TEXT, *, url: str = "https://example.com/report") -> FetchResult:
    return FetchResult(
        url=url,
        final_url=url,
        status=200,
        content_type="text/html; charset=utf-8",
        fetched_at=datetime(2026, 12, 4, 10, 30, tzinfo=timezone.utc),
        body_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version="lxml-main-v1",
        extractor_ok=True,
        warnings=("a warning",),
    )


def _store(tmp_path: Path) -> SnapshotStore:
    return SnapshotStore(tmp_path / "ledger")


def test_put_writes_an_addressed_object_and_one_index_line(tmp_path: Path) -> None:
    store = _store(tmp_path)
    result = _result()
    snapshot = store.put(result)
    expected = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
    assert snapshot.sha256 == expected
    assert snapshot.chars == len(TEXT)
    assert snapshot.text_path == store.objects_dir / f"{expected}.txt"
    assert snapshot.text_path.is_file()
    assert store.meta_path(expected).is_file()
    assert store.get(expected) == TEXT
    records = store.read_index()
    assert len(records) == 1
    assert records[0].sha256 == expected
    assert records[0].url == result.url
    assert records[0].source_id.startswith("s_")
    assert len(records[0].source_id) == 28


def test_the_metadata_records_what_the_extractor_produced(tmp_path: Path) -> None:
    store = _store(tmp_path)
    snapshot = store.put(_result())
    meta = store.read_meta(snapshot.sha256)
    assert meta.url == "https://example.com/report"
    assert meta.final_url == "https://example.com/report"
    assert meta.status == 200
    assert meta.content_type == "text/html; charset=utf-8"
    assert meta.extractor_version == "lxml-main-v1"
    assert meta.fetched_at == "2026-12-04T10:30:00.000000Z"
    assert meta.bytes == len(TEXT.encode("utf-8"))
    assert meta.text_chars == len(TEXT)
    assert meta.extractor_ok is True
    assert meta.warnings == ["a warning"]


def test_a_second_put_of_the_same_text_rewrites_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = store.put(_result())
    before = first.text_path.stat().st_mtime_ns
    second = store.put(_result())
    after = first.text_path.stat().st_mtime_ns
    assert second.sha256 == first.sha256
    assert after == before
    assert store.object_names() == (
        f"{first.sha256}.meta.json",
        f"{first.sha256}.txt",
    )
    records = store.read_index()
    assert len(records) == 2
    assert records[0].source_id != records[1].source_id


def test_a_missing_meta_is_written_without_touching_the_object(tmp_path: Path) -> None:
    store = _store(tmp_path)
    snapshot = store.put(_result())
    meta_path = store.meta_path(snapshot.sha256)
    meta_path.unlink()
    before = snapshot.text_path.stat().st_mtime_ns
    store.put(_result())
    after = snapshot.text_path.stat().st_mtime_ns
    assert meta_path.is_file()
    assert after == before


def test_a_tampered_object_reads_as_corrupt(tmp_path: Path) -> None:
    store = _store(tmp_path)
    snapshot = store.put(_result())
    snapshot.text_path.write_bytes(b"tampered")
    with pytest.raises(SnapshotCorruptError) as info:
        store.get(snapshot.sha256)
    assert info.value.sha256 == snapshot.sha256
    assert "corrupt" in str(info.value)


def test_a_missing_object_raises_not_found(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(SnapshotNotFoundError):
        store.get("0" * 64)


def test_an_address_that_is_not_a_hash_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for bad in ("", "../escape", "ABC", "0" * 63, "0" * 65, "g" * 64):
        with pytest.raises(SnapshotError):
            store.get(bad)
        with pytest.raises(SnapshotError):
            store.text_path(bad)


def test_an_empty_text_is_a_valid_snapshot(tmp_path: Path) -> None:
    store = _store(tmp_path)
    snapshot = store.put(_result(""))
    assert snapshot.chars == 0
    assert snapshot.sha256 == hashlib.sha256(b"").hexdigest()
    assert store.get(snapshot.sha256) == ""


def test_put_emits_source_captured_with_the_stored_size(tmp_path: Path) -> None:
    trace = TraceStore(tmp_path / "trace")
    run_id = trace.start_run("test-snapshots")
    store = SnapshotStore(tmp_path / "ledger", trace=trace, run_id=run_id)
    try:
        snapshot = store.put(_result())
        events = [event for event in trace.read(run_id) if isinstance(event, SourceCapturedEvent)]
        assert len(events) == 1
        payload = events[0].payload
        assert payload.sha256 == snapshot.sha256
        assert payload.url == "https://example.com/report"
        assert payload.status == 200
        assert payload.bytes == len(TEXT.encode("utf-8"))
        assert payload.source_id == store.read_index()[0].source_id
    finally:
        trace.close()


def test_a_store_without_a_trace_still_persists(tmp_path: Path) -> None:
    store = _store(tmp_path)
    snapshot = store.put(_result())
    assert store.get(snapshot.sha256) == TEXT


def test_the_index_is_one_lf_terminated_line_per_capture(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put(_result("first"))
    store.put(_result("second"))
    raw = store.index_path.read_bytes()
    assert b"\r\n" not in raw
    assert raw.count(b"\n") == 2
    records = store.read_index()
    assert [record.url for record in records] == ["https://example.com/report"] * 2
    assert store.index_lines() == 2


def test_a_torn_last_index_line_ends_the_read_quietly(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put(_result("first"))
    with store.index_path.open("ab") as stream:
        stream.write(b'{"source_id": "s_truncated')
    records = store.read_index()
    assert len(records) == 1
    assert records[0].url == "https://example.com/report"
    assert store.index_lines() == 2


def test_a_failed_write_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)

    def boom(fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("mas.ledger.snapshots.os.fsync", boom)
    with pytest.raises(OSError):
        store.put(_result())
    assert list(store.objects_dir.iterdir()) == []


def test_the_object_name_is_the_hash_of_the_stored_text(tmp_path: Path) -> None:
    store = _store(tmp_path)
    snapshot = store.put(_result())
    assert snapshot.sha256 == hashlib.sha256(TEXT.encode("utf-8")).hexdigest()
    assert store.get(snapshot.sha256).encode("utf-8") == TEXT.encode("utf-8")
    other = store.put(_result("A different page", url="https://example.com/other"))
    assert other.sha256 != snapshot.sha256
    assert len(store.object_names()) == 4
