"""The research eval suite: six live shapes, graded from the trace offline."""

from __future__ import annotations

from pathlib import Path

from mas.contracts import digest
from mas.evals import research
from mas.evals.harness import Harness
from mas.trace import TraceStore

REQUIRED_CHECKS = {
    "run.ok",
    "sources.captured",
    "claims.extracted",
    "answer.cited",
    "citations.supported",
    "contradicted.not_cited",
    "words.floor",
    "words.ceiling",
}


def test_the_suite_has_six_shaped_questions() -> None:
    cases = Harness().load_cases("research")
    assert len(cases) == 6
    questions = {case.input["question"] for case in cases}
    assert len(questions) == 6
    for case in cases:
        ids = {check.id for check in case.checks}
        assert REQUIRED_CHECKS <= ids, f"{case.id} is missing {REQUIRED_CHECKS - ids}"
        assert case.input["runner"] == "mas.evals.research:run_case"
        assert case.timeout_s >= 120


def test_without_the_network_every_check_is_unmeasured(tmp_path: Path) -> None:
    document = research.run_case({"case_id": "research.one", "question": "a question"}, tmp_path)
    assert document["measured"] is False
    assert "allow-network" in str(document["skipped"])
    assert "sources_captured" not in document


def _append(trace: TraceStore, run_id: str, kind: str, payload: dict[str, object]) -> None:
    trace.append(run_id, kind, payload)


def _run_with(tmp_path: Path, verdicts: dict[str, str], answer: str) -> dict[str, object]:
    trace = TraceStore(tmp_path / "traces")
    try:
        run_id = trace.start_run("research", digest("q"))
        source_id = "s_01M930C2FN26D2KJAKJ0R4D7VM"
        _append(
            trace,
            run_id,
            "source.captured",
            {
                "source_id": source_id,
                "url": "https://example.test/page",
                "status": 200,
                "sha256": "a" * 64,
                "bytes": 100,
            },
        )
        claims = {}
        for index, (claim_id, verdict) in enumerate(verdicts.items()):
            claims[claim_id] = {"text": f"claim {index}", "source_id": source_id}
            _append(
                trace,
                run_id,
                "claim.extracted",
                {"claim_id": claim_id, "text": f"claim {index}", "source_id": source_id},
            )
            _append(
                trace,
                run_id,
                "claim.verdict",
                {
                    "claim_id": claim_id,
                    "verdict": verdict,
                    "reason": "because",
                    "validator_model": "pooled-deepseek",
                    "evidence_quote": "a quote of at least twelve characters",
                    "quote_offset": 0,
                },
            )
        _append(
            trace,
            run_id,
            "answer.final",
            {"text": answer, "claims": list(verdicts), "sources": [source_id]},
        )
        _append(trace, run_id, "run.finished", {"status": "ok", "duration_ms": 10})
        sources, extracted, latest, text = research._read_trace(trace, run_id)
        summary = trace.summarize(run_id).model_dump(mode="json")
    finally:
        trace.close()
    return research._document(
        spec={"case_id": "research.one", "question": "q"},
        run_id=run_id,
        status=str(summary["status"]),
        answer_text=text,
        sources_captured=sources,
        claims=extracted,
        verdicts=latest,
        failure=None,
        summary=summary,
    )


def test_a_supported_citation_passes_and_a_contradicted_one_does_not(tmp_path: Path) -> None:
    support = "c_01M930C2FN26D2KJAKJ0R4D7VM"
    against = "c_01M930C2FN26D2KJAKJ0R4D7VN"
    good = _run_with(
        tmp_path / "good",
        {support: "supported"},
        "The figure rose by 2 percent in 2024. [c_01M930C2FN26D2KJAKJ0R4D7VM]",
    )
    assert good["citations_all_supported"] is True
    assert good["sentences_citing_contradicted"] == 0
    assert good["claims_extracted"] == 1
    assert good["sources_captured"] == 1

    bad = _run_with(
        tmp_path / "bad",
        {against: "contradicted"},
        "The figure rose by 2 percent in 2024. [c_01M930C2FN26D2KJAKJ0R4D7VN]",
    )
    assert bad["citations_all_supported"] is False
    assert bad["sentences_citing_contradicted"] == 1
    assert bad["contradicted"] == 1
