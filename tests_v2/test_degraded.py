"""`degraded` has one meaning: a needed step failed and was worked around.

The round-2 audit found the word inverted. Q2, Q6 and Q7 were marked degraded
because an honest limitation sentence carried no citation; Q3 and Q8 were not
marked degraded although a search provider was challenged and the run only
answered through another. These cases pin the definition and its causes.
"""

from __future__ import annotations

from mas.agents.writer import Answer
from mas.ledger.models import ConflictRecord, ConflictValue
from mas.runtime.completeness import (
    CompletenessReport,
    FidelityReport,
    NumericRepair,
    NumericStrip,
    PeriodFlag,
    QuantityFlag,
)
from mas.runtime.consistency import QualitativeReport
from mas.runtime.degraded import compute_degraded
from mas.runtime.state import RunState, SearchAttempt, SearchQueryRecord, SearchReport, SourceRef

SOURCE_A = "s_01M90RM4WMNRYCF223PDCRZDGA"
SOURCE_B = "s_01M90RM4WMNRYCF223PDCRZDGB"
CLAIM_A = "c_01M90RM4WMNRYCF223PDCRZDKG"
Q2_RUN = "run_01M9FK1FT28FXEZK1TWJP5FMRZ"
Q3_RUN = "run_01M9FJBYC2N5JD9E6HNSHX9TXC"
Q7_RUN = "run_01M9FKMNMXAZP1HGBBT1GZNDX3"

Q2_ANSWER = (
    "The claims available do not let me compare Japan's and Germany's nominal gross "
    "domestic product in 2024. Nothing in the list reports a figure for Germany at "
    "all, and the Japanese figures given are for 2026, not 2024: Japan's nominal "
    "gross domestic product was 169,942,675 in Q1 2026 and 171,929,550 millions of "
    "domestic currency in Q2 2026, seasonally adjusted [c_4XG1YKA9QN81QQ3PH8Z9WSET96]"
    "[c_67WHDKQECP0E4NF2TK2JR9PX3V]. That series is measured in millions of domestic "
    "currency and seasonally adjusted, and is sourced from the International "
    "Monetary Fund [c_1SMGXVT74NFRZRYDFQDQBERG9J][c_6KS446YPTE0TZRM85CQ4Y359PT]. "
    "Separately, Japan's nominal GDP declined 4.4% year over year, a change of "
    "$-186,956,416,759, and its 5-year cumulative nominal GDP growth was -21.3%, a "
    "change of $-1,091,783,031,870 [c_1SWS3MDMDR9Z8NS9CA71PC0D9Z]"
    "[c_6GS0M0DQEJY04D7DWBNSM2VYJ6]. What the claims establish is therefore limited "
    "to Japanese figures in 2026 and to growth rates without a stated base year; they "
    "do not establish any 2024 Japanese level, any German level, or a comparison "
    "between the two."
)


def _state(text: str = "Acme grew 12% in 2021.") -> RunState:
    state = RunState.new("How did Acme do?", run_id="run_01M90RM4WMNRYCF223PDCRZDKG")
    state.answer = Answer(text=text, word_count=len(text.split()))
    return state


def _codes(state: RunState) -> list[str]:
    degraded, causes = compute_degraded(state)
    state.degraded = degraded
    state.degraded_causes = causes
    return [cause.code for cause in causes]


def _with_claim_source(state: RunState, mapping: dict[str, str]) -> RunState:
    """The state with ``claim_sources`` set, through validation so an old build
    (which does not know the field) still constructs it as an extra."""
    return RunState.model_validate({**state.model_dump(), "claim_sources": mapping})


def _search(*, rotations: int = 0, unavailable: int = 0, served: int = 1) -> SearchReport:
    """The shape Q3 and Q8's search reports had: attempts, blocks, rotations."""
    queries: list[SearchQueryRecord] = []
    for index in range(served):
        queries.append(
            SearchQueryRecord(
                query=f"served {index}",
                provider="duckduckgo-lite",
                state="ok",
                results=2,
                rotated=bool(rotations),
                attempts=[
                    SearchAttempt(provider="duckduckgo-html", state="challenged", status=202),
                    SearchAttempt(provider="duckduckgo-lite", state="ok", status=200),
                ],
            )
        )
    for index in range(unavailable):
        queries.append(
            SearchQueryRecord(
                query=f"blocked {index}",
                state="search_unavailable",
                rotated=bool(rotations),
                attempts=[
                    SearchAttempt(provider="duckduckgo-html", state="challenged", status=202),
                    SearchAttempt(provider="mojeek", state="challenged", status=403),
                ],
            )
        )
    return SearchReport(
        queries=queries,
        attempts=2 * (served + unavailable),
        rotations=rotations,
        unavailable=unavailable,
        served=served,
    )


def test_a_clean_run_is_not_degraded() -> None:
    assert _codes(_state()) == []


def test_an_honest_meta_sentence_does_not_make_a_run_degraded() -> None:
    """The round-2 Q2 shape: two uncited limitation sentences, every step fine."""
    state = _state(Q2_ANSWER)
    state.answer = state.answer.model_copy(
        update={"uncited_sentences": 2, "stripped_citations": 1, "conflict_violations": 1}
    )
    state.completeness = CompletenessReport(
        period_flags=[
            PeriodFlag(
                claim_id="c_1",
                sentence_index=1,
                kind="claim_period_unquoted",
                periods=["2024"],
            )
        ],
        uncited=2,
    )
    state.conflicts = [
        ConflictRecord(
            group_id="g_1",
            kind="value_mismatch",
            subject="share",
            subject_label="the share",
            metric="share",
            period="q2:2024",
            period_label="2Q24",
            unit="percent",
            values=[
                ConflictValue(
                    claim_id="c_1", source_id=SOURCE_A, value=7.1, display="7.1%", text="7.1%"
                ),
                ConflictValue(
                    claim_id="c_2", source_id=SOURCE_B, value=7.4, display="7.4%", text="7.4%"
                ),
            ],
        )
    ]
    assert _codes(state) == []
    assert state.degraded is False


