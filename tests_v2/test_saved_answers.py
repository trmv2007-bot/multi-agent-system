"""Saved answers: naming one, listing it, and protecting the evidence it cites.

Three promises are measured here, each on a real ledger directory in a temporary
folder, with no model and no network:

* a finished answer can be named, and the name is still there when the process
  that gave it is gone (a new store, a new CLI call);
* ``mas cache prune`` never deletes a capture a claim cites, so saving an old
  answer keeps its evidence alive even when the capture is older than the cutoff
  — and the protection is the ledger's, not the saved flag's, which is why
  un-saving cannot expose it;
* the save refuses what it cannot name: an unknown run, a run still writing, a
  build.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

import pytest

from mas.agents.writer import Answer, SentenceRecord
from mas.contracts import format_ts, new_claim_id, new_source_id, utc_now
from mas.ledger.models import Claim, finalise_verdict
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.runtime import cli
from mas.runtime.engine import RunStore
from mas.runtime.saved import SavedAnswerError, save_run, saved_answers, title_from
from mas.runtime.state import DegradedCause, RunState, SourceRef
from mas.tools.fetch import FetchResult

RUN = "run_01M9SAVED000000000000000A"
OTHER = "run_01M9SAVED000000000000000B"
BUILD = "run_01M9SAVED000000000000000C"

CAPTURE_TEXT: str = (
    "Acme reported revenue of 4.2 billion dollars for the fiscal year 2021. "
    "Its cloud services grew faster than the hardware business."
)
QUOTE: str = "revenue of 4.2 billion dollars for the fiscal year 2021"


@pytest.fixture
def runtime_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("MAS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MAS_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setenv("MAS_LEDGER_DIR", str(tmp_path / "ledger"))
    return tmp_path


def _capture(ledger_dir: Path, url: str, text: str, *, days: int) -> str:
    """One capture through the real store, aged, and its address."""
    body = text.encode("utf-8")
    result = FetchResult(
        url=url,
        final_url=url,
        status=200,
        content_type="text/plain",
        fetched_at=utc_now() - timedelta(days=days),
        body_sha256=hashlib.sha256(body).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=True,
    )
    return SnapshotStore(ledger_dir).put(result).sha256


def _answer_run(  # noqa: PLR0913 - the fixture's knobs, one per fact it sets
    workdir: Path,
    run_id: str = RUN,
    *,
    question: str = "How did Acme's cloud business perform in 2021?",
    status: str = "succeeded",
    mode: str = "research",
    days: int = 40,
    degraded: bool = False,
) -> tuple[str, str]:
    """A terminal run with one captured source, one cited claim and an answer.

    Returns ``(sha256, claim_id)``. The capture is old on purpose: a prune with a
    short cutoff must be able to name it as a candidate before the ledger's
    protection is what keeps it.
    """
    state_dir = workdir / "state"
    ledger_dir = workdir / "ledger"
    sha256 = _capture(ledger_dir, "https://fixture.test/acme", CAPTURE_TEXT, days=days)
    source_id = new_source_id()
    claim_id = new_claim_id()
    claim = Claim(
        claim_id=claim_id,
        run_id=run_id,
        source_id=source_id,
        source_sha256=sha256,
        text="Acme reported revenue of 4.2 billion dollars in fiscal 2021.",
        quote=QUOTE,
        quote_offset=CAPTURE_TEXT.index(QUOTE),
        extracted_by="extract-model",
    )
    ledger = LedgerStore(ledger_dir, run_id)
    ledger.add_claim(claim)
    ledger.add_verdict(
        finalise_verdict(
            claim=claim,
            version=1,
            snapshot_text=CAPTURE_TEXT,
            verdict="supported",
            reason="The quote states what the claim says.",
            validator_model="validate-model",
            evidence_quote=QUOTE,
        )
    )
    text = (
        "Acme reported revenue of 4.2 billion dollars in fiscal 2021. "
        f"[{claim_id}]"
    )
    answer = Answer(
        text=text,
        cited_claim_ids=[claim_id],
        word_count=len(text.split()),
        sentences=[
            SentenceRecord(
                index=1, text_sha256="b" * 64, sentence_class="cited", markers=[claim_id]
            )
        ],
    )
    state = RunState.new(question, mode=mode, run_id=run_id).model_copy(
        update={
            "status": status,
            "phase": "finish",
            "answer": answer if mode == "research" else None,
            "sources": [
                SourceRef(
                    source_id=source_id,
                    url="https://fixture.test/acme",
                    final_url="https://fixture.test/acme",
                    title="Acme 2021 annual results",
                    sha256=sha256,
                    status=200,
                    chars=len(CAPTURE_TEXT),
                    fetched_at=format_ts(utc_now() - timedelta(days=days)),
                    analysis="analysed",
                    analysis_claims=1,
                )
            ],
            "claims": [claim_id],
            "claim_sources": {claim_id: source_id},
            "degraded": degraded,
            "degraded_causes": (
                [
                    DegradedCause(
                        code="search_rotated",
                        label="the search used a second provider",
                        detail="the first provider was challenged",
                    )
                ]
                if degraded
                else []
            ),
        }
    )
    with RunStore(state_dir) as store:
        store.create_run(state)
        store.save_state(state)
    return sha256, claim_id


# ---------------------------------------------------------------------------
# Naming an answer, and finding it again
# ---------------------------------------------------------------------------


def test_save_then_list_after_a_restart(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The name outlives the process that gave it: save in one call, list in the next."""
    _answer_run(runtime_dirs)
    saved_at = format_ts(utc_now())[:10]

    assert cli.main(["save", RUN, "--title", "Acme's cloud growth"]) == 0
    out = capsys.readouterr().out
    assert "saved " + RUN in out
    assert "Acme's cloud growth" in out

    # A second CLI call opens the run index afresh, as a restart would.
    assert cli.main(["saved"]) == 0
    out = capsys.readouterr().out
    assert "Acme's cloud growth" in out
    assert RUN in out
    assert "succeeded" in out
    assert saved_at in out
    assert "12" in out  # the answer's word count, read from the run

    with RunStore(runtime_dirs / "state") as store:
        rows = saved_answers(store)
    assert [row.run_id for row in rows] == [RUN]
    assert rows[0].title == "Acme's cloud growth"
    assert rows[0].saved_at.startswith(saved_at)


