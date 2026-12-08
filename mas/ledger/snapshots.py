"""Content-addressed snapshots: the bytes a verdict is allowed to be checked against.

A hash of a page is not evidence. It proves two fetches saw the same bytes, and
nothing else: months later, when a verdict is challenged, a hash cannot
reconstruct the sentence a model was shown. So every capture persists the exact
extracted text the model received, addressed by the SHA-256 of that text.

Layout under ``<ledger_dir>``::

    objects/<sha256>.txt         the extracted text, UTF-8, never rewritten
    objects/<sha256>.meta.json   url, status, content type, extractor, counts
    sources.jsonl                one line per capture, append-only
    cache.jsonl                  one line per capture, keyed by normalised URL (phase 15)

Two properties make this trustworthy:

* **The object is immutable.** ``put`` writes a temp file in the same directory,
  fsyncs it and renames it into place, and never replaces an existing object. A
  second put of the same text finds the object present and writes nothing, so
  the address keeps meaning the same bytes.
* **A read verifies the address.** ``get`` re-hashes what it reads and raises
  :class:`SnapshotCorruptError` rather than returning text that is not the text
  the address names — disk damage and a hand-edited object both surface as a
  typed error, never as a wrong quote.

The index is append-only: each capture gets its own ``s_<ulid>`` source id and
its own line, even when the text duplicates an earlier capture. The object is
content-addressed; the capture is not.

``put`` emits ``source.captured`` to the trace when the store has a sink, so a
run's record says which source id was captured from which URL at which hash.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from mas.contracts import format_ts, new_source_id
from mas.ledger.cache import SourceCache
from mas.tools.fetch import FetchResult
from mas.tools.registry import TraceSink, emit_event

OBJECTS_DIRNAME: Final = "objects"
INDEX_FILENAME: Final = "sources.jsonl"

_SHA256_RE: Final = re.compile(r"[0-9a-f]{64}")


class SnapshotError(Exception):
    """Base class for snapshot store failures."""


class SnapshotNotFoundError(SnapshotError):
    """No object exists at that address."""

    def __init__(self, sha256: str) -> None:
        super().__init__(f"no snapshot object {sha256!r} in this ledger")
        self.sha256 = sha256


class SnapshotCorruptError(SnapshotError):
    """The object exists but its bytes do not match its address."""

    def __init__(self, sha256: str, detail: str) -> None:
        super().__init__(f"snapshot object {sha256!r} is corrupt: {detail}")
        self.sha256 = sha256
        self.detail = detail


def _checked_sha(sha256: str) -> str:
    if not _SHA256_RE.fullmatch(sha256):
        raise SnapshotError(f"{sha256!r} is not a lowercase hex sha256")
    return sha256


class Snapshot(BaseModel):
    """The result of one ``put``: the capture, the address and where the text is.

    ``source_id`` is the capture's identity. It is returned here because a claim
    has to name the source it came from, and the capture that created it is the
    only place that knows it; recovering it by reading the index tail would be a
    race with the next capture.
    """

    model_config = ConfigDict(frozen=True)

    source_id: str
    sha256: str
    text_path: Path
    chars: int = Field(ge=0)


class SnapshotMeta(BaseModel):
    """The metadata stored beside one object.

    ``extractor_ok`` and ``warnings`` are additive to the phase-2a spec: without
    them a reader cannot tell a snapshot of a scanned PDF from a snapshot of a
    page, and both would look like evidence.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    final_url: str
    status: int
    content_type: str
    fetched_at: str
    extractor_version: str
    bytes: int = Field(ge=0)
    text_chars: int = Field(ge=0)
    extractor_ok: bool = True
    warnings: list[str] = Field(default_factory=list)
    title: str = ""
    """The document's declared title, when the fetch could read one (additive).

    A meta file written before this field existed loads as ``""``; a reader
    that wants a short name for the capture falls back to the URL.
    """


class SourceRecord(BaseModel):
    """One line of ``sources.jsonl``: a capture, not an object."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    url: str
    final_url: str
    sha256: str
    fetched_at: str
    status: int
    extractor_version: str
    title: str = ""


def _write_atomic(path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``path`` in one rename, or leave ``path`` untouched."""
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


