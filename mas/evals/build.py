"""The ``build`` eval suite: ten acceptance properties, offline, scripted.

Every case runs the real build graph over the real engine, trace and section
files. ``MAS_PROVIDER=stub`` fixes the model's answers and its web; the flags in
a brief (``[review]``, ``[risk36]``, ...) are the suite's local hooks, exactly
like the research stub's ``[fail]``. A real brief never contains them.

Scenarios return one JSON object per case; ``mas/evals/cases/build.json``
asserts on its fields.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final

from mas.contracts import BuildReviewEvent
from mas.providers.stub import StubProvider
from mas.runtime.build import (
    CHANGES_FILENAME,
    CHECK_DUPLICATE_IDS,
    CHECK_TEMPLATE_SYNTAX,
    BuildPathError,
    build_graph,
    build_workspace,
    rebuild_section,
    resolve_workspace_file,
    run_build,
    run_checks,
    section_fragment_path,
    section_spans,
)
from mas.runtime.engine import RunFailed, RunStore
from mas.runtime.state import RunState
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.trace import TraceStore

KILL_EXIT_CODE: Final = 88
CHILD_ARGV_LENGTH: Final = 3
DEFAULT_BRIEF: Final = "Write a docs page about the build runtime."
PROBE_BRIEF: Final = "Write the Alpha page. It covers alpha things and only alpha things."
SECOND_BRIEF: Final = "Write the Beta page. It covers beta things and only beta things."
TRAVERSAL_PATHS: Final[tuple[str, ...]] = (
    "../escape.html",
    "..\\escape.html",
    "/etc/passwd",
    "C:/Windows/win.ini",
    "sections/../../escape.html",
)

SCENARIOS: dict[str, Callable[[Mapping[str, Any], Path], Mapping[str, Any]]] = {}


def scenario(
    name: str,
) -> Callable[[Callable[..., Mapping[str, Any]]], Callable[..., Mapping[str, Any]]]:
    def register(fn: Callable[..., Mapping[str, Any]]) -> Callable[..., Mapping[str, Any]]:
        SCENARIOS[name] = fn
        return fn

    return register


def eval_settings(workdir: Path) -> Settings:
    return load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_BUILD_DIR": str(workdir / "builds"),
            "MAS_BUDGETS__RUN_DEADLINE_S": "120",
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


def _build(  # noqa: PLR0913 - one keyword per knob
    settings: Settings,
    trace: TraceStore,
    store: RunStore,
    brief: str,
    *,
    check_command: str | None = None,
    check_timeout_s: float = 10.0,
) -> RunState:
    return asyncio.run(
        run_build(
            brief,
            settings=settings,
            trace=trace,
            store=store,
            check_command=check_command,
            check_timeout_s=check_timeout_s,
        )
    )


def _page(settings: Settings, run_id: str) -> str:
    return (build_workspace(settings, run_id) / "page.html").read_text(encoding="utf-8")


def _checks(state: RunState) -> dict[str, str]:
    return {check.name: check.status for check in state.build_checks}


def run_build_eval(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    name = str(spec.get("scenario", ""))
    handler = SCENARIOS.get(name)
    if handler is None:
        raise KeyError(f"unknown build scenario {name!r}")
    return handler(spec, workdir)


# ---------------------------------------------------------------------------
# 1. Every planned section, and valid HTML
# ---------------------------------------------------------------------------


@scenario("page_has_every_section")
def _page_has_every_section(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    brief = str(spec.get("brief", DEFAULT_BRIEF))
    with open_stores(settings) as (trace, store):
        state = _build(settings, trace, store, brief)
        page = _page(settings, state.run_id)
    sections = [section.name for section in state.build_sections]
    headings = [section.heading for section in state.build_sections]
    return {
        "status": state.status,
        "sections": sections,
        "section_count": len(sections),
        "headings_present": all(heading in page for heading in headings),
        "html_parses": _checks(state).get("html-parses"),
        "checks": _checks(state),
        "page_bytes": len(page),
        "page_has_doctype": page.lstrip().lower().startswith("<!doctype html>"),
    }


# ---------------------------------------------------------------------------
# 2. Section replacement changes only one section
# ---------------------------------------------------------------------------


@scenario("section_replacement")
def _section_replacement(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        state = _build(settings, trace, store, str(spec.get("brief", DEFAULT_BRIEF)))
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
        after_checks = {
            item.name: item.status
            for item in run_checks(after, workspace=workspace, page_path=workspace / "page.html")
        }
    others = {
        name: before_spans[name] == after_spans.get(name)
        for name in before_spans
        if name != "details"
    }
    start_marker = "<!-- build:section:details:start -->"
    end_marker = "<!-- build:section:details:end -->"
    return {
        "status": state.status,
        "report_others_identical": report.others_identical,
        "others": others,
        "all_others_identical": bool(others) and all(others.values()),
        "target_changed": before_spans.get("details") != after_spans.get("details"),
        "prefix_identical": before[: before.find(start_marker)]
        == after[: after.find(start_marker)],
        "suffix_identical": before[before.find(end_marker) :] == after[after.find(end_marker) :],
        "page_valid_after": after_checks.get("html-parses"),
    }


# ---------------------------------------------------------------------------
# 3. Two concurrent builds do not share state
# ---------------------------------------------------------------------------


@scenario("concurrent_builds")
def _concurrent_builds(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):

        async def both() -> tuple[RunState, RunState]:
            return await asyncio.gather(
                run_build(PROBE_BRIEF, settings=settings, trace=trace, store=store),
                run_build(SECOND_BRIEF, settings=settings, trace=trace, store=store),
            )

        alpha, beta = asyncio.run(both())
        alpha_page = _page(settings, alpha.run_id)
        beta_page = _page(settings, beta.run_id)
    return {
        "status_a": alpha.status,
        "status_b": beta.status,
        "ids_differ": alpha.run_id != beta.run_id,
        "alpha_has_alpha": "Alpha" in alpha_page,
        "alpha_has_beta": "Beta" in alpha_page,
        "beta_has_beta": "Beta" in beta_page,
        "beta_has_alpha": "Alpha" in beta_page,
        "pages_differ": alpha_page != beta_page,
    }


# ---------------------------------------------------------------------------
# 4-5. The deterministic checks
# ---------------------------------------------------------------------------


@scenario("template_syntax")
def _template_syntax(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        state = _build(settings, trace, store, "Write a docs page. [risk36]")
        page = _page(settings, state.run_id)
    check = next(item for item in state.build_checks if item.name == CHECK_TEMPLATE_SYNTAX)
    return {
        "status": state.status,
        "degraded": state.degraded,
        "check_status": check.status,
        "check_ok": check.ok,
        "reason": check.reason,
        "page_has_opener": "{{" in page,
    }


@scenario("defect_check")
def _defect_check(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    name = str(spec.get("check", CHECK_DUPLICATE_IDS))
    flag = str(spec.get("flag", "[dup-id]"))
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        state = _build(settings, trace, store, f"Write a docs page. {flag}")
    checks = _checks(state)
    target = checks.get(name, "absent")
    others = [status for check, status in checks.items() if check != name]
    return {
        "status": state.status,
        "check": name,
        "check_status": target,
        "other_checks_passed": all(status == "passed" for status in others),
        "degraded": state.degraded,
    }


@scenario("skipped_check")
def _skipped_check(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    command = f'"{sys.executable}" -c "import time; time.sleep(1)"'
    with open_stores(settings) as (trace, store):
        state = _build(
            settings,
            trace,
            store,
            "Write a docs page.",
            check_command=command,
            check_timeout_s=0.3,
        )
    checks = _checks(state)
    command_check = next(
        (item for item in state.build_checks if item.name == "check-command"), None
    )
    builtin = [status for name, status in checks.items() if name != "check-command"]
    with open_stores(settings) as (trace, _store):
        finishes = [
            event.payload for event in trace.read(state.run_id) if event.kind == "build.finish"
        ]
    finish = finishes[0] if finishes else None
    return {
        "status": state.status,
        "command_status": "absent" if command_check is None else command_check.status,
        "command_ok": False if command_check is None else command_check.ok,
        "reason": "" if command_check is None else command_check.reason,
        "builtin_passed": bool(builtin) and all(status == "passed" for status in builtin),
        "degraded": state.degraded,
        "checks_ok": True if finish is None else bool(finish.checks_ok),  # type: ignore[attr-defined]
        "not_checked": [] if finish is None else list(finish.not_checked),  # type: ignore[attr-defined]
    }


# ---------------------------------------------------------------------------
# 6-7. Review and fix
# ---------------------------------------------------------------------------


@scenario("review_fix")
def _review_fix(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        state = _build(settings, trace, store, "Write a docs page. [review]")
        page = _page(settings, state.run_id)
        reviews = [
            event for event in trace.read(state.run_id) if isinstance(event, BuildReviewEvent)
        ]
        fixes = [event.payload for event in trace.read(state.run_id) if event.kind == "build.fix"]
        finishes = [
            event.payload for event in trace.read(state.run_id) if event.kind == "build.finish"
        ]
    return {
        "status": state.status,
        "review_rounds": [event.payload.round for event in reviews],
        "round1_findings": len(reviews[0].payload.findings) if reviews else 0,
        "round2_findings": len(reviews[1].payload.findings) if len(reviews) > 1 else -1,
        "fixes": [
            {"round": fix.round, "section": fix.section, "ok": fix.ok}  # type: ignore[attr-defined]
            for fix in fixes
        ],
        "marker_gone": "[review-me]" not in page,
        "checks_all_passed": all(check.status == "passed" for check in state.build_checks),
        "finish_remaining": len(finishes[0].remaining) if finishes else -1,  # type: ignore[attr-defined]
        "degraded": state.degraded,
    }


@scenario("change_diff")
def _change_diff(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """A fix rewrites an existing fragment and page; the workspace keeps the diff."""
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        state = _build(settings, trace, store, "Write a docs page. [review]")
        workspace = build_workspace(settings, state.run_id)
        receipt_path = workspace / CHANGES_FILENAME
        receipt = receipt_path.read_text(encoding="utf-8") if receipt_path.is_file() else ""
        files = [event.payload for event in trace.read(state.run_id) if event.kind == "build.file"]
    modified = {
        str(item.path): item
        for item in files
        if item.change == "modified"  # type: ignore[attr-defined]
    }
    created = [item for item in files if item.change == "created"]  # type: ignore[attr-defined]
    section = modified.get("sections/details.html")
    page = modified.get("page.html")
    return {
        "status": state.status,
        "receipt_exists": receipt_path.is_file(),
        "receipt_before": "-<p>[review-me] This section is a placeholder.</p>" in receipt,
        "receipt_after": "The section is rewritten from the reviewer's finding" in receipt,
        "receipt_headers": receipt.count("--- a/"),
        "section_modified": section is not None,
        "section_diff": None if section is None else section.diff,  # type: ignore[attr-defined]
        "page_modified": page is not None,
        "page_diff": None if page is None else page.diff,  # type: ignore[attr-defined]
        "created_have_no_diff": all(item.diff is None for item in created),  # type: ignore[attr-defined]
    }


@scenario("two_rounds")
def _two_rounds(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        state = _build(settings, trace, store, "Write a docs page. [stubborn]")
        reviews = [
            event for event in trace.read(state.run_id) if isinstance(event, BuildReviewEvent)
        ]
        finishes = [
            event.payload for event in trace.read(state.run_id) if event.kind == "build.finish"
        ]
        fix_events = sum(1 for event in trace.read(state.run_id) if event.kind == "build.fix")
    remaining = finishes[0].remaining if finishes else []  # type: ignore[attr-defined]
    return {
        "status": state.status,
        "review_rounds": [event.payload.round for event in reviews],
        "review_events": len(reviews),
        "fix_events": fix_events,
        "remaining_sections": [finding.section for finding in remaining],
        "degraded": state.degraded,
        "notes_mention_remaining": any("remain" in note for note in state.notes),
    }


# ---------------------------------------------------------------------------
# 8. Resume after a kill mid-build
# ---------------------------------------------------------------------------


class _KillingProvider:
    """The scripted model, killed on the Nth call to make a real crash."""

    name = "stub"

    def __init__(self, exit_on: int) -> None:
        self._inner = StubProvider()
        self._exit_on = exit_on
        self.calls = 0

    def complete(self, messages: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls >= self._exit_on:
            os._exit(KILL_EXIT_CODE)
        return self._inner.complete(messages, **kwargs)

    def close(self) -> None:
        self._inner.close()


@scenario("resume_after_kill")
def _resume_after_kill(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    exit_code = _run_child(workdir)
    run_id = (workdir / "run_id.txt").read_text(encoding="utf-8").strip()
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        after_kill = store.load_state(run_id)
        completed_after_kill = store.completed_nodes(run_id)
        workspace = build_workspace(settings, run_id)
        fragments_after_kill = sorted(path.stem for path in (workspace / "sections").glob("*.html"))
        graph = build_graph(settings, trace=trace, store=store, run_id=run_id)
        final = asyncio.run(graph.resume(run_id))
        files: dict[str, int] = {}
        for event in trace.read(run_id):
            if event.kind != "build.file":
                continue
            path = str(event.payload.path)  # type: ignore[attr-defined]
            if path.startswith("sections/"):
                files[path] = files.get(path, 0) + 1
        page = _page(settings, run_id)
    return {
        "child_exit_code": exit_code,
        "status_after_kill": after_kill.status,
        "completed_after_kill": completed_after_kill,
        "fragments_after_kill": fragments_after_kill,
        "status_after_resume": final.status,
        "section_file_events": files,
        "overview_events": files.get("sections/overview.html", 0),
        "details_events": files.get("sections/details.html", 0),
        "notes_events": files.get("sections/notes.html", 0),
        "max_events_per_section": max(files.values()) if files else 0,
        "page_sections": page.count('data-section="'),
        "page_has_every_section": all(
            section in page for section in ("Overview", "Details", "Notes")
        ),
    }


def _run_child(workdir: Path) -> int:
    root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(root)}
    completed = subprocess.run(
        [sys.executable, "-m", "mas.evals.build", "child", str(workdir)],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return completed.returncode


def _child(workdir: Path) -> int:
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("build", "kill-mid-draft")
        (workdir / "run_id.txt").write_text(run_id, encoding="utf-8")
        state = RunState.new(DEFAULT_BRIEF, mode="build", run_id=run_id)
        supervisor = Supervisor(
            settings,
            providers={"stub": _KillingProvider(3)},
            trace=trace,
            run_id=run_id,
        )
        graph = build_graph(
            settings, trace=trace, store=store, run_id=run_id, supervisor=supervisor
        )
        asyncio.run(graph.run(state))
    return 0


# ---------------------------------------------------------------------------
# 9. Path traversal
# ---------------------------------------------------------------------------


@scenario("traversal_refused")
def _traversal_refused(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    import tempfile

    settings = eval_settings(workdir)
    with tempfile.TemporaryDirectory() as outside:
        escape_target = Path(outside) / "escape.html"
        escape_target.write_text("outside the build", encoding="utf-8")
        workspace = settings.build_dir / "run_traversal"
        (workspace / "sections").mkdir(parents=True)
        refused: list[str] = []
        for bad in TRAVERSAL_PATHS:
            for attempt in (
                lambda value=bad: section_fragment_path(workspace, value),
                lambda value=bad: resolve_workspace_file(workspace, value),
            ):
                try:
                    attempt()
                except BuildPathError:
                    refused.append(bad)
                    break
        section_ok = section_fragment_path(workspace, "details").name == "details.html"
    page, path = _valid_page(workspace)
    results = {
        item.name: item.status for item in run_checks(page, workspace=workspace, page_path=path)
    }
    return {
        "refused": sorted(set(refused)),
        "all_refused": len(set(refused)) == len(TRAVERSAL_PATHS),
        "valid_section_resolves": section_ok,
        "html_parses": results.get("html-parses"),
    }


@scenario("malformed_plan")
def _malformed_plan(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """The planner answers with prose; the build must fail naming that, not a plan."""
    return _failed_build(workdir, "Write a docs page. [bad-plan]")


@scenario("empty_plan")
def _empty_plan(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """The planner answers with no sections; the build fails and writes nothing."""
    return _failed_build(workdir, "Write a docs page. [empty-plan]")


def _failed_build(workdir: Path, brief: str) -> Mapping[str, Any]:
    settings = eval_settings(workdir)
    with open_stores(settings) as (trace, store):
        try:
            state = _build(settings, trace, store, brief)
        except RunFailed as exc:
            if exc.state is None:  # pragma: no cover - this graph always carries it
                raise
            state = exc.state
        workspace = build_workspace(settings, state.run_id)
        kinds = [event.kind for event in trace.read(state.run_id)]
    return {
        "status": state.status,
        "error": state.error or "",
        "has_page": (workspace / "page.html").is_file(),
        "workspace_exists": workspace.is_dir(),
        "terminal": kinds[-1] if kinds else "",
    }


def _valid_page(workspace: Path) -> tuple[str, Path]:
    page = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>A page</title>'
        '</head><body><section id="one"><p>ok</p></section></body></html>'
    )
    path = workspace / "page.html"
    path.write_text(page, encoding="utf-8")
    return page, path


if __name__ == "__main__":
    if len(sys.argv) >= CHILD_ARGV_LENGTH and sys.argv[1] == "child":
        sys.exit(_child(Path(sys.argv[2])))
    print("usage: python -m mas.evals.build child <workdir>", file=sys.stderr)
    sys.exit(2)


__all__ = ["SCENARIOS", "eval_settings", "run_build_eval"]
