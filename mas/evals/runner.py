"""Command line entry point for the v2 eval suites.

    python -m mas.evals.runner --list
    python -m mas.evals.runner --suite smoke
    python -m mas.evals.runner --suite smoke --baseline
    python -m mas.evals.runner --suite smoke --update-baseline
    python -m mas.evals.runner --suite all --baseline   (every offline suite)

One entry point, seventeen suites. ``--list`` is the index: every suite with its case
count and whether it needs the network. A live suite is never part of ``all``
and never runs in CI: without ``--allow-network`` each of its cases is honestly
unmeasured, and ``--expect-unmeasured`` is the CI gate that asserts exactly that.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from mas.evals.harness import (
    EXIT_PASS,
    EXIT_REGRESSION,
    EXIT_UNMEASURED,
    Harness,
    HarnessError,
    Regression,
    SuiteResult,
    exit_code,
)
from mas.evals.suites import description_of, mode_of

DETAIL_WIDTH = 72


def _row(values: tuple[str, ...], widths: list[int]) -> str:
    return "  ".join(value.ljust(width) for value, width in zip(values, widths)).rstrip()


def render_table(result: SuiteResult) -> str:
    headers = ("CASE", "STATUS", "CHECKS", "MS", "DETAIL")
    rows: list[tuple[str, ...]] = []
    for case in result.cases:
        detail = case.reason or ""
        if not detail:
            pending = [check.id for check in case.checks if check.status != "pass"]
            detail = ("checks: " + ", ".join(pending)) if pending else ""
        if len(detail) > DETAIL_WIDTH:
            detail = detail[: DETAIL_WIDTH - 3] + "..."
        rows.append(
            (
                case.id,
                case.status,
                f"{case.passed_checks}/{len(case.checks)}",
                str(case.duration_ms),
                detail,
            )
        )
    widths = [len(header) for header in headers]
    for row in rows:
        widths = [max(width, len(value)) for width, value in zip(widths, row)]
    lines = [_row(headers, widths)]
    lines.extend(_row(row, widths) for row in rows)
    return "\n".join(lines)


def _counts(result: SuiteResult) -> str:
    return (
        f"{result.count('pass')} pass, {result.count('fail')} fail, "
        f"{result.count('unmeasured')} unmeasured"
    )


def _print_summary(
    result: SuiteResult,
    regressions: Sequence[Regression],
    results_path: Path | None,
    baseline_note: str,
) -> None:
    print(
        f"mas evals  suite={result.suite}  status={result.status}  "
        f"{_counts(result)}  {result.duration_ms} ms"
    )
    print(render_table(result))
    if regressions:
        print("REGRESSIONS")
        for regression in regressions:
            where = regression.case_id
            if regression.check_id:
                where = f"{where}.{regression.check_id}"
            print(f"  {where}: {regression.reason}")
    if results_path is not None:
        print(f"results: {results_path}")
    print(f"baseline: {baseline_note}")


def _print_list(harness: Harness) -> int:
    try:
        suites = harness.suite_names()
    except HarnessError as exc:
        print(f"UNMEASURED: {exc}")
        return EXIT_UNMEASURED
    headers = ("SUITE", "CASES", "MODE", "WHAT IT MEASURES")
    rows: list[tuple[str, ...]] = []
    for suite in suites:
        try:
            count = len(harness.load_cases(suite))
        except HarnessError as exc:
            print(f"UNMEASURED: {exc}")
            return EXIT_UNMEASURED
        rows.append((suite, str(count), mode_of(suite), description_of(suite)))
    widths = [len(header) for header in headers]
    for row in rows:
        widths = [max(width, len(value)) for width, value in zip(widths, row)]
    print(_row(headers, widths))
    for row in rows:
        print(_row(row, widths))
    offline = [suite for suite in suites if mode_of(suite) == "offline"]
    print(
        f"\n{len(rows)} suites: {len(offline)} offline (run by --suite all), "
        f"{len(rows) - len(offline)} live (explicit --allow-network only)"
    )
    return EXIT_PASS


@dataclass
class _Outcome:
    """One suite's result and the code it earns on its own."""

    result: SuiteResult | None
    regressions: list[Regression] = field(default_factory=list)
    results_path: Path | None = None
    baseline_note: str = "not compared"
    code: int = EXIT_PASS


