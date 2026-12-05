"""Response blobs and the recorded provider: replay against what actually happened."""

from __future__ import annotations

from pathlib import Path

import pytest

from mas import blobs
from mas.contracts import ModelResponseEvent
from mas.evals.runtime import ScriptedProvider, ScriptedStep, fixture_settings
from mas.providers.recorded import (
    RecordedProvider,
    RecordedResponse,
    ReplayExhausted,
    recorded_from_trace,
)
from mas.supervisor import Supervisor, SupervisorError
from mas.trace import TraceStore

PROMPT_A = [{"role": "user", "content": "question A"}]
PROMPT_B = [{"role": "user", "content": "question B"}]


def test_a_blob_round_trips_and_is_content_addressed(tmp_path: Path) -> None:
    sha = blobs.put(tmp_path, "hello")
    assert len(sha) == 64
    assert blobs.read(tmp_path, sha) == "hello"
    assert blobs.put(tmp_path, "hello") == sha
    assert blobs.count(tmp_path) == 1


def test_a_corrupt_blob_is_refused_not_returned(tmp_path: Path) -> None:
    sha = blobs.put(tmp_path, "hello")
    (tmp_path / "objects" / f"{sha}.txt").write_text("tampered", encoding="utf-8")
    with pytest.raises(blobs.BlobCorruptError):
        blobs.read(tmp_path, sha)
    with pytest.raises(blobs.BlobNotFoundError):
        blobs.read(tmp_path, "f" * 64)


def _run_one_call(settings: object) -> str:
    trace = TraceStore(settings.trace_dir)  # type: ignore[attr-defined]
    try:
        run_id = trace.start_run("eval", "d" * 64)
        provider = ScriptedProvider([ScriptedStep(match="question A", text='{"ok": true}')])
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )  # type: ignore[arg-type]
        supervisor.call(
            "classify",
            PROMPT_A,
            schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        )
        return run_id
    finally:
        trace.close()


def test_a_response_is_stored_once_and_addressed_from_the_event(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    run_id = _run_one_call(settings)
    trace = TraceStore(settings.trace_dir)
    events = [event for event in trace.read(run_id) if isinstance(event, ModelResponseEvent)]
    trace.close()
    assert len(events) == 1
    payload = events[0].payload
    assert payload.text_sha256 is not None
    assert payload.prompt_sha256 is not None
    assert blobs.read(settings.trace_dir, payload.text_sha256) == '{"ok": true}'
    assert (settings.trace_dir / "objects" / f"{payload.text_sha256}.txt").is_file()


def test_recorded_from_trace_rebuilds_the_answers_in_order(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    run_id = _run_one_call(settings)
    trace = TraceStore(settings.trace_dir)
    recorded = recorded_from_trace(trace, run_id)
    trace.close()
    assert len(recorded) == 1
    assert recorded[0].role == "classify"
    assert recorded[0].attempt == 1
    assert recorded[0].text == '{"ok": true}'


def test_the_provider_answers_the_same_prompt_and_refuses_the_others() -> None:
    recorded = [
        RecordedResponse(
            role="classify", attempt=1, prompt_sha256=blobs.messages_digest(PROMPT_A), text="A"
        ),
        RecordedResponse(
            role="classify", attempt=1, prompt_sha256=blobs.messages_digest(PROMPT_B), text="B"
        ),
    ]
    provider = RecordedProvider(recorded)

    first = provider.complete(PROMPT_B, model="m", role="classify", attempt=1)
    second = provider.complete(PROMPT_A, model="m", role="classify", attempt=1)
    assert (first.text, second.text) == ("B", "A")
    assert provider.remaining == 0
    with pytest.raises(ReplayExhausted) as caught:
        provider.complete(PROMPT_A, model="m", role="classify", attempt=1)
    assert caught.value.prompt_sha256 == blobs.messages_digest(PROMPT_A)


def test_a_retried_call_finds_the_answer_that_eventually_worked() -> None:
    recorded = [
        RecordedResponse(
            role="write", attempt=2, prompt_sha256=blobs.messages_digest(PROMPT_A), text="ok"
        ),
    ]
    provider = RecordedProvider(recorded)
    completion = provider.complete(PROMPT_A, model="m", role="write", attempt=1)
    assert completion.text == "ok"


def test_an_unusable_blob_shortens_the_recording_instead_of_inventing_it(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    run_id = _run_one_call(settings)
    trace = TraceStore(settings.trace_dir)
    source = next(path for path in (settings.trace_dir / "objects").glob("*.txt"))
    source.write_text("tampered", encoding="utf-8")
    recorded = recorded_from_trace(trace, run_id)
    trace.close()
    assert recorded == []


def test_the_supervisor_does_not_raise_when_a_blob_cannot_be_written(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    settings.trace_dir.mkdir(parents=True, exist_ok=True)
    # A file where the objects directory belongs makes every blob write fail.
    (settings.trace_dir / "objects").write_text("not a directory", encoding="utf-8")
    trace = TraceStore(settings.trace_dir)
    try:
        run_id = trace.start_run("eval", "d" * 64)
        provider = ScriptedProvider([ScriptedStep(match="question A", text="plain answer")])
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        result = supervisor.call("classify", PROMPT_A)
        assert result.text == "plain answer"
        events = [event for event in trace.read(run_id) if isinstance(event, ModelResponseEvent)]
        assert events[0].payload.text_sha256 is None
    finally:
        trace.close()


def test_a_provider_error_is_not_a_recorded_response(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    trace = TraceStore(settings.trace_dir)
    try:
        run_id = trace.start_run("eval", "d" * 64)
        # Two terminal failures: one per link in the classify chain.
        provider = ScriptedProvider(
            [
                ScriptedStep(match="question A", fail="auth"),
                ScriptedStep(match="question A", fail="auth"),
            ]
        )
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        with pytest.raises(SupervisorError) as caught:
            supervisor.call("classify", PROMPT_A)
        assert caught.value.last_kind == "auth"
        assert recorded_from_trace(trace, run_id) == []
    finally:
        trace.close()
