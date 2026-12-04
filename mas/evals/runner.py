"""Command line entry point for the v2 eval suite.

    python -m mas.evals.runner --suite smoke
    python -m mas.evals.runner --suite smoke --baseline
    python -m mas.evals.runner --suite smoke --update-baseline
"""

from __future__ import annotations

import argparse
from pathlib import Path

from mas.evals.harness import (
    EXIT_PASS,
    EXIT_UNMEASURED,
    Harness,
    HarnessError,
    Regression,
    SuiteResult,
    exit_code,
)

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


def _print_summary(
    result: SuiteResult,
    regressions: list[Regression],
    results_path: Path | None,
    baseline_note: str,
) -> None:
    counts = (
        f"{result.count('pass')} pass, {result.count('fail')} fail, "
        f"{result.count('unmeasured')} unmeasured"
    )
    print(
        f"mas evals  suite={result.suite}  status={result.status}  "
        f"{counts}  {result.duration_ms} ms"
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


def _update_baseline(harness: Harness, result: SuiteResult, results_path: Path) -> int:
    try:
        baseline_path = harness.save_baseline(result)
    except HarnessError as exc:
        _print_summary(result, [], results_path, "not written")
        print(f"UNMEASURED: {exc}")
        return EXIT_UNMEASURED if result.status == "unmeasured" else exit_code(result)
    _print_summary(result, [], results_path, f"{baseline_path} (updated)")
    return exit_code(result)


def _compare_baseline(
    harness: Harness, result: SuiteResult, suite: str, results_path: Path
) -> int:
    try:
        baseline = harness.load_baseline(suite)
    except HarnessError as exc:
        _print_summary(result, [], results_path, "unreadable")
        print(f"UNMEASURED: {exc}")
        return EXIT_UNMEASURED
    if baseline is None:
        _print_summary(result, [], results_path, "missing")
        print(
            "UNMEASURED: --baseline was requested but no baseline exists at "
            f"{harness.baseline_path(suite)}"
        )
        return EXIT_UNMEASURED
    regressions = harness.compare(result, baseline)
    note = "match" if not regressions else f"{len(regressions)} regression(s)"
    _print_summary(result, regressions, results_path, note)
    return exit_code(result, regressions)


def _expect_unmeasured(result: SuiteResult, results_path: Path) -> int:
    """The CI gate for a live suite: every case must be honestly unmeasured.

    A live case that quietly "passed" with no network would be a measurement of
    nothing. This makes the offline state an assertion instead of a hope.
    """
    _print_summary(result, [], results_path, "not compared")
    unmeasured = result.count("unmeasured")
    if result.status == "unmeasured" and unmeasured == len(result.cases):
        print(
            f"EXPECTED UNMEASURED: all {len(result.cases)} cases were not measured here "
            "(no network); run with --allow-network to measure them."
        )
        return EXIT_PASS
    print(
        f"EXPECTED UNMEASURED: {len(result.cases) - unmeasured} case(s) were measured; "
        "a live suite must not run in this environment"
    )
    return exit_code(result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mas.evals.runner",
        description="Run a deterministic eval suite and optionally compare a baseline.",
    )
    parser.add_argument("--suite", required=True, help="suite name, e.g. smoke")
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
    args = parser.parse_args(argv)
    if args.expect_unmeasured and (args.baseline or args.update_baseline):
        parser.error("--expect-unmeasured cannot be combined with --baseline/--update-baseline")

    harness = Harness(
        cases_dir=args.cases_dir,
        results_dir=args.results_dir,
        baselines_dir=args.baselines_dir,
        input_defaults={"allow_network": True} if args.allow_network else None,
    )
    try:
        result = harness.run(args.suite)
    except HarnessError as exc:
        print(f"UNMEASURED: {exc}")
        return EXIT_UNMEASURED
    results_path = harness.write_results(result)
    if args.expect_unmeasured:
        return _expect_unmeasured(result, results_path)
    if args.update_baseline:
        return _update_baseline(harness, result, results_path)
    if args.baseline:
        return _compare_baseline(harness, result, args.suite, results_path)
    _print_summary(result, [], results_path, "not compared")
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
