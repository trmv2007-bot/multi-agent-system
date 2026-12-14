"""Phase 31 R4-13: a temporal relation the quote does not state is a violation.

Round 4's Q5 quote said ``between 1850-1900`` and the answer said ``since``.
The period tokens matched, so the period check was blind; there was no numeral
for the figure check to compare. These cases pin the closed vocabulary, the one
repair call and the strip that follows a failed one.
"""

from __future__ import annotations

from mas.agents.writer import finalise_answer
from mas.contracts import derived_claim_id, new_source_id
from mas.ledger.models import Claim
from mas.runtime.fidelity import enforce_fidelity
from mas.runtime.temporal import find_relation_flags, relation_tokens

QUESTION = "How much warming did the report find?"
CLAIM_TEXT = "The report finds approximately 1.1C of warming between 1850-1900."
QUOTE = "approximately 1.1C of warming between 1850-1900"
RUN = "run_01M90RM4WMNRYCF223PDCRZDKG"


def _claim(text: str = CLAIM_TEXT, quote: str = QUOTE) -> Claim:
    source_id = new_source_id()
    return Claim(
        claim_id=derived_claim_id(source_id, text),
        run_id=RUN,
        source_id=source_id,
        source_sha256="a" * 64,
        text=text,
        quote=quote,
        quote_offset=0,
        extracted_by="test",
    )


def _answer(sentence: str, claim: Claim):
    return finalise_answer(f"{sentence} [{claim.claim_id}]", [claim])


def test_the_sentence_relation_differs_from_the_quote_relation() -> None:
    """``between`` bounds an interval; ``since`` opens it to the present."""
    claim = _claim()
    flags = find_relation_flags(
        _answer("The report finds approximately 1.1C of warming since 1850-1900", claim),
        [claim],
    )
    assert [flag.relation for flag in flags] == ["since"]
    assert flags[0].evidence == ["between"]


def test_a_range_spelled_two_ways_is_not_a_violation() -> None:
    """A writer may paraphrase ``from ... to`` as ``between ... and``."""
    claim = _claim(
        "The report finds approximately 1.1C of warming from 1850 to 1900.",
        "approximately 1.1C of warming between 1850-1900",
    )
    answer = _answer("The report finds approximately 1.1C of warming from 1850 to 1900", claim)
    assert find_relation_flags(answer, [claim]) == []


def test_a_quote_that_states_no_relation_leaves_the_sentence_free() -> None:
    """The guard: silent evidence may not invent a prohibition."""
    claim = _claim(
        "The rate was held at 5 percent in 2024.",
        "the rate was held at 5 percent in 2024",
    )
    answer = _answer("The rate was held at 5 percent since 2024", claim)
    assert relation_tokens("the rate was held at 5 percent in 2024") == set()
    assert find_relation_flags(answer, [claim]) == []


def test_a_relation_word_that_does_not_govern_a_period_is_ignored() -> None:
    """``by the Committee`` is not a time span; ``by 2024`` is."""
    assert relation_tokens("the report by the Committee on monetary policy") == set()
    assert relation_tokens("the range was set by 2024") == {"by"}


def test_the_one_repair_rewrites_the_relation_the_quote_states() -> None:
    """One call, named with the quoted relation, and the comparator re-passes it."""
    claim = _claim()
    answer = _answer("The report finds approximately 1.1C of warming since 1850-1900", claim)
    seen: list[str] = []

    def repair(quantities, relations):
        seen.extend(flag.relation for flag in relations)
        return {
            1: (
                "The report finds approximately 1.1C of warming between 1850-1900 "
                f"[{claim.claim_id}]"
            )
        }

    final, report = enforce_fidelity(answer, [claim], repair=repair)
    assert seen == ["since"]
    assert "since 1850-1900" not in final.text
    assert "between 1850-1900" in final.text
    assert [record.relations for record in report.relation_repairs] == [["since"]]
    assert report.relation_stripped == []
    assert report.checked_relations == 1


def test_a_failed_repair_strips_the_citation_and_says_so() -> None:
    """The fallback: the words stay, the citation goes, one line says why."""
    claim = _claim()
    answer = _answer("The report finds approximately 1.1C of warming since 1850-1900", claim)
    final, report = enforce_fidelity(answer, [claim])
    assert "since 1850-1900" in final.text
    assert claim.claim_id not in final.cited_claim_ids
    assert final.sentences[0].reason == "uncited_relation_violation"
    assert [record.relation for record in report.relation_stripped] == ["since"]
    assert "time span does not appear in the quoted evidence" in report.line
