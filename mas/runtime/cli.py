"""The phase-3 command line: run, resume, replay, cancel, list.

``python -m mas.runtime.cli run "question" --max-sources 4`` is the whole
product in one command: it reads the gateway from settings (never printing the
key), runs the research graph, and prints one compact table plus the answer.

The table is deliberately the same shape for a fresh run, a resume and a replay,
so two runs can be compared by eye. Everything in it is read from the run's own
trace and ledger after the fact — nothing is remembered in this process and
printed as if it were evidence.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from mas.contracts import BuildFinishEvent, BuildFixEvent, BuildReviewEvent, digest
from mas.ledger.cache import SourceCache
from mas.ledger.store import LedgerStore
from mas.overlay import attach_overlay
from mas.runtime.build import (
    BUILD_MODE,
    CHANGES_FILENAME,
    DEFAULT_CHECK_TIMEOUT_S,
    build_graph,
    build_workspace,
    rebuild_section,
    run_build,
)
from mas.runtime.computer import (
    COMPUTER_MODE,
    COMPUTER_NOT_ALLOWED_MESSAGE,
    COMPUTER_NOT_RESUMABLE_MESSAGE,
    DECIDE_ROLE,
    DEFAULT_MAX_ACTIONS,
    MAX_ACTIONS_HARD_CAP,
    computer_graph,
)
from mas.runtime.doctor import DOCTOR_TIMEOUT_S, run_doctor
from mas.runtime.engine import (
    Graph,
    ReplayReport,
    RunFailed,
    RunNotResumableError,
    RunStateError,
    RunStore,
    request_cancel,
)
from mas.runtime.export import ExportError, document_for, write_export
from mas.runtime.inheritance import FollowUp, FollowUpError, resolve_follow_up
from mas.runtime.research import (
    DEEP_MODE,
    DEEP_SOURCE_CEILING,
    DEFAULT_MAX_SOURCES,
    SourceCapError,
    deep_report,
    research_graph,
    resolve_source_cap,
)
from mas.runtime.saved import SavedAnswerError, save_run, saved_answers, saved_status
from mas.runtime.state import RESUMABLE_STATUSES, RunState, status_line
from mas.settings import Settings, load_settings
from mas.supervisor import model_account_lines
from mas.tools.search import DEFAULT_PROBE_QUERY
from mas.trace import RunNotFoundError as TraceRunNotFoundError
from mas.trace import TraceStore

MODES: Final[tuple[str, ...]] = ("research", DEEP_MODE, "build", "computer")


def main(argv: Sequence[str] | None = None) -> int:  # noqa: C901, PLR0911, PLR0912 - one branch per command
    _utf8_console()
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    settings = load_settings()
    if args.command == "run":
        if args.resume:
            return _resume(settings, args.resume, max_sources=args.max_sources)
        if not args.question:
            parser.error("a run needs a question, or --resume <run_id> to continue one")
        return _run(settings, args)
    if args.command == "build":
        return _build(settings, args)
    if args.command == "resume":
        return _resume(settings, args.run_id, max_sources=args.max_sources)
    if args.command == "replay":
        return _replay(settings, args.run_id, node=args.node)
    if args.command == "cancel":
        return _cancel(settings, args.run_id)
    if args.command == "runs":
        return _runs(settings, limit=args.limit)
    if args.command == "save":
        return _save(settings, args)
    if args.command == "saved":
        return _saved(settings, args)
    if args.command == "export":
        return _export(settings, args)
    if args.command == "cache":
        return _cache(settings, args)
    if args.command == "doctor":
        return _doctor(settings, args)
    parser.error(f"unknown command {args.command!r}")
    return 2


def _utf8_console() -> None:
    """Make stdout/stderr survive any text a model produces.

    A Windows console defaults to cp1252, and a model answer can contain a
    non-breaking hyphen, an arrow or an emoji. Printing it must not turn a
    finished run into a traceback: the report is the point.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):  # pragma: no cover - an exotic stream
                continue


