"""The claim and verdict records, and the guard that makes a verdict mean something.

Two rules shape this module.

**A quote is evidence only if it is in the snapshot.** Every claim and every
verdict carries a verbatim quote and the offset where it starts in the captured
text. :func:`finalise_verdict` is the only way to produce a verdict with
``method="model"``: it resolves the validator's quote against the snapshot with
:func:`~mas.ledger.verify.find_quote`, and anything that does not resolve comes
back as ``insufficient_evidence`` with a guard reason that says exactly what was
wrong. A model cannot talk its way past that check, because the model's words
are not what the check reads.

**A verdict is a version, not a field.** A claim's history is a list of
:class:`VerdictVersion` records, each with its own version number. A challenge
appends; nothing is edited in place, so a reader can always see what was
believed before and what changed.

``method`` records how the verdict was reached, because a reader comparing two
verdicts needs to know whether the validator saw the whole document, saw only a
window, or was overruled by the guard. It is the one field that explains the
difference between "the model said insufficient" and "the model said supported
and the quote was not there".
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mas.contracts import VERDICTS, Verdict, format_ts, utc_now
from mas.ledger.verify import (
    QuoteTooShortError,
    find_quote,
    quote_at_offset,
)

Method = Literal["model", "guard:quote_not_found", "guard:invalid_output", "guard:window"]
"""How a verdict was reached. ``guard:window`` can accompany a real verdict."""

METHODS: Final[tuple[Method, ...]] = (
    "model",
    "guard:quote_not_found",
    "guard:invalid_output",
    "guard:window",
)

GUARD_METHODS: Final[tuple[Method, ...]] = (
    "guard:quote_not_found",
    "guard:invalid_output",
    "guard:window",
)

_REJECTING_GUARDS: Final[frozenset[str]] = frozenset(
    {"guard:quote_not_found", "guard:invalid_output"}
)
"""These two replace the validator's verdict outright; ``guard:window`` does not."""

_FABRICATED: Final[frozenset[str]] = frozenset({"supported", "contradicted"})
"""Verdicts that assert an answer and therefore cannot exist without a quote."""

_SHA256_PATTERN: Final = r"^[0-9a-f]{64}$"
_ULID_PATTERN: Final = r"[0-9A-HJKMNP-TV-Z]{26}"
_CLAIM_ID_PATTERN: Final = rf"^c_{_ULID_PATTERN}$"
_SOURCE_ID_PATTERN: Final = rf"^s_{_ULID_PATTERN}$"


class SnapshotText(BaseModel):
    """The exact text a model was shown, plus the capture and address that own it.

    Nothing in this module reads the disk: an agent receives this value and the
    verify guard runs against ``text``. ``source_id`` and ``sha256`` are copied
    onto every record so a verdict remains checkable after the run is over.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str = Field(pattern=_SOURCE_ID_PATTERN)
    sha256: str = Field(pattern=_SHA256_PATTERN)
    text: str


class Claim(BaseModel):
    """One sentence a run says a source asserted, with the words that prove it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str = Field(pattern=_CLAIM_ID_PATTERN)
    run_id: str = Field(min_length=1)
    source_id: str = Field(pattern=_SOURCE_ID_PATTERN)
    source_sha256: str = Field(pattern=_SHA256_PATTERN)
    text: str = Field(min_length=1)
    quote: str = Field(min_length=1)
    quote_offset: int = Field(ge=0)
    extracted_by: str = Field(min_length=1)
    extracted_at: str = ""
    """When the extraction that produced this claim ran (phase 16).

    For a fresh claim it is this run's moment. For a reused claim it is the
    earlier run's, because that is when the model was actually asked; the
    record's own ``created_at`` still says when this run wrote it.
    """
    reused: bool = False
    """True when this run read the claim from an extraction record, not a call."""
    created_at: str = Field(default_factory=lambda: format_ts(utc_now()))


