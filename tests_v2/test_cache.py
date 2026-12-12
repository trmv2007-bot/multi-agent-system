"""The source cache: the index, the window, the object check, and prune.

Two layers are tested here and they are tested separately on purpose.

The **store** tests drive :class:`~mas.ledger.cache.SourceCache` over a real
:class:`~mas.ledger.snapshots.SnapshotStore` on a temporary directory: what
enters the index, what a lookup does with a stale, missing or corrupt object, and
what a prune may delete. No model, no network.

The **run** tests drive the real research graph over a scripted web, because the
phase's promise is about a run, not about a store: the second run over the same
URL must make no fetch call at all, and a run with ``fresh`` set must ignore the
cache. Those two properties cannot be shown by a store test.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from mas.contracts import digest, format_ts, utc_now
from mas.evals.runtime import (
    SNAPSHOT_TEXT,
    URL_A,
    ScriptedProvider,
    fixture_settings,
    open_stores,
    research_fixture,
    scripted_registry,
)
from mas.jsonl import append_json_line
from mas.ledger.cache import (
    CacheEntry,
    SourceCache,
    ledger_references,
    normalise_url,
    parse_ts,
)
from mas.ledger.snapshots import SnapshotStore
from mas.runtime.engine import Graph
from mas.runtime.research import research_context, research_nodes
from mas.runtime.state import RunState
from mas.settings import load_settings
from mas.supervisor import Supervisor
from mas.tools.fetch import FetchResult

WEEK_S = 7 * 24 * 60 * 60


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _result(  # noqa: PLR0913 - the record's fields are the fixture's knobs
    url: str = URL_A,
    text: str = SNAPSHOT_TEXT,
    *,
    status: int = 200,
    fetched_at: datetime | None = None,
    extractor_ok: bool = True,
    challenge: bool = False,
) -> FetchResult:
    body = text.encode("utf-8")
    return FetchResult(
        url=url,
        final_url=url,
        status=status,
        content_type="text/plain",
        fetched_at=fetched_at or utc_now(),
        body_sha256=hashlib.sha256(body).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=extractor_ok,
        warnings=() if extractor_ok else ("no text",),
        challenge=challenge,
    )


def _capture(store: SnapshotStore, result: FetchResult) -> str:
    snapshot = store.put(result)
    return snapshot.sha256


# ---------------------------------------------------------------------------
# URL identity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "left, right",
    [
        ("https://example.test/a#top", "https://example.test/a"),
        ("https://example.test/a/?utm_source=x&utm_medium=y", "https://example.test/a"),
        ("https://example.test/a?gclid=1&fbclid=2", "https://example.test/a"),
        ("https://example.test/a?ref=hn&source=reddit", "https://example.test/a"),
        ("https://EXAMPLE.test/a", "https://example.test/a"),
        ("https://www.example.test/a/", "https://example.test/a"),
        ("https://example.test:443/a", "https://example.test/a"),
        ("http://example.test/a", "http://example.test:80/a"),
    ],
)
def test_two_spellings_of_one_page_are_one_key(left: str, right: str) -> None:
    assert normalise_url(left) == normalise_url(right)


@pytest.mark.parametrize(
    "left, right",
    [
        ("https://example.test/a?id=7", "https://example.test/a?id=8"),
        ("https://example.test/a?page=2", "https://example.test/a"),
        ("http://example.test/a", "https://example.test/a"),
        ("https://example.test/A", "https://example.test/a"),
    ],
)
def test_different_pages_keep_different_keys(left: str, right: str) -> None:
    assert normalise_url(left) != normalise_url(right)


def test_an_empty_url_has_no_key() -> None:
    assert normalise_url("") == ""
    assert normalise_url("   ") == ""


# ---------------------------------------------------------------------------
# The index
# ---------------------------------------------------------------------------


def test_a_capture_enters_the_index_with_the_capture_path(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    result = _result()
    sha256 = _capture(store, result)

    assert store.index_lines() == 1
    entries = store.cache.entries()
    assert len(entries) == 1
    entry = entries[0]
    assert entry.url == normalise_url(URL_A)
    assert entry.sha256 == sha256
    assert entry.requested_url == URL_A
    assert entry.chars == len(SNAPSHOT_TEXT)
    assert entry.content_type == "text/plain"
    assert parse_ts(entry.fetched_at) is not None


def test_the_same_text_captured_twice_is_one_object_and_two_entries(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    first = _capture(store, _result())
    second = _capture(store, _result())
    assert first == second
    assert store.index_lines() == 2
    assert len(store.cache.entries()) == 2
    assert len(store.cache.object_shas()) == 1


@pytest.mark.parametrize(
    "result",
    [
        _result(status=403, text="", extractor_ok=False),
        _result(status=500, text="server error"),
        _result(text="   "),
        _result(text="some bytes", extractor_ok=False),
    ],
)
def test_an_unusable_response_never_enters_the_index(
    tmp_path: Path, result: FetchResult
) -> None:
    store = SnapshotStore(tmp_path)
    store.put(result)
    assert store.cache.entries() == []


def test_a_challenge_result_is_never_indexed(tmp_path: Path) -> None:
    """A challenge body must not become reusable, even from a caller that puts one."""
    store = SnapshotStore(tmp_path)
    store.put(_result(text="Checking your browser - reCAPTCHA", challenge=True))
    assert store.cache.entries() == []
    assert store.cache.lookup(URL_A, max_age_s=WEEK_S) is None


def test_a_challenge_capture_from_an_older_build_is_never_reused(tmp_path: Path) -> None:
    """A ledger an older build wrote holds one; a lookup must refuse it by content."""
    store = SnapshotStore(tmp_path)
    text = "Checking your browser - reCAPTCHA"
    snapshot = store.put(_result(text=text))
    entry = CacheEntry(
        url=normalise_url(URL_A),
        requested_url=URL_A,
        final_url=URL_A,
        source_id=snapshot.source_id,
        sha256=snapshot.sha256,
        fetched_at=format_ts(utc_now()),
        status=200,
        content_type="text/plain",
        extractor_version="text-v1",
        title=text,
        chars=len(text),
    )
    append_json_line(store.cache.index_path, entry.model_dump_json())
    hit, reason = store.cache.lookup_detail(URL_A, max_age_s=WEEK_S)
    assert hit is None
    assert reason == "challenge"


# ---------------------------------------------------------------------------
# Lookup: hit, stale, missing, corrupt
# ---------------------------------------------------------------------------


def test_a_capture_inside_the_window_is_a_hit_with_its_age(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    captured = utc_now() - timedelta(days=2)
    _capture(store, _result(fetched_at=captured))

    hit = store.cache.lookup(URL_A, max_age_s=WEEK_S)
    assert hit is not None
    assert hit.sha256 == hashlib.sha256(SNAPSHOT_TEXT.encode("utf-8")).hexdigest()
    assert 172_000 <= hit.age_s <= 172_900
    assert hit.requested_url == URL_A


def test_past_the_window_the_same_capture_is_a_stale_miss(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    _capture(store, _result(fetched_at=utc_now() - timedelta(days=8)))
    hit, reason = store.cache.lookup_detail(URL_A, max_age_s=WEEK_S)
    assert hit is None
    assert reason == "stale"


def test_a_deleted_object_is_a_missing_miss(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    sha256 = _capture(store, _result())
    store.text_path(sha256).unlink()

    hit, reason = store.cache.lookup_detail(URL_A, max_age_s=WEEK_S)
    assert hit is None
    assert reason == "missing"


def test_a_corrupt_object_is_a_corrupt_miss_and_never_a_hit(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    sha256 = _capture(store, _result())
    store.text_path(sha256).write_bytes(b"not the text the address names")

    hit, reason = store.cache.lookup_detail(URL_A, max_age_s=WEEK_S)
    assert hit is None
    assert reason == "corrupt"


def test_the_newest_capture_of_a_url_wins(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    _capture(store, _result(text="older text, still the same page", fetched_at=utc_now() - timedelta(days=3)))
    newer = _capture(store, _result(text="newer text, still the same page"))

    hit = store.cache.lookup(URL_A, max_age_s=WEEK_S)
    assert hit is not None
    assert hit.sha256 == newer
    assert hit.age_s < 5


def test_an_unknown_url_is_not_indexed(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    hit, reason = store.cache.lookup_detail("https://example.test/never", max_age_s=WEEK_S)
    assert hit is None
    assert reason == "not_indexed"


def test_a_damaged_object_is_repaired_by_the_next_capture_of_it(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    sha256 = _capture(store, _result())
    store.text_path(sha256).write_bytes(b"damage")

    again = _capture(store, _result())
    assert again == sha256
    assert store.get(sha256) == SNAPSHOT_TEXT
    assert store.cache.verify_object(sha256) is None


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def test_stats_reports_objects_bytes_the_range_and_missing_objects(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    older = _capture(store, _result(text="the older page", fetched_at=utc_now() - timedelta(days=4)))
    _capture(store, _result(text="the newer page"))
    store.text_path(older).unlink()

    stats = store.cache.stats(max_age_s=WEEK_S)
    assert stats.entries == 2
    assert stats.urls == 1
    assert stats.objects == 1
    assert stats.object_bytes == len("the newer page")
    assert stats.missing_objects == 1
    assert stats.oldest < stats.newest
    assert stats.cacheable_max_age_s == WEEK_S


def test_an_empty_store_has_empty_stats(tmp_path: Path) -> None:
    stats = SourceCache(tmp_path / "nothing").stats()
    assert stats.entries == 0
    assert stats.objects == 0
    assert stats.oldest == ""
    assert stats.newest == ""


# ---------------------------------------------------------------------------
# Prune
# ---------------------------------------------------------------------------


def _old(store: SnapshotStore, text: str, *, days: int = 40) -> str:
    return _capture(store, _result(text=text, fetched_at=utc_now() - timedelta(days=days)))


def test_prune_is_a_dry_run_unless_asked(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    sha256 = _old(store, "old and uncited")

    report = store.cache.prune(older_than_days=30)
    assert report.dry_run is True
    assert report.candidate_objects == 1
    assert report.deleted_objects == 0
    assert report.bytes_freed == 0
    assert store.text_path(sha256).is_file()
    assert len(store.cache.entries()) == 1


def test_prune_deletes_an_unreferenced_old_object_and_its_entry(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    sha256 = _old(store, "old and uncited")

    report = store.cache.prune(older_than_days=30, dry_run=False)
    assert report.deleted_objects == 1
    assert report.deleted_entries == 1
    assert report.bytes_reclaimable == report.bytes_freed
    assert report.bytes_freed > 0
    assert not store.text_path(sha256).exists()
    assert store.cache.entries() == []
    assert report.kept_objects == 0


def test_a_referenced_object_is_never_deleted(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    sha256 = _old(store, "old but cited by a claim")

    report = store.cache.prune(older_than_days=30, dry_run=False, referenced={sha256})
    assert report.deleted_objects == 0
    assert report.kept_referenced == 1
    assert store.text_path(sha256).is_file()
    assert len(store.cache.entries()) == 1


def test_a_recent_capture_is_kept_and_counted(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    _capture(store, _result(text="captured a minute ago"))

    report = store.cache.prune(older_than_days=30, dry_run=False)
    assert report.deleted_objects == 0
    assert report.kept_recent == 1
    assert len(store.cache.entries()) == 1


def test_one_object_named_by_an_old_and_a_new_capture_is_kept(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    text = "the same page captured twice"
    _old(store, text, days=40)
    _capture(store, _result(text=text))

    report = store.cache.prune(older_than_days=30, dry_run=False)
    assert report.deleted_objects == 0
    assert report.kept_recent == 1
    assert len(store.cache.entries()) == 2


def test_an_orphan_object_is_pruned_by_its_own_mtime(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path)
    orphan = store.objects_dir / ("a" * 64 + ".txt")
    orphan.write_text("an object no entry names", encoding="utf-8")
    old = (utc_now() - timedelta(days=90)).timestamp()
    os.utime(orphan, (old, old))

    report = store.cache.prune(older_than_days=30, dry_run=False)
    assert report.deleted_objects == 1
    assert not orphan.exists()


def test_ledger_references_reads_only_claim_lines(tmp_path: Path) -> None:
    ledger = tmp_path / "runs" / "run_x" / "ledger.jsonl"
    cited = "b" * 64
    append_json_line(
        ledger,
        json.dumps(
            {
                "record": "claim",
                "claim": {
                    "claim_id": "c_x",
                    "run_id": "run_x",
                    "source_id": "s_x",
                    "source_sha256": cited,
                    "text": "t",
                    "quote": "q",
                    "quote_offset": 0,
                    "extracted_by": "m",
                },
            }
        ),
    )
    append_json_line(
        ledger,
        json.dumps(
            {
                "record": "verdict",
                "verdict": {"claim_id": "c_x", "checked_against_sha256": "c" * 64},
            }
        ),
    )
    assert ledger_references(tmp_path) == {cited}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_the_window_and_the_switch_come_from_the_environment(tmp_path: Path) -> None:
    settings = load_settings(
        env_file=None,
        environ={
            "MAS_CACHE__MAX_AGE_S": "3600",
            "MAS_CACHE__ENABLED": "false",
            "MAS_LEDGER_DIR": str(tmp_path / "ledger"),
        },
    )
    assert settings.cache.max_age_s == 3600
    assert settings.cache.enabled is False


def test_the_defaults_are_seven_days_and_on(tmp_path: Path) -> None:
    settings = load_settings(env_file=None, environ={"MAS_LEDGER_DIR": str(tmp_path / "l")})
    assert settings.cache.enabled is True
    assert settings.cache.max_age_s == 604_800


# ---------------------------------------------------------------------------
# The run: zero requests on the second pass
# ---------------------------------------------------------------------------


def _graph_settings(tmp_path: Path):
    settings = fixture_settings(tmp_path)
    return settings.model_copy(
        update={"breadth": settings.breadth.model_copy(update={"enabled": False})}
    )


def _run(
    settings,
    *,
    fresh: bool = False,
    question: str = "How did Acme's revenue change in 2021?",
    results: dict[str, list[str]] | None = None,
):
    """One real graph run over the scripted web; returns the state and the log."""
    log: list[str] = []
    registry = scripted_registry(
        pages={URL_A: SNAPSHOT_TEXT},
        results=results or {"acme revenue 2021": [URL_A]},
        fetch_log=log,
    )
    provider = ScriptedProvider(research_fixture(include_second_source=False))
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", digest(question))
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            supervisor=supervisor,
            max_sources=1,
        )
        state = RunState.new(question, run_id=run_id)
        state.fresh = fresh
        final = asyncio.run(Graph(research_nodes(breadth=False), ctx).run(state))
        events = [event.kind for event in trace.read(run_id)]
        reused = [
            event.payload.model_dump()
            for event in trace.read(run_id)
            if event.kind == "source.reused"
        ]
    final_sources = [source.model_dump(mode="json") for source in final.sources]
    return final, log, events, reused, final_sources


def test_a_second_run_over_the_same_url_makes_no_fetch_call(tmp_path: Path) -> None:
    settings = _graph_settings(tmp_path)
    first, first_log, _, _, first_sources = _run(settings)
    second, second_log, second_events, reused, second_sources = _run(settings)

    assert first.status == "succeeded"
    assert first_log == [URL_A]
    assert second.status == "succeeded"
    assert second_log == []
    assert second.counters.sources_reused == 1
    assert "source.reused" in second_events
    assert reused and reused[0]["url"] == URL_A
    assert reused[0]["age_s"] >= 0
    assert reused[0]["sha256"] == second_sources[0]["sha256"]

    assert first_sources[0]["reused"] is False
    assert first_sources[0]["age_s"] == 0
    assert second_sources[0]["reused"] is True
    assert second_sources[0]["source_id"] == first_sources[0]["source_id"]
    assert second.claims, "a reused source is still read: its claims enter this run"


def test_a_fresh_run_ignores_the_cache(tmp_path: Path) -> None:
    settings = _graph_settings(tmp_path)
    _run(settings)
    fresh, log, events, reused, sources = _run(settings, fresh=True)

    assert log == [URL_A]
    assert fresh.fresh is True
    assert fresh.counters.sources_reused == 0
    assert "cache.bypassed" in events
    assert reused == []
    assert sources[0]["reused"] is False


def test_a_run_with_the_cache_off_keeps_fetching(tmp_path: Path) -> None:
    settings = _graph_settings(tmp_path)
    off = settings.model_copy(
        update={"cache": settings.cache.model_copy(update={"enabled": False})}
    )
    _run(off)
    second, log, _, reused, _ = _run(off)

    assert log == [URL_A]
    assert reused == []
    assert second.status == "succeeded"
    assert len(SourceCache(settings.ledger_dir).entries()) == 2

