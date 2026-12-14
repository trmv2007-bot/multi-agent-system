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
import html
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mas.agents.writer import Answer, SentenceRecord
from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.contracts import format_ts, new_claim_id, new_source_id, utc_now
from mas.ledger.models import Claim, ClaimRecord, finalise_verdict
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.runtime import cli
from mas.runtime.contested import ContestedReport, ContraryPlan, Shape, Sides, disclosure
from mas.runtime.engine import RunStore
from mas.runtime.export import ExportError, build_export, document_for
from mas.runtime.saved import SavedAnswerError, save_run, saved_answers, title_from
from mas.runtime.state import DegradedCause, RunState, SourceRef, status_line
from mas.settings import load_settings
from mas.tools.fetch import FetchResult

RUN = "run_01M9SAVED000000000000000A"
OTHER = "run_01M9SAVED000000000000000B"
BUILD = "run_01M9SAVED000000000000000C"

CAPTURE_TEXT: str = (
    "Acme reported revenue of 4.2 billion dollars for the fiscal year 2021. "
    "Its cloud services grew faster than the hardware business."
)
QUOTE: str = "revenue of 4.2 billion dollars for the fiscal year 2021"
SECOND_QUOTE: str = "cloud services grew faster than the hardware business"
SECOND_CLAIM: str = "Acme's cloud business grew faster than its hardware business."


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
    second: bool = False,
) -> tuple[str, str]:
    """A terminal run with one captured source, its claims and an answer.

    Returns ``(sha256, first_claim_id)``. The capture is old on purpose: a prune
    with a short cutoff must be able to name it as a candidate before the
    ledger's protection is what keeps it. With ``second``, a second claim from
    the same capture is cited too, so an export can be checked against more than
    one marker.
    """
    state_dir = workdir / "state"
    ledger_dir = workdir / "ledger"
    sha256 = _capture(ledger_dir, "https://fixture.test/acme", CAPTURE_TEXT, days=days)
    source_id = new_source_id()
    claim_id = new_claim_id()
    pairs = [
        (
            claim_id,
            "Acme reported revenue of 4.2 billion dollars in fiscal 2021.",
            QUOTE,
        )
    ]
    if second:
        pairs.append((new_claim_id(), SECOND_CLAIM, SECOND_QUOTE))
    ledger = LedgerStore(ledger_dir, run_id)
    for item_id, claim_text, quote in pairs:
        claim = Claim(
            claim_id=item_id,
            run_id=run_id,
            source_id=source_id,
            source_sha256=sha256,
            text=claim_text,
            quote=quote,
            quote_offset=CAPTURE_TEXT.index(quote),
            extracted_by="extract-model",
        )
        ledger.add_claim(claim)
        ledger.add_verdict(
            finalise_verdict(
                claim=claim,
                version=1,
                snapshot_text=CAPTURE_TEXT,
                verdict="supported",
                reason="The quote states what the claim says.",
                validator_model="validate-model",
                evidence_quote=quote,
            )
        )
    sentences = [f"Acme reported revenue of 4.2 billion dollars in fiscal 2021. [{pairs[0][0]}]"]
    if second:
        sentences.append(f"Its cloud business grew faster than hardware that year. [{pairs[1][0]}]")
    text = " ".join(sentences)
    answer = Answer(
        text=text,
        cited_claim_ids=[item_id for item_id, _, _ in pairs],
        word_count=len(text.split()),
        sentences=[
            SentenceRecord(
                index=index,
                text_sha256="b" * 64,
                sentence_class="cited",
                markers=[item_id],
            )
            for index, (item_id, _, _) in enumerate(pairs, start=1)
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
                    analysis_claims=len(pairs),
                )
            ],
            "claims": [item_id for item_id, _, _ in pairs],
            "claim_sources": {item_id: source_id for item_id, _, _ in pairs},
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


# ---------------------------------------------------------------------------
# One answer, as one file
# ---------------------------------------------------------------------------


def _state_and_records(workdir: Path, **kwargs: object) -> tuple[RunState, list[ClaimRecord]]:
    """The finished fixture run's state and its ledger, as the export reads them."""
    _answer_run(workdir, **kwargs)  # type: ignore[arg-type]
    with RunStore(workdir / "state") as store:
        state = store.load_state(RUN)
    return state, LedgerStore(workdir / "ledger", RUN).records()