def _parser() -> argparse.ArgumentParser:  # noqa: PLR0915 - one subcommand per line
    parser = argparse.ArgumentParser(
        prog="python -m mas.runtime.cli",
        description="Run, resume, replay and inspect v2 research and build runs.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="start a research run, or continue one")
    run_parser.add_argument("question", nargs="?", default=None, help="the question to answer")
    run_parser.add_argument(
        "--resume",
        default=None,
        metavar="RUN_ID",
        help="continue a failed or interrupted run from its first unfinished node",
    )
    run_parser.add_argument(
        "--mode",
        default=None,
        choices=MODES,
        help=(
            "research (default, or MAS_DEFAULTS__MODE) reads a handful of pages; deep "
            f"searches many queries for up to {DEEP_SOURCE_CEILING} sources and stops "
            "at its own time budget"
        ),
    )
    run_parser.add_argument(
        "--max-sources",
        type=int,
        default=None,
        help=(
            f"how many pages to capture (research default: MAS_DEFAULTS__MAX_SOURCES "
            f"or {DEFAULT_MAX_SOURCES}; deep defaults to its configured cap and may "
            f"not exceed {DEEP_SOURCE_CEILING})"
        ),
    )
    run_parser.add_argument(
        "--deadline-s",
        type=float,
        default=None,
        help="override the run's wall deadline in seconds",
    )
    run_parser.add_argument(
        "--fresh",
        action="store_true",
        help=(
            "bypass the source cache for this run: fetch every page from the network "
            "even if the ledger captured it inside the freshness window"
        ),
    )
    run_parser.add_argument(
        "--follow-up",
        default=None,
        metavar="RUN_ID",
        help=(
            "ask this question against an earlier research run's captured evidence: "
            "its captures that still answer are reused, its claims are never inherited"
        ),
    )
    run_parser.add_argument(
        "--check-command",
        default=None,
        help="a command the build runs as one more deterministic check",
    )
    run_parser.add_argument(
        "--check-timeout-s",
        type=float,
        default=DEFAULT_CHECK_TIMEOUT_S,
        help="timeout for --check-command (a timeout is skipped, not passed)",
    )
    run_parser.add_argument(
        "--allow-computer",
        action="store_true",
        help="allow a computer run to drive this PC's desktop (off by default)",
    )
    run_parser.add_argument(
        "--max-actions",
        type=int,
        default=None,
        help=f"actions a computer run may perform (default {DEFAULT_MAX_ACTIONS}, max "
        f"{MAX_ACTIONS_HARD_CAP})",
    )
    run_parser.add_argument(
        "--cursor",
        dest="cursor",
        action="store_true",
        default=None,
        help="show the cursor overlay for a computer run (default: from settings)",
    )
    run_parser.add_argument(
        "--no-cursor",
        dest="cursor",
        action="store_false",
        help="never build the cursor overlay",
    )

    build_parser = subparsers.add_parser(
        "build", help="start a build, or rebuild one section in an existing build"
    )
    build_parser.add_argument("brief", nargs="?", default=None, help="what the page must be about")
    build_parser.add_argument(
        "--run-id",
        default=None,
        help="the build to edit with --section (default: the most recent build)",
    )
    build_parser.add_argument(
        "--section",
        default=None,
        help="rebuild only this section and splice it into the existing page",
    )
    build_parser.add_argument("--check-command", default=None)
    build_parser.add_argument("--check-timeout-s", type=float, default=DEFAULT_CHECK_TIMEOUT_S)
    build_parser.add_argument("--deadline-s", type=float, default=None)

    resume_parser = subparsers.add_parser("resume", help="continue a crashed run")
    resume_parser.add_argument("run_id")
    resume_parser.add_argument(
        "--max-sources",
        type=int,
        default=None,
        help="override the cap this run resumes with (default: the run's own)",
    )

    replay_parser = subparsers.add_parser("replay", help="re-run a recorded run's nodes")
    replay_parser.add_argument("run_id")
    replay_parser.add_argument(
        "--node",
        default=None,
        help="where to start (default: the first node after the last capture)",
    )

    cancel_parser = subparsers.add_parser("cancel", help="ask a run to stop")
    cancel_parser.add_argument("run_id")

    runs_parser = subparsers.add_parser("runs", help="list runs")
    runs_parser.add_argument("--limit", type=int, default=20)

    save_parser = subparsers.add_parser(
        "save",
        help="name a finished answer so it can be found again",
        description=(
            "Name one finished research answer. Saving is metadata: the run, its ledger "
            "and its trace are untouched, and the captures its claims cite stay protected "
            "from `mas cache prune`. Re-saving renames it and keeps the original save date."
        ),
    )
    save_parser.add_argument("run_id")
    save_parser.add_argument(
        "--title",
        default="",
        help="the name to file it under (default: the question)",
    )

    saved_parser = subparsers.add_parser("saved", help="list saved answers, newest save first")
    saved_parser.add_argument("--limit", type=int, default=20)

    export_parser = subparsers.add_parser(
        "export",
        help="write one answer as a single self-contained HTML file",
        description=(
            "Write one answer and its evidence as one HTML file: the question, the answer "
            "with each citation marker numbered, every cited claim's quote, verdict and "
            "source with the source's capture date and sha256, and the run's disclosures. "
            "No script, no font, no network: the file opens from disk on any machine."
        ),
    )
    export_parser.add_argument("run_id")
    export_parser.add_argument(
        "--out",
        required=True,
        metavar="PATH",
        help="where to write the file (e.g. answer.html)",
    )
    export_parser.add_argument(
        "--title",
        default="",
        help="the document's name (default: its saved title, or its question)",
    )

    cache_parser = subparsers.add_parser("cache", help="inspect and prune the source cache")
    cache_commands = cache_parser.add_subparsers(dest="cache_command", required=True)
    stats_parser = cache_commands.add_parser(
        "stats", help="object count and bytes, the capture range, missing objects"
    )
    stats_parser.add_argument(
        "--max-age-s",
        type=float,
        default=None,
        help="the window to report against (default: MAS_CACHE__MAX_AGE_S)",
    )
    prune_parser = cache_commands.add_parser(
        "prune",
        help="delete old unreferenced captures (dry run unless --yes)",
        description=(
            "Delete captures older than the cutoff that no claim in any run's ledger "
            "cites. A real prune is refused while a run is still active, because that "
            "run may be about to reuse a capture this would delete; --force overrides "
            "the refusal. A dry run touches nothing and is always allowed."
        ),
    )
    prune_parser.add_argument(
        "--older-than",
        type=float,
        required=True,
        metavar="DAYS",
        help="only captures older than this many days are candidates",
    )
    prune_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="delete nothing and report what would go (this is already the default)",
    )
    prune_parser.add_argument(
        "--yes",
        action="store_true",
        help="actually delete; without it the command is a dry run",
    )
    prune_parser.add_argument(
        "--force",
        action="store_true",
        help="delete even while a run is active (a deliberate override)",
    )

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="check what a research run needs before it starts one",
    )
    doctor_parser.add_argument(
        "--probe-query",
        default=None,
        help="the query each search provider is probed with",
    )
    doctor_parser.add_argument(
        "--timeout-s",
        type=float,
        default=DOCTOR_TIMEOUT_S,
        help=f"per-check network timeout (default {DOCTOR_TIMEOUT_S:.0f} s)",
    )
    return parser


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _follow_up_refusal(args: argparse.Namespace) -> str:
    """The sentence a follow-up that cannot start gets, or ``""`` when it can."""
    if not args.follow_up:
        return ""
    if args.mode == DEEP_MODE:
        return (
            "a follow-up asks a question of a previous answer, and runs in research mode; "
            "a deep run plans its own searches, so it cannot stand on another run's captures"
        )
    if args.mode != "research":
        return "a follow-up needs a research run: --follow-up is not used by build or computer"
    if args.fresh:
        return (
            "a follow-up cannot bypass the cache: --follow-up reuses its parent's "
            "captures only while the cache policy allows it, so --fresh cannot be used"
        )
    return ""


def _research_setup(settings: Settings, args: argparse.Namespace) -> tuple[Settings, int] | None:
    """The settings and the source cap a research-shaped run starts with.

    ``None`` means the run was refused, and the one sentence that says why has
    already been printed. Deep mode takes its own time budget here: the mode
    exists to spend an hour, and a deep run that inherited the ten-minute
    research deadline would stop before its plan had been searched.
    """
    try:
        cap = resolve_source_cap(
            args.mode, args.max_sources, default_sources=settings.deep.default_sources
        )
    except SourceCapError as exc:
        print(f"cannot start this run: {exc}")
        return None
    if args.mode == DEEP_MODE and args.deadline_s is None:
        settings = _with_deadline(settings, settings.deep.max_seconds)
    return settings, cap


