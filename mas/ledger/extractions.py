"""Reusable extraction records: a claim set addressed by what produced it.

The same page text, shown to the same model under the same prompt, is the same
extraction. A later run pays for it once more and gets a different number of
claims: phase 15 measured three identical page texts producing 2-4 claims in
30-58 s on one run and 1 claim each in 1.8-5.2 s on the next. Retrieval is
deterministic; claiming is not, and every check downstream — conflicts,
corroboration, the answer's thinness — reads the claim count as its input.

This module is what makes that input reproducible. An extraction is keyed by
**the snapshot's sha256, the extractor prompt's hash and the model id**, and the
claim set it produced is stored as one immutable JSON record:

    <ledger_dir>/extractions/<key>.json

The key is the SHA-256 of those three fields, so a changed prompt or a changed
model addresses a different file: a stale extraction cannot answer for a fresh
one. The record repeats its key fields inside the file and :meth:`lookup`
re-checks them against the caller's key and against the file name. A record
that does not verify — damaged, hand-edited, written by an older policy — is a
**miss**, never a hit, exactly like a snapshot whose bytes no longer hash to
their address.

What it is not:

* **Not a second ledger.** The run's claims are still recorded in
  ``runs/<run_id>/ledger.jsonl`` with this run's id and source. Reuse rebuilds a
  ``Claim`` for the current capture from the stored text and quote offset, and
  re-proves every quote against the snapshot before it is recorded.
* **Not a verdict cache.** Validation is never inherited: a reused claim is
  judged again by this run's validator, because a verdict is a judgement about
  a claim this run made.
* **Not a place for an absence.** Only a record with at least one surviving
  claim is written. A zero-claim extraction is not a reusable fact; storing it
  would freeze a thin answer for as long as the record lived.

The first valid record for a key wins. A later extraction of the same key — two
machines racing, or a rerun after the record was deleted — does not replace it,
so the claim set a key names does not change under a reader's feet.
"""

from __future__ import annotations

import hashlib
import re
import threading
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from mas.ledger.atomic import write_atomic

EXTRACTIONS_DIRNAME: Final = "extractions"
SCHEMA_VERSION: Final = 1

EXTRACTOR_POLICY: Final = "mas-extract-v1"
"""The extraction policy's identity, folded into every key.

It is separate from the prompt text because the claim set also depends on rules
that are not in the prompt: the quote guard, the dedupe rule, the claim ceiling.
Bumping this string invalidates every record this build did not write, which is
what a changed guard needs.
"""

_SHA256_RE: Final = re.compile(r"[0-9a-f]{64}")


class ExtractionError(Exception):
    """An extraction record cannot be built or stored."""


def key_digest(sha256: str, prompt_hash: str, model: str) -> str:
    """The address of one extraction: its snapshot, prompt and model.

    The three fields are joined with a NUL so no concatenation of them can
    collide with a different triple, and the policy string leads so a policy
    change moves every address.
    """
    if not _SHA256_RE.fullmatch(sha256):
        raise ExtractionError(f"{sha256!r} is not a lowercase hex sha256")
    if not _SHA256_RE.fullmatch(prompt_hash):
        raise ExtractionError(f"{prompt_hash!r} is not a lowercase hex sha256")
    if not model.strip():
        raise ExtractionError("an extraction key needs a model id")
    material = "\0".join((EXTRACTOR_POLICY, sha256, prompt_hash, model))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class ExtractionClaim(BaseModel):
    """One surviving claim as the record stores it: text, quote, offset, model.

    The run and the capture are deliberately absent. A claim id is derived from
    ``(source_id, text)``, and a later run has its own capture id even when it
    reads the same bytes, so the record keeps only what is true of the claim
    itself.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1)
    quote: str = Field(min_length=1)
    quote_offset: int = Field(ge=0)
    extracted_by: str = Field(min_length=1)


class ExtractionRecord(BaseModel):
    """One extraction, as it is stored: provenance, the raw count and the claims."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = SCHEMA_VERSION
    key: str = Field(pattern=r"^[0-9a-f]{64}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prompt_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: str = Field(min_length=1)
    provider: str = ""
    extractor_version: str = EXTRACTOR_POLICY
    extracted_at: str = Field(min_length=1)
    requested: int = Field(ge=0)
    """How many claims the model returned before the guard dropped any."""
    retried: bool = False
    """True when the coverage floor fired inside this extraction."""
    retry_prompt_hash: str = ""
    """The stricter prompt that produced the stored claims, when it fired."""
    claims: tuple[ExtractionClaim, ...] = ()

    @property
    def count(self) -> int:
        return len(self.claims)


class ExtractionStore:
    """One ledger directory's reusable extractions: lookup, save, nothing else."""

    def __init__(self, ledger_dir: str | Path) -> None:
        self.ledger_dir = Path(ledger_dir)
        self.dir = self.ledger_dir / EXTRACTIONS_DIRNAME
        self._lock = threading.Lock()

    def path_for(self, key: str) -> Path:
        return self.dir / f"{key}.json"

    def lookup(self, *, sha256: str, prompt_hash: str, model: str) -> ExtractionRecord | None:
        """The record this key names, or ``None`` when there is no usable one.

        Unreadable JSON, a key that does not match the file name, a record from
        another policy or schema, and a record with no claims are all a miss.
        The alternative — returning a record the caller did not ask for — would
        be a stale extraction masquerading as a fresh one.
        """
        key = key_digest(sha256, prompt_hash, model)
        path = self.path_for(key)
        if not path.is_file():
            return None
        try:
            record = ExtractionRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        ok = (
            record.schema_version == SCHEMA_VERSION
            and record.extractor_version == EXTRACTOR_POLICY
            and record.key == key
            and record.sha256 == sha256
            and record.prompt_hash == prompt_hash
            and record.model == model
            and bool(record.claims)
        )
        return record if ok else None

    def save(self, record: ExtractionRecord, *, replace: bool = False) -> bool:
        """Store ``record``. Returns ``True`` only when this call wrote the file.

        A valid record already at the key is kept: the claim set a key names is
        written once and never replaced, so two runs that extract the same page
        do not overwrite each other's answer. An existing file that does not
        validate is replaced, because a damaged record can never be reused and
        leaving it would make the key permanently cold.

        ``replace`` is for the one case this store cannot see: a record whose
        fields verify but whose claims do not resolve against the snapshot it
        names. The caller has the text and proves that, and asks for the record
        to be replaced rather than left as a permanent miss.
        """
        expected = key_digest(record.sha256, record.prompt_hash, record.model)
        if record.key != expected:
            raise ExtractionError(
                f"record key {record.key!r} is not the key of its own fields ({expected})"
            )
        if not record.claims:
            raise ExtractionError("an extraction with no claims is not reusable and is not stored")
        with self._lock:
            existing = self.lookup(
                sha256=record.sha256,
                prompt_hash=record.prompt_hash,
                model=record.model,
            )
            if existing is not None and not replace:
                return False
            self.dir.mkdir(parents=True, exist_ok=True)
            write_atomic(
                self.path_for(record.key),
                record.model_dump_json(indent=2).encode("utf-8"),
            )
            return True

    def keys(self) -> tuple[str, ...]:
        """Every stored record's key, sorted; a reader's index, not a policy."""
        if not self.dir.is_dir():
            return ()
        return tuple(sorted(path.stem for path in self.dir.glob("*.json")))

    def count(self) -> int:
        return len(self.keys())
