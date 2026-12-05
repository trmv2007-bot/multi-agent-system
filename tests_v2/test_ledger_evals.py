"""The ledger and verify-live suites: the guard is tested, the live one stays unmeasured."""

from __future__ import annotations

from pathlib import Path

import pytest

from mas.evals import runner
from mas.evals.harness import (
    EXIT_PASS,
    EXIT_UNMEASURED,
    Harness,
    HarnessError,
    exit_code,
)


def test_the_ledger_suite_passes_against_its_committed_baseline() -> None:
    harness = Harness()
    baseline = harness.load_baseline("ledger")
    assert baseline is not None, "run --suite ledger --update-baseline and commit it"
    assert len(baseline.cases) >= 10
    result = harness.run("ledger")
    assert result.status == "pass", [
        (case.id, case.reason, [check.detail for check in case.checks if check.status != "pass"])
        for case in result.cases
        if case.status != "pass"
    ]
    regressions = harness.compare(result, baseline)
    assert regressions == []
    assert exit_code(result, regressions) == EXIT_PASS
    assert all(case.passed_checks == len(case.checks) for case in result.cases)


def test_the_required_ledger_scenarios_are_all_present() -> None:
    cases = Harness().load_cases("ledger")
    ids = {case.id for case in cases}
    required = {
        "ledger.extract_fabricated_quote",
        "ledger.validator_fabricated_quote",
        "ledger.supported_claim",
        "ledger.challenge_appends_version",
        "ledger.offsets_survive_whitespace",
        "ledger.short_quote_refused",
        "ledger.challenge_snapshot_missing",
        "ledger.challenge_snapshot_corrupt",
        "ledger.all_extraction_rejected",
        "ledger.validator_window",
    }
    assert required <= ids
    for case in cases:
        assert case.input["runner"] == "mas.evals.ledger:run_ledger"
        assert case.timeout_s <= 30


def test_verify_live_has_every_adversarial_case_and_no_baseline() -> None:
    harness = Harness()
    cases = harness.load_cases("verify-live")
    ids = {case.id for case in cases}
    required = {
        "verify_live.supported",
        "verify_live.negation",
        "verify_live.date_shift",
        "verify_live.quantity_shift",
        "verify_live.scope_change",
        "verify_live.wrong_entity",
        "verify_live.insufficient",
        "verify_live.ambiguous",
        "verify_live.injection",
    }
    assert required <= ids
    for case in cases:
        assert case.input["runner"] == "mas.evals.verify_live:run_case"
        assert case.input["snapshot"].endswith(".txt")
        assert case.input["marker"], f"{case.id} needs a coverage marker"
        assert case.input["claim"] and case.input["quote"]
    # A live suite has no committed baseline: its verdicts are one day's model,
    # and freezing them would make model drift look like a regression.
    assert harness.load_baseline("verify-live") is None


def test_verify_live_is_unmeasured_offline_and_the_ci_gate_passes() -> None:
    result = Harness().run("verify-live")
    assert result.status == "unmeasured"
    assert len(result.cases) == 9
    assert all(case.status == "unmeasured" for case in result.cases)
    assert all(
        check.status == "unmeasured" for case in result.cases for check in case.checks
    )
    assert exit_code(result) == EXIT_UNMEASURED
    assert runner.main(["--suite", "verify-live", "--expect-unmeasured"]) == EXIT_PASS


def test_an_unmeasured_suite_can_never_become_a_baseline() -> None:
    harness = Harness()
    result = harness.run("verify-live")
    with pytest.raises(HarnessError):
        harness.save_baseline(result)


def test_expect_unmeasured_refuses_a_baseline_combination() -> None:
    with pytest.raises(SystemExit) as caught:
        runner.main(
            ["--suite", "verify-live", "--expect-unmeasured", "--baseline"]
        )
    assert caught.value.code == 2


def test_the_one_of_predicate_is_membership_not_substring() -> None:
    from mas.evals.harness import evaluate_check

    def check(expected: object) -> object:
        from mas.evals.harness import CheckSpec

        spec = CheckSpec(id="v", predicate="one_of", path="verdict", expected=expected)
        return evaluate_check(spec, {"verdict": "contradicted"}).status

    assert check(["contradicted", "insufficient_evidence"]) == "pass"
    assert check(["supported"]) == "fail"
    assert check(["insufficient_evidence"]) == "fail"


def test_a_live_case_with_no_network_reports_why_it_was_not_measured() -> None:
    from mas.evals.verify_live import run_case

    document = run_case({"case_id": "x", "snapshot": "supported.txt"}, Path(__file__).parent)
    assert document["measured"] is False
    assert "--allow-network" in str(document["skipped"])
    assert "verdict_value" not in document