def _run(settings: Settings, args: argparse.Namespace) -> int:  # noqa: PLR0911 - one branch per mode
    settings = _with_deadline(settings, args.deadline_s)
    args.mode = args.mode or settings.defaults.mode
    # A deep run has its own configured default; the product-wide research
    # cap must not silently replace it when the mode is chosen by default.
    if args.mode != DEEP_MODE and args.max_sources is None:
        args.max_sources = settings.defaults.max_sources
    refusal = _follow_up_refusal(args)
    if refusal:
        print(refusal)
        return 2
    setup = _research_setup(settings, args)
    if setup is None:
        return 2
    settings, cap = setup
    if args.mode == COMPUTER_MODE:
        return _run_computer(
            settings,
            args.question,
            allow_computer=args.allow_computer,
            max_actions=args.max_actions,
            cursor=args.cursor,
        )
    if args.mode == BUILD_MODE:
        return _run_build(
            settings,
            args.question,
            check_command=args.check_command,
            check_timeout_s=args.check_timeout_s,
        )
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    run_id = ""
    parent: FollowUp | None = None
    try:
        try:
            if args.follow_up:
                parent = resolve_follow_up(store.load_state, args.follow_up)
        except FollowUpError as exc:
            print(f"cannot follow up: {exc}")
            return 2
        run_id = trace.start_run(args.mode, digest(args.question))
        state = RunState.new(args.question, mode=args.mode, run_id=run_id)
        state.fresh = bool(getattr(args, "fresh", False))
        state.follow_up_of = parent.run_id if parent is not None else ""
        try:
            graph = research_graph(
                settings,
                trace=trace,
                store=store,
                run_id=run_id,
                max_sources=cap,
                follow_up_of=state.follow_up_of or None,
                mode=args.mode,
            )
        except FollowUpError as exc:
            print(f"cannot follow up: {exc}")
            return 2
        _print_run_head(settings, args.question, run_id, args.mode, cap, parent, fresh=state.fresh)
        try:
            state = asyncio.run(graph.run(state))
        except RunFailed as exc:
            print(f"FAILED   {exc}")
            _print_report(settings, run_id, trace, store)
            return 1
        _print_report(settings, run_id, trace, store)
        return 0
    finally:
        store.close()
        trace.close()


def _print_run_head(  # noqa: PLR0913, PLR0917 - the head of a run, one fact per line
    settings: Settings,
    question: str,
    run_id: str,
    mode: str,
    cap: int,
    parent: FollowUp | None,
    *,
    fresh: bool,
) -> None:
    """The five lines a run prints before it starts, including what it will spend."""
    print(f"run      {run_id}")
    print(f"question {question}")
    if mode == DEEP_MODE:
        print(
            f"mode     deep: up to {cap} sources, {settings.budgets.run_deadline_s:.0f}s "
            "budget, stops and reports what it cut"
        )
    if parent is not None:
        print(f"follow   {parent.run_id}: {parent.question}")
    print(f"gateway  {settings.gateway.base_url} ({settings.gateway.model})")
    if fresh:
        print("cache    bypassed (--fresh): every page is fetched")
    elif settings.cache.enabled:
        print(f"cache    on, reuse a capture younger than {_age_window(settings)}")
    else:
        print("cache    off (MAS_CACHE__ENABLED=false)")


def _doctor(settings: Settings, args: argparse.Namespace) -> int:
    """Print the doctor table and return its exit code: 0 when a run can work."""
    timeout_s = max(1.0, args.timeout_s)
    probe_query = str(args.probe_query) if args.probe_query else DEFAULT_PROBE_QUERY
    report = run_doctor(settings, timeout_s=timeout_s, probe_query=probe_query)
    print("")
    print(report.render())
    return report.exit_code


def _run_computer(
    settings: Settings,
    task: str,
    *,
    allow_computer: bool,
    max_actions: int | None,
    cursor: bool | None,
) -> int:
    """A computer run, with the overlay observing the trace it writes."""
    if not settings.computer.enabled:
        print(
            "computer use is off in settings (MAS_COMPUTER__ENABLED=false); "
            "turn it on before starting a computer run"
        )
        return 2
    if not allow_computer:
        print(COMPUTER_NOT_ALLOWED_MESSAGE)
        return 2
    cap = max(1, min(int(max_actions or settings.computer.max_actions), MAX_ACTIONS_HARD_CAP))
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    observer = None
    try:
        run_id = trace.start_run(COMPUTER_MODE, digest(task), allow_computer=True)
        state = RunState.new(task, mode=COMPUTER_MODE, run_id=run_id)
        state.allow_computer = True
        state.computer_max_actions = cap
        print(f"run      {run_id}")
        print(f"task     {task}")
        print(f"actions  at most {cap}")
        enabled = settings.computer.cursor if cursor is None else cursor
        observer = attach_overlay(
            settings=settings,
            trace=trace,
            run_id=run_id,
            store=store,
            enabled=enabled,
        )
        if enabled:
            print("cursor   on (Escape cancels the run)")
        try:
            graph = computer_graph(
                settings,
                trace=trace,
                store=store,
                run_id=run_id,
                allow_computer=True,
                max_actions=cap,
            )
            state = asyncio.run(graph.run(state))
        except RunFailed as exc:
            print(f"FAILED   {exc}")
            _print_computer_report(settings, run_id, trace)
            return 1
        _print_computer_report(settings, run_id, trace)
        return 0
    finally:
        if observer is not None:
            observer.stop()
        store.close()
        trace.close()


def _model_line(models: dict[tuple[str, str], int]) -> str:
    """The decide calls as one line: every model that answered, with its count."""
    return ", ".join(
        f"{provider}:{model} ({calls} call(s))" for (provider, model), calls in models.items()
    )


