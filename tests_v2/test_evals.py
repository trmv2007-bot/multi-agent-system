"""The eval harness: pass, fail, unmeasured, baselines and the CLI."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from mas.evals import runner as eval_runner
from mas.evals.harness import (
    EXIT_PASS,
    EXIT_REGRESSION,
    EXIT_UNMEASURED,
    Harness,
    HarnessError,
    exit_code,
)
from mas.evals.suites import LIVE_SUITES, mode_of

ROOT = Path(__file__).resolve().parents[1]


def _case(**overrides: Any) -> dict[str, Any]:
    case: dict[str, Any] = {
        "id": "suite.one",
        "suite": "suite",
        "premise": "a passing case",
        "input": {
            "runner": "mas.evals.smoke:run_faulty_sequence",
            "plan": ["ok"],
            "max_attempts": 2,
        },
        "checks": [
            {"id": "status", "predicate": "equals", "path": "summary.status", "expected": "ok"}
        ],
        "timeout_s": 10,
    }
    case.update(overrides)
    return case


def _harness(tmp_path: Path, cases: list[dict[str, Any]]) -> tuple[Harness, Path]:
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir(parents=True, exist_ok=True)
    (cases_dir / "suite.json").write_text(json.dumps(cases), encoding="utf-8")
    harness = Harness(
        cases_dir=cases_dir,
        results_dir=tmp_path / "results",
        baselines_dir=tmp_path / "baselines",
    )
    return harness, cases_dir


def test_the_smoke_suite_passes_end_to_end() -> None:
    result = Harness().run("smoke")
    assert result.status == "pass"
    assert len(result.cases) == 3
    assert all(case.status == "pass" for case in result.cases)
    assert all(check.status == "pass" for case in result.cases for check in case.checks)
    assert exit_code(result) == EXIT_PASS


def test_a_passing_tmp_case_exits_zero(tmp_path: Path) -> None:
    harness, _ = _harness(tmp_path, [_case()])
    result = harness.run("suite")
    assert result.status == "pass"
    assert result.cases[0].passed_checks == 1
    assert exit_code(result) == EXIT_PASS


def test_a_failing_check_is_reported_and_exits_two(tmp_path: Path) -> None:
    checks = [{"id": "status", "predicate": "equals", "path": "summary.status", "expected": "nope"}]
    harness, _ = _harness(tmp_path, [_case(checks=checks)])
    result = harness.run("suite")
    assert result.status == "fail"
    check = result.cases[0].checks[0]
    assert check.status == "fail"
    assert "expected 'nope'" in check.detail
    assert exit_code(result) == EXIT_REGRESSION


def test_a_missing_runner_is_unmeasured_and_exits_three(tmp_path: Path) -> None:
    case = _case(input={"runner": "mas.evals.smoke:does_not_exist"})
    harness, _ = _harness(tmp_path, [case])
    result = harness.run("suite")
    assert result.status == "unmeasured"
    assert "cannot load runner" in (result.cases[0].reason or "")
    assert exit_code(result) == EXIT_UNMEASURED


def test_a_crashing_runner_is_unmeasured(tmp_path: Path) -> None:
    case = _case(input={"runner": "mas.evals.smoke:run_faulty_sequence"})
    harness, _ = _harness(tmp_path, [case])
    result = harness.run("suite")
    assert result.status == "unmeasured"
    assert "KeyError" in (result.cases[0].reason or "")
    assert exit_code(result) == EXIT_UNMEASURED


def test_an_unknown_predicate_is_unmeasured(tmp_path: Path) -> None:
    checks = [{"id": "weird", "predicate": "trust_me", "path": "summary.status"}]
    harness, _ = _harness(tmp_path, [_case(checks=checks)])
    result = harness.run("suite")
    assert result.cases[0].status == "unmeasured"
    assert "unknown predicate" in result.cases[0].checks[0].detail


def test_a_missing_result_path_is_unmeasured(tmp_path: Path) -> None:
    checks = [{"id": "absent", "predicate": "equals", "path": "not.there", "expected": 1}]
    harness, _ = _harness(tmp_path, [_case(checks=checks)])
    result = harness.run("suite")
    assert result.cases[0].status == "unmeasured"
    assert "no value" in result.cases[0].checks[0].detail


def test_a_case_with_no_checks_is_unmeasured(tmp_path: Path) -> None:
    harness, _ = _harness(tmp_path, [_case(checks=[])])
    result = harness.run("suite")
    assert result.status == "unmeasured"
    assert exit_code(result) == EXIT_UNMEASURED


def test_a_hanging_runner_is_unmeasured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, _ = _harness(tmp_path, [_case(timeout_s=0.05)])

    def slow_runner(spec: dict[str, Any], workdir: Path) -> dict[str, Any]:
        time.sleep(1.0)
        return {}

    monkeypatch.setattr("mas.evals.harness.load_runner", lambda spec: slow_runner)
    result = harness.run("suite")
    assert result.cases[0].status == "unmeasured"
    assert "did not finish" in (result.cases[0].reason or "")
    assert exit_code(result) == EXIT_UNMEASURED


def test_baseline_round_trip_and_regression_detection(tmp_path: Path) -> None:
    harness, cases_dir = _harness(tmp_path, [_case()])
    first = harness.run("suite")
    assert first.status == "pass"
    harness.save_baseline(first)
    baseline = harness.load_baseline("suite")
    assert baseline is not None
    assert harness.compare(first, baseline) == []

    failing = _case(
        checks=[{"id": "status", "predicate": "equals", "path": "summary.status", "expected": "no"}]
    )
    (cases_dir / "suite.json").write_text(json.dumps([failing]), encoding="utf-8")
    second = harness.run("suite")
    regressions = harness.compare(second, baseline)
    assert len(regressions) == 1
    assert regressions[0].check_id == "status"
    assert "was pass, now fail" in regressions[0].reason
    assert exit_code(second, regressions) == EXIT_REGRESSION


def test_a_removed_case_is_a_regression(tmp_path: Path) -> None:
    harness, cases_dir = _harness(tmp_path, [_case(), _case(id="suite.two")])
    first = harness.run("suite")
    harness.save_baseline(first)
    (cases_dir / "suite.json").write_text(json.dumps([_case()]), encoding="utf-8")
    second = harness.run("suite")
    baseline = harness.load_baseline("suite")
    assert baseline is not None
    regressions = harness.compare(second, baseline)
    assert any(regression.reason == "case missing from this run" for regression in regressions)
    assert exit_code(second, regressions) == EXIT_REGRESSION


def test_baseline_is_refused_for_an_unmeasured_suite(tmp_path: Path) -> None:
    case = _case(input={"runner": "mas.evals.smoke:does_not_exist"})
    harness, _ = _harness(tmp_path, [case])
    result = harness.run("suite")
    with pytest.raises(HarnessError):
        harness.save_baseline(result)
    assert harness.load_baseline("suite") is None


def test_results_file_is_written(tmp_path: Path) -> None:
    harness, _ = _harness(tmp_path, [_case()])
    result = harness.run("suite")
    path = harness.write_results(result)
    assert path.exists()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["suite"] == "suite"
    assert payload["status"] == "pass"
    assert payload["cases"][0]["checks"][0]["status"] == "pass"


def test_unknown_suite_is_unmeasured(tmp_path: Path) -> None:
    harness, _ = _harness(tmp_path, [_case()])
    with pytest.raises(HarnessError):
        harness.run("no-such-suite")


def test_cli_runs_the_smoke_suite_against_the_baseline() -> None:
    process = subprocess.run(
        [sys.executable, "-m", "mas.evals.runner", "--suite", "smoke", "--baseline"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert process.returncode == EXIT_PASS, process.stdout + process.stderr
    assert "status=pass" in process.stdout
    assert "baseline: match" in process.stdout


def test_cli_reports_a_missing_baseline_as_unmeasured(tmp_path: Path) -> None:
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "mas.evals.runner",
            "--suite",
            "smoke",
            "--baseline",
            "--baselines-dir",
            str(tmp_path / "absent"),
            "--results-dir",
            str(tmp_path / "results"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert process.returncode == EXIT_UNMEASURED
    assert "UNMEASURED" in process.stdout


def _fake_outcome(suite: str, code: int) -> Any:
    from mas.evals.harness import CaseResult, SuiteResult

    result = SuiteResult(
        suite=suite,
        generated_at="2026-12-05T00:00:00.000000Z",
        status="pass",
        cases=[
            CaseResult(
                id=f"{suite}.one",
                suite=suite,
                premise="a fake case",
                status="pass",
                checks=[],
            )
        ],
    )
    return eval_runner._Outcome(result=result, code=code, baseline_note="match")


def test_list_prints_every_suite_with_its_count_and_mode(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = eval_runner.main(["--list"])
    out = capsys.readouterr().out
    assert code == EXIT_PASS
    suites = Harness().suite_names()
    lines = {
        line.split()[0]: line
        for line in out.splitlines()
        if line.strip() and line.split()[0] in suites
    }
    assert set(lines) == set(suites)
    for suite in suites:
        columns = lines[suite].split()
        assert columns[1] == str(len(Harness().load_cases(suite)))
        assert mode_of(suite) in lines[suite]
    assert "live" in out
    assert "offline" in out


def test_suite_all_runs_every_offline_suite_and_never_a_live_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    def fake(harness: Harness, suite: str, args: Any) -> Any:
        seen.append(suite)
        return _fake_outcome(suite, EXIT_PASS)

    monkeypatch.setattr(eval_runner, "_run_suite", fake)
    code = eval_runner.main(["--suite", "all", "--baseline"])
    assert code == EXIT_PASS
    assert set(seen) == {name for name in Harness().suite_names() if mode_of(name) == "offline"}
    assert not set(seen) & LIVE_SUITES


def test_suite_all_takes_the_worst_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    codes = {"smoke": EXIT_UNMEASURED, "providers": EXIT_REGRESSION}

    def fake(harness: Harness, suite: str, args: Any) -> Any:
        return _fake_outcome(suite, codes.get(suite, EXIT_PASS))

    monkeypatch.setattr(eval_runner, "_run_suite", fake)
    assert eval_runner.main(["--suite", "all"]) == EXIT_REGRESSION


def test_suite_all_refuses_expect_unmeasured() -> None:
    with pytest.raises(SystemExit):
        eval_runner.main(["--suite", "all", "--expect-unmeasured"])
