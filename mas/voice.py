"""Optional local voice: speech to text, and text to a WAV.

Both halves are optional extras and neither is a core dependency:

* speech-to-text uses ``faster-whisper`` (Whisper on CTranslate2, CPU or CUDA),
  loaded once and reused, so no audio leaves this machine;
* speech uses ``pyttsx3``, whose Windows driver is SAPI (the voice Windows
  already ships).

The imports are guarded inside the functions that need them, and every failure
is a :class:`VoiceUnavailable` with a ``kind`` in ``stt``, ``tts`` or ``input``.
The API turns that into a 501 with a message naming the extra; it never fails to
start because a voice dependency is missing.

This is a port of the old ``src/voice.py``'s behaviour (clean transcripts,
Whisper noise tags dropped, one cached model, a CUDA-to-CPU fallback) without
its coupling to the v1 settings module or its log file.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import re
import sysconfig
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from mas.settings import Settings, load_settings

ENGINE: Final = "faster-whisper (local)"
TTS_ENGINE: Final = "pyttsx3 (SAPI)"
NOISE_TAG: Final = re.compile(r"\[[^\]]*\]|\([^)]*\)")

Importer = Callable[[str], Any]


class VoiceUnavailable(RuntimeError):
    """Speech could not run here: the extra is missing, or the input is unusable."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message


def _import(name: str) -> Any:
    return importlib.import_module(name)


def stt_available(*, importer: Importer | None = None) -> bool:
    """Whether local speech-to-text can run here."""
    try:
        (importer or _import)("faster_whisper")
    except Exception:
        return False
    return True


def tts_available(*, importer: Importer | None = None) -> bool:
    """Whether local speech synthesis can run here."""
    try:
        (importer or _import)("pyttsx3")
    except Exception:
        return False
    return True


def clean_transcript(text: str) -> str:
    """Strip the noise tags Whisper invents, and drop a clip with no words."""
    stripped = NOISE_TAG.sub(" ", str(text or ""))
    collapsed = " ".join(stripped.split())
    return collapsed if len(collapsed) > 1 else ""


def _prepare_cuda() -> bool:
    """Let CTranslate2 find CUDA libraries installed by pip (Windows loader path)."""
    try:
        site = sysconfig.get_paths()["purelib"]
    except Exception:
        return False
    directories: list[str] = []
    for package in ("cublas", "cudnn"):
        candidate = Path(site) / "nvidia" / package / "bin"
        if candidate.is_dir():
            directories.append(str(candidate))
    if not directories:
        return False
    os.environ["PATH"] = os.pathsep.join(directories) + os.pathsep + os.environ.get("PATH", "")
    for directory in directories:
        try:
            os.add_dll_directory(directory)
        except Exception:
            continue
    return True


def _cuda_devices() -> int:
    try:
        import ctranslate2

        return int(ctranslate2.get_cuda_device_count())
    except Exception:
        return 0


def _choose_device(settings: Settings) -> tuple[str, str]:
    wanted = (settings.voice.device or "auto").lower()
    if wanted == "auto":
        _prepare_cuda()
        wanted = "cuda" if _cuda_devices() > 0 else "cpu"
    compute = settings.voice.compute or ("float16" if wanted == "cuda" else "int8")
    if compute == "auto":
        compute = "float16" if wanted == "cuda" else "int8"
    return wanted, compute


_model_cache: dict[str, Any] = {"model": None, "name": "", "device": ""}


def _load_model(settings: Settings, *, importer: Importer | None = None) -> Any:
    name = settings.voice.whisper_model
    if _model_cache["model"] is not None and _model_cache["name"] == name:
        return _model_cache["model"]
    try:
        module = (importer or _import)("faster_whisper")
    except Exception as error:
        raise VoiceUnavailable(
            "stt",
            "speech-to-text needs the optional voice extra: "
            'pip install -e ".[voice]" (faster-whisper is not installed)',
        ) from error
    model_class = getattr(module, "WhisperModel")
    device, compute = _choose_device(settings)
    try:
        model = model_class(name, device=device, compute_type=compute)
    except Exception as first:
        if device != "cuda":
            raise VoiceUnavailable("stt", f"cannot load the {name} model: {first}") from first
        device, compute = "cpu", "int8"
        try:
            model = model_class(name, device=device, compute_type=compute)
        except Exception as error:
            raise VoiceUnavailable("stt", f"cannot load the {name} model: {error}") from error
    _model_cache.update(model=model, name=name, device=device)
    return model