def _print_computer_report(  # noqa: C901 - one branch per event kind
    settings: Settings, run_id: str, trace: TraceStore
) -> None:
    """The action audit, read from the trace after the run, never from memory.

    The report names the model that actually answered each decide call, so a
    run that fell back is visible here rather than only in the trace, and it
    prints a budget stop's own sentence: the limit, what was spent and how to
    raise it.
    """
    rows: dict[int, list[str]] = {}
    captures: list[str] = []
    models: dict[tuple[str, str], int] = {}
    finish: dict[str, object] = {}
    for event in trace.read(run_id):
        payload = event.typed_payload()
        if payload is None:
            continue
        if event.kind == "action.requested":
            index = int(getattr(payload, "index", 0))
            rows[index] = [
                str(index),
                str(getattr(payload, "action", "")),
                str(getattr(payload, "target", "") or ""),
                "requested",
                "",
            ]
        elif event.kind == "action.completed":
            index = int(getattr(payload, "index", 0))
            row = rows.get(index) or [str(index), str(getattr(payload, "action", "")), "", "", ""]
            row[3] = str(getattr(payload, "outcome", ""))
            row[4] = str(getattr(payload, "error", "") or "")
            rows[index] = row
        elif event.kind == "computer.capture":
            captures.append(str(getattr(payload, "name", "")))
        elif event.kind == "model.response" and getattr(payload, "role", "") == DECIDE_ROLE:
            key = (str(getattr(payload, "provider", "")), str(getattr(payload, "model", "")))
            models[key] = models.get(key, 0) + 1
        elif event.kind == "computer.finish":
            finish = {
                "reason": getattr(payload, "reason", ""),
                "actions": getattr(payload, "actions", 0),
                "budget": getattr(payload, "budget", 0),
                "detail": getattr(payload, "detail", "") or "",
            }
    print(
        _table(
            ("#", "ACTION", "TARGET", "OUTCOME", "ERROR"),
            [tuple(rows[index]) for index in sorted(rows)] or [("-", "no actions", "", "", "")],
        )
    )
    if models:
        print(f"model    {_model_line(models)}")
    print(
        f"actions  {finish.get('actions', 0)}/{finish.get('budget', 0)}  "
        f"stopped: {finish.get('reason', 'unknown')}"
    )
    detail = str(finish.get("detail", "") or "")
    if detail:
        print(f"stop     {detail}")
    if captures:
        directory = settings.computer.capture_dir / run_id
        print(f"capture  {directory / captures[-1]}")


def _build(settings: Settings, args: argparse.Namespace) -> int:
    settings = _with_deadline(settings, args.deadline_s)
    if args.section:
        return _rebuild_section(settings, args)
    if not args.brief:
        print("a build needs a brief (or --run-id with --section to rebuild one)")
        return 2
    return _run_build(
        settings,
        args.brief,
        check_command=args.check_command,
        check_timeout_s=args.check_timeout_s,
    )


def _run_build(
    settings: Settings,
    brief: str,
    *,
    check_command: str | None,
    check_timeout_s: float,
) -> int:
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        print(f"brief    {brief}")
        try:
            state = asyncio.run(
                run_build(
                    brief,
                    settings=settings,
                    trace=trace,
                    store=store,
                    check_command=check_command,
                    check_timeout_s=check_timeout_s,
                )
            )
        except RunFailed as exc:
            print(f"FAILED   {exc}")
            if exc.state is not None:
                _print_build_report(settings, exc.state.run_id, trace, store)
            return 1
        _print_build_report(settings, state.run_id, trace, store)
        return 0
    finally:
        store.close()
        trace.close()


def _rebuild_section(settings: Settings, args: argparse.Namespace) -> int:
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        run_id = args.run_id or _latest_build(settings, store)
        if not run_id:
            print('no build run to edit; start one with `build "brief"` first')
            return 1
        try:
            report = rebuild_section(
                settings,
                run_id=run_id,
                section=args.section,
                store=store,
                trace=trace,
            )
        except (RunStateError, TraceRunNotFoundError) as exc:
            print(f"cannot rebuild: {exc}")
            return 1
        except Exception as exc:
            print(f"cannot rebuild: {type(exc).__name__}: {exc}")
            return 1
        print(
            _table(
                ("FIELD", "VALUE"),
                [
                    ("run", report.run_id),
                    ("section", report.section),
                    ("fragment", f"{report.fragment_bytes} bytes"),
                    ("page", f"{report.page_bytes} bytes"),
                    ("checks", f"{report.checks_passed} passed on the rebuilt page"),
                    ("other sections unchanged", "yes" if report.others_identical else "NO"),
                    (
                        "diff",
                        str(build_workspace(settings, report.run_id) / report.diff)
                        if report.diff
                        else "(none: the rewritten bytes were identical)",
                    ),
                    ("page path", str(build_workspace(settings, report.run_id) / "page.html")),
                ],
            )
        )
        return 0
    finally:
        store.close()
        trace.close()


def _latest_build(settings: Settings, store: RunStore) -> str | None:
    for row in store.list_runs(limit=200):
        if row.mode != BUILD_MODE:
            continue
        page = build_workspace(settings, row.run_id) / "page.html"
        if page.is_file():
            return row.run_id
    return None


def _resume_graph(  # noqa: PLR0913 - the graph needs all four stores plus the run
    settings: Settings,
    trace: TraceStore,
    store: RunStore,
    run_id: str,
    state: RunState,
    *,
    max_sources: int,
) -> Graph | None:
    """The graph a resume continues, or ``None`` when the run cannot be resumed.

    A resumed follow-up re-resolves its parent from the state it carries; a
    parent the ledger no longer holds refuses the resume with the same sentence
    the original run would have gotten.
    """
    try:
        if state.mode == BUILD_MODE:
            return build_graph(settings, trace=trace, store=store, run_id=run_id)
        return research_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            max_sources=max(1, max_sources),
        )
    except FollowUpError as exc:
        print(f"cannot resume {run_id}: {exc}")
        return None


def _resume_cap(settings: Settings, state: RunState, max_sources: int | None) -> int:
    """The cap a resumed run continues with: its own, unless the caller overrides.

    A deep run's cap lives on its own state. Resuming it with the research
    default would cut a hundred-source run down to four pages mid-flight, which
    is the one thing a resume must never do.
    """
    if max_sources is not None:
        return max(1, max_sources)
    if state.mode == DEEP_MODE:
        return max(1, deep_report(state).cap or settings.deep.default_sources)
    return DEFAULT_MAX_SOURCES


