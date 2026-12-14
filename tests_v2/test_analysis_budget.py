"""Phase 13: the analysis reservation, the honest partial run, the base URL.

The evals measure the same behaviours end to end; these are the unit-level
facts they rest on: the arithmetic, the source record, the status line, the
normalised gateway URL, and the API's read path.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pytest

from mas.api.manager import RunManager
from mas.evals.runtime import (
    ScriptedProvider,
    fixture_settings,
    open_stores,
    research_registry,
    scripted_registry,
)
from mas.runtime.engine import RunStore
from mas.runtime.research import GatherNode, research_context
from mas.runtime.reservation import (
    AnalysisReservation,
    analysis_failure_reason,
    analysis_reservation,
    per_source_reserve_s,
    source_analysis_budget_s,
)
from mas.runtime.state import RunState, SourceRef
from mas.settings import load_settings, normalise_gateway_base_url
from mas.supervisor import RunBudget, Supervisor, SupervisorError


def _settings(workdir: Path, **environ: str) -> Any:
    return load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            **environ,
        },
    )


# ---------------------------------------------------------------------------
# 1. The gateway base URL: three shapes, one request path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "normalised"),
    [
        ("http://127.0.0.1:8787", "http://127.0.0.1:8787/v1"),
        ("http://127.0.0.1:8787/v1", "http://127.0.0.1:8787/v1"),
        ("http://127.0.0.1:8787/v1/", "http://127.0.0.1:8787/v1"),
        ("http://127.0.0.1:8787/", "http://127.0.0.1:8787/v1"),
        ("https://gateway.example/openai/v1", "https://gateway.example/openai/v1"),
        ("", ""),
    ],
)
def test_the_gateway_base_url_has_one_shape(raw: str, normalised: str) -> None:
    assert normalise_gateway_base_url(raw) == normalised


def test_a_bare_base_url_setting_gains_the_v1_path(tmp_path: Path) -> None:
    settings = _settings(tmp_path, MAS_GATEWAY__BASE_URL="http://127.0.0.1:8787")
    assert settings.gateway.base_url == "http://127.0.0.1:8787/v1"


def test_the_normalised_base_url_is_logged_and_the_key_is_not(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="mas.settings"):
        _settings(
            tmp_path,
            MAS_GATEWAY__BASE_URL="http://127.0.0.1:8787",
            MAS_GATEWAY__API_KEY="sk-never-print-this-9382",
        )
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "http://127.0.0.1:8787/v1" in logged
    assert "sk-never-print-this" not in logged
    assert "9382" not in logged


# ---------------------------------------------------------------------------
# 2. The reservation arithmetic
# ---------------------------------------------------------------------------


def test_the_share_is_the_configured_floor_capped_by_the_deadline(tmp_path: Path) -> None:
    budget = RunBudget(deadline_s=140.0, attempt_timeout_s=90.0)
    ctx = type(
        "Ctx",
        (),
        {
            "budget": budget,
            "max_sources": 4,
            "settings": _settings(tmp_path, MAS_ANALYSIS__RESERVE_PER_SOURCE_S="40"),
        },
    )()
    # 40 s configured, but 140 / 4 = 35 s is the equal share, so 35 wins.
    assert per_source_reserve_s(ctx) == pytest.approx(35.0)


def test_the_share_can_never_exceed_one_attempt(tmp_path: Path) -> None:
    budget = RunBudget(deadline_s=600.0, attempt_timeout_s=90.0)
    ctx = type(
        "Ctx",
        (),
        {"budget": budget, "max_sources": 4, "settings": _settings(tmp_path)},
    )()
    assert per_source_reserve_s(ctx) == pytest.approx(90.0)
    budget.started_at = budget.clock() - 100.0
    assert source_analysis_budget_s(ctx) == pytest.approx(90.0)


def test_the_reservation_covers_every_pending_source_and_the_incoming_one() -> None:
    reservation = AnalysisReservation(per_source_s=30.0, pending=2, incoming=1)
    assert reservation.required_s == 90.0
    assert reservation.fits(90.1) is True
    assert reservation.fits(90.0) is False
    assert "2+1 source(s) x 30s = 90s reserved" in reservation.describe(90.0)


def test_an_unfetched_or_unanalysed_source_does_not_hold_a_share() -> None:
    state = RunState.new("q", run_id="run_test")
    state.add_source(SourceRef(source_id="s_1", url="https://a", sha256="a" * 64))
    state.add_source(SourceRef(source_id="s_2", url="https://b", error="http 403"))
    state.add_source(
        SourceRef(
            source_id="s_3",
            url="https://c",
            sha256="c" * 64,
            analysis="unanalysed",
            analysis_reason="deadline",
        )
    )
    captured, analysed, unanalysed = state.analysis_counts()
    # s_1 is captured but not yet read, so it is unanalysed too; s_2 never was.
    assert (captured, analysed, unanalysed) == (2, 0, 2)
    assert state.analysis_line() == "2 captured, 0 analysed, 2 unanalysed (deadline), 1 failed"


# ---------------------------------------------------------------------------
# 3. The source record and the summary line
# ---------------------------------------------------------------------------


def test_a_finished_run_with_an_unread_page_is_partial_but_keeps_its_outcome() -> None:
    state = RunState.new("q", run_id="run_test")
    state.add_source(
        SourceRef(
            source_id="s_1",
            url="https://a",
            sha256="a" * 64,
            analysis="analysed",
            analysis_claims=2,
        )
    )
    state.add_source(
        SourceRef(
            source_id="s_2",
            url="https://b",
            sha256="b" * 64,
            analysis="unanalysed",
            analysis_reason="deadline",
        )
    )
    state.refresh_analysis()
    state.outcome = "succeeded (conflicted)"
    assert state.partial is True
    assert state.outcome == "succeeded (conflicted)"
    assert state.counters.sources_analysed == 1
    assert state.counters.sources_unanalysed == 1
    assert state.counters.sources_unused == 1
    assert state.analysis_line() == "2 captured, 1 analysed, 1 unused (deadline)"


def test_every_source_analysed_is_not_partial() -> None:
    state = RunState.new("q", run_id="run_test")
    state.add_source(
        SourceRef(source_id="s_1", url="https://a", sha256="a" * 64, analysis="analysed")
    )
    state.refresh_analysis()
    assert state.partial is False
    assert state.analysis_line() == "1 captured, 1 analysed"


# ---------------------------------------------------------------------------
# 4. The failure reason is a short word a person can read
# ---------------------------------------------------------------------------


def test_a_timeout_with_no_budget_is_a_deadline_and_one_with_budget_is_a_timeout(
    tmp_path: Path,
) -> None:
    budget = RunBudget(deadline_s=10.0, attempt_timeout_s=5.0)
    error = SupervisorError("extract", attempts=1, last_kind="timeout", links_tried=["gateway"])
    assert analysis_failure_reason(error, budget) == "timeout"
    auth = SupervisorError("extract", attempts=1, last_kind="auth", links_tried=["gateway"])
    assert analysis_failure_reason(auth, budget) == "auth"
    budget.started_at = budget.clock() - 11.0
    assert analysis_failure_reason(error, budget) == "deadline"


# ---------------------------------------------------------------------------
# 5. Gather refuses the fetch before it is made
# ---------------------------------------------------------------------------


def test_gather_stops_before_a_fetch_that_would_break_the_reservation(
    tmp_path: Path,
) -> None:
    settings = _settings(
        tmp_path,
        MAS_BUDGETS__RUN_DEADLINE_S="100",
        MAS_ANALYSIS__RESERVE_PER_SOURCE_S="40",
        MAS_BREADTH__ENABLED="false",
    )
    urls = [f"https://fixture.test/page-{index}" for index in range(4)]
    fetches: list[str] = []
    registry = scripted_registry(
        pages={
            url: f"Page {index} says something worth reading." for index, url in enumerate(urls)
        },
        results={"q": urls},
        fetch_log=fetches,
    )
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            supervisor=Supervisor(
                settings, providers={"stub": ScriptedProvider([])}, trace=trace, run_id=run_id
            ),
            max_sources=4,
        )
        state = RunState.new("q", run_id=run_id)
        state.queries = ["q"]
        final = asyncio.run(GatherNode().run(state, ctx)).state
    # 100 s over four pages is a 25 s share; a fourth fetch would need 100 s.
    assert len(fetches) == 3
    assert len([source for source in final.sources if source.ok]) == 3
    assert final.counters.fetch_refusals == 1
    assert any("3+1 source(s) x 25s = 100s reserved" in note for note in final.notes)
    assert all(source.analysis == "pending" for source in final.sources if source.ok)


# ---------------------------------------------------------------------------
# 6. The API read path
# ---------------------------------------------------------------------------


def test_the_sources_endpoint_carries_the_analysis_state(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    state = RunState.new("q", mode="research", run_id="run_analysis_api")
    state.add_source(
        SourceRef(
            source_id="s_1",
            url="https://a",
            sha256="a" * 64,
            analysis="analysed",
            analysis_claims=3,
        )
    )
    state.add_source(
        SourceRef(
            source_id="s_2",
            url="https://b",
            sha256="b" * 64,
            analysis="unanalysed",
            analysis_reason="deadline",
            analysis_error="run deadline exhausted",
        )
    )
    state.add_source(SourceRef(source_id="s_3", url="https://c", error="http 403"))
    state.refresh_analysis()
    store = RunStore(settings.state_dir)
    try:
        store.create_run(state)
        manager = RunManager(settings)
        manager.start()
        try:
            document = manager.sources("run_analysis_api")
            summary = manager.summary(state)
        finally:
            manager.close()
    finally:
        store.close()
    assert [item["analysis"] for item in document["sources"]] == [
        "analysed",
        "unanalysed",
        "not_captured",
    ]
    assert document["analysed"] == 1
    assert document["unanalysed"] == 1
    assert document["line"] == "2 captured, 1 analysed, 1 unused (deadline), 1 failed"
    assert document["partial"] is True
    assert summary.partial is True
    assert summary.analysis_line == document["line"]
    assert summary.sources_analysed == 1
    assert summary.sources_unanalysed == 1


def test_a_complete_run_summary_is_not_partial(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    state = RunState.new("q", mode="research", run_id="run_complete_api")
    state.add_source(
        SourceRef(
            source_id="s_1",
            url="https://a",
            sha256="a" * 64,
            analysis="analysed",
            analysis_claims=1,
        )
    )
    state.refresh_analysis()
    manager = RunManager(settings)
    manager.start()
    try:
        summary = manager.summary(state)
    finally:
        manager.close()
    assert summary.partial is False
    assert summary.analysis_line == "1 captured, 1 analysed"
    assert summary.sources_unanalysed == 0


def test_the_breadth_reservation_reads_the_same_arithmetic(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "e" * 64)
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=research_registry(include_second_source=False),
            supervisor=Supervisor(
                settings, providers={"stub": ScriptedProvider([])}, trace=trace, run_id=run_id
            ),
            max_sources=4,
        )
        state = RunState.new("q", run_id=run_id)
        reservation = analysis_reservation(ctx, state, incoming=1)
        assert reservation.required_s == pytest.approx(90.0)
        assert reservation.sources == 1
