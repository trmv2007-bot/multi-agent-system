"""Content-addressed text blobs under a run's trace directory.

The trace is a log of what happened; it is not a place for a model's full
answer. A ``model.response`` event carries the counters, the latency and the
model, and now also the SHA-256 of the response text, which is stored once at
``<trace_dir>/objects/<sha256>.txt``. Replay reads the text by that address.

Two properties matter:

* **The object is immutable.** ``put`` writes a temp file in the objects
  directory, fsyncs it and renames it into place, and never rewrites an existing
  object. A second put of the same text finds the object present and writes
  nothing, so the address keeps meaning the same bytes.
* **A read verifies the address.** ``read`` re-hashes what it reads and raises
  :class:`BlobCorruptError` rather than returning text that is not the text the
  address names.

The same text stored twice (a retried identical prompt) is one object and two
events; the address is the text, not the call.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

OBJECTS_DIRNAME: Final = "objects"

_SHA256_RE: Final = re.compile(r"[0-9a-f]{64}")


class BlobError(Exception):
    """Base class for content-addressed blob failures."""


class BlobNotFoundError(BlobError):
    """No object exists at that address."""

    def __init__(self, sha256: str) -> None:
        super().__init__(f"no text object {sha256!r} under this directory")
        self.sha256 = sha256


class BlobCorruptError(BlobError):
    """The object exists but its bytes do not match its address."""

    def __init__(self, sha256: str, detail: str) -> None:
        super().__init__(f"text object {sha256!r} is corrupt: {detail}")
        self.sha256 = sha256
        self.detail = detail


def _checked(sha256: str) -> str:
    if not _SHA256_RE.fullmatch(sha256):
        raise BlobError(f"{sha256!r} is not a lowercase hex sha256")
    return sha256


def objects_dir(base_dir: str | Path) -> Path:
    """The objects directory under a trace directory (created on demand)."""
    return Path(base_dir) / OBJECTS_DIRNAME


def object_path(base_dir: str | Path, sha256: str) -> Path:
    return objects_dir(base_dir) / f"{_checked(sha256)}.txt"


def put(base_dir: str | Path, text: str) -> str:
    """Store ``text`` and return the SHA-256 address that names it."""
    payload = text.encode("utf-8")
    sha256 = hashlib.sha256(payload).hexdigest()
    path = object_path(base_dir, sha256)
    if path.exists():
        return sha256
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    except BaseException:
        with suppress(OSError):
            temp.unlink(missing_ok=True)
        raise
    return sha256


def read(base_dir: str | Path, sha256: str) -> str:
    """The stored text, after proving it still hashes to its address."""
    path = object_path(base_dir, sha256)
    if not path.is_file():
        raise BlobNotFoundError(sha256)
    payload = path.read_bytes()
    actual = hashlib.sha256(payload).hexdigest()
    if actual != sha256:
        raise BlobCorruptError(sha256, f"the stored bytes hash to {actual}, not to their address")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BlobCorruptError(sha256, "the stored text is not valid UTF-8") from exc


def count(base_dir: str | Path) -> int:
    """How many complete objects the directory holds."""
    path = Path(base_dir) / OBJECTS_DIRNAME
    if not path.is_dir():
        return 0
    return sum(1 for item in path.iterdir() if item.suffix == ".txt")


def messages_digest(messages: Sequence[Mapping[str, Any]]) -> str:
    """A stable address for the messages one model call sent.

    The supervisor writes this on ``model.response`` and replay recomputes it,
    so a recorded answer is matched to the prompt it answered. Only the parts a
    provider actually sends (role and content) are hashed: order matters, keys
    do not.
    """
    canonical = [
        [str(message.get("role", "")), str(message.get("content", ""))]
        for message in messages
    ]
    body = json.dumps(canonical, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(body).hexdigest()