def _resume(  # noqa: C901, PLR0911, PLR0912
    settings: Settings, run_id: str, *, max_sources: int | None
) -> int:
    """Continue a run from its first node with no completed row (phase 39).

    Reachable as ``mas resume <run_id>`` and as ``mas run --resume <run_id>``.
    A failed run is resumable: it stopped at a node, the nodes behind it are on
    disk, and re-running the whole graph would throw away captures that are
    still there. A succeeded run has nothing to do and a cancelled run is a
    decision the person made, so both are refused with one sentence.
    """
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        state = store.load_state(run_id)
        if state.status not in RESUMABLE_STATUSES:
            print(
                f"cannot resume {run_id}: it is {state.status}. Only a run that stopped "
                "before finishing (failed, interrupted or queued) can be resumed."
            )
            return 1
        if state.mode == COMPUTER_MODE:
            print(f"cannot resume {run_id}: {COMPUTER_NOT_RESUMABLE_MESSAGE}")
            return 1
        if trace.run_is_live(run_id):
            print(
                f"cannot resume {run_id}: a live process is still writing it. Stop that "
                "process (or wait for it to finish), then resume."
            )
            return 1
        cap = _resume_cap(settings, state, max_sources)
        graph = _resume_graph(settings, trace, store, run_id, state, max_sources=cap)
        if graph is None:
            return 1
        completed = set(store.completed_nodes(run_id))
        from_node = next((node.name for node in graph.nodes if node.name not in completed), "")
        print(
            f"run      {run_id} (resume from {from_node or 'the end'}, was {state.status}, "
            f"mode {state.mode})"
        )
        if state.mode == DEEP_MODE:
            print(f"deep     continues at its own {cap}-source cap")
        if state.resumes:
            print(f"resumed  {state.resumes} time(s) before this")
        if state.follow_up_of:
            print(f"follow   {state.follow_up_of} (read from the run's own state)")
        print(f"gateway  {settings.gateway.base_url} ({settings.gateway.model})")
        if state.fresh:
            print("cache    bypassed (--fresh): every page is fetched")
        elif settings.cache.enabled:
            print(f"cache    on, reuse a capture younger than {_age_window(settings)}")
        else:
            print("cache    off (MAS_CACHE__ENABLED=false)")
        try:
            state = asyncio.run(graph.resume(run_id))
        except (RunFailed, RunNotResumableError, RunStateError) as exc:
            print(f"FAILED   {exc}")
            if state.mode == BUILD_MODE:
                _print_build_report(settings, run_id, trace, store)
            else:
                _print_report(settings, run_id, trace, store)
            return 1
        if state.mode == BUILD_MODE:
            _print_build_report(settings, run_id, trace, store)
        else:
            _print_report(settings, run_id, trace, store)
        return 0
    except (RunStateError, TraceRunNotFoundError) as exc:
        print(f"no such run: {exc}")
        return 1
    finally:
        store.close()
        trace.close()


def _replay(settings: Settings, run_id: str, *, node: str | None) -> int:
    trace = TraceStore(settings.trace_dir)
    store = RunStore(settings.state_dir)
    try:
        state = store.load_state(run_id)
        if state.mode not in {"research", DEEP_MODE}:
            print(f"replay is only implemented for research runs, not {state.mode!r}")
            return 1
        graph = research_graph(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            max_sources=(
                max(1, deep_report(state).cap)
                if state.mode == DEEP_MODE and deep_report(state).cap
                else DEFAULT_MAX_SOURCES
            ),
            mode=state.mode,
        )
        print(f"replay   {run_id} (mode {state.mode})")
        try:
            report = asyncio.run(graph.replay(run_id, node=node))
        except RunStateError as exc:
            print(f"cannot replay: {exc}")
            return 1
        except RunFailed as exc:
            print(f"REPLAY FAILED: {exc}")
            return 1
        except Exception as exc:  # ReplayExhausted is the interesting one here
            print(f"REPLAY FAILED: {type(exc).__name__}: {exc}")
            return 1
        _print_replay(report)
        return 0 if report.ok else 1
    finally:
        store.close()
        trace.close()


def _cancel(settings: Settings, run_id: str) -> int:
    store = RunStore(settings.state_dir)
    try:
        if not request_cancel(store, run_id, by="cli"):
            print(f"no such run: {run_id}")
            return 1
        print(
            f"cancel requested for {run_id}: the run stops at its next node boundary "
            "(a call already in flight finishes)"
        )
        return 0
    finally:
        store.close()


def _runs(settings: Settings, *, limit: int) -> int:
    store = RunStore(settings.state_dir)
    try:
        rows = store.list_runs(limit=limit)
    finally:
        store.close()
    if not rows:
        print(f"no runs under {settings.state_dir / 'runs.db'}")
        return 0
    headers = ("RUN", "MODE", "STATUS", "PHASE", "NODES", "UPDATED")
    body = [
        (
            row.run_id,
            row.mode,
            row.status,
            row.phase,
            str(row.completed_nodes),
            row.updated_at,
        )
        for row in rows
    ]
    print(_table(headers, body))
    return 0


# ---------------------------------------------------------------------------
# Saved answers and the one-file export (phase 33)
# ---------------------------------------------------------------------------


def _save(settings: Settings, args: argparse.Namespace) -> int:
    """``mas save``: name one finished answer. Nothing about the run is written."""
    with RunStore(settings.state_dir) as store:
        try:
            saved = save_run(store, args.run_id, title=args.title)
        except SavedAnswerError as exc:
            print(str(exc))
            return 1
    print(f"saved {saved.run_id} as {saved.title!r}")
    print(f"list it with: mas saved    export it with: mas export {saved.run_id} --out answer.html")
    return 0


def _saved(settings: Settings, args: argparse.Namespace) -> int:
    """``mas saved``: every named answer, newest save first. The reading list."""
    with RunStore(settings.state_dir) as store:
        rows = saved_answers(store)
        if not rows:
            print('no saved answers yet. Name one with: mas save <run_id> --title "..."')
            return 0
        limit = max(1, args.limit)
        body: list[tuple[str, ...]] = []
        for saved in rows[:limit]:
            try:
                state = store.load_state(saved.run_id)
            except RunStateError:  # pragma: no cover - a row whose state is gone
                continue
            words = state.answer.word_count if state.answer is not None else 0
            body.append(
                (
                    _short(saved.title, _SAVED_TITLE_WIDTH),
                    saved.run_id,
                    saved_status(state),
                    saved.saved_at[:10],
                    str(words),
                )
            )
    print(_table(("TITLE", "RUN", "STATUS", "SAVED", "WORDS"), body))
    if len(rows) > limit:
        print(f"{len(rows) - limit} more; raise --limit to list them.")
    return 0


