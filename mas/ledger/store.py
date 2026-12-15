"""The run's claim ledger: append-only, fsynced, and never rewritten.

One file per run at ``<ledger_dir>/runs/<run_id>/ledger.jsonl``. Each line is one
JSON object with a ``record`` discriminator:

``{"record": "claim", "claim": {...}}``
    A claim that survived the extraction guard.
``{"record": "verdict", "verdict": {...}}``
    One version of one claim's verdict.
``{"record": "extraction", "extraction": {...}}``
    What an extraction attempt produced and threw away, so a summary can count
    fabricated quotes after the run is over.

Why append-only: a challenge has to be able to say "version 1 said this, version
2 says that", and a reader has to be able to see whether the system changed its
mind because the evidence changed or because the model did. Editing a verdict in
place destroys exactly that.

The write path follows the trace's discipline through :mod:`mas.jsonl`: one
write of one complete line, then flush and fsync, with a torn tail repaired
before the next append. There is no ``seq`` and no writer lock; a run has one
writer (phase 3 owns orchestration), and the file is the truth either way.

A challenge re-validates against the *stored* snapshot. If the snapshot is
missing or does not hash to its address, :meth:`LedgerStore.challenge` raises
:class:`LedgerSnapshotError`: a challenge that cannot see the evidence must not
produce a verdict.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.contracts import VERDICTS
from mas.jsonl import append_json_line, iter_json_lines
from mas.ledger.models import (
    GUARD_METHODS,
    METHODS,
    Claim,
    ClaimRecord,
    ExtractionAudit,
    VerdictVersion,
)
from mas.ledger.verify import QuoteTooShortError, find_quote
from mas.tools.registry import TraceSink

RUNS_DIRNAME: Final = "runs"
LEDGER_FILENAME: Final = "ledger.jsonl"

_RUN_ID_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

VerdictFn = Callable[[Claim, str], VerdictVersion]
"""Re-validate one claim against one snapshot text. :func:`mas.agents.validator.make_validator` builds one."""

RecordKind = Literal["claim", "verdict", "extraction"]


class LedgerError(Exception):
    """A ledger operation that could not be completed."""


class LedgerSnapshotError(LedgerError):
    """A challenge asked to re-check evidence that is missing or corrupt.

    ``cause_kind`` is ``missing`` or ``corrupt``. This is deliberately not a
    verdict: the system cannot say a claim is unsupported when it has lost the
    text the claim was made from.
    """

    def __init__(self, sha256: str, cause_kind: Literal["missing", "corrupt"], detail: str) -> None:
        super().__init__(
            f"cannot re-check a claim against snapshot {sha256!r}: the snapshot is "
            f"{cause_kind} ({detail})"
        )
        self.sha256 = sha256
        self.cause_kind = cause_kind
        self.detail = detail


class LedgerVersionError(LedgerError):
    """A claim or verdict does not fit the ledger's existing history."""


class ClaimRejectedError(LedgerError):
    """A claim was offered whose quote does not exist in the snapshot."""


class _ClaimLine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record: Literal["claim"] = "claim"
    claim: Claim


class _VerdictLine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record: Literal["verdict"] = "verdict"
    verdict: VerdictVersion


class _ExtractionLine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    record: Literal["extraction"] = "extraction"
    extraction: ExtractionAudit


