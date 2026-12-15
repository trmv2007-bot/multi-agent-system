"""The JSONL append and read discipline the trace and the ledger share.

Both files are one JSON object per line, both are written by one process, and
both must survive being killed between two instructions. The rules are the same
in each place, so they are written once here:

* an append is one ``write`` of a complete line, then ``flush``, then
  ``os.fsync`` — when the call returns, the record is on disk;
* a reader returns every complete, parseable line before the first damaged one
  and never raises on the damage; a torn tail is a crash artefact, not a
  corrupt file;
* a writer repairs a torn tail before appending, so the next record cannot glue
  itself onto a fragment and lose two records instead of one.

What is *not* shared is each file's own identity: the trace assigns ``seq``
under an exclusive OS lock per run, and the ledger has neither. A ledger line
has no ordering contract beyond file order, and one writer per run is a phase-3
invariant rather than something this module enforces.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

_CHUNK: int = 64 * 1024


def write_line(handle: IO[bytes], line: bytes) -> None:
    """Write one complete line and fsync it before returning."""
    handle.write(line)
    handle.flush()
    os.fsync(handle.fileno())


def truncate_torn_tail(path: Path) -> int:
    """Truncate ``path`` back to its last newline and return the new size.

    Appends here are a single write of a whole line, so a file that does not end
    in a newline ended mid-write: bytes after the last newline are a fragment of
    a record that never became durable.
    """
    if not path.exists():
        return 0
    with path.open("rb+") as handle:
        size = handle.seek(0, os.SEEK_END)
        if size == 0:
            return 0
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return size
        end = 0
        position = size
        while position > 0:
            read_from = max(0, position - _CHUNK)
            handle.seek(read_from)
            block = handle.read(position - read_from)
            found = block.rfind(b"\n")
            if found >= 0:
                end = read_from + found + 1
                break
            position = read_from
        handle.seek(end)
        handle.truncate(end)
        handle.flush()
        os.fsync(handle.fileno())
        return end


def iter_json_lines(path: Path) -> Iterator[dict[str, Any]]:
    """Every complete JSON object, oldest first, up to the first damaged line."""
    if not path.is_file():
        return
    with path.open("r", encoding="utf-8") as stream:
        for raw in stream:
            if not raw.strip() or not raw.endswith("\n"):
                return
            try:
                value = json.loads(raw)
            except ValueError:
                return
            if not isinstance(value, dict):
                return
            yield value


_PATH_LOCKS: dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _append_lock(path: Path) -> threading.Lock:
    """One lock per file for the whole process (phase 39).

    The v2 API may run two runs at once, and the two indexes it shares with every
    other run - ``sources.jsonl`` and ``cache.jsonl`` - are appended by each run's
    own store. A lock on the store is not enough when the store is per-run: two
    runs appended to one file under two different locks, and the torn-tail repair
    one of them does could truncate a line the other was still writing. Keyed by
    the resolved, case-folded path, so two spellings of one file share the lock.
    """
    key = os.path.normcase(str(path.resolve()))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def append_json_line(path: Path, payload: str) -> None:
    """Append one line, repairing a torn tail first; fsync before returning."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _append_lock(path):
        truncate_torn_tail(path)
        with path.open("ab") as handle:
            write_line(handle, payload.encode("utf-8") + b"\n")
