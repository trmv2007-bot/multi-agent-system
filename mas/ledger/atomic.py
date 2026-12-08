"""One atomic file write, shared by the stores that must never leave a half file.

A snapshot object, a capture index line and an extraction record are all written
through this helper: the payload lands in a temporary file in the target's own
directory, is fsynced, and is renamed into place. A crash before the rename
leaves the old file (or no file) and a stray temp file, never a file that is
half the old bytes and half the new.
"""

from __future__ import annotations

import os
import tempfile
from contextlib import suppress
from pathlib import Path


def write_atomic(path: Path, payload: bytes) -> None:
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
