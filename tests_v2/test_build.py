"""Build mode: plan, sections, assembly, deterministic checks, review and fix.

Every test here runs offline with the scripted provider. The runtime is the real
one: the engine, the trace, the resume index and the section files are all real.
The only fixed inputs are the model's answers.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from mas.contracts import BuildReviewEvent
from mas.runtime.build import (
    CHANGES_FILENAME,
    CHECK_ANCHORS,
    CHECK_COMMAND,
    CHECK_DUPLICATE_IDS,
    CHECK_TEMPLATE_SYNTAX,
    CHECK_TITLE,
    CHECK_UTF8,
    HTML_CHECK_NAMES,
    UNMET_CAUSE_CODE,
    AssembleNode,
    BuildError,
    BuildPathError,
    BuildPlanError,
    DraftSectionsNode,
    FixNode,
    PageDesign,
    PlanDesignPayload,
    PlanNode,
    PlanPayload,
    PlanSectionPayload,
    PlanUnmetPayload,
    UnmetAsk,
    build_context,
    build_workspace,
    delivered_by_design,
    explicit_asks,
    normalise_design,
    normalise_plan,
    normalise_unmet,
    rebuild_section,
    render_page,
    resolve_workspace_file,
    run_build,
    run_checks,
    safe_section_name,
    section_fragment_path,
    section_spans,
)
from mas.runtime.engine import Graph, RunFailed, RunStore
from mas.runtime.state import BuildCheck, BuildSection, RunState
from mas.settings import Settings, load_settings
from mas.trace import TraceStore


def build_settings(workdir: Path) -> Settings:
    return load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_BUILD_DIR": str(workdir / "builds"),
            "MAS_BUDGETS__RUN_DEADLINE_S": "60",
        },
    )


@contextmanager
def open_stores(settings: Settings) -> Iterator[tuple[TraceStore, RunStore]]:
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        yield trace, store
    finally:
        store.close()
        trace.close()


def run_one(
    workdir: Path, brief: str, *, check_command: str | None = None
) -> tuple[RunState, TraceStore, RunStore, Settings]:
    settings = build_settings(workdir)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    state = asyncio.run(
        run_build(
            brief,
            settings=settings,
            trace=trace,
            store=store,
            check_command=check_command,
            check_timeout_s=0.3 if check_command else 10.0,
        )
    )
    return state, trace, store, settings


def events_of(trace: TraceStore, run_id: str, kind: str) -> list[object]:
    return [event for event in trace.read(run_id) if event.kind == kind]


def checks_by_name(state: RunState) -> dict[str, str]:
    return {check.name: check.status for check in state.build_checks}


# ---------------------------------------------------------------------------
# A whole build
# ---------------------------------------------------------------------------


def test_a_build_writes_every_planned_section_and_a_valid_page(tmp_path: Path) -> None:
    state, trace, store, settings = run_one(tmp_path, "Write a docs page about the build runtime.")
    try:
        assert state.status == "succeeded"
        assert state.mode == "build"
        assert state.build_title
        assert [section.name for section in state.build_sections] == [
            "overview",
            "details",
            "notes",
        ]
        workspace = build_workspace(settings, state.run_id)
        page = (workspace / "page.html").read_text(encoding="utf-8")
        for section in state.build_sections:
            assert section.heading in page
            assert (workspace / "sections" / f"{section.name}.html").is_file()
        assert checks_by_name(state) == {
            "html-parses": "passed",
            "no-duplicate-ids": "passed",
            "internal-anchors-resolve": "passed",
            "no-template-syntax": "passed",
            "utf-8": "passed",
            "title-non-empty": "passed",
        }
        kinds = [event.kind for event in trace.read(state.run_id)]
        assert kinds[0] == "run.started"
        assert kinds[-1] == "run.finished"
        assert kinds.count("build.plan") == 1
        assert kinds.count("build.review") == 1
        assert kinds.count("build.finish") == 1
        files = [event for event in trace.read(state.run_id) if event.kind == "build.file"]
        paths = [event.payload.path for event in files]  # type: ignore[attr-defined]
        assert "page.html" in paths
        assert "sections/overview.html" in paths
    finally:
        store.close()
        trace.close()


def test_section_replacement_changes_only_the_named_section(tmp_path: Path) -> None:
    state, trace, store, settings = run_one(tmp_path, "Write a docs page about the build runtime.")
    try:
        workspace = build_workspace(settings, state.run_id)
        before = (workspace / "page.html").read_text(encoding="utf-8")
        before_spans = section_spans(before)
        report = rebuild_section(
            settings,
            run_id=state.run_id,
            section="details",
            store=store,
            trace=trace,
        )
        after = (workspace / "page.html").read_text(encoding="utf-8")
        after_spans = section_spans(after)
        assert report.others_identical is True
        for name in before_spans:
            if name == "details":
                continue
            assert before_spans[name] == after_spans[name], name
        start_token = "<!-- build:section:details:start -->"
        end_token = "<!-- build:section:details:end -->"
        assert before[: before.find(start_token)] == after[: after.find(start_token)]
        assert before[before.find(end_token) :] == after[after.find(end_token) :]
        assert before_spans["details"] != after_spans["details"]
    finally:
        store.close()
        trace.close()


def test_two_concurrent_builds_do_not_share_state(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)

    async def both() -> tuple[RunState, RunState]:
        return await asyncio.gather(
            run_build(
                "Write the Alpha page about alpha things.",
                settings=settings,
                trace=trace,
                store=store,
            ),
            run_build(
                "Write the Beta page about beta things.",
                settings=settings,
                trace=trace,
                store=store,
            ),
        )

    try:
        alpha, beta = asyncio.run(both())
        assert alpha.run_id != beta.run_id
        alpha_dir = build_workspace(settings, alpha.run_id)
        beta_dir = build_workspace(settings, beta.run_id)
        alpha_page = (alpha_dir / "page.html").read_text(encoding="utf-8")
        beta_page = (beta_dir / "page.html").read_text(encoding="utf-8")
        assert "Alpha" in alpha_page and "Alpha" not in beta_page
        assert "Beta" in beta_page and "Beta" not in alpha_page
        for section in alpha.build_sections:
            assert (alpha_dir / "sections" / f"{section.name}.html").is_file()
            assert (beta_dir / "sections" / f"{section.name}.html").is_file()
        assert alpha_page != beta_page
    finally:
        store.close()
        trace.close()


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def _page(workspace: Path, body: str, *, title: str = "A page") -> tuple[str, Path]:
    page = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f"<title>{title}</title></head><body>{body}</body></html>"
    )
    path = workspace / "page.html"
    path.write_text(page, encoding="utf-8")
    return page, path


def test_duplicate_ids_and_dead_anchors_fail_their_checks(tmp_path: Path) -> None:
    page, path = _page(
        tmp_path,
        '<section id="one"></section><section id="one"></section>'
        '<p><a href="#missing">gone</a><a href="#one">present</a></p>',
    )
    results = {item.name: item for item in run_checks(page, workspace=tmp_path, page_path=path)}
    assert results[CHECK_DUPLICATE_IDS].status == "failed"
    assert results[CHECK_ANCHORS].status == "failed"
    assert results[CHECK_TEMPLATE_SYNTAX].status == "passed"


def test_unrendered_template_syntax_fails_ris36(tmp_path: Path) -> None:
    page, path = _page(tmp_path, "<p>The {{ title }} never rendered.</p>")
    results = {item.name: item for item in run_checks(page, workspace=tmp_path, page_path=path)}
    assert results[CHECK_TEMPLATE_SYNTAX].status == "failed"
    assert "RIS-36" in results[CHECK_TEMPLATE_SYNTAX].reason


@pytest.mark.parametrize("sequence", ["{{", "{%", "${"])
def test_each_template_opener_is_caught(tmp_path: Path, sequence: str) -> None:
    page, path = _page(tmp_path, f"<p>left {sequence} x }} behind</p>")
    results = {item.name: item for item in run_checks(page, workspace=tmp_path, page_path=path)}
    assert results[CHECK_TEMPLATE_SYNTAX].status == "failed"


def test_utf8_and_title_checks(tmp_path: Path) -> None:
    page, path = _page(tmp_path, "<p>ok</p>", title="  ")
    results = {item.name: item for item in run_checks(page, workspace=tmp_path, page_path=path)}
    assert results[CHECK_TITLE].status == "failed"
    assert results[CHECK_UTF8].status == "passed"
    path.write_bytes(b"<title>x</title>\xff")
    raw = path.read_bytes().decode("utf-8", errors="replace")
    results = {item.name: item for item in run_checks(raw, workspace=tmp_path, page_path=path)}
    assert results[CHECK_UTF8].status == "failed"


def test_a_check_that_cannot_run_is_skipped_never_passed(tmp_path: Path) -> None:
    page, path = _page(tmp_path, "<p>ok</p>")
    command = f'"{sys.executable}" -c "import time; time.sleep(1)"'
    results = {
        item.name: item
        for item in run_checks(
            page,
            workspace=tmp_path,
            page_path=path,
            check_command=command,
            timeout_s=0.3,
        )
    }
    assert results[CHECK_COMMAND].status == "skipped"
    assert results[CHECK_COMMAND].ok is False
    assert "did not finish" in results[CHECK_COMMAND].reason


def test_the_page_check_outcome_survives_into_state_and_events(tmp_path: Path) -> None:
    state, trace, store, _settings = run_one(tmp_path, "Write a docs page. [risk36]")
    try:
        check = next(item for item in state.build_checks if item.name == CHECK_TEMPLATE_SYNTAX)
        assert check.status == "failed"
        assert state.degraded is True
        payloads = [
            event.payload
            for event in trace.read(state.run_id)
            if event.kind == "build.check" and event.payload.name == CHECK_TEMPLATE_SYNTAX  # type: ignore[attr-defined]
        ]
        assert payloads and payloads[-1].status == "failed"  # type: ignore[attr-defined]
        assert payloads[-1].ok is False  # type: ignore[attr-defined]
    finally:
        store.close()
        trace.close()


# ---------------------------------------------------------------------------
# Review and fix
# ---------------------------------------------------------------------------


def test_review_fix_rewrites_the_section_and_records_the_fix(tmp_path: Path) -> None:
    state, trace, store, settings = run_one(tmp_path, "Write a docs page. [review]")
    try:
        reviews = [
            event for event in trace.read(state.run_id) if isinstance(event, BuildReviewEvent)
        ]
        assert [event.payload.round for event in reviews] == [1, 2]
        assert len(reviews[0].payload.findings) == 1
        assert reviews[0].payload.findings[0].severity == "blocking"
        assert reviews[1].payload.findings == []
        fixes = [event.payload for event in trace.read(state.run_id) if event.kind == "build.fix"]
        assert [(fix.round, fix.section, fix.ok) for fix in fixes] == [(1, "details", True)]  # type: ignore[attr-defined]
        page = (build_workspace(settings, state.run_id) / "page.html").read_text(encoding="utf-8")
        assert "[review-me]" not in page
        assert all(check.status == "passed" for check in state.build_checks)
        finishes = [event for event in trace.read(state.run_id) if event.kind == "build.finish"]
        assert finishes[0].payload.remaining == []  # type: ignore[attr-defined]
        assert finishes[0].payload.checks_ok is True  # type: ignore[attr-defined]
    finally:
        store.close()
        trace.close()


def test_two_review_rounds_do_not_loop_and_remaining_is_reported(tmp_path: Path) -> None:
    state, trace, store, _settings = run_one(tmp_path, "Write a docs page. [stubborn]")
    try:
        reviews = [
            event for event in trace.read(state.run_id) if isinstance(event, BuildReviewEvent)
        ]
        assert [event.payload.round for event in reviews] == [1, 2]
        assert len(reviews) == 2
        finishes = [event for event in trace.read(state.run_id) if event.kind == "build.finish"]
        remaining = finishes[0].payload.remaining  # type: ignore[attr-defined]
        assert [finding.section for finding in remaining] == ["ghost"]
        assert state.degraded is True
        assert state.status == "succeeded"
        assert "remain" in " ".join(state.notes)
    finally:
        store.close()
        trace.close()


# ---------------------------------------------------------------------------
# Resume and paths
# ---------------------------------------------------------------------------


def test_a_resumed_fix_reruns_checks_instead_of_trusting_stale_ones(tmp_path: Path) -> None:
    state, trace, store, settings = run_one(tmp_path, "Write a docs page. [stubborn]")
    try:
        assert state.build_rounds == 2
        assert all(check.status == "passed" for check in state.build_checks)
        # A kill between the last rewrite and its re-check leaves the fixes in
        # the trace and the checks from before them in state.
        state.build_checks = [
            BuildCheck(
                name="html-parses", status="failed", excerpt="stale", reason="before the fix"
            )
        ]
        store.save_state(state)
        ctx = build_context(settings, trace=trace, store=store, run_id=state.run_id)
        asyncio.run(FixNode().run(state, ctx))
        assert [check.status for check in state.build_checks] == ["passed"] * len(HTML_CHECK_NAMES)
        reviews = [
            event for event in trace.read(state.run_id) if isinstance(event, BuildReviewEvent)
        ]
        assert len(reviews) == 2
        assert state.build_rounds == 2
    finally:
        store.close()
        trace.close()


def test_a_fragment_already_on_disk_is_not_written_again(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        run_id = trace.start_run("build", "digest")
        title, sections, _dropped = normalise_plan(
            PlanPayload(
                title="A page",
                sections=[
                    PlanSectionPayload(heading="Overview", brief="one"),
                    PlanSectionPayload(heading="Details", brief="two"),
                    PlanSectionPayload(heading="Notes", brief="three"),
                ],
            ),
            "a page",
        )
        state = RunState.new("a page", mode="build", run_id=run_id)
        state.build_title = title
        state.build_sections = sections
        workspace = build_workspace(settings, run_id)
        (workspace / "sections").mkdir(parents=True)
        first = section_fragment_path(workspace, "overview")
        first.write_text("<h2>Overview</h2><p>already here</p>", encoding="utf-8")
        ctx = build_context(settings, trace=trace, store=store, run_id=run_id)
        final = asyncio.run(Graph([DraftSectionsNode(), AssembleNode()], ctx).run(state))
        assert final.status == "succeeded"
        files = [event.payload.path for event in trace.read(run_id) if event.kind == "build.file"]
        assert files.count("sections/overview.html") == 0
        assert files.count("sections/details.html") == 1
        assert files.count("sections/notes.html") == 1
        page = (workspace / "page.html").read_text(encoding="utf-8")
        assert "already here" in page
        assert page.count('data-section="overview"') == 1
    finally:
        store.close()
        trace.close()


def test_path_traversal_in_a_section_or_file_is_refused(tmp_path: Path) -> None:
    workspace = tmp_path / "builds" / "run_x"
    workspace.mkdir(parents=True)
    for bad in ("../evil", "..\\evil", "/etc/passwd", "C:/Windows/win.ini", "a/../b"):
        with pytest.raises(BuildPathError):
            safe_section_name(bad)
        with pytest.raises(BuildPathError):
            resolve_workspace_file(workspace, bad)
    assert section_fragment_path(workspace, "details").name == "details.html"
    assert resolve_workspace_file(workspace, "sections/details.html").parent.name == "sections"


def test_an_empty_plan_is_refused(tmp_path: Path) -> None:
    with pytest.raises(BuildPlanError, match="no sections"):
        normalise_plan(PlanPayload(title="", sections=[]), "a brief")


def test_the_plan_is_capped_at_eight_sections() -> None:
    payload = PlanPayload(
        title="A page",
        sections=[PlanSectionPayload(heading=f"Part {index}", brief="x") for index in range(12)],
    )
    _title, sections, dropped = normalise_plan(payload, "a brief")
    assert len(sections) == 8
    assert dropped == 4


# ---------------------------------------------------------------------------
# What a run changed, and what it could not check
# ---------------------------------------------------------------------------


def test_a_fix_records_the_before_and_after_of_every_file_it_rewrites(tmp_path: Path) -> None:
    state, trace, store, settings = run_one(tmp_path, "Write a docs page. [review]")
    try:
        workspace = build_workspace(settings, state.run_id)
        receipt = (workspace / CHANGES_FILENAME).read_text(encoding="utf-8")
        files = [event.payload for event in trace.read(state.run_id) if event.kind == "build.file"]
        modified = {
            payload.path: payload
            for payload in files
            if payload.change == "modified"  # type: ignore[attr-defined]
        }
        created = [
            payload
            for payload in files
            if payload.change == "created"  # type: ignore[attr-defined]
        ]
        assert set(modified) == {"sections/details.html", "page.html"}
        assert all(payload.diff == CHANGES_FILENAME for payload in modified.values())  # type: ignore[attr-defined]
        assert all(payload.diff is None for payload in created)  # type: ignore[attr-defined]
        assert "-<p>[review-me] This section is a placeholder.</p>" in receipt
        assert "+<p>The section is rewritten from the reviewer's finding" in receipt
        assert "a/sections/details.html" in receipt
        assert "b/sections/details.html" in receipt
        assert "a/page.html" in receipt
        assert "a/sections/overview.html" not in receipt
        assert receipt.count("--- a/") == 2
    finally:
        store.close()
        trace.close()


def test_a_section_rebuild_records_its_diff_after_checking_the_new_page(
    tmp_path: Path,
) -> None:
    state, trace, store, settings = run_one(tmp_path, "Write a docs page about the build runtime.")
    try:
        workspace = build_workspace(settings, state.run_id)
        before_page = (workspace / "page.html").read_text(encoding="utf-8")
        before_fragment = (workspace / "sections/details.html").read_text(encoding="utf-8")
        report = rebuild_section(
            settings,
            run_id=state.run_id,
            section="details",
            store=store,
            trace=trace,
        )
        after_page = (workspace / "page.html").read_text(encoding="utf-8")
        after_fragment = (workspace / "sections/details.html").read_text(encoding="utf-8")
        receipt = (workspace / CHANGES_FILENAME).read_text(encoding="utf-8")
        assert report.others_identical is True
        assert report.checks_passed == len(HTML_CHECK_NAMES)
        assert report.diff == CHANGES_FILENAME
        assert "-<p>The specifics" in receipt
        assert "+<p>This section was rewritten for the test.</p>" in receipt
        assert "a/sections/details.html" in receipt
        assert "b/sections/details.html" in receipt
        assert "a/page.html" in receipt and "b/page.html" in receipt
        assert before_fragment != after_fragment
        assert before_page != after_page
    finally:
        store.close()
        trace.close()


def test_a_rebuild_that_would_break_the_page_is_refused_and_changes_nothing(
    tmp_path: Path,
) -> None:
    state, trace, store, settings = run_one(
        tmp_path, "Write a docs page about the build runtime. [break-page]"
    )
    try:
        workspace = build_workspace(settings, state.run_id)
        before_page = (workspace / "page.html").read_bytes()
        before_fragment = (workspace / "sections/details.html").read_bytes()
        with pytest.raises(BuildError, match="does not pass"):
            rebuild_section(
                settings,
                run_id=state.run_id,
                section="details",
                store=store,
                trace=trace,
            )
        assert (workspace / "page.html").read_bytes() == before_page
        assert (workspace / "sections/details.html").read_bytes() == before_fragment
        assert not (workspace / CHANGES_FILENAME).exists()
    finally:
        store.close()
        trace.close()


@pytest.mark.parametrize(
    ("brief", "expected"),
    [
        ("Write a docs page. [bad-plan]", "not the agreed JSON"),
        ("Write a docs page. [empty-plan]", "no sections"),
    ],
)
def test_a_build_that_produced_nothing_says_why_and_writes_no_workspace(
    tmp_path: Path, brief: str, expected: str
) -> None:
    settings = build_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        with pytest.raises(RunFailed) as caught:
            asyncio.run(run_build(brief, settings=settings, trace=trace, store=store))
        state = caught.value.state
        assert state is not None
        assert state.status == "failed"
        assert state.error is not None and expected in state.error
        assert state.build_sections == []
        assert not build_workspace(settings, state.run_id).exists()
        kinds = [event.kind for event in trace.read(state.run_id)]
        assert kinds[-1] == "run.failed"
    finally:
        store.close()
        trace.close()


def test_a_skipped_check_degrades_the_run_and_is_named_in_the_finish(
    tmp_path: Path,
) -> None:
    command = f'"{sys.executable}" -c "import time; time.sleep(1)"'
    state, trace, store, _settings = run_one(tmp_path, "Write a docs page.", check_command=command)
    try:
        assert state.status == "succeeded"
        assert state.degraded is True
        assert any("could not run: check-command" in note for note in state.notes)
        finishes = [
            event.payload for event in trace.read(state.run_id) if event.kind == "build.finish"
        ]
        assert finishes[0].checks_ok is False  # type: ignore[attr-defined]
        assert list(finishes[0].not_checked) == ["check-command"]  # type: ignore[attr-defined]
    finally:
        store.close()
        trace.close()


# ---------------------------------------------------------------------------
# The page the brief asked for: a fixed design vocabulary and its limits
# ---------------------------------------------------------------------------


def test_a_3d_scrolling_brief_gets_a_compiled_scrollytelling_page(tmp_path: Path) -> None:
    state, trace, store, settings = run_one(
        tmp_path, "make a 3D scrolling page about the build runtime. [design]"
    )
    try:
        assert state.status == "succeeded"
        page = (build_workspace(settings, state.run_id) / "page.html").read_text(encoding="utf-8")
        assert (
            'class="page page--layout-scrollytelling page--theme-dark page--accent-cyan"' in page
        )
        assert "perspective: 1100px" in page
        assert "animation-timeline: view()" in page
        assert "@media (prefers-reduced-motion: reduce)" in page
        # Every planned section is still on the page; the design never hides content.
        for section in state.build_sections:
            assert section.heading in page
        assert checks_by_name(state)["html-parses"] == "passed"
        plans = [event.payload for event in trace.read(state.run_id) if event.kind == "build.plan"]
        assert plans[0].design.layout == "scrollytelling"  # type: ignore[attr-defined]
        assert plans[0].design.theme == "dark"  # type: ignore[attr-defined]
    finally:
        store.close()
        trace.close()


def test_a_brief_ask_the_page_cannot_deliver_is_named_and_degrades_the_run(
    tmp_path: Path,
) -> None:
    state, trace, store, _settings = run_one(
        tmp_path, "Write a page with interactive 3D controls. [unmet]"
    )
    try:
        assert state.status == "succeeded"
        assert state.degraded is True
        causes = [cause for cause in state.degraded_causes if cause.code == UNMET_CAUSE_CODE]
        assert len(causes) == 1
        assert "interactive 3D controls" in causes[0].label
        assert any("interactive 3D controls" in note for note in state.notes)
        plan = next(
            event.payload for event in trace.read(state.run_id) if event.kind == "build.plan"
        )
        assert [item.ask for item in plan.unmet] == ["interactive 3D controls"]  # type: ignore[attr-defined]
        finish = next(
            event.payload for event in trace.read(state.run_id) if event.kind == "build.finish"
        )
        assert [item.ask for item in finish.unmet] == ["interactive 3D controls"]  # type: ignore[attr-defined]
        # The page itself is still delivered and checked.
        assert checks_by_name(state)["title-non-empty"] == "passed"
    finally:
        store.close()
        trace.close()


def test_the_plan_event_names_the_page_workspace_for_the_dashboard(tmp_path: Path) -> None:
    state, trace, store, settings = run_one(tmp_path, "Write a docs page.")
    try:
        plan = next(
            event.payload for event in trace.read(state.run_id) if event.kind == "build.plan"
        )
        assert plan.workspace == str(build_workspace(settings, state.run_id))  # type: ignore[attr-defined]
    finally:
        store.close()
        trace.close()


def test_a_design_outside_the_vocabulary_is_normalised_not_refused() -> None:
    design = normalise_design(
        PlanDesignPayload(layout="3D scrolling", theme="dark_technical", accent="teal")
    )
    assert design == PageDesign(layout="scrollytelling", theme="dark", accent="cyan")
    assert normalise_design(None) == PageDesign()
    assert normalise_design(PlanDesignPayload(layout="", theme="", accent="")) == PageDesign()
    bare = PlanPayload.model_validate({"title": "A page", "design": "scrollytelling"})
    assert normalise_design(bare.design) == PageDesign(layout="scrollytelling")


def test_unmet_asks_are_deduplicated_bounded_and_never_empty() -> None:
    asks = normalise_unmet(
        [
            PlanUnmetPayload(ask="  interactive   controls ", reason=" no JavaScript "),
            PlanUnmetPayload(ask="Interactive controls", reason="duplicate"),
            PlanUnmetPayload(ask="", reason="not an ask"),
            PlanUnmetPayload(ask="a video"),
        ]
    )
    assert [item.ask for item in asks] == ["interactive controls", "a video"]
    assert asks[0].reason == "no JavaScript"
    many = normalise_unmet([PlanUnmetPayload(ask=f"ask {index}") for index in range(9)])
    assert len(many) == 4


def test_the_renderer_keeps_the_editorial_layout_when_no_design_is_chosen() -> None:
    section = BuildSection(name="overview", heading="Overview", brief="one")
    page = render_page(
        "A page", [section], {"overview": "<h2>Overview</h2><p>Text.</p>"}
    )
    assert "page--layout-editorial" in page
    assert "perspective: 1100px" not in page
    assert "animation-timeline: view()" not in page


def test_the_plan_node_records_unmet_asks_in_the_state(tmp_path: Path) -> None:
    settings = build_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)

    class _PlanSupervisor:
        def call(self, role, messages, **kwargs):
            del messages, kwargs
            text = (
                '{"title": "A page",'
                ' "design": {"layout": "scrollytelling"},'
                ' "sections": [{"heading": "Overview", "brief": "one"}],'
                ' "unmet": [{"ask": "a live 3D scene", "reason": "no WebGL"}]}'
            )
            return type(
                "R",
                (),
                {"text": text, "parsed": None, "data": None, "repair_attempts": 0, "role": role},
            )()

        def health(self):
            return type("H", (), {"calls": 0, "retries": 0})()

    try:
        run_id = trace.start_run("build", "digest")
        state = RunState.new("make a page with a live 3D scene", mode="build", run_id=run_id)
        ctx = build_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=_PlanSupervisor()
        )
        asyncio.run(PlanNode().run(state, ctx))
        assert state.degraded is True
        assert [cause.code for cause in state.degraded_causes] == [UNMET_CAUSE_CODE]
        assert "a live 3D scene" in state.degraded_causes[0].label
        plan = next(event.payload for event in trace.read(run_id) if event.kind == "build.plan")
        assert plan.design.layout == "scrollytelling"  # type: ignore[attr-defined]
        assert [item.ask for item in plan.unmet] == ["a live 3D scene"]  # type: ignore[attr-defined]
    finally:
        store.close()
        trace.close()


def test_a_scrollytelling_design_does_not_call_its_own_3d_scroll_unmet() -> None:
    asks = [
        UnmetAsk("3D scrolling page", "not true 3D rendering or WebGL"),
        UnmetAsk("interactive 3D controls", "no JavaScript"),
        UnmetAsk("a live 3D scene", "no WebGL"),
        UnmetAsk("parallax sections", ""),
    ]
    kept = delivered_by_design(PageDesign(layout="scrollytelling"), asks)
    assert [item.ask for item in kept] == ["interactive 3D controls", "a live 3D scene"]
    # An editorial page delivers none of them, so nothing is dropped.
    assert delivered_by_design(PageDesign(), asks) == asks


def test_the_plan_node_does_not_degrade_a_scrollytelling_plan_for_its_own_3d_scroll(
    tmp_path: Path,
) -> None:
    settings = build_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)

    class _PlanSupervisor:
        def call(self, role, messages, **kwargs):
            del messages, kwargs
            text = (
                '{"title": "A page",'
                ' "design": {"layout": "scrollytelling", "theme": "dark"},'
                ' "sections": [{"heading": "Overview", "brief": "one"}],'
                ' "unmet": [{"ask": "3D scrolling page",'
                ' "reason": "not true 3D rendering or WebGL"}]}'
            )
            return type(
                "R",
                (),
                {"text": text, "parsed": None, "data": None, "repair_attempts": 0, "role": role},
            )()

        def health(self):
            return type("H", (), {"calls": 0, "retries": 0})()

    try:
        run_id = trace.start_run("build", "digest")
        state = RunState.new("make a 3D scrolling page", mode="build", run_id=run_id)
        ctx = build_context(
            settings, trace=trace, store=store, run_id=run_id, supervisor=_PlanSupervisor()
        )
        asyncio.run(PlanNode().run(state, ctx))
        assert state.degraded is False
        assert state.degraded_causes == []
        plan = next(event.payload for event in trace.read(run_id) if event.kind == "build.plan")
        assert plan.unmet == []  # type: ignore[attr-defined]
        assert plan.design.layout == "scrollytelling"  # type: ignore[attr-defined]
    finally:
        store.close()
        trace.close()


def test_an_unmet_ask_must_be_a_phrase_the_person_actually_wrote() -> None:
    brief = "make a 3D scrolling page about jarvis from ironman"
    asks = [
        UnmetAsk("3D scrolling page", "not rendered 3D"),
        UnmetAsk("A rendered 3D scene of J.A.R.V.I.S.", "no WebGL"),
        UnmetAsk("J.A.R.V.I.S.'s spoken voice or audio clips", "no audio"),
    ]
    kept = explicit_asks(brief, asks)
    assert [item.ask for item in kept] == ["3D scrolling page"]
    # And scrollytelling delivers that one, so the page is not degraded for it.
    assert delivered_by_design(PageDesign(layout="scrollytelling"), kept) == []
    # A phrase that is in the brief and not delivered survives both guards.
    interactive = [UnmetAsk("interactive 3D controls", "no JavaScript")]
    assert explicit_asks("make a page with interactive 3D controls", interactive) == interactive
    assert delivered_by_design(PageDesign(layout="scrollytelling"), interactive) == interactive
