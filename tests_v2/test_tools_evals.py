"""The tools eval suite is the proof; this keeps it honest against its baseline."""

from __future__ import annotations

from mas.evals.harness import Harness, exit_code


def test_the_tools_suite_passes_against_its_committed_baseline() -> None:
    harness = Harness()
    baseline = harness.load_baseline("tools")
    assert baseline is not None, "run --suite tools --update-baseline and commit it"
    assert len(baseline.cases) >= 15
    result = harness.run("tools")
    assert result.status == "pass", [
        (case.id, case.reason, [check.detail for check in case.checks if check.status != "pass"])
        for case in result.cases
        if case.status != "pass"
    ]
    assert harness.compare(result, baseline) == []
    assert exit_code(result, harness.compare(result, baseline)) == 0
    assert all(case.passed_checks == len(case.checks) for case in result.cases)


def test_the_required_scenarios_are_all_present() -> None:
    harness = Harness()
    ids = {case.id for case in harness.load_cases("tools")}
    required = {
        "tools.html_extract",
        "tools.entities_whitespace",
        "tools.json_pretty",
        "tools.not_found",
        "tools.oversized_body",
        "tools.slow_endpoint",
        "tools.ssrf_guard",
        "tools.snapshot_immutable",
        "tools.registry_denied",
    }
    assert required <= ids
    for case in harness.load_cases("tools"):
        assert case.input["runner"].startswith("mas.evals.tools:")
        assert case.timeout_s <= 30