def _update_baseline(harness: Harness, result: SuiteResult) -> _Outcome:
    results_path = harness.write_results(result)
    try:
        baseline_path = harness.save_baseline(result)
    except HarnessError as exc:
        _print_summary(result, [], results_path, "not written")
        print(f"UNMEASURED: {exc}")
        return _Outcome(
            result,
            results_path=results_path,
            baseline_note="not written",
            code=EXIT_UNMEASURED if result.status == "unmeasured" else exit_code(result),
        )
    _print_summary(result, [], results_path, f"{baseline_path} (updated)")
    return _Outcome(
        result,
        results_path=results_path,
        baseline_note=f"{baseline_path.name} (updated)",
        code=exit_code(result),
    )


def _compare_baseline(harness: Harness, result: SuiteResult, suite: str) -> _Outcome:
    results_path = harness.write_results(result)
    try:
        baseline = harness.load_baseline(suite)
    except HarnessError as exc:
        _print_summary(result, [], results_path, "unreadable")
        print(f"UNMEASURED: {exc}")
        return _Outcome(
            result, results_path=results_path, baseline_note="unreadable", code=EXIT_UNMEASURED
        )
    if baseline is None:
        _print_summary(result, [], results_path, "missing")
        print(
            "UNMEASURED: --baseline was requested but no baseline exists at "
            f"{harness.baseline_path(suite)}"
        )
        return _Outcome(
            result, results_path=results_path, baseline_note="missing", code=EXIT_UNMEASURED
        )
    regressions = harness.compare(result, baseline)
    note = "match" if not regressions else f"{len(regressions)} regression(s)"
    _print_summary(result, regressions, results_path, note)
    return _Outcome(
        result,
        regressions=regressions,
        results_path=results_path,
        baseline_note=note,
        code=exit_code(result, regressions),
    )


def _expect_unmeasured(harness: Harness, result: SuiteResult) -> _Outcome:
    """The CI gate for a live suite: every case must be honestly unmeasured.

    A live case that quietly "passed" with no network would be a measurement of
    nothing. This makes the offline state an assertion instead of a hope.
    """
    results_path = harness.write_results(result)
    _print_summary(result, [], results_path, "not compared")
    unmeasured = result.count("unmeasured")
    if result.status == "unmeasured" and unmeasured == len(result.cases):
        print(
            f"EXPECTED UNMEASURED: all {len(result.cases)} cases were not measured here "
            "(no network); run with --allow-network to measure them."
        )
        return _Outcome(
            result, results_path=results_path, baseline_note="not compared", code=EXIT_PASS
        )
    print(
        f"EXPECTED UNMEASURED: {len(result.cases) - unmeasured} case(s) were measured; "
        "a live suite must not run in this environment"
    )
    return _Outcome(
        result,
        results_path=results_path,
        baseline_note="not compared",
        code=exit_code(result),
    )


def _run_suite(harness: Harness, suite: str, args: argparse.Namespace) -> _Outcome:
    try:
        result = harness.run(suite)
    except HarnessError as exc:
        print(f"UNMEASURED: {exc}")
        return _Outcome(None, code=EXIT_UNMEASURED)
    if args.expect_unmeasured:
        return _expect_unmeasured(harness, result)
    if args.update_baseline:
        return _update_baseline(harness, result)
    if args.baseline:
        return _compare_baseline(harness, result, suite)
    results_path = harness.write_results(result)
    _print_summary(result, [], results_path, "not compared")
    return _Outcome(
        result,
        results_path=results_path,
        baseline_note="not compared",
        code=exit_code(result),
    )