class LedgerSummary(BaseModel):
    """Counts over one run's ledger, all zero-filled so a report never shows a gap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    claims: int = Field(ge=0)
    verdicts: int = Field(ge=0)
    by_verdict: dict[str, int]
    by_method: dict[str, int]
    guards: dict[str, int]
    unvalidated: int = Field(ge=0)
    challenged: int = Field(ge=0)
    supported: int = Field(ge=0)
    extraction_runs: int = Field(ge=0)
    extracted: int = Field(ge=0)
    rejected_extraction: int = Field(ge=0)
    rejected_by_reason: dict[str, int]


class LedgerStore:
    """One run's ledger file, plus the writes and reads that keep it honest."""

    def __init__(
        self,
        ledger_dir: str | Path,
        run_id: str,
        *,
        trace: TraceSink | None = None,
        snapshots: object | None = None,
        validator: VerdictFn | None = None,
    ) -> None:
        if not _RUN_ID_RE.fullmatch(run_id):
            raise LedgerError(f"{run_id!r} is not a usable run id")
        self.ledger_dir = Path(ledger_dir)
        self.run_id = run_id
        self.path = self.ledger_dir / RUNS_DIRNAME / run_id / LEDGER_FILENAME
        self._trace = trace
        self._snapshots = snapshots
        self._validator = validator
        self._mutex = threading.Lock()
        self._loaded = False
        self._claims: dict[str, Claim] = {}
        self._order: list[str] = []
        self._versions: dict[str, list[VerdictVersion]] = {}
        self._audits: list[ExtractionAudit] = []

    # -- wiring ------------------------------------------------------------

    @property
    def snapshots(self) -> object | None:
        """The snapshot store a challenge reads from, if one is wired."""
        return self._snapshots

    def with_validator(self, validator: VerdictFn) -> LedgerStore:
        """Return a copy of this store wired to a validator (same run, same file)."""
        return LedgerStore(
            self.ledger_dir,
            self.run_id,
            trace=self._trace,
            snapshots=self._snapshots,
            validator=validator,
        )

    # -- write path --------------------------------------------------------

    def add_claim(
        self,
        claim: Claim,
        *,
        snapshot_text: str | None = None,
        reuse: bool = False,
    ) -> Claim:
        """Append a claim. With ``snapshot_text``, re-prove its quote first.

        The extractor already resolved the quote before building the record; this
        second check is the wall, not the door: a caller that assembles a
        :class:`Claim` by hand cannot write a quote the snapshot does not
        contain, and cannot name an offset the snapshot disagrees with.

        ``reuse=True`` is how a resumed extraction stays idempotent: a claim id
        is derived from ``(source_id, text)``, so an identical record already in
        the ledger *is* this claim, and returning it writes nothing. A different
        record that happens to share the id is still a conflict and raises.
        """
        if claim.run_id != self.run_id:
            raise LedgerVersionError(
                f"claim {claim.claim_id} belongs to run {claim.run_id!r}, "
                f"but this ledger is run {self.run_id!r}"
            )
        with self._mutex:
            self._ensure_loaded()
            existing = self._claims.get(claim.claim_id)
            if existing is not None:
                if reuse and existing.model_dump(exclude={"created_at"}) == claim.model_dump(
                    exclude={"created_at"}
                ):
                    return existing
                raise LedgerVersionError(f"claim {claim.claim_id} is already in the ledger")
            if snapshot_text is not None:
                self._verify_claim(claim, snapshot_text)
            self._append(_ClaimLine(claim=claim).model_dump_json())
            self._claims[claim.claim_id] = claim
            self._order.append(claim.claim_id)
            self._versions.setdefault(claim.claim_id, [])
        return claim

    def add_verdict(self, verdict: VerdictVersion) -> VerdictVersion:
        """Append the next version of a claim's verdict.

        The version number has to be exactly one past the highest existing
        version. A caller cannot skip, reuse or renumber history; a challenge
        computes it from what is on disk.
        """
        with self._mutex:
            self._ensure_loaded()
            claim = self._claims.get(verdict.claim_id)
            if claim is None:
                raise LedgerVersionError(
                    f"claim {verdict.claim_id} is not in this ledger; a verdict cannot "
                    "precede its claim"
                )
            if verdict.checked_against_sha256 != claim.source_sha256:
                raise LedgerVersionError(
                    f"verdict for {claim.claim_id} was checked against "
                    f"{verdict.checked_against_sha256}, but the claim's source is "
                    f"{claim.source_sha256}"
                )
            expected = len(self._versions[claim.claim_id]) + 1
            if verdict.version != expected:
                raise LedgerVersionError(
                    f"claim {claim.claim_id} is at version {expected - 1}; "
                    f"a new verdict must be version {expected}, not {verdict.version}"
                )
            self._append(_VerdictLine(verdict=verdict).model_dump_json())
            self._versions[claim.claim_id].append(verdict)
        return verdict

    def record_extraction(self, audit: ExtractionAudit) -> ExtractionAudit:
        """Append what one extraction attempt produced, including its rejects.

        An audit identical to one already recorded is the same attempt resumed
        after a crash, not a second attempt, so it is not appended twice: the
        rejected count would otherwise inflate on every resume. ``created_at``
        is ignored in the comparison because it is the only field that differs.
        """
        if audit.run_id != self.run_id:
            raise LedgerVersionError(
                f"extraction audit belongs to run {audit.run_id!r}, not {self.run_id!r}"
            )
        key = audit.model_dump(exclude={"created_at"})
        with self._mutex:
            self._ensure_loaded()
            for existing in self._audits:
                if existing.model_dump(exclude={"created_at"}) == key:
                    return existing
            self._append(_ExtractionLine(extraction=audit).model_dump_json())
            self._audits.append(audit)
        return audit

    def challenge(self, claim: Claim) -> VerdictVersion:
        """Re-validate a stored claim against its snapshot and append the next version.

        Earlier versions are not touched: the new record is a new line. The
        validator receives the text re-read from the snapshot store, so the
        challenge is against the same evidence the claim was made from, not
        against a live page that may have changed since.
        """
        if self._validator is None:
            raise LedgerError(
                "this ledger has no validator wired, so it cannot challenge a claim"
            )
        with self._mutex:
            self._ensure_loaded()
            stored = self._claims.get(claim.claim_id)
            if stored is None:
                raise LedgerVersionError(f"claim {claim.claim_id} is not in this ledger")
            if stored.source_sha256 != claim.source_sha256:
                raise LedgerVersionError(
                    f"claim {claim.claim_id} was made from {stored.source_sha256}, "
                    f"not {claim.source_sha256}"
                )
            version = len(self._versions[claim.claim_id]) + 1
        text = self._read_snapshot(stored.source_sha256)
        record = self._validator(stored, text)
        final = VerdictVersion.model_validate({**record.model_dump(), "version": version})
        return self.add_verdict(final)

    def _read_snapshot(self, sha256: str) -> str:
        snapshots = self._snapshots
        if snapshots is None:
            raise LedgerSnapshotError(sha256, "missing", "this ledger has no snapshot store wired")
        get = getattr(snapshots, "get", None)
        if not callable(get):  # pragma: no cover - defensive on a wrong wiring
            raise LedgerSnapshotError(sha256, "missing", "the wired store has no get()")
        try:
            text = get(sha256)
        except Exception as exc:
            kind = _snapshot_cause(exc)
            raise LedgerSnapshotError(sha256, kind, str(exc)) from exc
        if not isinstance(text, str):  # pragma: no cover - defensive on a wrong wiring
            raise LedgerSnapshotError(sha256, "corrupt", "the store returned no text")
        return text

    # -- read path ---------------------------------------------------------

    def claims(self) -> list[Claim]:
        """Every claim in the order it was recorded."""
        with self._mutex:
            self._ensure_loaded()
            return [self._claims[claim_id] for claim_id in self._order]

    def verdicts(self, claim_id: str) -> list[VerdictVersion]:
        """Every verdict version for one claim, oldest first."""
        with self._mutex:
            self._ensure_loaded()
            return list(self._versions.get(claim_id, ()))

    def latest(self, claim_id: str) -> VerdictVersion | None:
        """The highest version for one claim, or ``None`` when unvalidated."""
        versions = self.verdicts(claim_id)
        return max(versions, key=lambda version: version.version) if versions else None

    def record(self, claim_id: str) -> ClaimRecord | None:
        """One claim together with its verdict history."""
        claim = self._claim(claim_id)
        if claim is None:
            return None
        return ClaimRecord(claim=claim, versions=tuple(self.verdicts(claim_id)))

    def records(self) -> list[ClaimRecord]:
        return [ClaimRecord(claim=claim, versions=tuple(self.verdicts(claim.claim_id))) for claim in self.claims()]

    def supported_claims(self) -> list[Claim]:
        """Claims whose latest verdict is ``supported`` (an earlier one does not count)."""
        records = self.records()
        return [record.claim for record in records if record.is_supported()]

    def audits(self) -> list[ExtractionAudit]:
        with self._mutex:
            self._ensure_loaded()
            return list(self._audits)

    def summary(self) -> LedgerSummary:
        """Counts by verdict, by method and by guard, plus what extraction rejected."""
        with self._mutex:
            self._ensure_loaded()
            by_verdict: dict[str, int] = {verdict: 0 for verdict in VERDICTS}
            by_method: dict[str, int] = {method: 0 for method in METHODS}
            guards: dict[str, int] = {method: 0 for method in GUARD_METHODS}
            verdicts = 0
            challenged = 0
            for claim_id in self._order:
                versions = self._versions.get(claim_id, [])
                if len(versions) > 1:
                    challenged += 1
                for version in versions:
                    verdicts += 1
                    by_verdict[version.verdict] += 1
                    by_method[version.method] += 1
                    if version.method in guards:
                        guards[version.method] += 1
            rejected_by_reason: dict[str, int] = {}
            for audit in self._audits:
                for reason, count in audit.rejected_by_reason.items():
                    rejected_by_reason[reason] = rejected_by_reason.get(reason, 0) + count
            unvalidated = sum(1 for claim_id in self._order if not self._versions.get(claim_id))
            return LedgerSummary(
                run_id=self.run_id,
                claims=len(self._order),
                verdicts=verdicts,
                by_verdict=by_verdict,
                by_method=by_method,
                guards=guards,
                unvalidated=unvalidated,
                challenged=challenged,
                supported=by_verdict["supported"],
                extraction_runs=len(self._audits),
                extracted=sum(audit.kept for audit in self._audits),
                rejected_extraction=sum(audit.rejected_count for audit in self._audits),
                rejected_by_reason=rejected_by_reason,
            )

    # -- internals ---------------------------------------------------------

    def delete(self) -> int:
        """Remove this run's ledger file, and its directory when now empty.

        Returns the number of lines removed. The shared snapshot objects are
        deliberately untouched: another run's ledger may cite the same capture,
        and ``mas cache prune`` owns that decision (phase 37).
        """
        lines = 0
        if self.path.is_file():
            with self.path.open("rb") as handle:
                lines = sum(1 for _ in handle)
            self.path.unlink()
        with suppress(OSError):
            self.path.parent.rmdir()
        return lines

    def _claim(self, claim_id: str) -> Claim | None:
        with self._mutex:
            self._ensure_loaded()
            return self._claims.get(claim_id)

    def _append(self, payload: str) -> None:
        append_json_line(self.path, payload)

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        for raw in iter_json_lines(self.path):
            kind = raw.get("record")
            try:
                if kind == "claim":
                    claim = _ClaimLine.model_validate(raw).claim
                    if claim.run_id != self.run_id:
                        break
                    self._claims[claim.claim_id] = claim
                    self._order.append(claim.claim_id)
                    self._versions.setdefault(claim.claim_id, [])
                elif kind == "verdict":
                    verdict = _VerdictLine.model_validate(raw).verdict
                    if verdict.claim_id not in self._claims:
                        break
                    self._versions[verdict.claim_id].append(verdict)
                elif kind == "extraction":
                    audit = _ExtractionLine.model_validate(raw).extraction
                    if audit.run_id != self.run_id:
                        break
                    self._audits.append(audit)
                else:
                    break
            except ValueError:
                break
        self._loaded = True

    def _verify_claim(self, claim: Claim, snapshot_text: str) -> None:
        try:
            match = find_quote(snapshot_text, claim.quote)
        except QuoteTooShortError as exc:
            raise ClaimRejectedError(
                f"claim {claim.claim_id} quotes {claim.quote!r}, which is too weak: {exc}"
            ) from exc
        if match is None:
            raise ClaimRejectedError(
                f"claim {claim.claim_id} quotes text that is not in snapshot "
                f"{claim.source_sha256}: {claim.quote!r}"
            )
        if match.offset != claim.quote_offset:
            raise ClaimRejectedError(
                f"claim {claim.claim_id} records offset {claim.quote_offset}, but its quote "
                f"starts at {match.offset} in the snapshot"
            )


def _snapshot_cause(exc: Exception) -> Literal["missing", "corrupt"]:
    name = type(exc).__name__
    if "NotFound" in name:
        return "missing"
    return "corrupt"


def read_run_ledger(ledger_dir: str | Path, run_id: str) -> LedgerStore:
    """Open an existing run's ledger for reading (or an empty one if it is new)."""
    return LedgerStore(ledger_dir, run_id)


def iter_raw_lines(store: LedgerStore) -> Iterator[dict[str, object]]:
    """Every line of the ledger file as a raw object, for tests and forensics."""
    return iter_json_lines(store.path)
