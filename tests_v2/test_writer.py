"""The writer: markers resolve or are stripped, sentences are counted, the cap holds."""

from __future__ import annotations

from pathlib import Path

from mas.agents.writer import (
    Answer,
    WriterSource,
    finalise_answer,
    write_answer,
    writer_prompt,
)
from mas.contracts import derived_claim_id
from mas.ledger.models import Claim

SUPPORTED_ID = derived_claim_id("s_01M90RM4WMNRYCF223PDCRZDKG", "Acme grew 12% in 2021.")
OTHER_ID = derived_claim_id("s_01M90RM4WMNRYCF223PDCRZDKG", "Acme shrank in 2021.")


def _claim(claim_id: str, text: str = "Acme grew 12% in 2021.") -> Claim:
    return Claim(
        claim_id=claim_id,
        run_id="run_01M90RM4WMNRYCF223PDCRZDKG",
        source_id="s_01M90RM4WMNRYCF223PDCRZDKG",
        source_sha256="a" * 64,
        text=text,
        quote="revenue rose 12 percent",
        quote_offset=0,
        extracted_by="test",
    )


def test_a_marker_for_a_supported_claim_survives() -> None:
    answer = finalise_answer(f"Acme grew 12% in 2021. [{SUPPORTED_ID}]", [_claim(SUPPORTED_ID)])
    assert answer.cited_claim_ids == [SUPPORTED_ID]
    assert answer.stripped_citations == 0
    assert answer.uncited_sentences == 0
    assert f"[{SUPPORTED_ID}]" in answer.text


def test_a_marker_for_an_unsupported_claim_is_stripped_and_counted() -> None:
    draft = f"Acme grew 12% in 2021. [{SUPPORTED_ID}] Acme also shrank. [{OTHER_ID}]"
    answer = finalise_answer(draft, [_claim(SUPPORTED_ID)])
    assert answer.stripped_citations == 1
    assert OTHER_ID not in answer.text
    assert answer.cited_claim_ids == [SUPPORTED_ID]


def test_uncited_sentences_are_counted_not_deleted() -> None:
    draft = f"Acme grew 12% in 2021. [{SUPPORTED_ID}] The figure is annual. Both sources agree."
    answer = finalise_answer(draft, [_claim(SUPPORTED_ID)])
    assert answer.uncited_sentences == 2
    assert "The figure is annual." in answer.text


def test_a_marker_after_the_punctuation_belongs_to_its_sentence() -> None:
    answer = finalise_answer(
        f"Acme grew 12% in 2021 [{SUPPORTED_ID}]. Next sentence.", [_claim(SUPPORTED_ID)]
    )
    assert answer.uncited_sentences == 1


def test_the_word_cap_trims_whole_sentences_never_mid_sentence() -> None:
    sentence = "Acme grew twelve percent in the fiscal year we are discussing here."
    draft = " ".join(f"{sentence} [{SUPPORTED_ID}]" for _ in range(5))
    answer = finalise_answer(draft, [_claim(SUPPORTED_ID)], max_words=15)
    assert answer.word_count <= max(len(sentence.split()) + 3, 15)
    assert answer.text.endswith(f"[{SUPPORTED_ID}]")
    # Never a partial sentence: every kept sentence ends with its marker.
    assert answer.text.count(f"[{SUPPORTED_ID}]") == len(
        [part for part in answer.text.split(f"[{SUPPORTED_ID}]") if part.strip()]
    )


def test_the_first_sentence_is_kept_even_when_it_exceeds_the_cap() -> None:
    long_sentence = " ".join(["word"] * 30)
    answer = finalise_answer(
        f"{long_sentence}. [{SUPPORTED_ID}] Short one.", [_claim(SUPPORTED_ID)], max_words=5
    )
    assert long_sentence in answer.text
    assert "Short one." not in answer.text


def test_an_empty_draft_reports_a_reason_not_an_answer() -> None:
    answer = finalise_answer("   ", [_claim(SUPPORTED_ID)])
    assert answer.text == ""
    assert answer.reason is not None
    assert answer.word_count == 0


def test_no_supported_claims_is_an_empty_answer_without_a_model_call() -> None:
    class _Exploding:
        def call(self, *args: object, **kwargs: object) -> object:
            raise AssertionError("the writer must not be called with no claims")

    from mas.agents.context import AgentContext
    from mas.settings import load_settings

    ctx = AgentContext(supervisor=_Exploding(), settings=load_settings(env_file=None, environ={}))  # type: ignore[arg-type]
    answer = write_answer(ctx, "q", [], [WriterSource(source_id="s_x", url="https://x.test")])
    assert answer.text == ""
    assert answer.reason is not None
    assert "no evidence" in answer.reason


def test_the_prompt_offers_every_supported_claim_with_its_id_and_url() -> None:
    claim = _claim(SUPPORTED_ID)
    system, user = writer_prompt(
        "How did Acme grow?",
        [claim],
        [WriterSource(source_id=claim.source_id, url="https://acme.test/report")],
        max_words=120,
    )
    assert str(SUPPORTED_ID) in user
    assert "https://acme.test/report" in user
    assert "How did Acme grow?" in user
    assert "120 words" in system
    assert "must end with one or more citation markers" in system


def test_the_answer_is_what_the_state_stores(tmp_path: Path) -> None:
    from mas.runtime.state import RunState as State

    state = State.new("q", run_id="run_01M90RM4WMNRYCF223PDCRZDKG")
    state.answer = Answer(text="x", word_count=1)
    restored = State.model_validate_json(state.model_dump_json())
    assert restored.answer == state.answer