def _export(settings: Settings, args: argparse.Namespace) -> int:
    """``mas export``: one answer as one self-contained HTML file."""
    out = Path(args.out)
    with RunStore(settings.state_dir) as store:
        try:
            document = document_for(
                store,
                LedgerStore(settings.ledger_dir, args.run_id),
                args.run_id,
                title=args.title,
            )
        except RunStateError:
            print(f"there is no run {args.run_id} in this state directory to export")
            return 1
        except ExportError as exc:
            print(str(exc))
            return 1
    try:
        size = write_export(out, document)
    except OSError as exc:
        print(f"could not write {out}: {exc}")
        return 1
    print(f"wrote {out} ({_bytes_text(size)}): {document.title!r}")
    print("one file, no script and no network: open it from disk, or send it.")
    return 0


def _short(text: str, width: int) -> str:
    """One table cell: the text, cut at a word when it is longer than the column."""
    joined = " ".join((text or "").split())
    if len(joined) <= width:
        return joined
    cut = joined[:width]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return f"{cut.rstrip(' ,.;:')}…"


_SAVED_TITLE_WIDTH: Final = 60


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _print_report(settings: Settings, run_id: str, trace: TraceStore, store: RunStore) -> None:
    try:
        state = store.load_state(run_id)
    except RunStateError:  # pragma: no cover - the row was just written
        return
    summary = trace.summarize(run_id)
    ledger_summary = LedgerStore(settings.ledger_dir, run_id).summary()
    verdicts = ledger_summary.by_verdict
    print("")
    print(_table(("FIELD", "VALUE"), _report_rows(state, verdicts)))
    _print_model_chains(state)
    tokens = f"{summary.prompt_tokens:,} prompt / {summary.completion_tokens:,} completion"
    cost = (
        f"${summary.cost_usd:.4f} ({tokens} tokens)"
        if summary.cost_usd
        else f"unpriced ({tokens} tokens)"
    )
    print(f"{'cost'.ljust(10)} {cost}")
    print(f"{'wall'.ljust(10)} {summary.wall_ms / 1000:.1f} s")
    answer = state.answer
    if answer is not None and answer.text:
        print("")
        print("ANSWER")
        print(answer.text)
    elif answer is not None:
        print("")
        print(f"ANSWER   (empty) {answer.reason or ''}")
    if state.conflicts:
        print("")
        print("CONFLICTS")
        handled = {item.group_id: item for item in (answer.conflicts if answer else [])}
        for conflict in state.conflicts:
            sides = " vs ".join(
                f"{value.display} [{value.claim_id}] ({value.source_id})"
                for value in conflict.values
            )
            print(f"- {conflict.group_id} {conflict.kind}: {sides}")
            outcome = handled.get(conflict.group_id)
            if outcome is not None:
                reason = f" — {outcome.reason}" if outcome.reason else ""
                print(f"  handled: {outcome.handling}{reason}")
    if state.notes:
        print("")
        print("NOTES")
        for note in state.notes:
            print(f"- {note}")


def _follow_up_row(state: RunState) -> str:
    """What the follow-up inherited, in the one line the report carries."""
    if state.follow_up is not None:
        return state.follow_up.line()
    if state.follow_up_of:
        return f"follow-up of {state.follow_up_of} (the parent could not be read)"
    return ""


def _deep_row(state: RunState) -> str:
    """What the deep run planned, captured and cut, or ``""`` for any other run."""
    if state.mode != DEEP_MODE:
        return ""
    return deep_report(state).line()


def _plan_row(state: RunState) -> str:
    """The queries and the path that produced them (phase 19), or ``""``."""
    if not state.plan_path:
        return ""
    count = len(state.queries)
    listed = ", ".join(f'"{query}"' for query in state.queries)
    noun = "query" if count == 1 else "queries"
    return f"{state.plan_path} · {count} {noun}: {listed}"


def _qualitative_row(state: RunState) -> str:
    """What the pair judgment did, including a skip or a failure."""
    report = state.qualitative
    if report is None or not report.candidates:
        return ""
    text = f", {report.judged}/{report.candidates} pair(s) judged"
    if report.leftovers:
        text += f", {report.leftovers} left over the cap"
    if report.status != "judged":
        text += f", {report.status}"
    return text


def _completeness_row(state: RunState) -> str:
    """What the answer's figures and disagreements amount to, or ``""``."""
    report = state.completeness
    if report is None:
        return ""
    if (
        report.conclusion is None
        and not report.corroboration
        and not report.period_flags
        and not report.quantity_flags
        and not report.numeric_violations
    ):
        return ""
    parts = []
    if report.corroboration:
        corroborated = sum(1 for value in report.corroboration.values() if value == "corroborated")
        single = sum(1 for value in report.corroboration.values() if value == "single_source")
        parts.append(f"{corroborated} corroborated, {single} single-source figure(s)")
    if report.conclusion is not None:
        parts.append(f"conclusion {report.conclusion}")
        if report.unresolved:
            parts.append(f"{len(report.unresolved)} disagreement(s) named in the final line")
    if report.period_flags:
        parts.append(f"{len(report.period_flags)} period flag(s)")
    if report.quantity_flags:
        parts.append(f"{len(report.quantity_flags)} figure flag(s)")
    if report.numeric_violations:
        parts.append(
            f"{len(report.numeric_violations)} numeric violation(s), "
            f"{len(report.numeric_repairs)} repaired, "
            f"{len(report.numeric_stripped)} citation(s) stripped"
        )
    return ", ".join(parts)


def _cache_row(state: RunState) -> str:
    """What the cache did for this run, or ``""`` when it had nothing to say."""
    captured = sum(1 for source in state.sources if source.ok)
    reused = sum(1 for source in state.sources if source.ok and source.reused)
    if state.fresh:
        return "bypassed (--fresh): every page fetched from the network"
    if not reused:
        return ""
    return f"{reused} of {captured} captured page(s) reused, with their capture age"