def test_export_carries_every_cited_claims_quote_and_source(runtime_dirs: Path) -> None:
    state, records = _state_and_records(runtime_dirs, second=True)
    sha256 = records[0].claim.source_sha256
    document = build_export(
        state, records, title="Handed to Sam", generated_at="2026-12-14T10:00:00Z"
    )

    assert document.startswith("<!doctype html>")
    assert "<title>Handed to Sam</title>" in document
    # The answer, with each marker numbered by first appearance.
    assert document.count('class="cite"') == 2
    assert 'href="#c1"' in document and 'href="#c2"' in document
    # Every cited claim's text and its exact captured quote.
    for expected in (
        "Acme reported revenue of 4.2 billion dollars in fiscal 2021.",
        SECOND_CLAIM,
        QUOTE,
        SECOND_QUOTE,
    ):
        assert html.escape(expected) in document
    # Each claim's verdict, its reason, and the model that gave it.
    assert "supported" in document
    assert "The quote states what the claim says." in document
    assert "validate-model" in document
    # The source: title, address, capture date and hash, twice (one per claim).
    assert document.count("Acme 2021 annual results") >= 2
    assert document.count("https://fixture.test/acme") >= 2
    assert state.sources[0].fetched_at[:10] in document
    assert document.count(sha256) >= 2


def test_export_is_one_file_with_nothing_to_fetch(runtime_dirs: Path) -> None:
    state, records = _state_and_records(runtime_dirs, second=True)
    document = build_export(state, records)
    lowered = document.lower()
    assert "<script" not in lowered
    assert "<link" not in lowered
    assert " src=" not in lowered
    assert "@import" not in lowered
    assert "url(" not in lowered
    assert "default-src 'none'" in document
    assert "<style>" in document


def test_export_carries_no_key_and_no_local_path(runtime_dirs: Path) -> None:
    state, records = _state_and_records(runtime_dirs)
    document = build_export(state, records)
    assert "C:\\Users" not in document
    assert "C:/Users" not in document
    assert "/home/" not in document
    assert re.search(r"sk-[A-Za-z0-9_-]{8,}", document) is None
    assert "api_key" not in document.lower()
    assert "bearer " not in document.lower()


def test_export_of_a_degraded_run_carries_its_cause(runtime_dirs: Path) -> None:
    state, records = _state_and_records(runtime_dirs, degraded=True)
    document = build_export(state, records)
    assert html.escape(status_line(state)) in document
    assert "degraded" in document
    assert "the search used a second provider" in document
    assert "the first provider was challenged" in document


def test_export_of_a_one_sided_run_carries_its_disclosure(runtime_dirs: Path) -> None:
    state, records = _state_and_records(runtime_dirs)
    report = ContestedReport(
        shape=Shape(contested=True),
        contrary=ContraryPlan(query="acme revenue did not grow"),
        sides=Sides(
            supports=[records[0].claim.claim_id],
            contrary_state="ok",
            contrary_pages=2,
        ),
    )
    sentence = disclosure(report)
    assert "No source questioning this was captured" in sentence
    document = build_export(state.model_copy(update={"contested": report}), records)
    assert html.escape(sentence) in document
    assert "one side only" in document


def test_export_refuses_a_marker_the_ledger_does_not_hold(runtime_dirs: Path) -> None:
    state, records = _state_and_records(runtime_dirs)
    ghost = new_claim_id()
    broken = state.answer.model_copy(update={"text": f"A sentence [{ghost}]."})
    with pytest.raises(ExportError) as caught:
        build_export(state.model_copy(update={"answer": broken}), records)
    assert ghost in str(caught.value)
    assert "refuses" in str(caught.value)


def test_export_does_not_treat_an_appended_line_as_a_citation(runtime_dirs: Path) -> None:
    """A marker in a line code appended is not the writer's citation."""
    state, records = _state_and_records(runtime_dirs)
    ghost = new_claim_id()
    line = f"The run recorded one claim, cited as [{ghost}]."
    answer = state.answer.model_copy(
        update={"text": f"{state.answer.text}\n\n{line}", "appended": [line]}
    )
    document = build_export(state.model_copy(update={"answer": answer}), records)
    assert document.count('class="cite"') == 1
    assert f"[{ghost}]" in document  # shown as a note, not numbered
    assert 'class="aside"' in document


def test_export_refuses_a_run_that_is_still_writing(runtime_dirs: Path) -> None:
    _answer_run(runtime_dirs, status="running")
    with RunStore(runtime_dirs / "state") as store:
        with pytest.raises(ExportError) as caught:
            document_for(store, LedgerStore(runtime_dirs / "ledger", RUN), RUN)
    assert "still running" in str(caught.value)
    assert "once it is finished" in str(caught.value)