class SnapshotStore:
    """One ledger directory: an object store and the capture index beside it."""

    def __init__(
        self,
        ledger_dir: str | Path,
        *,
        trace: TraceSink | None = None,
        run_id: str | None = None,
    ) -> None:
        self.ledger_dir = Path(ledger_dir)
        self.objects_dir = self.ledger_dir / OBJECTS_DIRNAME
        self.index_path = self.ledger_dir / INDEX_FILENAME
        # The reuse index is written by this store's put, under the same lock,
        # so ``cache.jsonl`` cannot drift from ``sources.jsonl`` by construction.
        self.cache = SourceCache(self.ledger_dir)
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._trace = trace
        self._run_id = run_id

    # -- paths -------------------------------------------------------------

    def text_path(self, sha256: str) -> Path:
        return self.objects_dir / f"{_checked_sha(sha256)}.txt"

    def meta_path(self, sha256: str) -> Path:
        return self.objects_dir / f"{_checked_sha(sha256)}.meta.json"

    # -- write path --------------------------------------------------------

    def put(
        self,
        fetch_result: FetchResult,
        *,
        trace: TraceSink | None = None,
        run_id: str | None = None,
    ) -> Snapshot:
        """Persist the fetch's extracted text and append one capture to the index.

        The text is addressed by its own SHA-256. An object that already exists
        and still hashes to its address is left exactly as it is; the capture is
        still indexed and still emits ``source.captured``, because two captures
        of the same text are two events in a run.

        An object that exists but does **not** hash to its address is rewritten
        from the bytes in hand (phase 15). Without that, disk damage is
        permanent: a re-fetch of the same page produces the same address, the
        file is never replaced, and every later read of the capture fails while
        the run that fetched it again looks healthy. The address still means the
        same text — the damage was the thing that did not match it.
        """
        text = fetch_result.text
        payload = text.encode("utf-8")
        sha256 = hashlib.sha256(payload).hexdigest()
        text_path = self.text_path(sha256)
        meta_path = self.meta_path(sha256)
        meta = SnapshotMeta(
            url=fetch_result.url,
            final_url=fetch_result.final_url,
            status=fetch_result.status,
            content_type=fetch_result.content_type,
            fetched_at=format_ts(fetch_result.fetched_at),
            extractor_version=fetch_result.extractor_version,
            bytes=len(payload),
            text_chars=len(text),
            extractor_ok=fetch_result.extractor_ok,
            warnings=list(fetch_result.warnings),
            title=fetch_result.title,
        )
        with self._lock:
            if not text_path.exists() or self._damaged(text_path, sha256):
                _write_atomic(text_path, payload)
            if not meta_path.exists():
                _write_atomic(meta_path, meta.model_dump_json(indent=2).encode("utf-8"))
            source_id = new_source_id()
            self._append_index(
                SourceRecord(
                    source_id=source_id,
                    url=fetch_result.url,
                    final_url=fetch_result.final_url,
                    sha256=sha256,
                    fetched_at=meta.fetched_at,
                    status=fetch_result.status,
                    extractor_version=fetch_result.extractor_version,
                    title=fetch_result.title,
                )
            )
            # One call, two indexes: the reuse index is written here and nowhere
            # else, so every capture is reusable and every reusable line is a
            # capture. A response this store was willing to keep is still not
            # cacheable if it was an error page or had no text; record refuses it.
            self.cache.record(
                fetch_result, source_id=source_id, sha256=sha256, chars=len(text)
            )
        emit_event(
            trace if trace is not None else self._trace,
            run_id if run_id is not None else self._run_id,
            "source.captured",
            {
                "source_id": source_id,
                "url": fetch_result.url,
                "status": fetch_result.status,
                "sha256": sha256,
                "bytes": len(payload),
            },
        )
        return Snapshot(
            source_id=source_id, sha256=sha256, text_path=text_path, chars=len(text)
        )

    @staticmethod
    def _damaged(path: Path, sha256: str) -> bool:
        """True when an existing object no longer holds the text it is named for."""
        try:
            stored = path.read_bytes()
        except OSError:
            return True
        return hashlib.sha256(stored).hexdigest() != sha256

    def _append_index(self, record: SourceRecord) -> None:
        with self.index_path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(record.model_dump_json() + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    # -- read path ---------------------------------------------------------

    def get(self, sha256: str) -> str:
        """The stored text, after proving it still hashes to its address."""
        path = self.text_path(sha256)
        if not path.is_file():
            raise SnapshotNotFoundError(sha256)
        payload = path.read_bytes()
        actual = hashlib.sha256(payload).hexdigest()
        if actual != sha256:
            raise SnapshotCorruptError(
                sha256, f"the stored bytes hash to {actual}, not to their address"
            )
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SnapshotCorruptError(sha256, "the stored text is not valid UTF-8") from exc

    def read_meta(self, sha256: str) -> SnapshotMeta:
        path = self.meta_path(sha256)
        if not path.is_file():
            raise SnapshotNotFoundError(sha256)
        try:
            return SnapshotMeta.model_validate_json(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise SnapshotCorruptError(sha256, f"unreadable metadata: {exc}") from exc

    def read_index(self) -> list[SourceRecord]:
        """Every capture, oldest first, up to the first unreadable line.

        Like the trace reader, a torn final line is a crash artefact and ends
        the read quietly instead of making the whole ledger unreadable.
        """
        if not self.index_path.is_file():
            return []
        records: list[SourceRecord] = []
        with self.index_path.open("r", encoding="utf-8") as stream:
            for raw in stream:
                line = raw.strip()
                if not line:
                    continue
                try:
                    records.append(SourceRecord.model_validate_json(line))
                except ValueError:
                    break
        return records

    def object_names(self) -> tuple[str, ...]:
        """Every stored object name, sorted; ``.txt`` and ``.meta.json`` together."""
        return tuple(sorted(path.name for path in self.objects_dir.iterdir()))

    def index_lines(self) -> int:
        """The number of complete capture lines in ``sources.jsonl``."""
        if not self.index_path.is_file():
            return 0
        return sum(1 for line in self.index_path.read_text(encoding="utf-8").splitlines() if line)