def _report_rows(  # noqa: C901, PLR0912 - one branch per row
    state: RunState,
    verdicts: dict[str, int],
) -> list[tuple[str, str]]:
    answer = state.answer
    if answer is None:
        answer_text = "(none)"
    elif answer.text:
        counts = answer.sentence_counts
        answer_text = (
            f"{answer.word_count} words, {len(answer.cited_claim_ids)} cited claims, "
            f"{counts['cited']} cited / {counts['uncited']} uncited / "
            f"{counts['conflict']} conflict sentence(s), "
            f"{answer.stripped_citations} stripped marker(s)"
        )
    else:
        answer_text = "empty"
    verdict_text = " · ".join(f"{name} {count}" for name, count in verdicts.items())
    rows = [
        ("phase", state.phase),
        ("status", status_line(state)),
        ("sources", state.analysis_line()),
        (
            "claims",
            f"{state.counters.claims_extracted} extracted, "
            f"{state.counters.claims_reused} reused, "
            f"{state.counters.claims_rejected} rejected",
        ),
        ("verdicts", verdict_text or "(none)"),
        (
            "consistency",
            f"{state.counters.signatures} signature(s), "
            f"{len(state.conflicts)} conflict(s)"
            + (
                f", {state.counters.conflict_violations} citation violation(s)"
                if state.counters.conflict_violations
                else ""
            )
            + _qualitative_row(state),
        ),
    ]
    follow_up_line = _follow_up_row(state)
    if follow_up_line:
        rows.append(("follow-up", follow_up_line))
    plan_line = _plan_row(state)
    if plan_line:
        rows.append(("plan", plan_line))
    deep_line = _deep_row(state)
    if deep_line:
        rows.append(("deep", deep_line))
    search_line = state.search.line()
    if search_line:
        rows.append(("search", search_line))
    cache_line = _cache_row(state)
    if cache_line:
        rows.append(("cache", cache_line))
    if state.breadth is not None:
        line = state.breadth.line()
        if line:
            rows.append(("breadth", line))
    sides_line = state.contested.line() if state.contested is not None else ""
    if sides_line:
        rows.append(("sides", sides_line))
    completeness = _completeness_row(state)
    if completeness:
        rows.append(("completeness", completeness))
    reservation = state.write_reservation
    if reservation is not None:
        rows.append(("reserve", reservation.line()))
    models = _model_row(state)
    if models:
        rows.append(("models", models))
    rows.append(("answer", answer_text))
    return rows


def _print_model_chains(state: RunState) -> None:
    """The per-role account: which link answered, which failed, which was skipped."""
    lines = model_account_lines(state.model_calls)
    if not lines:
        return
    print("")
    print("MODEL CHAINS")
    for line in lines:
        print(f"- {line}")


def _model_row(state: RunState) -> str:
    """How the role chains behaved, or ``""`` when every first link answered."""
    if not state.model_calls:
        return ""
    failed = sum(1 for record in state.model_calls if record.outcome == "failed")
    fell_back = sum(
        1
        for record in state.model_calls
        if record.outcome != "failed" and any(link.kind or link.skipped for link in record.links)
    )
    parts: list[str] = []
    if fell_back:
        parts.append(f"{fell_back} call(s) needed more than one attempt")
    if failed:
        parts.append(f"{failed} call(s) with no link left")
    return ", ".join(parts)


def _print_build_report(
    settings: Settings, run_id: str, trace: TraceStore, store: RunStore
) -> None:
    try:
        state = store.load_state(run_id)
    except RunStateError:  # pragma: no cover - the row was just written
        return
    summary = trace.summarize(run_id)
    workspace = build_workspace(settings, run_id)
    page = workspace / "page.html"
    written = sum(1 for section in state.build_sections if section.status != "pending")
    checks = state.build_checks
    passed = sum(1 for check in checks if check.status == "passed")
    failed = sum(1 for check in checks if check.status == "failed")
    skipped = sum(1 for check in checks if check.status == "skipped")
    reviews = [event for event in trace.read(run_id) if isinstance(event, BuildReviewEvent)]
    fixes = [event for event in trace.read(run_id) if isinstance(event, BuildFixEvent)]
    finish = next(
        (event for event in trace.read(run_id) if isinstance(event, BuildFinishEvent)), None
    )
    fixed = sum(1 for event in fixes if event.payload.ok)
    findings = sum(len(event.payload.findings) for event in reviews)
    remaining = len(finish.payload.remaining) if finish is not None else 0
    rows = [
        ("run", run_id),
        ("title", state.build_title or "(none)"),
        ("phase", state.phase),
        ("status", state.status + (" (degraded)" if state.degraded else "")),
        ("sections", f"{written}/{len(state.build_sections)} written"),
        (
            "checks",
            f"{passed} passed, {failed} failed, {skipped} skipped",
        ),
        ("review", f"{len(reviews)} round(s), {findings} finding(s), {fixed} fixed"),
        ("remaining", f"{remaining} blocking finding(s)"),
        ("page", str(page) if page.is_file() else "(none)"),
        (
            "diff",
            str(workspace / CHANGES_FILENAME)
            if (workspace / CHANGES_FILENAME).is_file()
            else "(none)",
        ),
    ]
    print("")
    print(_table(("FIELD", "VALUE"), rows))
    if checks:
        print("")
        print(
            _table(
                ("CHECK", "STATUS", "DETAIL"),
                [
                    (check.name, check.status, (check.reason or check.excerpt)[:70])
                    for check in checks
                ],
            )
        )
    tokens = f"{summary.prompt_tokens:,} prompt / {summary.completion_tokens:,} completion"
    print(f"{'cost'.ljust(10)} unpriced ({tokens} tokens)")
    print(f"{'wall'.ljust(10)} {summary.wall_ms / 1000:.1f} s")
    if state.notes:
        print("")
        print("NOTES")
        for note in state.notes:
            print(f"- {note}")