def test_export_refuses_a_run_with_no_answer(runtime_dirs: Path) -> None:
    _answer_run(runtime_dirs, BUILD, mode="build")
    with RunStore(runtime_dirs / "state") as store:
        with pytest.raises(ExportError) as caught:
            document_for(store, LedgerStore(runtime_dirs / "ledger", BUILD), BUILD)
    assert "has no answer to export" in str(caught.value)


def test_export_command_writes_the_file_and_names_its_size(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _answer_run(runtime_dirs, second=True)
    out = runtime_dirs / "answer.html"
    assert cli.main(["export", RUN, "--out", str(out), "--title", "For Sam"]) == 0
    printed = capsys.readouterr().out
    assert "wrote" in printed
    assert "answer.html" in printed
    document = out.read_text(encoding="utf-8")
    assert QUOTE in document and SECOND_QUOTE in document
    assert "<title>For Sam</title>" in document
    assert "C:\\Users" not in document


def test_export_of_an_unknown_run_refuses_in_one_sentence(
    runtime_dirs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["export", "run_missing", "--out", str(runtime_dirs / "x.html")]) == 1
    out = capsys.readouterr().out
    assert "no run run_missing" in out
    assert "to export" in out
    assert not (runtime_dirs / "x.html").exists()


# ---------------------------------------------------------------------------
# The same three through the HTTP API the dashboard uses
# ---------------------------------------------------------------------------


@contextmanager
def api_client(workdir: Path) -> Iterator[TestClient]:
    settings = load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
        },
    )
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    with TestClient(app) as client:
        yield client


def test_api_saves_lists_exports_and_forgets(runtime_dirs: Path) -> None:
    _answer_run(runtime_dirs, second=True)
    with api_client(runtime_dirs) as client:
        assert client.get("/saved").json()["count"] == 0

        saved = client.post(f"/runs/{RUN}/save", json={"title": "Handed to Sam"})
        assert saved.status_code == 200, saved.text
        assert saved.json()["saved"] is True
        assert saved.json()["title"] == "Handed to Sam"

        listing = client.get("/saved").json()
        assert listing["count"] == 1
        row = listing["saved"][0]
        assert row["run_id"] == RUN
        assert row["saved_title"] == "Handed to Sam"
        assert row["question"].startswith("How did Acme")

        assert client.get(f"/runs/{RUN}").json()["summary"]["saved"] is True

        exported = client.get(f"/runs/{RUN}/export.html")
        assert exported.status_code == 200
        assert exported.headers["content-type"].startswith("text/html")
        assert "attachment" in exported.headers["content-disposition"]
        assert "default-src 'none'" in exported.headers["content-security-policy"]
        body = exported.text
        assert QUOTE in body and SECOND_QUOTE in body
        assert "Acme 2021 annual results" in body
        assert "<script" not in body.lower()

        forgotten = client.delete(f"/runs/{RUN}/save")
        assert forgotten.status_code == 200
        assert forgotten.json()["saved"] is False
        assert client.get("/saved").json()["count"] == 0

        # No body at all is a save with the question as its name, which is what
        # a one-line curl does.
        bare = client.post(f"/runs/{RUN}/save")
        assert bare.status_code == 200
        assert bare.json()["title"].startswith("How did Acme")


def test_api_refuses_what_it_cannot_save_or_export(runtime_dirs: Path) -> None:
    # A build has no answer: the save and the export each refuse in one sentence.
    # (A synthetic "running" row is not used here: the API's own start-up sweep
    # marks a stale live row interrupted, which is the honest repair, not a save.)
    _answer_run(runtime_dirs, BUILD, mode="build")
    with api_client(runtime_dirs) as client:
        response = client.post(f"/runs/{BUILD}/save", json={"title": "A page"})
        assert response.status_code == 422
        body = response.json()["error"]
        assert body["kind"] == "invalid_request"
        assert "only a research answer can be saved" in body["message"]
        refused = client.get(f"/runs/{BUILD}/export.html")
        assert refused.status_code == 422
        assert "has no answer to export" in refused.json()["error"]["message"]


def test_api_says_not_found_for_an_unknown_run(runtime_dirs: Path) -> None:
    with api_client(runtime_dirs) as client:
        assert client.post("/runs/run_missing/save", json={}).status_code == 404
        assert client.delete("/runs/run_missing/save").status_code == 404
        assert client.get("/runs/run_missing/export.html").status_code == 404
