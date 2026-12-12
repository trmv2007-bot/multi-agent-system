"""Numeric fidelity, enforced: one repair, a strip if it fails, never silence.

These pin the three rules the eval cases prove end to end: a violation gets one
repair call and no more, a repair that does not pass the same comparator costs
the sentence its citation, and a clean draft costs no call at all.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from mas.agents.writer import finalise_answer
from mas.contracts import derived_claim_id, new_source_id
from mas.ledger.models import Claim
from mas.runtime.completeness import complete_answer
from mas.runtime.fidelity import enforce_numeric_fidelity, make_numeric_repairer
from mas.runtime.quantities import missing_numerals, quantities_stated

Q5_CLAIM = (
    "Well-mixed greenhouse gases likely contributed a warming of 1.0°C to 2.0°C, "
    "other human drivers (principally aerosols) contributed a cooling of 0.0°C to "
    "0.8°C, natural drivers changed global surface temperature by \u20130.1°C to 0.1°C, "
    "and internal variability changed it by \u20132°C to 0.2°C."
)
Q5_BAD = Q5_CLAIM.replace("\u20132°C", "\u20130.2°C")
Q5_FIXED = Q5_CLAIM


def _claim(text: str = Q5_CLAIM, quote: str = Q5_CLAIM) -> Claim:
    source_id = new_source_id()
    return Claim(
        claim_id=derived_claim_id(source_id, text),
        run_id="run_01M90RM4WMNRYCF223PDCRZDKG",
        source_id=source_id,
        source_sha256="a" * 64,
        text=text,
        quote=quote,
        quote_offset=0,
        extracted_by="test",
    )


def _answer(text: str, claim: Claim) -> Any:
    return finalise_answer(f"{text} [{claim.claim_id}]", [claim])


def test_a_clean_answer_makes_no_repair_call() -> None:
    claim = _claim()
    answer = _answer(Q5_CLAIM, claim)

    def repair(violations: Any) -> dict[int, str]:
        raise AssertionError(f"repair called for {violations!r}")

    final, report = enforce_numeric_fidelity(answer, [claim], repair=repair)
    assert report.clean
    assert report.violations == []
    assert report.repairs == []
    assert report.stripped == []
    assert report.repair_attempted is False
    assert final.text == answer.text
    assert report.checked_sentences == 1
    assert report.checked_numerals >= 8


def test_the_repair_is_applied_and_the_same_comparator_passes_it() -> None:
    claim = _claim()
    answer = _answer(Q5_BAD, claim)
    calls: list[int] = []

    def repair(violations: Any) -> dict[int, str]:
        calls.append(len(violations))
        assert violations[0].value == "\u20130.2°C"
        assert "\u20132°C" in violations[0].evidence_values
        return {1: f"{Q5_FIXED} [{claim.claim_id}]"}

    final, report = enforce_numeric_fidelity(answer, [claim], repair=repair)
    assert calls == [1], "the repair must be called exactly once"
    assert [item.value for item in report.violations] == ["\u20130.2°C"]
    assert len(report.repairs) == 1
    assert report.repairs[0].before.startswith("Well-mixed")
    assert report.repairs[0].after.startswith("Well-mixed")
    assert report.stripped == []
    assert "\u20132°C" in final.text
    assert "\u20130.2°C" not in final.text
    assert final.sentences[0].sentence_class == "cited"
    assert missing_numerals(final.text, quantities_stated(f"{claim.text}\n{claim.quote}")) == {}


def test_a_failed_repair_strips_the_citation_and_names_the_count() -> None:
    claim = _claim()
    answer = _answer(Q5_BAD, claim)

    final, report = enforce_numeric_fidelity(
        answer, [claim], repair=lambda violations: {1: f"{Q5_BAD} [{claim.claim_id}]"}
    )
    assert report.repairs == []
    assert len(report.stripped) == 1
    assert report.stripped[0].reason == "uncited_numeric_violation"
    assert report.stripped[0].value == "\u20130.2°C"
    assert final.sentences[0].sentence_class == "uncited"
    assert final.sentences[0].reason == "uncited_numeric_violation"
    assert final.sentences[0].markers == []
    assert "\u20130.2°C" in final.text, "the sentence keeps its words"
    completed, completeness = complete_answer(final, [claim], fidelity=report)
    assert completeness.appended == [
        "One sentence's citation was removed because its figure does not appear "
        "in the quoted evidence."
    ]
    assert completed.text.endswith(completeness.appended[0])


def test_a_repair_that_drops_a_marker_is_not_accepted() -> None:
    """A model that deletes the citation while "fixing" a number has not fixed it."""
    claim = _claim()
    answer = _answer(Q5_BAD, claim)

    final, report = enforce_numeric_fidelity(
        answer, [claim], repair=lambda violations: {1: Q5_FIXED}
    )
    assert report.repairs == []
    assert len(report.stripped) == 1
    assert final.sentences[0].reason == "uncited_numeric_violation"


def test_a_repair_that_adds_a_second_sentence_is_not_accepted() -> None:
    claim = _claim()
    answer = _answer(Q5_BAD, claim)

    _, report = enforce_numeric_fidelity(
        answer,
        [claim],
        repair=lambda violations: {1: f"{Q5_FIXED} [{claim.claim_id}] A second sentence."},
    )
    assert report.repairs == []
    assert len(report.stripped) == 1


def test_no_repairer_means_every_violation_is_stripped() -> None:
    claim = _claim()
    answer = _answer(Q5_BAD, claim)
    final, report = enforce_numeric_fidelity(answer, [claim])
    assert report.repair_attempted is False
    assert len(report.stripped) == 1
    assert final.sentences[0].markers == []


def test_one_call_repairs_two_sentences_and_strips_the_third() -> None:
    first = _claim(
        "Acme revenue was 4.2 billion dollars in 2021.",
        "Acme revenue was 4.2 billion dollars in 2021.",
    )
    second = _claim(
        "Acme revenue was 4.0 billion dollars in 2020.",
        "Acme revenue was 4.0 billion dollars in 2020.",
    )
    third = _claim(
        "The share was 7.1% in 2Q24.",
        "The share was 7.1% in 2Q24.",
    )
    draft = (
        f"Acme revenue was 4.2 billion in 2021 [{first.claim_id}]. "
        f"Acme revenue was 4.2 billion in 2020 [{second.claim_id}]. "
        f"The share was 7.4% in 2Q24 [{third.claim_id}]."
    )
    answer = finalise_answer(draft, [first, second, third])
    calls: list[int] = []

    def repair(violations: Any) -> dict[int, str]:
        calls.append(len(violations))
        return {
            2: f"Acme revenue was 4.0 billion dollars in 2020 [{second.claim_id}].",
            3: f"The share was 7.1% in 2Q24 [{third.claim_id}].",
        }

    final, report = enforce_numeric_fidelity(answer, [first, second, third], repair=repair)
    assert calls == [2]
    assert [record.sentence_index for record in report.repairs] == [2, 3]
    assert report.stripped == []
    assert "4.0 billion" in final.text
    assert "7.1%" in final.text


def test_the_repair_call_returns_the_indexed_replacement() -> None:
    claim = _claim()
    answer = _answer(Q5_BAD, claim)
    supervisor = _ScriptedRepairSupervisor(
        [{"sentences": [{"index": 1, "text": f"{Q5_FIXED} [{claim.claim_id}]"}]}]
    )
    ctx = SimpleNamespace(supervisor=supervisor, budget=None)
    repair = make_numeric_repairer(ctx, [claim])  # type: ignore[arg-type]
    final, report = enforce_numeric_fidelity(answer, [claim], repair=repair)
    assert len(supervisor.prompts) == 1
    assert "Your sentence says \u20130.2°C" in supervisor.prompts[0]
    assert "internal variability" in supervisor.prompts[0]
    assert len(report.repairs) == 1
    assert "\u20130.2°C" not in final.text


class _ScriptedRepairSupervisor:
    """The two attributes ``make_numeric_repairer`` reads, and nothing else."""

    def __init__(self, replies: list[dict[str, Any]]) -> None:
        self._replies = list(replies)
        self.prompts: list[str] = []

    def call(  # noqa: PLR0913 - mirrors the supervisor's call surface
        self,
        role: str,
        messages: Any,
        *,
        schema: Any = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: Any = None,
    ) -> Any:
        del role, max_tokens, temperature, budget
        self.prompts.append("\n".join(str(message["content"]) for message in messages))
        payload = self._replies.pop(0)
        parsed = schema.model_validate(payload) if schema is not None else None
        return SimpleNamespace(text=json.dumps(payload), parsed=parsed, model="scripted")


def test_a_supervisor_failure_strips_instead_of_crashing() -> None:
    from mas.supervisor import SupervisorError

    class _Broken:
        def call(self, *args: Any, **kwargs: Any) -> Any:
            raise SupervisorError("write", attempts=1, last_kind="auth")

    claim = _claim()
    answer = _answer(Q5_BAD, claim)
    ctx = SimpleNamespace(supervisor=_Broken(), budget=None)
    repair = make_numeric_repairer(ctx, [claim])  # type: ignore[arg-type]
    final, report = enforce_numeric_fidelity(answer, [claim], repair=repair)
    assert len(report.stripped) == 1
    assert final.sentences[0].reason == "uncited_numeric_violation"