def _print_replay(report: ReplayReport) -> None:
    rows = [
        ("replay run", report.run_id),
        ("original", report.original_run_id),
        ("start node", report.start_node),
        ("claims", f"{report.claims_matched}/{report.claims_total} matched"),
        ("verdicts", f"{report.verdicts_matched}/{report.verdicts_total} matched"),
        ("status", report.status),
        ("wall", f"{report.duration_ms / 1000:.1f} s"),
    ]
    print("")
    print(_table(("FIELD", "VALUE"), rows))
    if report.detail:
        print(f"detail   {report.detail}")


_MINUTE_S: Final = 60.0
_HOUR_S: Final = 3_600.0
_DAY_S: Final = 86_400.0
_BYTES_PER_KB: Final = 1024.0


def _age_window(settings: Settings) -> str:
    """The freshness window in words, for the run header and the cache table."""
    seconds = settings.cache.max_age_s
    if seconds <= 0:
        return "0s (nothing is reused)"
    if seconds < 2 * _MINUTE_S:
        return f"{seconds:.0f}s"
    if seconds < 2 * _HOUR_S:
        return f"{seconds / _MINUTE_S:.0f} min"
    if seconds < 2 * _DAY_S:
        return f"{seconds / _HOUR_S:.0f} h"
    return f"{seconds / _DAY_S:.0f} days"


def _bytes_text(count: int) -> str:
    value = float(max(0, count))
    for unit in ("B", "KB", "MB", "GB"):
        if value < _BYTES_PER_KB or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= _BYTES_PER_KB
    return f"{value:.1f} GB"  # pragma: no cover - the loop returns at GB


def _cache(settings: Settings, args: argparse.Namespace) -> int:
    """``mas cache stats`` and ``mas cache prune``: the store, on the record."""
    cache = SourceCache(settings.ledger_dir)
    if args.cache_command == "stats":
        return _cache_stats(settings, cache, max_age_s=args.max_age_s)
    return _cache_prune(settings, cache, args)


def _cache_stats(settings: Settings, cache: SourceCache, *, max_age_s: float | None) -> int:
    window = settings.cache.max_age_s if max_age_s is None else max(0.0, max_age_s)
    stats = cache.stats(max_age_s=window)
    newest = stats.newest or "(none)"
    oldest = stats.oldest or "(none)"
    print(
        _table(
            ("FIELD", "VALUE"),
            [
                ("ledger", stats.ledger_dir),
                (
                    "objects",
                    f"{stats.objects} ({_bytes_text(stats.object_bytes)} text, "
                    f"{_bytes_text(stats.meta_bytes)} metadata)",
                ),
                ("entries", f"{stats.entries} captures of {stats.urls} URL(s)"),
                ("oldest", oldest),
                ("newest", newest),
                (
                    "missing",
                    f"{stats.missing_objects} "
                    f"{'entry' if stats.missing_objects == 1 else 'entries'} with no object",
                ),
                (
                    "window",
                    f"reuse a capture younger than {_age_window(settings)}"
                    if settings.cache.enabled
                    else "off (MAS_CACHE__ENABLED=false)",
                ),
            ],
        )
    )
    if stats.missing_objects:
        print(
            "\nThose entries are captures the ledger can no longer show; a lookup on "
            "their URL is a miss and fetches again. Run `mas cache prune` to clear them."
        )
    return 0


def _active_run(settings: Settings) -> str | None:
    """The id of the first run the state index still calls in flight.

    A run is in flight while its state says ``running`` or ``queued``. The trace
    writer lock is deliberately not the test: a queued API run holds no writer
    yet and can still reuse a capture the moment its worker starts. A stale
    ``running`` row (a killed process) also blocks, until ``mas-api`` marks it
    interrupted; ``--force`` is the deliberate way past that.
    """
    if not (settings.state_dir / "runs.db").is_file():
        return None
    with RunStore(settings.state_dir) as store:
        for row in store.list_runs(limit=10_000):
            if row.status in {"running", "queued"}:
                return row.run_id
    return None


def _cache_prune(settings: Settings, cache: SourceCache, args: argparse.Namespace) -> int:
    """Prune is a dry run unless ``--yes``: deleting evidence is irreversible."""
    if args.dry_run and args.yes:
        print("--dry-run and --yes disagree; pick one")
        return 2
    dry_run = not args.yes
    if not dry_run and not args.force:
        try:
            active = _active_run(settings)
        except Exception as exc:
            print(
                "prune refused: the run store could not be read "
                f"({type(exc).__name__}: {exc}); pass --force if you have checked it"
            )
            return 1
        if active is not None:
            print(
                f"prune refused: run {active} is still active. It may reuse a capture "
                "this would delete, so a real prune waits for it to finish. A dry run "
                "is allowed; pass --force only if you have checked that no live run "
                "needs this ledger."
            )
            return 1
    report = cache.prune(older_than_days=args.older_than, dry_run=dry_run)
    kept = (
        f"kept {report.kept_referenced} object(s) a claim in a ledger cites and "
        f"{report.kept_recent} inside the cutoff"
    )
    objects = f"{report.candidate_objects} object(s)"
    entries = (
        f"{report.candidate_entries} index entr{'y' if report.candidate_entries == 1 else 'ies'}"
    )
    if dry_run:
        print(
            f"would delete {objects} and {entries} older than {report.cutoff} "
            f"({_bytes_text(report.bytes_reclaimable)}); {kept}"
        )
        print("dry run: nothing was deleted. Add --yes to delete.")
        return 0
    print(
        f"deleted {report.deleted_objects} object(s) and {report.deleted_entries} index "
        f"entr{'y' if report.deleted_entries == 1 else 'ies'} older than "
        f"{report.cutoff} ({_bytes_text(report.bytes_freed)}); {kept}"
    )
    print(f"{report.kept_objects} object(s) remain in {cache.objects_dir}")
    return 0


def _table(headers: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    widths = [len(header) for header in headers]
    for row in rows:
        widths = [max(width, len(value)) for width, value in zip(widths, row)]
    lines = ["  ".join(value.ljust(width) for value, width in zip(headers, widths)).rstrip()]
    lines.extend(
        "  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip() for row in rows
    )
    return "\n".join(lines)


def _with_deadline(settings: Settings, deadline_s: float | None) -> Settings:
    if deadline_s is None:
        return settings
    budgets = settings.budgets.model_copy(update={"run_deadline_s": max(1.0, deadline_s)})
    return settings.model_copy(update={"budgets": budgets})


if __name__ == "__main__":
    sys.exit(main())
