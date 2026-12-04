"""The providers eval suite is the proof; this keeps it honest against its baseline."""

from __future__ import annotations

from mas.evals.harness import Harness, exit_code


def test_the_providers_suite_passes_against_its_committed_baseline() -> None:
    harness = Harness()
    baseline = harness.load_baseline("providers")
    assert baseline is not None, "run --suite providers --update-baseline and commit it"
    assert len(baseline.cases) >= 14
    result = harness.run("providers")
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
    ids = {case.id for case in harness.load_cases("providers")}
    required = {
        "providers.retry_then_ok",
        "providers.retry_after_huge",
        "providers.empty_then_fallback",
        "providers.malformed_json_repaired",
        "providers.malformed_unrepairable",
        "providers.timeout_then_fallback",
        "providers.everything_fails",
        "providers.breaker_opens",
        "providers.quality_never_trips_breaker",
        "providers.auth_called_once",
        "providers.unknown_model_moves_on",
        "providers.reasoning_only_not_an_answer",
        "providers.deadline_respected",
    }
    assert required <= ids
    for case in harness.load_cases("providers"):
        assert case.input["runner"] == "mas.evals.providers:run_supervisor"
        assert "providers" in case.input
        assert case.timeout_s <= 30