def forget_model() -> None:
    """Drop the loaded model so the next call picks up a new setting."""
    _model_cache.update(model=None, name="", device="")


def _transcribe_file(path: str, settings: Settings, *, importer: Importer | None) -> str:
    model = _load_model(settings, importer=importer)
    language = settings.voice.language or None
    try:
        segments, _info = model.transcribe(
            path,
            language=language,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        # ``segments`` is lazy: the decoder runs while it is consumed, so the
        # join belongs inside the guard as much as the call does.
        return clean_transcript(" ".join(str(segment.text).strip() for segment in segments))
    except VoiceUnavailable:
        raise
    except Exception as error:
        # An undecodable upload used to escape as a decoder exception and reach
        # the API as a bare 500. It is an input problem, and it says so.
        raise VoiceUnavailable(
            "input",
            f"the clip could not be decoded as audio ({type(error).__name__})",
        ) from error


async def transcribe(
    audio: bytes,
    filename: str = "speech.webm",
    *,
    settings: Settings | None = None,
    importer: Importer | None = None,
) -> str:
    """Turn recorded audio into text, on this machine."""
    resolved = settings or load_settings()
    if not audio:
        raise VoiceUnavailable("input", "no audio received")
    if len(audio) > resolved.voice.max_audio_bytes:
        raise VoiceUnavailable(
            "input",
            f"audio is too large ({len(audio)} bytes; the cap is {resolved.voice.max_audio_bytes})",
        )
    suffix = Path(filename).suffix or ".webm"
    handle, path = tempfile.mkstemp(suffix=suffix)
    os.close(handle)
    try:
        Path(path).write_bytes(audio)
        text = await asyncio.to_thread(_transcribe_file, path, resolved, importer=importer)
    finally:
        try:
            Path(path).unlink()
        except OSError:
            pass
    if not text:
        raise VoiceUnavailable(
            "input", "nothing was understood in that clip — try again closer to the mic"
        )
    return text


def synthesize(
    text: str,
    *,
    settings: Settings | None = None,
    importer: Importer | None = None,
) -> bytes:
    """Turn text into WAV bytes with the local SAPI voice."""
    resolved = settings or load_settings()
    spoken = str(text or "").strip()
    if not spoken:
        raise VoiceUnavailable("input", "no text received")
    if len(spoken) > resolved.voice.max_speak_chars:
        raise VoiceUnavailable(
            "input",
            f"text is too long ({len(spoken)} chars; the cap is {resolved.voice.max_speak_chars})",
        )
    try:
        engine_module = (importer or _import)("pyttsx3")
    except Exception as error:
        raise VoiceUnavailable(
            "tts",
            'speech needs the optional voice extra: pip install -e ".[voice]" '
            "(pyttsx3 is not installed)",
        ) from error
    handle, path = tempfile.mkstemp(suffix=".wav")
    os.close(handle)
    try:
        engine = engine_module.init()
        engine.save_to_file(spoken, path)
        engine.runAndWait()
        data = Path(path).read_bytes()
    except VoiceUnavailable:
        raise
    except Exception as error:
        raise VoiceUnavailable("tts", f"cannot synthesize speech: {error}") from error
    finally:
        try:
            Path(path).unlink()
        except OSError:
            pass
    if not data.startswith(b"RIFF"):
        raise VoiceUnavailable("tts", "the speech engine did not produce a WAV file")
    return data


def voice_status(settings: Settings | None = None) -> dict[str, Any]:
    """What a settings sheet or a health check needs to know about voice."""
    resolved = settings or load_settings()
    device, compute = _choose_device(resolved)
    return {
        "stt_available": stt_available(),
        "tts_available": tts_available(),
        "stt_engine": ENGINE,
        "tts_engine": TTS_ENGINE,
        "model": resolved.voice.whisper_model,
        "language": resolved.voice.language or "auto",
        "device": device,
        "compute": compute,
    }


__all__ = [
    "ENGINE",
    "TTS_ENGINE",
    "VoiceUnavailable",
    "clean_transcript",
    "forget_model",
    "stt_available",
    "synthesize",
    "transcribe",
    "tts_available",
    "voice_status",
]