class VerdictVersion(BaseModel):
    """One validator's answer about one claim, at one version.

    The construction invariant is checked here, without the snapshot:

    * a rejecting guard always carries ``insufficient_evidence`` and no evidence;
    * ``supported`` and ``contradicted`` always carry a quote and its offset;
    * a quote and an offset always appear together.

    The correspondence between the quote and the offset *in the snapshot* cannot
    be checked from the record alone; :func:`finalise_verdict` does that, and it
    is the only supported way to build this model.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str = Field(pattern=_CLAIM_ID_PATTERN)
    version: int = Field(ge=1)
    verdict: Verdict
    reason: str = Field(min_length=1)
    validator_model: str = Field(min_length=1)
    evidence_quote: str | None = None
    evidence_offset: int | None = Field(default=None, ge=0)
    checked_against_sha256: str = Field(pattern=_SHA256_PATTERN)
    method: Method
    created_at: str = Field(default_factory=lambda: format_ts(utc_now()))

    @model_validator(mode="after")
    def _evidence_matches_method(self) -> VerdictVersion:
        if (self.evidence_quote is None) != (self.evidence_offset is None):
            raise ValueError("a verdict carries both an evidence quote and its offset, or neither")
        if self.method in _REJECTING_GUARDS:
            if self.verdict != "insufficient_evidence":
                raise ValueError(
                    f"{self.method} always records insufficient_evidence, not {self.verdict!r}"
                )
            if self.evidence_quote is not None:
                raise ValueError(f"{self.method} cannot carry a quote it failed to find")
        if self.verdict in _FABRICATED and not self.evidence_quote:
            raise ValueError(
                f"verdict {self.verdict!r} asserts an answer and needs an evidence quote"
            )
        return self


class ClaimRecord(BaseModel):
    """A claim and every verdict ever recorded about it, oldest version first."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim: Claim
    versions: tuple[VerdictVersion, ...] = ()

    def latest(self) -> VerdictVersion | None:
        """The highest version, or ``None`` when the claim is unvalidated."""
        if not self.versions:
            return None
        return max(self.versions, key=lambda version: version.version)

    def is_supported(self) -> bool:
        latest = self.latest()
        return latest is not None and latest.verdict == "supported"

    @property
    def state(self) -> Verdict | Literal["unvalidated"]:
        """The latest verdict, or ``unvalidated`` when none was recorded.

        ``unvalidated`` is not a verdict and must never be rendered as one: a
        claim with no verdict was not judged, which is different from being
        judged insufficient.
        """
        latest = self.latest()
        return "unvalidated" if latest is None else latest.verdict


class ExtractionAudit(BaseModel):
    """What one extraction attempt produced, including what it threw away.

    Persisted so a summary can say "three quotes were fabricated here" after the
    run is over. Without it the ledger would only show the claims that survived,
    and a source that produced nothing but fabrications would look like a source
    that had nothing to say.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    source_id: str = Field(pattern=_SOURCE_ID_PATTERN)
    source_sha256: str = Field(pattern=_SHA256_PATTERN)
    extracted_by: str = Field(min_length=1)
    requested: int = Field(ge=0)
    kept: int = Field(ge=0)
    rejected_count: int = Field(ge=0)
    rejected_by_reason: dict[str, int] = Field(default_factory=dict)
    rejected_texts: list[str] = Field(default_factory=list)
    attempt: int = Field(default=1, ge=1)
    """1 for one call, 2 for the coverage floor's stricter retry (phase 16)."""
    reused: bool = False
    """True when this run resolved the extraction from a stored record."""
    created_at: str = Field(default_factory=lambda: format_ts(utc_now()))


def _guarded(  # noqa: PLR0913 - one argument per field of the record
    *,
    claim_id: str,
    version: int,
    validator_model: str,
    reason: str,
    method: Method,
    checked_against_sha256: str,
) -> VerdictVersion:
    """Build the record the guard path produces: no verdict, no evidence, a reason."""
    return VerdictVersion(
        claim_id=claim_id,
        version=version,
        verdict="insufficient_evidence",
        reason=reason,
        validator_model=validator_model,
        evidence_quote=None,
        evidence_offset=None,
        checked_against_sha256=checked_against_sha256,
        method=method,
    )