def test_saved_lists_newest_first_and_marks_a_degraded_answer(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _answer_run(runtime_dirs, OTHER, question="What did Acme say about revenue?", degraded=True)
    _answer_run(runtime_dirs)
    # Saved a moment apart, so "newest first" is a fact about the store rather
    # than about which run id sorts first.
    with RunStore(runtime_dirs / "state") as store:
        save_run(store, OTHER, title="The degraded one")
    with RunStore(runtime_dirs / "state") as store:
        save_run(store, RUN, title="The plain one")
    assert cli.main(["saved"]) == 0
    out = capsys.readouterr().out
    assert out.index("The plain one") < out.index("The degraded one")
    assert "succeeded (degraded)" in out


def test_save_uses_the_question_when_no_title_is_given(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _answer_run(runtime_dirs)
    assert cli.main(["save", RUN]) == 0
    out = capsys.readouterr().out
    assert "How did Acme" in out
    with RunStore(runtime_dirs / "state") as store:
        assert saved_answers(store)[0].title == "How did Acme's cloud business perform in 2021?"


def test_resaving_renames_without_moving_the_saved_date(runtime_dirs: Path) -> None:
    _answer_run(runtime_dirs)
    with RunStore(runtime_dirs / "state") as store:
        first = save_run(store, RUN, title="First name")
    with RunStore(runtime_dirs / "state") as store:
        again = save_run(store, RUN, title="Second name")
        rows = saved_answers(store)
    assert again.title == "Second name"
    assert again.saved_at == first.saved_at
    assert [row.title for row in rows] == ["Second name"]


def test_save_refuses_a_run_that_is_still_writing(runtime_dirs: Path) -> None:
    _answer_run(runtime_dirs, status="running")
    with RunStore(runtime_dirs / "state") as store, pytest.raises(SavedAnswerError) as caught:
        save_run(store, RUN, title="Too early")
    assert "still running" in str(caught.value)
    assert "once it is finished" in str(caught.value)


def test_save_refuses_an_unknown_run(runtime_dirs: Path) -> None:
    with RunStore(runtime_dirs / "state") as store, pytest.raises(SavedAnswerError) as caught:
        save_run(store, "run_missing", title="Nothing to name")
    assert "no run run_missing" in str(caught.value)


def test_save_refuses_a_build(runtime_dirs: Path) -> None:
    _answer_run(runtime_dirs, BUILD, mode="build")
    with RunStore(runtime_dirs / "state") as store, pytest.raises(SavedAnswerError) as caught:
        save_run(store, BUILD, title="A page, not an answer")
    assert "only a research answer can be saved" in str(caught.value)


def test_save_never_touches_the_run_or_its_ledger(runtime_dirs: Path) -> None:
    _answer_run(runtime_dirs)
    ledger_path = runtime_dirs / "ledger" / "runs" / RUN / "ledger.jsonl"
    before = ledger_path.read_bytes()
    with RunStore(runtime_dirs / "state") as store:
        state_before = store.load_state(RUN).model_dump_json()
        save_run(store, RUN, title="A name only")
    with RunStore(runtime_dirs / "state") as store:
        state_after = store.load_state(RUN).model_dump_json()
    assert ledger_path.read_bytes() == before
    assert state_after == state_before


def test_title_from_cuts_at_a_word_boundary() -> None:
    long = "Why did the committee decide to raise the federal funds rate by a quarter point in December"
    title = title_from(long, limit=40)
    assert len(title) <= 41
    assert title.endswith("…")
    assert " " not in title[-2:]
    assert title_from("  a   short question ") == "a short question"


# ---------------------------------------------------------------------------
# The prune may not delete what a saved answer cites
# ---------------------------------------------------------------------------


def test_prune_protects_a_saved_runs_cited_capture_and_drops_an_uncited_one(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The saved run's old capture survives; the unsaved run's uncited one does not.

    Both captures are forty days old, so the cutoff selects both before the
    ledger is consulted; what keeps the cited one is the claim, and that is the
    rule the phase relies on instead of a second protection keyed on "saved".
    """
    cited_sha, _ = _answer_run(runtime_dirs)
    uncited_sha = _capture(
        runtime_dirs / "ledger", "https://fixture.test/unused", "a page no claim came from", days=40
    )
    with RunStore(runtime_dirs / "state") as store:
        save_run(store, RUN, title="Saved, and its evidence")
    ledger_path = runtime_dirs / "ledger" / "runs" / RUN / "ledger.jsonl"
    ledger_before = ledger_path.read_bytes()
    objects = SnapshotStore(runtime_dirs / "ledger")

    assert cli.main(["cache", "prune", "--older-than", "1", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "kept 1 object(s) a claim in a ledger cites" in out
    assert "deleted 1 object(s)" in out

    assert objects.text_path(cited_sha).is_file(), "a saved answer's cited capture survived"
    assert not objects.text_path(uncited_sha).exists(), "an uncited capture was pruned"
    assert ledger_path.read_bytes() == ledger_before
    with RunStore(runtime_dirs / "state") as store:
        assert saved_answers(store)[0].title == "Saved, and its evidence"


def test_unsaving_does_not_expose_the_evidence(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Protection belongs to the ledger, not the flag: a plain run's capture survives too."""
    cited_sha, _ = _answer_run(runtime_dirs)
    with RunStore(runtime_dirs / "state") as store:
        save_run(store, RUN, title="Named, then forgotten")
        assert store.clear_saved(RUN) is True
    assert cli.main(["cache", "prune", "--older-than", "1", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "kept 1 object(s) a claim in a ledger cites" in out
    assert SnapshotStore(runtime_dirs / "ledger").text_path(cited_sha).is_file()


def test_prune_dry_run_names_the_saved_answer_as_kept(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cited_sha, _ = _answer_run(runtime_dirs)
    with RunStore(runtime_dirs / "state") as store:
        save_run(store, RUN, title="Dry run")
    assert cli.main(["cache", "prune", "--older-than", "1"]) == 0
    out = capsys.readouterr().out
    assert "would delete 0 object(s)" in out
    assert "kept 1 object(s) a claim in a ledger cites" in out
    assert SnapshotStore(runtime_dirs / "ledger").text_path(cited_sha).is_file()