def test_an_empty_answer_is_not_degraded_even_when_a_source_was_missed() -> None:
    state = _state("")
    state.sources = [SourceRef(source_id=SOURCE_A, url="https://fixture.test/a", sha256="a" * 64)]
    state.sources[0].analysis = "unanalysed"
    state.sources[0].analysis_reason = "deadline"
    state.refresh_analysis()
    assert _codes(state) == []


def test_a_blocked_and_rotated_search_is_degraded() -> None:
    """Q3's accepted run: providers challenged, others served, two queries blocked."""
    state = _state()
    state.search = _search(rotations=2, unavailable=2, served=3)
    assert _codes(state) == ["search_rotated", "search_unavailable"]
    assert state.degraded_causes[0].label.startswith("search providers were blocked")


def test_a_query_no_provider_could_serve_is_degraded() -> None:
    state = _state()
    state.search = _search(unavailable=1, served=0)
    assert _codes(state) == ["search_unavailable"]


def test_a_captured_source_that_was_not_analysed_is_degraded() -> None:
    """A capture a claim was drawn from is a step the answer needed."""
    state = _with_claim_source(_state(), {CLAIM_A: SOURCE_A})
    state.claims = [CLAIM_A]
    state.sources = [SourceRef(source_id=SOURCE_A, url="https://fixture.test/a", sha256="a" * 64)]
    state.sources[0].analysis = "unanalysed"
    state.sources[0].analysis_reason = "deadline"
    state.refresh_analysis()
    assert _codes(state) == ["source_unanalysed"]


def test_a_capture_no_claim_came_from_is_unused_not_degraded() -> None:
    """Round 4's Q4: a breadth capture the answer never needed is not a cause."""
    state = _with_claim_source(_state(), {CLAIM_A: SOURCE_A})
    state.claims = [CLAIM_A]
    state.sources = [
        SourceRef(source_id=SOURCE_A, url="https://fixture.test/a", sha256="a" * 64),
        SourceRef(source_id=SOURCE_B, url="https://fixture.test/b", sha256="b" * 64),
    ]
    state.sources[0].analysis = "analysed"
    state.sources[0].analysis_claims = 1
    state.sources[1].analysis = "unanalysed"
    state.sources[1].analysis_reason = "deadline"
    state.refresh_analysis()
    assert _codes(state) == []
    assert state.sources[1].unused is True
    assert state.counters.sources_unused == 1
    assert state.counters.sources_unanalysed == 1
    assert "1 unused (deadline)" in state.analysis_line()
    assert "unanalysed" not in state.analysis_line()


def test_a_failed_validation_is_degraded() -> None:
    state = _state()
    state.counters.validations_failed = 2
    assert _codes(state) == ["validation_failed"]


def test_a_failed_ambiguity_label_is_degraded() -> None:
    state = _state()
    state.counters.ambiguity_failures = 1
    assert _codes(state) == ["consistency_check_failed"]


def test_a_failed_qualitative_judgement_is_degraded() -> None:
    state = _state()
    state.qualitative = QualitativeReport(
        status="judgement_failed", reason="the pair judgment returned no usable JSON"
    )
    assert _codes(state) == ["consistency_check_failed"]
    assert "qualitative comparison failed" in state.degraded_causes[0].label


def test_a_numeric_repair_is_degraded() -> None:
    state = _state()
    state.fidelity = FidelityReport(
        checked_sentences=1,
        checked_numerals=4,
        violations=[
            QuantityFlag(
                sentence_index=1,
                claim_ids=["c_1"],
                value="\u20130.2°C",
                normalised=-0.2,
                sentence="the bound was \u20130.2°C",
            )
        ],
        repairs=[
            NumericRepair(
                sentence_index=1,
                before="the bound was \u20130.2°C",
                after="the bound was \u20132°C",
                values=["\u20130.2°C"],
            )
        ],
        repair_attempted=True,
    )
    assert _codes(state) == ["numeric_repaired"]


def test_a_stripped_numeric_citation_is_degraded() -> None:
    state = _state()
    state.fidelity = FidelityReport(
        checked_sentences=1,
        checked_numerals=4,
        violations=[],
        stripped=[
            NumericStrip(
                sentence_index=1,
                value="\u20130.2°C",
                sentence="the bound was \u20130.2°C.",
            )
        ],
        repair_attempted=True,
    )
    assert _codes(state) == ["numeric_citation_stripped"]


def test_the_round2_q2_q6_q7_shape_is_not_degraded() -> None:
    """The three false positives, on the real Q2 answer text."""
    for run_id in (Q2_RUN, "run_01M9FM92Z8ZSS6QJN5ZG93GHXN", Q7_RUN):
        state = _state(Q2_ANSWER)
        state.answer = state.answer.model_copy(update={"uncited_sentences": 2})
        assert _codes(state) == [], run_id


def test_the_round2_q3_q8_shape_is_degraded_for_the_search_not_the_answer() -> None:
    state = _state("The maximum fine is €20 million or 4% of turnover.")
    state.search = _search(rotations=4, unavailable=4, served=1)
    assert _codes(state) == ["search_rotated", "search_unavailable"]
    assert state.degraded_causes[0].detail == state.search.line()
