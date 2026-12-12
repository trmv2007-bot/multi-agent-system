"""The source cache: one capture, reused while it is fresh, with its age shown.

A run takes minutes and tens of thousands of tokens, and a good part of that is
paid again for a page the ledger already holds: the fetch costs a round trip, the
extraction costs a model call, and re-fetching buys a chance for the source to
change underneath a claim that cites it. The snapshot store already keeps the
exact text. This module is the index that makes it reusable.

What it is:

* **An index, not a second store.** ``<ledger_dir>/cache.jsonl`` gets one line per
  capture, written by :meth:`~mas.ledger.snapshots.SnapshotStore.put`, which is
  the only path a capture enters the ledger by. The index therefore cannot drift
  from ``sources.jsonl``: the same call writes both, under the same lock.
* **Keyed by normalised URL.** ``https://Example.com/a/?utm_source=x#top`` and
  ``https://example.com/a`` are one entry (:func:`normalise_url`, the same rule
  the wider search dedupes with). A meaningful query parameter keeps entries
  apart, because ``?id=7`` and ``?id=8`` are different pages.
* **Time is the policy.** ``lookup(url, max_age_s)`` answers with the newest
  capture of that URL when it is inside the window *and its object still
  verifies*. A missing object or a hash that does not match its address is a
  miss — never a hit — so a damaged disk cannot become a quotation.
* **A failure is never cached.** A non-2xx response, an empty body, a failed
  extraction or a browser challenge interstitial has no capture at all (the
  capture path refuses it before ``put``), and :meth:`SourceCache.record`
  refuses one too, belt and braces. A 403 stays a 403 and is retried on the
  next run; a challenge page an older build stored is a ``challenge`` miss and
  is fetched again.

The index is append-only like the rest of the ledger. ``prune`` is the one
exception: it rewrites the file without the lines whose objects it deleted, in
one atomic replace, because the alternative is an index that names objects that
are gone.

Nothing here decides *whether* to reuse a capture. That is a run-level policy
(``MAS_CACHE__MAX_AGE_S``, ``--fresh``), and the decision is recorded on the run
and emitted to its trace, because a reused page's age is part of what an answer
rests on.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

from mas.contracts import format_ts, utc_now
from mas.jsonl import append_json_line, iter_json_lines
from mas.tools.fetch import FetchResult, is_challenge_text

CACHE_FILENAME: Final = "cache.jsonl"
OBJECTS_DIRNAME: Final = "objects"
RUNS_DIRNAME: Final = "runs"
LEDGER_FILENAME: Final = "ledger.jsonl"

DEFAULT_MAX_AGE_S: Final = 7 * 24 * 60 * 60.0
"""Seven days: long enough to cover a follow-up run, short enough that a changed
page is re-read within the week."""

CACHEABLE_MAX_STATUS: Final = 400
"""The same threshold the capture path uses: an HTTP error is not a capture."""

_SHA256_RE: Final = re.compile(r"[0-9a-f]{64}")

_DEFAULT_PORTS: Final[dict[str, int]] = {"http": 80, "https": 443}

_TRACKING_PARAMS: Final = frozenset(
    {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "source",
    }
)
"""Parameters that identify a campaign, not a page. ``utm_*`` is matched by prefix."""

MissReason = str
"""``"stale"``, ``"corrupt"``, ``"missing"``, ``"challenge"``, ``"not_indexed"``
or ``""`` for a hit."""


# ---------------------------------------------------------------------------
# URL identity
# ---------------------------------------------------------------------------


def normalise_url(url: str) -> str:
    """A URL's identity for dedupe: scheme, host, path and real query params.

    Two spellings of the same page must compare equal: case in the scheme and
    host, a leading ``www.``, a default port, a fragment, a trailing slash and
    the common tracking parameters do not make a second page. The real query
    parameters stay in their original order; sorting them would claim two
    different searches are the same page.
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    scheme = parts.scheme.casefold()
    host = (parts.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None and _DEFAULT_PORTS.get(scheme) != port:
        host = f"{host}:{port}"
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/")
    query = [
        (name, value)
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
        if name.casefold() not in _TRACKING_PARAMS and not name.casefold().startswith("utm_")
    ]
    return urlunsplit((scheme, host, path, urlencode(query), ""))


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


class CacheEntry(BaseModel):
    """One line of ``cache.jsonl``: one capture, indexed by its normalised URL.

    ``url`` is the key; ``requested_url`` and ``final_url`` keep the spelling the
    run actually fetched and where it landed, so a reader can say which link was
    reused. ``chars`` and ``title`` duplicate the snapshot metadata on purpose:
    a hit must not need a second file read to describe a page.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    url: str
    requested_url: str = ""
    final_url: str = ""
    source_id: str
    sha256: str
    fetched_at: str
    status: int = 200
    content_type: str = ""
    extractor_version: str = ""
    title: str = ""
    chars: int = Field(default=0, ge=0)


class CacheHit(BaseModel):
    """One usable capture inside the window: what a run may reuse.

    ``age_s`` is measured from the capture to the lookup, not to the end of the
    run: it is the age the evidence panel shows, and the number the run records.
    """

    model_config = ConfigDict(frozen=True)

    requested_url: str
    url: str
    final_url: str
    source_id: str
    sha256: str
    fetched_at: datetime
    age_s: int = Field(ge=0)
    status: int
    content_type: str
    extractor_version: str
    title: str = ""
    chars: int = Field(default=0, ge=0)

    @property
    def corrected(self) -> bool:
        """True when the fetch landed somewhere other than the requested URL."""
        return bool(self.final_url) and self.final_url != self.requested_url


class CacheStats(BaseModel):
    """What the store holds, in the numbers a person can act on.

    ``missing_objects`` is the count that matters for trust: an index entry whose
    object is gone is a capture that will miss on the next lookup, so the number
    being non-zero explains a run that fetched a page the ledger claims to have.
    """

    model_config = ConfigDict(frozen=True)

    ledger_dir: str
    entries: int = Field(default=0, ge=0)
    urls: int = Field(default=0, ge=0)
    objects: int = Field(default=0, ge=0)
    object_bytes: int = Field(default=0, ge=0)
    meta_bytes: int = Field(default=0, ge=0)
    oldest: str = ""
    newest: str = ""
    missing_objects: int = Field(default=0, ge=0)
    cacheable_max_age_s: float = 0.0


class PruneReport(BaseModel):
    """What a prune did, and — on a dry run — what it would have done.

    Every count is in **objects** except the entry counts: an object is one
    stored text (plus its metadata file), and one object can be named by several
    captures. ``candidate_*`` is what the cutoff and the reference check selected;
    ``deleted_*`` and ``bytes_freed`` are what actually happened, so a dry run
    reports candidates and zeros rather than claiming a deletion it did not make.
    ``kept_referenced`` is the number the command must say out loud: it is
    storage the ledger needs, and the alternative to keeping it is a claim whose
    evidence no longer exists.
    """

    model_config = ConfigDict(frozen=True)

    dry_run: bool = True
    older_than_days: float = 0.0
    cutoff: str = ""
    candidate_objects: int = Field(default=0, ge=0)
    candidate_entries: int = Field(default=0, ge=0)
    bytes_reclaimable: int = Field(default=0, ge=0)
    deleted_objects: int = Field(default=0, ge=0)
    deleted_entries: int = Field(default=0, ge=0)
    bytes_freed: int = Field(default=0, ge=0)
    kept_referenced: int = Field(default=0, ge=0)
    kept_recent: int = Field(default=0, ge=0)
    kept_objects: int = Field(default=0, ge=0)


def is_cacheable(result: FetchResult) -> bool:
    """True for a response a run may reuse: HTTP ok, real text, extraction stood.

    The capture path already refuses the other cases before it calls
    ``put``; this is the same rule, in one place, so the cache cannot index a
    page the run itself considered unusable. A browser challenge interstitial
    is refused here even when a caller put one directly: it is not the page
    and reusing it would make a retry inherit the failure.
    """
    return (
        result.status < CACHEABLE_MAX_STATUS
        and bool(result.text.strip())
        and result.extractor_ok
        and not result.challenge
        and not is_challenge_text(result.text, result.title)
    )


def parse_ts(value: str) -> datetime | None:
    """Parse a stored timestamp, or ``None`` for anything unreadable."""
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _write_atomic(path: Path, payload: bytes) -> None:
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


def ledger_references(ledger_dir: str | Path) -> set[str]:
    """Every ``sha256`` some run's ledger cites from a claim record.

    This is the set a prune may never delete from. It is read from the ledgers
    themselves rather than from a summary, because the question is "can this
    object still be quoted?", and only the claim lines answer it.
    """
    shas: set[str] = set()
    for path in sorted((Path(ledger_dir) / RUNS_DIRNAME).glob(f"*/{LEDGER_FILENAME}")):
        for record in iter_json_lines(path):
            if record.get("record") != "claim":
                continue
            claim = record.get("claim")
            if not isinstance(claim, dict):
                continue
            sha256 = claim.get("source_sha256")
            if isinstance(sha256, str) and _SHA256_RE.fullmatch(sha256):
                shas.add(sha256)
    return shas


def _newest_entry(
    candidates: Iterable[CacheEntry],
) -> tuple[CacheEntry | None, datetime | None]:
    """The latest capture among ``candidates``, and its timestamp.

    Later lines win a tie on the same timestamp: the index is append-only, so a
    later line is a later write.
    """
    newest: CacheEntry | None = None
    newest_at: datetime | None = None
    for entry in candidates:
        captured = parse_ts(entry.fetched_at)
        if captured is None:
            continue
        if newest_at is None or captured >= newest_at:
            newest, newest_at = entry, captured
    return newest, newest_at


class SourceCache:
    """One ledger directory's capture index, and the object checks over it."""

    def __init__(self, ledger_dir: str | Path) -> None:
        self.ledger_dir = Path(ledger_dir)
        self.index_path = self.ledger_dir / CACHE_FILENAME
        self.objects_dir = self.ledger_dir / OBJECTS_DIRNAME
        self._lock = threading.Lock()

    # -- paths -------------------------------------------------------------

    def object_path(self, sha256: str) -> Path:
        return self.objects_dir / f"{sha256}.txt"

    def meta_path(self, sha256: str) -> Path:
        return self.objects_dir / f"{sha256}.meta.json"

    # -- write path --------------------------------------------------------

    def record(
        self,
        fetch_result: FetchResult,
        *,
        source_id: str,
        sha256: str,
        chars: int,
    ) -> CacheEntry | None:
        """Index one capture. Called by the capture path, never by a node.

        Returns the entry, or ``None`` when the response is not something a run
        may reuse; a refused entry writes nothing at all, so the next lookup
        cannot see a 403 as a capture.
        """
        if not is_cacheable(fetch_result):
            return None
        key = normalise_url(fetch_result.url)
        if not key:
            return None
        entry = CacheEntry(
            url=key,
            requested_url=fetch_result.url,
            final_url=fetch_result.final_url,
            source_id=source_id,
            sha256=sha256,
            fetched_at=format_ts(fetch_result.fetched_at),
            status=fetch_result.status,
            content_type=fetch_result.content_type,
            extractor_version=fetch_result.extractor_version,
            title=fetch_result.title,
            chars=max(0, chars),
        )
        with self._lock:
            self.ledger_dir.mkdir(parents=True, exist_ok=True)
            append_json_line(self.index_path, entry.model_dump_json())
        return entry

    # -- read path ---------------------------------------------------------

    def entries(self) -> list[CacheEntry]:
        """Every complete entry, oldest first, up to the first damaged line."""
        if not self.index_path.is_file():
            return []
        values: list[CacheEntry] = []
        for raw in iter_json_lines(self.index_path):
            try:
                values.append(CacheEntry.model_validate(raw))
            except ValueError:
                break
        return values

    def entries_for(self, url: str) -> list[CacheEntry]:
        key = normalise_url(url)
        if not key:
            return []
        return [entry for entry in self.entries() if entry.url == key]

    def lookup_detail(
        self, url: str, *, max_age_s: float, now: datetime | None = None
    ) -> tuple[CacheHit | None, str]:
        """The newest usable capture of ``url``, or ``None`` and the reason.

        The reasons are the words the trace records: ``not_indexed`` (nothing
        for that URL), ``stale`` (older than the window), ``missing`` (the object
        is gone), ``corrupt`` (the object does not hash to its address) and
        ``challenge`` (the object is a browser interstitial an older build
        stored). A reason is always one of those five, never ``""`` alongside
        ``None``.
        """
        if max_age_s < 0:
            raise ValueError(f"max_age_s must not be negative, got {max_age_s}")
        key = normalise_url(url)
        candidates = [entry for entry in self.entries() if entry.url == key] if key else []
        newest, newest_at = _newest_entry(candidates)
        if newest is None or newest_at is None:
            return None, "not_indexed" if not candidates else "corrupt"
        age = int(max(0.0, ((now or utc_now()) - newest_at).total_seconds()))
        if age > max_age_s:
            return None, "stale"
        problem = self.verify_object(newest.sha256)
        if problem is not None:
            return None, "missing" if problem == "missing" else "corrupt"
        try:
            stored = self.object_path(newest.sha256).read_text(encoding="utf-8")
        except OSError:
            return None, "missing"
        if is_challenge_text(stored, newest.title):
            return None, "challenge"
        return (
            CacheHit(
                requested_url=newest.requested_url or url,
                url=newest.url,
                final_url=newest.final_url,
                source_id=newest.source_id,
                sha256=newest.sha256,
                fetched_at=newest_at,
                age_s=age,
                status=newest.status,
                content_type=newest.content_type,
                extractor_version=newest.extractor_version,
                title=newest.title,
                chars=newest.chars,
            ),
            "",
        )

    def lookup(self, url: str, *, max_age_s: float, now: datetime | None = None) -> CacheHit | None:
        """The newest capture of ``url`` inside the window and still verifying."""
        hit, _ = self.lookup_detail(url, max_age_s=max_age_s, now=now)
        return hit

    def verify_object(self, sha256: str) -> str | None:
        """``None`` when the object exists and hashes to its address, else why."""
        if not _SHA256_RE.fullmatch(sha256):
            return "corrupt"
        path = self.object_path(sha256)
        if not path.is_file():
            return "missing"
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != sha256:
            return "corrupt"
        try:
            payload.decode("utf-8")
        except UnicodeDecodeError:
            return "corrupt"
        return None

    # -- storage control ---------------------------------------------------

    def object_shas(self) -> tuple[str, ...]:
        """Every stored text's address, sorted; metadata files are not objects."""
        if not self.objects_dir.is_dir():
            return ()
        names = (
            path.name[: -len(".txt")]
            for path in self.objects_dir.iterdir()
            if path.is_file() and path.name.endswith(".txt") and not path.name.startswith(".")
        )
        return tuple(sorted(name for name in names if _SHA256_RE.fullmatch(name)))

    def stats(self, *, max_age_s: float = DEFAULT_MAX_AGE_S) -> CacheStats:
        """Object count and bytes, capture range, and index lines with no object."""
        entries = self.entries()
        shas = self.object_shas()
        object_bytes = 0
        meta_bytes = 0
        for sha256 in shas:
            with suppress(OSError):
                object_bytes += self.object_path(sha256).stat().st_size
            meta = self.meta_path(sha256)
            with suppress(OSError):
                if meta.is_file():
                    meta_bytes += meta.stat().st_size
        present = set(shas)
        missing = sum(1 for entry in entries if entry.sha256 not in present)
        stamps = [stamp for stamp in (parse_ts(entry.fetched_at) for entry in entries) if stamp]
        return CacheStats(
            ledger_dir=str(self.ledger_dir),
            entries=len(entries),
            urls=len({entry.url for entry in entries}),
            objects=len(shas),
            object_bytes=object_bytes,
            meta_bytes=meta_bytes,
            oldest=format_ts(min(stamps)) if stamps else "",
            newest=format_ts(max(stamps)) if stamps else "",
            missing_objects=missing,
            cacheable_max_age_s=max_age_s,
        )

    def prune(
        self,
        *,
        older_than_days: float,
        dry_run: bool = True,
        referenced: Iterable[str] | None = None,
        now: datetime | None = None,
    ) -> PruneReport:
        """Delete old objects and their entries that no claim in the ledger cites.

        An object is only deleted when **every** capture naming it is older than
        the cutoff and no claim in any run cites it; otherwise it is kept and
        counted. The report separates the two reasons a keep happens, because
        "kept: a claim cites it" is the sentence a person needs before the next
        prune. With ``dry_run`` nothing is written or deleted.
        """
        if older_than_days < 0:
            raise ValueError(f"older_than_days must not be negative, got {older_than_days}")
        current = now or utc_now()
        cutoff = current - timedelta(days=older_than_days)
        cited = set(referenced) if referenced is not None else ledger_references(self.ledger_dir)
        entries = self.entries()
        by_sha: dict[str, list[int]] = {}
        for index, entry in enumerate(entries):
            by_sha.setdefault(entry.sha256, []).append(index)

        objects_before = set(self.object_shas())
        candidates: set[str] = set()
        candidate_entries: set[int] = set()
        bytes_reclaimable = 0
        kept_referenced = 0
        kept_recent = 0
        for sha256 in sorted(set(by_sha) | objects_before):
            captures = [entries[index] for index in by_sha.get(sha256, [])]
            action = self._prune_action(sha256, captures, cutoff=cutoff, cited=cited)
            if action == "keep_recent":
                kept_recent += 1
                continue
            if action == "keep_referenced":
                kept_referenced += 1
                continue
            candidates.add(sha256)
            candidate_entries.update(by_sha.get(sha256, []))
            bytes_reclaimable += self._object_bytes(sha256)
        deleted = (
            {sha256 for sha256 in candidates if sha256 in objects_before} if not dry_run else set()
        )
        bytes_freed = 0
        if not dry_run:
            for sha256 in sorted(candidates):
                bytes_freed += self._drop_object(sha256)
            if candidate_entries:
                self._rewrite_without(entries, candidate_entries)
        return PruneReport(
            dry_run=dry_run,
            older_than_days=older_than_days,
            cutoff=format_ts(cutoff),
            candidate_objects=len(candidates),
            candidate_entries=len(candidate_entries),
            bytes_reclaimable=bytes_reclaimable,
            deleted_objects=len(deleted),
            deleted_entries=len(candidate_entries) if not dry_run else 0,
            bytes_freed=bytes_freed,
            kept_referenced=kept_referenced,
            kept_recent=kept_recent,
            kept_objects=len(objects_before) - len(deleted),
        )

    def _object_bytes(self, sha256: str) -> int:
        """The bytes one object occupies, text and metadata together."""
        total = 0
        for path in (self.object_path(sha256), self.meta_path(sha256)):
            with suppress(OSError):
                if path.is_file():
                    total += path.stat().st_size
        return total

    def _drop_object(self, sha256: str) -> int:
        """Delete one object's two files and return the bytes they held."""
        freed = 0
        for path in (self.object_path(sha256), self.meta_path(sha256)):
            with suppress(OSError):
                if not path.is_file():
                    continue
                freed += path.stat().st_size
                path.unlink(missing_ok=True)
        return freed

    def _prune_action(
        self,
        sha256: str,
        captures: list[CacheEntry],
        *,
        cutoff: datetime,
        cited: set[str],
    ) -> Literal["delete", "keep_recent", "keep_referenced"]:
        """What a prune may do with one object, and why.

        ``keep_recent`` covers both "a capture of it is inside the cutoff" and
        "an object with no index entry was written recently": in each case the
        age the command was asked about does not apply to every reference.
        """
        if captures:
            stamps = [parse_ts(entry.fetched_at) for entry in captures]
            if any(stamp is None or stamp >= cutoff for stamp in stamps):
                return "keep_recent"
        else:
            try:
                written = self.object_path(sha256).stat().st_mtime
            except OSError:
                return "keep_recent"
            if datetime.fromtimestamp(written, tz=timezone.utc) >= cutoff:
                return "keep_recent"
        return "keep_referenced" if sha256 in cited else "delete"

    def _rewrite_without(self, entries: list[CacheEntry], dropped: set[int]) -> None:
        """Replace the index with every line whose entry survived the prune."""
        kept = [
            entry.model_dump_json() for index, entry in enumerate(entries) if index not in dropped
        ]
        payload = ("\n".join(kept) + "\n").encode("utf-8") if kept else b""
        with self._lock:
            if payload:
                _write_atomic(self.index_path, payload)
            else:
                with suppress(OSError):
                    self.index_path.unlink(missing_ok=True)


__all__ = [
    "CACHEABLE_MAX_STATUS",
    "CACHE_FILENAME",
    "DEFAULT_MAX_AGE_S",
    "CacheEntry",
    "CacheHit",
    "CacheStats",
    "PruneReport",
    "SourceCache",
    "is_cacheable",
    "ledger_references",
    "normalise_url",
    "parse_ts",
]