def finalise_verdict(  # noqa: PLR0911, PLR0913 - one guard return each, one arg per field
    *,
    claim: Claim,
    version: int,
    snapshot_text: str,
    verdict: str,
    reason: str,
    validator_model: str,
    evidence_quote: str | None = None,
    evidence_offset: int | None = None,
    visible: Sequence[tuple[int, int]] | None = None,
) -> VerdictVersion:
    """Turn a validator's answer into a record, or into a guard reason.

    This is the choke point. A ``supported`` or ``contradicted`` verdict exists
    only when the quote it cites is found in ``snapshot_text`` at an offset that
    matches, and (when ``visible`` is given) inside the part of the document the
    validator actually saw.

    ``visible`` is the list of ranges the prompt contained; ``None`` means the
    whole document. When it is not ``None`` the verdict records
    ``method="guard:window"``, because a reader is entitled to know the validator
    was not shown everything.
    """
    wanted = verdict.strip().lower()
    if wanted not in VERDICTS:
        return _guarded(
            claim_id=claim.claim_id,
            version=version,
            validator_model=validator_model,
            reason=(
                f"the validator returned the unknown verdict {verdict!r}; expected one of "
                + ", ".join(VERDICTS)
            ),
            method="guard:invalid_output",
            checked_against_sha256=claim.source_sha256,
        )
    written_reason = reason.strip()
    if not written_reason:
        return _guarded(
            claim_id=claim.claim_id,
            version=version,
            validator_model=validator_model,
            reason="the validator returned no reason, so the verdict cannot be reviewed",
            method="guard:invalid_output",
            checked_against_sha256=claim.source_sha256,
        )

    quoted = (evidence_quote or "").strip()
    if wanted in _FABRICATED and not quoted:
        return _guarded(
            claim_id=claim.claim_id,
            version=version,
            validator_model=validator_model,
            reason=(
                f"the validator returned {wanted!r} with no evidence quote; "
                "an answer without a quote cannot be checked"
            ),
            method="guard:invalid_output",
            checked_against_sha256=claim.source_sha256,
        )

    match_text: str | None = None
    match_offset: int | None = None
    if quoted:
        try:
            match = find_quote(snapshot_text, quoted)
        except QuoteTooShortError as exc:
            return _guarded(
                claim_id=claim.claim_id,
                version=version,
                validator_model=validator_model,
                reason=f"the evidence quote is too weak to be evidence: {exc}",
                method="guard:quote_not_found",
                checked_against_sha256=claim.source_sha256,
            )
        if match is None:
            return _guarded(
                claim_id=claim.claim_id,
                version=version,
                validator_model=validator_model,
                reason=(
                    "the evidence quote is not present in the snapshot "
                    "(whitespace-normalised, case-sensitive); the validator did not "
                    "quote the source it was shown"
                ),
                method="guard:quote_not_found",
                checked_against_sha256=claim.source_sha256,
            )
        if evidence_offset is not None and not quote_at_offset(
            snapshot_text, evidence_offset, quoted
        ):
            return _guarded(
                claim_id=claim.claim_id,
                version=version,
                validator_model=validator_model,
                reason=(
                    f"the recorded evidence offset {evidence_offset} does not hold the "
                    "quoted text in the snapshot, so the record and the source disagree"
                ),
                method="guard:quote_not_found",
                checked_against_sha256=claim.source_sha256,
            )
        if visible is not None:
            located = _locate_visible(snapshot_text, quoted, visible)
            if located is None:
                return _guarded(
                    claim_id=claim.claim_id,
                    version=version,
                    validator_model=validator_model,
                    reason=(
                        "the evidence quote exists in the snapshot but outside the window "
                        "the validator was shown, so it cannot have been read from its excerpt"
                    ),
                    method="guard:invalid_output",
                    checked_against_sha256=claim.source_sha256,
                )
            match_text, match_offset = located
        else:
            match_text = match.text
            match_offset = match.offset

    return VerdictVersion(
        claim_id=claim.claim_id,
        version=version,
        verdict=wanted,
        reason=written_reason,
        validator_model=validator_model,
        evidence_quote=match_text,
        evidence_offset=match_offset,
        checked_against_sha256=claim.source_sha256,
        method="guard:window" if visible is not None else "model",
    )