def _print_totals(outcomes: Sequence[tuple[str, _Outcome]]) -> None:
    print("\nSUMMARY")
    headers = ("SUITE", "CASES", "PASS", "FAIL", "UNMEASURED", "BASELINE", "MS")
    rows: list[tuple[str, ...]] = []
    suites = cases = passed = failed = unmeasured = 0
    for suite, outcome in outcomes:
        result = outcome.result
        if result is None:
            rows.append((suite, "-", "-", "-", "-", outcome.baseline_note, "-"))
            continue
        suites += 1
        cases += len(result.cases)
        passed += result.count("pass")
        failed += result.count("fail")
        unmeasured += result.count("unmeasured")
        rows.append(
            (
                suite,
                str(len(result.cases)),
                str(result.count("pass")),
                str(result.count("fail")),
                str(result.count("unmeasured")),
                outcome.baseline_note,
                str(result.duration_ms),
            )
        )
    rows.append(
        (
            "total",
            str(cases),
            str(passed),
            str(failed),
            str(unmeasured),
            "",
            "",
        )
    )
    headers = ("SUITE", "CASES", "PASS", "FAIL", "UNMEASURED", "BASELINE", "MS")
    widths = [len(header) for header in headers]
    for row in rows:
        widths = [max(width, len(value)) for width, value in zip(widths, row)]
    print(_row(headers, widths))
    for row in rows:
        print(_row(row, widths))
    print(f"{suites} suites, {cases} cases: {passed} pass, {failed} fail, {unmeasured} unmeasured")


def _run_all(harness: Harness, args: argparse.Namespace) -> int:
    try:
        suites = [suite for suite in harness.suite_names() if mode_of(suite) == "offline"]
    except HarnessError as exc:
        print(f"UNMEASURED: {exc}")
        return EXIT_UNMEASURED
    if not suites:
        print("UNMEASURED: no offline suite was found")
        return EXIT_UNMEASURED
    outcomes: list[tuple[str, _Outcome]] = []
    for suite in suites:
        print(f"\n=== {suite} ===")
        outcomes.append((suite, _run_suite(harness, suite, args)))
    _print_totals(outcomes)
    codes = [outcome.code for _, outcome in outcomes]
    if EXIT_REGRESSION in codes:
        return EXIT_REGRESSION
    if EXIT_UNMEASURED in codes:
        return EXIT_UNMEASURED
    return EXIT_PASS


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mas.evals.runner",
        description="List, run and grade the v2 eval suites.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="print every suite with its case count and whether it is offline or live",
    )
    parser.add_argument(
        "--suite",
        default=None,
        help="suite name, or 'all' for every offline suite",
    )
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="compare this run against the committed baseline",
    )
    parser.add_argument(
        "--update-baseline",
        action="store_true",
        help="write this run as the committed baseline (refused unless every case passes)",
    )
    parser.add_argument(
        "--allow-network",
        action="store_true",
        help="let a live case call real services; without it every case is unmeasured",
    )
    parser.add_argument(
        "--expect-unmeasured",
        action="store_true",
        help="assert that no case was measured (the offline CI gate for a live suite)",
    )
    parser.add_argument("--cases-dir", type=Path, default=None)
    parser.add_argument("--results-dir", type=Path, default=None)
    parser.add_argument("--baselines-dir", type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.expect_unmeasured and (args.baseline or args.update_baseline):
        parser.error("--expect-unmeasured cannot be combined with --baseline/--update-baseline")
    harness = Harness(
        cases_dir=args.cases_dir,
        results_dir=args.results_dir,
        baselines_dir=args.baselines_dir,
        input_defaults={"allow_network": True} if args.allow_network else None,
    )
    if args.list:
        if args.suite is not None:
            parser.error("--list prints every suite; it cannot be combined with --suite")
        return _print_list(harness)
    if args.suite is None:
        parser.error("--suite is required unless --list is used")
    if args.suite == "all":
        if args.expect_unmeasured:
            parser.error("--expect-unmeasured applies to one live suite, not --suite all")
        return _run_all(harness, args)
    return _run_suite(harness, args.suite, args).code


if __name__ == "__main__":
    raise SystemExit(main())
