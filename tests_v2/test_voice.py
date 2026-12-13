"""Voice: the optional extra, the guarded import, and the WAV it returns.

The real ``faster-whisper`` is installed on this PC, but these tests never load
a model: the importer is injected, so what is proven is the module's own
behaviour (clean transcripts, the cached model, the typed failure, a WAV that is
really written) rather than a 100 MB download's.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from mas.settings import load_settings
from mas.voice import (
    VoiceUnavailable,
    clean_transcript,
    forget_model,
    stt_available,
    synthesize,
    transcribe,
    tts_available,
)


def default_settings() -> Any:
    return load_settings(
        env_file=None,
        environ={"MAS_VOICE__WHISPER_MODEL": "tiny-test"},
    )


def small_settings() -> Any:
    return load_settings(
        env_file=None,
        environ={"MAS_VOICE__MAX_AUDIO_BYTES": "10", "MAS_VOICE__WHISPER_MODEL": "tiny-test"},
    )


class FakeModel:
    constructed: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, name: str, *, device: str, compute_type: str) -> None:
        FakeModel.constructed.append({"name": name, "device": device, "compute": compute_type})

    def transcribe(self, path: str, **kwargs: Any) -> tuple[list[Any], Any]:
        assert Path(path).is_file(), "the audio file must exist while the model reads it"
        assert Path(path).suffix == ".webm"
        assert kwargs["vad_filter"] is True
        return (
            [SimpleNamespace(text=" [noise] Hello "), SimpleNamespace(text=" world ")],
            {"language": "en"},
        )


def whisper_module() -> Any:
    return SimpleNamespace(WhisperModel=FakeModel)


def importer_for(name: str) -> Any:
    assert name == "faster_whisper"
    return whisper_module()


def test_transcribe_cleans_the_whisper_noise_tags() -> None:
    forget_model()
    FakeModel.constructed.clear()
    text = asyncio.run(
        transcribe(
            b"audio-bytes", "speech.webm", settings=default_settings(), importer=importer_for
        )
    )
    assert text == "Hello world"
    assert [item["name"] for item in FakeModel.constructed] == ["tiny-test"]
    assert FakeModel.constructed[0]["device"] in {"cpu", "cuda"}


def test_the_model_is_loaded_once() -> None:
    forget_model()
    FakeModel.constructed.clear()
    settings = default_settings()
    asyncio.run(transcribe(b"one", "a.webm", settings=settings, importer=importer_for))
    asyncio.run(transcribe(b"two", "b.webm", settings=settings, importer=importer_for))
    assert len(FakeModel.constructed) == 1


def test_no_audio_and_oversized_audio_are_input_failures() -> None:
    with pytest.raises(VoiceUnavailable) as empty:
        asyncio.run(transcribe(b"", "a.webm", settings=small_settings(), importer=importer_for))
    assert empty.value.kind == "input"
    with pytest.raises(VoiceUnavailable) as large:
        asyncio.run(
            transcribe(b"x" * 11, "a.webm", settings=small_settings(), importer=importer_for)
        )
    assert large.value.kind == "input"
    assert "cap is 10" in large.value.message


def test_a_missing_whisper_is_a_typed_stt_failure() -> None:
    forget_model()

    def missing(name: str) -> Any:
        raise ImportError(name)

    with pytest.raises(VoiceUnavailable) as caught:
        asyncio.run(transcribe(b"audio", "a.webm", settings=small_settings(), importer=missing))
    assert caught.value.kind == "stt"
    assert "voice" in caught.value.message.lower()


def test_an_undecodable_clip_is_a_typed_input_failure() -> None:
    """The decoder's own exception must not escape as an opaque server error.

    faster-whisper decodes through PyAV, which raises ``InvalidDataError`` for a
    file that is not audio. That used to reach the API as a bare 500. It is the
    upload's problem, and the message says what happened.
    """
    forget_model()

    class RefusingModel(FakeModel):
        def transcribe(self, path: str, **kwargs: Any) -> tuple[list[Any], Any]:
            raise RuntimeError("Invalid data found when processing input")

    module = SimpleNamespace(WhisperModel=RefusingModel)

    def importer(name: str) -> Any:
        return module

    with pytest.raises(VoiceUnavailable) as caught:
        asyncio.run(
            transcribe(b"not audio", "a.webm", settings=small_settings(), importer=importer)
        )
    assert caught.value.kind == "input"
    assert "decode" in caught.value.message.lower()
    assert "RuntimeError" in caught.value.message


def test_a_decoder_that_fails_while_iterating_is_typed_too() -> None:
    """``transcribe`` returns a lazy generator: the join must be inside the guard."""
    forget_model()

    class LazyModel(FakeModel):
        def transcribe(self, path: str, **kwargs: Any) -> tuple[Any, Any]:
            def segments() -> Any:
                raise ValueError("invalid container")

            return segments(), {"language": "en"}

    module = SimpleNamespace(WhisperModel=LazyModel)

    def importer(name: str) -> Any:
        return module

    with pytest.raises(VoiceUnavailable) as caught:
        asyncio.run(
            transcribe(b"not audio", "a.webm", settings=small_settings(), importer=importer)
        )
    assert caught.value.kind == "input"
    assert "decode" in caught.value.message.lower()


def test_speak_writes_a_real_wav(tmp_path: Path) -> None:
    class Engine:
        def save_to_file(self, text: str, path: str) -> None:
            assert text == "hello there"
            Path(path).write_bytes(b"RIFF" + b"\x00" * 32 + b"WAVEfmt ")

        def runAndWait(self) -> None:
            return None

    module = SimpleNamespace(init=Engine)

    def importer(name: str) -> Any:
        assert name == "pyttsx3"
        return module

    data = synthesize("hello there", settings=small_settings(), importer=importer)
    assert data.startswith(b"RIFF")
    assert b"WAVE" in data


def test_a_missing_tts_is_a_typed_tts_failure() -> None:
    def missing(name: str) -> Any:
        raise ImportError(name)

    with pytest.raises(VoiceUnavailable) as caught:
        synthesize("hello", settings=small_settings(), importer=missing)
    assert caught.value.kind == "tts"

    with pytest.raises(VoiceUnavailable) as empty:
        synthesize("   ", settings=small_settings(), importer=missing)
    assert empty.value.kind == "input"


def test_availability_is_a_guarded_probe() -> None:
    assert stt_available(importer=lambda name: object()) is True
    assert tts_available(importer=lambda name: object()) is True

    def missing(name: str) -> Any:
        raise ImportError(name)

    assert stt_available(importer=missing) is False
    assert tts_available(importer=missing) is False


def test_clean_transcript_drops_tags_and_silence() -> None:
    assert clean_transcript("[BLANK_AUDIO] (applause)  hello   there ") == "hello there"
    assert clean_transcript("[BLANK_AUDIO]") == ""
    assert clean_transcript(" a ") == ""