def _locate_visible(
    snapshot_text: str,
    quote: str,
    visible: Sequence[tuple[int, int]],
) -> tuple[str, int] | None:
    """Find the quote inside one of the ranges the validator actually saw.

    Returns ``(text, offset)`` with the offset in the full snapshot, or ``None``.
    Searching each range separately is what makes the check exact: a quote that
    straddles the end of the head is not visible even though it exists in the
    document, and a quote that repeats later in the window is visible even when
    its first occurrence is not.
    """
    for start, stop in visible:
        segment = snapshot_text[start:stop]
        match = find_quote(segment, quote)
        if match is not None:
            return match.text, start + match.offset
    return None


ConflictKind = Literal["value_mismatch", "cross_measure", "qualitative_contradiction"]
"""Two supported claims that disagree: same measure, different measures, or no
comparable number at all (``qualitative_contradiction``)."""

AmbiguityLabel = Literal["same_quantity", "different_measure"]
"""What the one ambiguity call may answer. It never says which value is right."""

QualitativeLabel = Literal["contradicts", "consistent", "unrelated"]
"""What the one qualitative judgement may answer about a candidate pair."""

CONFLICT_TOLERANCE: Final = 0.01
"""Relative difference above which two normalised values are a disagreement."""


class AmbiguityVerdict(BaseModel):
    """The label for a group whose members describe their measure differently."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: AmbiguityLabel
    reason: str = Field(min_length=1)
    method: Literal["model", "fallback"] = "model"
    model: str = ""


class QualitativeVerdict(BaseModel):
    """What the judgment said about one candidate pair, and how code checked it.

    ``contradicts`` is only ever kept when both quotes resolved in their own
    snapshots, at a real offset. A verdict without two locatable quotes is
    downgraded to ``unrelated`` with ``method="guard:quote_not_found"``, which is
    the same discipline the claim verdicts use: a model cannot assert a
    contradiction whose evidence it cannot point at.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    pair_id: str
    label: QualitativeLabel
    reason: str = Field(min_length=1)
    quote_a: str = ""
    quote_b: str = ""
    offset_a: int | None = Field(default=None, ge=0)
    offset_b: int | None = Field(default=None, ge=0)
    method: Literal["model", "guard:quote_not_found", "guard:invalid_output"] = "model"
    model: str = ""


class ConflictValue(BaseModel):
    """One side of a disagreement: the claim, its normalised value and its words."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str
    source_id: str
    value: float
    display: str
    text: str = ""
    quote: str = ""


class ConflictRecord(BaseModel):
    """Two or more supported claims that cannot all be true as written.

    There is no ``winner`` field, on purpose: a conflict is presented or
    omitted, never resolved by picking a value, averaging, or trusting the
    newer source. ``kind`` is ``value_mismatch`` when the claims describe the
    same measure and the numbers differ, ``cross_measure`` when the words
    around the numbers differ and a model judged them the same quantity anyway,
    and ``qualitative_contradiction`` when two claims cannot both be true but
    carry no comparable number at all. A qualitative record's ``judgement``
    carries the two quotes and their offsets; its values have no number.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    group_id: str
    kind: ConflictKind
    subject: str
    subject_label: str
    metric: str
    period: str
    period_label: str
    unit: str
    values: list[ConflictValue] = Field(min_length=2)
    relative_difference: float = 0.0
    tolerance: float = CONFLICT_TOLERANCE
    ambiguity: AmbiguityVerdict | None = None
    judgement: QualitativeVerdict | None = None

    @property
    def claim_ids(self) -> list[str]:
        return [item.claim_id for item in self.values]

    @property
    def sources(self) -> list[str]:
        return list(dict.fromkeys(item.source_id for item in self.values))

    def event_payload(self) -> dict[str, object]:
        """The ``claim.conflict`` body, additive to the trace contract."""
        return {
            "group_id": self.group_id,
            "kind": self.kind,
            "claim_ids": self.claim_ids,
            "sources": self.sources,
            "values": [item.value for item in self.values],
            "displays": [item.display for item in self.values],
            "subject": self.subject,
            "metric": self.metric,
            "period": self.period,
            "relative_difference": round(self.relative_difference, 6),
            "tolerance": self.tolerance,
        }
