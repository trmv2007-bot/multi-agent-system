"""The v2 run/event contract.

Everything observable in v2 is a :class:`RunEvent` appended to a run's trace.
This module fixes that wire format once: the envelope, one event class and one
payload model per kind, the ID scheme, and the four-value verdict vocabulary.

Two rules shape the design:

* Writers are strict. Building an event validates its payload against the
  model declared for that kind, so a misspelled field fails at the call site
  instead of producing a trace nobody can query later.
* Readers are tolerant. A kind this build does not know comes back as
  :class:`UnknownEvent` with every field preserved, so a trace written by a
  newer build still reads here. That is what lets the trace outlive the code
  that wrote it.

Note that ``run.failed``, ``model.retry`` and ``model.failure`` carry a payload
field named ``kind`` that is the *failure* kind. The envelope's ``kind`` is the
event kind; the two are deliberately separate namespaces.

See ``docs/CONTRACTS.md`` for the event table, ordering guarantee and the SSE
framing rules built on top of this module.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_serializer,
    field_validator,
)

SCHEMA_VERSION: Final[int] = 1

Verdict = Literal["supported", "contradicted", "insufficient_evidence", "ambiguous"]
"""The only claim verdicts v2 emits. There is no confidence score."""

VERDICTS: Final[tuple[Verdict, ...]] = (
    "supported",
    "contradicted",
    "insufficient_evidence",
    "ambiguous",
)

EMPTY_DIGEST: Final[str] = hashlib.sha256(b"").hexdigest()


class ContractError(Exception):
    """Base class for contract violations raised before anything is written."""


class UnknownEventKindError(ContractError):
    """A writer tried to emit a kind this build has no event class for."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"unknown event kind {kind!r}; update the contract first")
        self.kind = kind


class PayloadContractError(ContractError):
    """A payload does not match the model declared for its kind."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(f"invalid payload for {kind!r}: {detail}")
        self.kind = kind
        self.detail = detail


# ---------------------------------------------------------------------------
# Identifiers
# ---------------------------------------------------------------------------

_ULID_ALPHABET: Final = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_TIME_WIDTH: Final = 10
_ULID_RANDOM_WIDTH: Final = 16
_ULID_MAX_RANDOM: Final = (1 << 80) - 1


def _base32_encode(value: int, width: int) -> str:
    chars = []
    for _ in range(width):
        chars.append(_ULID_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def _base32_decode(value: str) -> int:
    decoded = 0
    for char in value:
        if char not in _ULID_ALPHABET:
            raise ValueError(f"not a ULID character: {char!r}")
        decoded = (decoded << 5) | _ULID_ALPHABET.index(char)
    return decoded


class _MonotonicUlid:
    """A ULID generator that never repeats or goes backwards.

    Within one millisecond the 80 random bits are incremented instead of
    redrawn, so two ids produced by this process always sort in creation
    order. If 2**80 ids are somehow produced inside one millisecond the
    generator borrows the next millisecond rather than wrap.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_ms = -1
        self._last_random = 0

    def next(self) -> str:
        with self._lock:
            now_ms = time.time_ns() // 1_000_000
            if now_ms > self._last_ms:
                self._last_ms = now_ms
                self._last_random = secrets.randbits(80)
            else:
                self._last_random += 1
                if self._last_random > _ULID_MAX_RANDOM:
                    self._last_ms += 1
                    self._last_random = 0
            return _base32_encode(self._last_ms, _ULID_TIME_WIDTH) + _base32_encode(
                self._last_random, _ULID_RANDOM_WIDTH
            )


_ULIDS = _MonotonicUlid()


def new_ulid() -> str:
    """Return a 26-character Crockford base32 ULID, monotonic per process."""
    return _ULIDS.next()


def ulid_time_ms(value: str) -> int:
    """Decode the 48-bit millisecond timestamp from a ULID."""
    if len(value) < _ULID_TIME_WIDTH:
        raise ValueError(f"not a ULID: {value!r}")
    return _base32_decode(value[:_ULID_TIME_WIDTH])


def new_run_id() -> str:
    return "run_" + new_ulid()


def new_source_id() -> str:
    return "s_" + new_ulid()


def new_claim_id() -> str:
    return "c_" + new_ulid()


def derived_claim_id(source_id: str, text: str) -> str:
    """A claim id that depends on what the claim says, not on when it was made.

    ``c_`` + 26 Crockford base32 characters holding the first 128 bits of
    SHA-256 over ``source_id`` and the whitespace-normalised claim text. Two
    consequences matter in phase 3:

    * a resume that re-extracts a source after a crash produces the same ids, so
      the ledger reuses the claims it already has instead of duplicating them;
    * a replay of a recorded run produces the same ids, so the answer's
      ``[c_...]`` markers and the verdicts can be compared exactly.

    It is deliberately not a ULID: the id names the claim, and a claim is the
    same claim whenever the same sentence is extracted from the same capture.
    """
    normalised = " ".join(text.split())
    payload = f"{source_id}\x00{normalised}".encode()
    value = int.from_bytes(hashlib.sha256(payload).digest()[:16], "big")
    return "c_" + _base32_encode(value, _ULID_RANDOM_WIDTH + _ULID_TIME_WIDTH)


def digest(value: str | bytes) -> str:
    """SHA-256 hex digest, used for input and argument fingerprints."""
    body = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(body).hexdigest()


# ---------------------------------------------------------------------------
# Payload models — one per event kind
# ---------------------------------------------------------------------------


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class LinkReportPayload(_Payload):
    """One link of one model call, as the run state records it.

    Additive in phase 23: the terminal trace event carries the same account the
    run state and the CLI show, so none of the three can disagree.
    """

    provider: str
    model: str
    kind: str = ""
    attempts: int = Field(default=0, ge=0)
    retried: bool = False
    skipped: bool = False
    served: bool = False
    reason: str = ""


class ModelCallPayload(_Payload):
    """One model call that did not go cleanly, for a terminal trace event."""

    role: str
    outcome: str
    attempts: int = Field(default=0, ge=0)
    last_kind: str = ""
    links: list[LinkReportPayload] = Field(default_factory=list)


class RunStartedPayload(_Payload):
    mode: str
    input_digest: str
    # Additive (phase 7): whether this run was created with computer use
    # explicitly allowed. False is the default and the only value a research or
    # build run can have; a computer run records True here and in its state.
    allow_computer: bool = False


class RunFinishedPayload(_Payload):
    status: str
    duration_ms: int = Field(ge=0)
    cost_usd: float | None = None
    # Phase 22 (additive): the stable codes behind ``status == "degraded"``,
    # so the terminal trace names the cause instead of only the badge.
    degraded_causes: list[str] = Field(default_factory=list)
    # Phase 23 (additive): every role call that retried, skipped a link or
    # fell back. Empty on a run whose first link always answered.
    model_calls: list[ModelCallPayload] = Field(default_factory=list)


class RunFailedPayload(_Payload):
    kind: str
    message: str
    # Phase 23 (additive): the same account ``run.failed`` carries in its
    # message, structured, so a reader can tell which link failed and why
    # without parsing prose.
    model_calls: list[ModelCallPayload] = Field(default_factory=list)


class RunCancelledPayload(_Payload):
    by: str


class RunResumedPayload(_Payload):
    """A run continued from the node it stopped at (phase 39).

    ``from_node`` is the first node with no completed row, ``status_before`` is
    what the run was when the resume started, ``attempt`` counts resumes on this
    run, and ``completed`` says how much of the graph was already done and is
    therefore not re-run.
    """

    from_node: str
    status_before: str
    attempt: int = Field(ge=1)
    completed: list[str] = Field(default_factory=list)


class PhaseStartedPayload(_Payload):
    phase: str


class PhaseFinishedPayload(_Payload):
    phase: str
    ok: bool
    duration_ms: int = Field(ge=0)


class ModelRequestPayload(_Payload):
    role: str
    provider: str
    model: str
    attempt: int = Field(ge=1)
    prompt_tokens_est: int = Field(ge=0)


class ModelResponsePayload(_Payload):
    role: str
    provider: str
    model: str
    attempt: int = Field(ge=1)
    latency_ms: int = Field(ge=0)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    cost_usd: float | None = None
    outcome: Literal["ok", "repaired"]
    # Additive to the phase-0 row. ``text_sha256`` addresses the response text
    # in ``<trace_dir>/objects/<sha256>.txt``; ``prompt_sha256`` addresses the
    # exact messages that produced it. Together they make a replay deterministic:
    # a recorded answer is matched to the prompt it answered, never to "the next
    # call". Both are optional so older traces stay valid.
    text_sha256: str | None = None
    prompt_sha256: str | None = None


class ModelRetryPayload(_Payload):
    role: str
    provider: str
    model: str
    attempt: int = Field(ge=1)
    kind: str
    delay_ms: int = Field(ge=0)


class ModelFailurePayload(_Payload):
    role: str
    provider: str
    model: str
    kind: str
    attempts: int = Field(ge=1)
    fell_back_to: str | None = None


class ModelSkipPayload(_Payload):
    """A link the breaker removed from this call's chain, before it was tried.

    Additive in phase 23. ``kind`` is the last failure the breaker saw on that
    link; ``attempts`` are always zero, which is why this is its own event
    rather than a ``model.failure`` with a relaxed count.
    """

    role: str
    provider: str
    model: str
    kind: str
    reason: str = ""
    fell_back_to: str | None = None


class ToolCallPayload(_Payload):
    tool: str
    effect: str
    args_digest: str


class ToolResultPayload(_Payload):
    tool: str
    ok: bool
    duration_ms: int = Field(ge=0)
    bytes: int = Field(ge=0)


class SourceCapturedPayload(_Payload):
    source_id: str
    url: str
    status: int
    sha256: str
    bytes: int = Field(ge=0)


class SourceAnalysedPayload(_Payload):
    """One captured page that an extract call finished reading (phase 13).

    ``claims`` is the count that entered the ledger, and zero is a real
    analysis: the page was read and asserted nothing quotable. ``seconds`` is
    the extract call's wall clock, useful when a later reservation is tuned.
    """

    source_id: str
    url: str = ""
    claims: int = Field(default=0, ge=0)
    seconds: float = Field(default=0.0, ge=0.0)


class SourceUnanalysedPayload(_Payload):
    """One captured page the run could not read, and why (phase 13).

    ``reason`` is the short word the CLI and the dashboard show (``deadline``,
    ``timeout``, ``auth``, ``snapshot``, ...); ``detail`` is the exception text
    for a reader that needs the whole failure.
    """

    source_id: str
    url: str = ""
    reason: str = ""
    detail: str = ""


class SourceReusedPayload(_Payload):
    """One page a run took from the cache instead of the network (phase 15).

    ``age_s`` is the capture's age at the moment of reuse, and it is the number
    the answer's evidence carries: a reused page is older than the run, and the
    trace says by how much. ``source_id`` names the *earlier* capture, which is
    also the capture the claims of this run cite.
    """

    url: str
    sha256: str
    age_s: int = Field(ge=0)
    source_id: str = ""
    inherited_from: str = ""
    """The parent run whose capture this is, on a follow-up (phase 32).

    Empty on a capture the source cache served for an ordinary run. A follow-up
    that inherits a parent's capture sets it, so the trace says which run's
    evidence the child reused; the claims drawn from it are still the child's.
    """


class SourceCacheMissedPayload(_Payload):
    """A URL the cache had a record for and could not use (phase 15).

    Only the interesting misses are events: ``stale`` (outside the window),
    ``corrupt`` (the object no longer hashes to its address), ``missing`` (the
    object is gone) and ``challenge`` (the object is a browser interstitial an
    older build stored). A URL the cache has never seen is the ordinary first
    fetch and is not announced, so this event always means "there was
    something, and it was not usable".
    """

    url: str
    reason: str
    age_s: int | None = None


class SourceFetchRetryPayload(_Payload):
    """A capture that timed out and got one bounded second attempt (phase 25).

    ``reason`` is the tool error kind that triggered it: ``timeout`` for the
    registry's own deadline, ``failed`` for an httpx timeout inside the tool
    (the cause carries the real kind). Nothing else is retried.
    """

    url: str
    reason: str


class CacheBypassedPayload(_Payload):
    """A run that refused the cache on purpose (phase 15).

    ``reason`` is ``fresh``: the run was started with ``--fresh`` or
    ``{"fresh": true}``. Recorded so a run's own trace explains why it fetched
    pages the ledger already had.
    """

    reason: str
    max_age_s: float = 0.0


class ClaimExtractedPayload(_Payload):
    claim_id: str
    text: str
    source_id: str
    reused: bool = False
    """True when this run read the claim from an extraction record (phase 16)."""


class ClaimReattachedPayload(_Payload):
    """One claim moved from a directive that repeats a decision to the page stating it.

    Phase 31: the text, the replaced claim id, the source it came from and the
    source it now cites. ``quote`` is the captured decision sentence the claim
    was reattached to; ``shared_terms`` are the claim's own terms the ranker
    found in it, so the choice is checkable after the run.
    """

    claim_id: str
    replaced: str
    from_source: str
    to_source: str
    quote: str
    score: int = Field(default=0, ge=0)
    shared_terms: list[str] = Field(default_factory=list)


class ClaimsReusedPayload(_Payload):
    """A source whose claim set this run read instead of asking the model (phase 16).

    ``sha256`` is the snapshot the extraction was made from, ``count`` the number
    of claims recorded against this run, and ``extracted_at``/``model`` the
    provenance a reader needs to tell a reused claim from a fresh one. A later
    run over the same text, prompt and model reuses only when all three match.
    """

    source_id: str
    sha256: str
    count: int = Field(ge=0)
    extracted_at: str
    model: str
    prompt_hash: str = ""
    retried: bool = False
    """True when the reused extraction itself needed the coverage floor."""


class ExtractionRetriedPayload(_Payload):
    """A zero-claim extraction over a long document that got one stricter retry.

    ``reason`` is ``zero_claims``; ``chars`` is the document length that made the
    absence suspicious, and ``requested`` is how many claims the first attempt
    proposed (often zero). One retry, recorded, then accepted either way.
    """

    source_id: str
    sha256: str
    reason: str
    chars: int = Field(ge=0)
    requested: int = Field(default=0, ge=0)


class ClaimVerdictPayload(_Payload):
    claim_id: str
    verdict: Verdict
    reason: str
    validator_model: str
    evidence_quote: str | None = None
    quote_offset: int | None = Field(default=None, ge=0)
    # Additive to the phase-0 row: how the verdict was reached. "model" is a
    # real answer; the "guard:" values mean code overruled or framed it, and a
    # reader that ignores this field reads a windowed verdict as a full one.
    method: Literal["model", "guard:quote_not_found", "guard:invalid_output", "guard:window"] = (
        "model"
    )


class ClaimConflictPayload(_Payload):
    """Two or more supported claims that cannot all be true as written.

    Additive to the phase-2b contract. The record names both sides and their
    sources; it carries no winner and no confidence, because a conflict is
    presented or omitted, never resolved.
    """

    group_id: str
    kind: Literal["value_mismatch", "cross_measure", "qualitative_contradiction"]
    claim_ids: list[str]
    sources: list[str]
    values: list[float]
    displays: list[str]
    subject: str
    metric: str
    period: str
    relative_difference: float = 0.0
    tolerance: float = 0.01


class BreadthQueryPayload(_Payload):
    """One wider-search query, and the claim it was built from.

    Additive to the phase-2b contract. ``claim_id`` names the uncorroborated
    claim the query exists to check; the query itself is the exact string the
    search tool received.
    """

    query: str
    claim_id: str
    # Additive (phase 20): the claim-built text the query was shaped from, and
    # whether the two differ. The query above is what the search tool received;
    # ``asked`` is what the claim's signature produced before the budget cut.
    asked: str = ""
    shaped: bool = False


class BreadthResultPayload(_Payload):
    """What the wider search found, fetched, and why it stopped.

    Additive to the phase-2b contract. ``found`` counts new candidate URLs
    after dedupe, ``fetched`` counts pages successfully captured, and
    ``skipped_reason`` is empty when the pass ran to its own end. An honest
    ``found=0``/``fetched=0`` is a result, not a failure.
    """

    found: int = Field(ge=0)
    fetched: int = Field(ge=0)
    skipped_reason: str = ""
    # Additive (phase 13): URLs the analysis reservation kept the pass from
    # fetching. A refused fetch is a skip, not a failure: the run chose not to
    # capture a page it could not read.
    refused: int = Field(default=0, ge=0)


class SearchAttemptPayload(_Payload):
    """One provider's try at one query, as the trace records it."""

    provider: str
    state: Literal["ok", "no_results", "challenged", "empty", "http_error", "error"]
    detail: str = ""
    status: int = Field(default=0, ge=0)
    latency_ms: int = Field(default=0, ge=0)


class SearchFallbackPayload(_Payload):
    """The chain rotated away from one provider and why (phase 18)."""

    query: str
    from_provider: str
    to_provider: str
    reason: str = ""
    detail: str = ""


class SearchProviderPayload(_Payload):
    """The one line a run records per query: who served it, out of what."""

    query: str
    provider: str = ""
    state: Literal["ok", "no_results", "search_unavailable"] = "ok"
    results: int = Field(default=0, ge=0)
    rotated: bool = False
    attempts: list[SearchAttemptPayload] = Field(default_factory=list)


class SearchHealthPayload(_Payload):
    """A chain pass that tried some providers last (phase 20).

    ``deferred`` names the providers the health memory moved to the back of the
    chain, ``reasons`` says why in the memory's own words (a cooldown, its age
    and the streak), and ``tried`` is the order the pass actually attempted.
    A provider can be deferred and still serve: it is tried last, not skipped.
    """

    query: str
    deferred: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    tried: list[str] = Field(default_factory=list)


class SearchUnavailablePayload(_Payload):
    """Every provider refused or failed for this query (phase 18)."""

    query: str
    providers: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class SearchRetryPayload(_Payload):
    """The whole chain is being tried once more, after a recorded backoff."""

    query: str
    backoff_s: float = Field(ge=0)
    providers: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class PlanQueriesPayload(_Payload):
    """The queries a run will search, and which path produced them (phase 19).

    Phase 30 adds the question's shape: whether it has two sides (``contested``),
    the plan's words for why (``reason``), the query that asks for the other side
    (``contrary``) and the planned query it replaced (``displaced``).
    """

    question: str
    path: Literal["planned", "shaped_after_plan_failure", "shaped_for_budget"] = "planned"
    queries: list[str] = Field(default_factory=list)
    planned: list[str] = Field(default_factory=list)
    failure: str = ""
    contested: bool = False
    reason: str = ""
    contrary: str = ""
    displaced: str = ""


class SearchShapedRetryPayload(_Payload):
    """A blocked planned query is being retried in its shaped form (phase 19)."""

    query: str
    shaped_query: str
    backoff_s: float = Field(ge=0)
    providers: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class SearchShapedRetryResultPayload(_Payload):
    """What the shaped retry itself returned (phase 19)."""

    query: str
    provider: str = ""
    state: Literal["ok", "no_results", "search_unavailable"] = "ok"
    results: int = Field(default=0, ge=0)


class AnswerDeltaPayload(_Payload):
    text: str


class AnswerFinalPayload(_Payload):
    text: str
    claims: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


class AnswerCompletenessPayload(_Payload):
    """How complete the answer is, in words code decided (phase 14, additive).

    ``conclusion`` is empty when the run detected no disagreement. ``single_source``
    and ``unresolved`` are claim ids and group ids respectively, not prose: the
    event says what was classified, and the answer text carries the sentence a
    person reads.
    """

    conclusion: str = ""
    cited: int = Field(default=0, ge=0)
    uncited: int = Field(default=0, ge=0)
    conflict_sentences: int = Field(default=0, ge=0)
    single_source: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    appended: list[str] = Field(default_factory=list)
    # Phase 22 (additive): what the numeric fidelity check compared and did.
    # The values are the figures as the answer wrote them; the counts are the
    # denominators and the outcome so a zero-violation check is still visible.
    numeric_checked: int = Field(default=0, ge=0)
    numeric_violations: list[str] = Field(default_factory=list)
    numeric_repairs: int = Field(default=0, ge=0)
    numeric_stripped: int = Field(default=0, ge=0)
    # Phase 31 (additive): the temporal-relation check, same shape as the numeric
    # one. ``relation_violations`` are the vocabulary codes the sentence used and
    # the quote did not; the counts are the denominator and the outcome.
    relation_checked: int = Field(default=0, ge=0)
    relation_violations: list[str] = Field(default_factory=list)
    relation_repairs: int = Field(default=0, ge=0)
    relation_stripped: int = Field(default=0, ge=0)
    # Phase 26 (additive): the period repair's outcome. ``period_flag_count`` is
    # the final answer's flags, so zero after a successful repair is on the
    # record; ``period_repairs`` is how many sentences the one call rewrote.
    period_repairs: int = Field(default=0, ge=0)
    period_flag_count: int = Field(default=0, ge=0)
    period_repair_attempted: bool = False


class BuildFilePayload(_Payload):
    path: str
    change: Literal["created", "modified"]
    bytes: int = Field(ge=0)
    # Additive in phase 35. ``change`` says the bytes changed, not what they
    # changed from. The workspace's ``changes.diff`` receipt holds that
    # before/after, and this field names it so a reader does not have to guess.
    # A created file has no diff: the file itself is the new content.
    diff: str | None = None


class BuildCheckPayload(_Payload):
    name: str
    ok: bool
    excerpt: str | None = None
    # Additive to the phase-0 row. ``ok`` alone cannot tell "failed" from "never
    # ran", and a build must never report a check it could not run as a pass.
    # ``status`` is the authoritative word when present; a reader that ignores
    # it falls back to ``ok`` and loses only the skipped distinction.
    status: Literal["passed", "failed", "skipped"] | None = None
    reason: str | None = None


class BuildSectionPayload(_Payload):
    """One section of a build's plan, as it was planned."""

    name: str
    heading: str
    brief: str


class BuildDesignPayload(_Payload):
    """The page's presentation, chosen from a fixed vocabulary (phase 40).

    The values are words, not CSS. :mod:`mas.runtime.build` compiles them into
    one trusted stylesheet, so a model can choose a look but can never inject a
    rule, a selector, a URL or a script into the delivered page.
    """

    layout: Literal["editorial", "scrollytelling"] = "editorial"
    theme: Literal["light", "dark", "warm"] = "light"
    accent: Literal["blue", "cyan", "amber"] = "blue"


class BuildUnmetPayload(_Payload):
    """One explicit ask from the brief the page format cannot deliver.

    A run that records this is ``degraded``: the page was delivered, and the
    record says exactly which part of what the person asked for is not in it.
    """

    ask: str
    reason: str = ""


class BuildPlanPayload(_Payload):
    """The planned page: a title, ordered sections (at most eight), the design.

    ``workspace`` (additive, phase 40) is the run's build directory on the
    machine, so the dashboard can show the page's real path and offer it for
    copying. ``unmet`` names the brief's asks this page format cannot deliver;
    the plan node marks the run degraded when it is non-empty.
    """

    title: str
    sections: list[BuildSectionPayload] = Field(default_factory=list)
    design: BuildDesignPayload = Field(default_factory=BuildDesignPayload)
    unmet: list[BuildUnmetPayload] = Field(default_factory=list)
    workspace: str = ""


class BuildFindingPayload(_Payload):
    """One typed review finding, exactly as the reviewer returned it."""

    section: str = ""
    line: int | None = Field(default=None, ge=1)
    severity: Literal["blocking", "minor"]
    issue: str
    suggested_fix: str = ""


class BuildReviewPayload(_Payload):
    """One review round's findings. ``round`` is 1 or 2 in this contract."""

    round: int = Field(ge=1)
    findings: list[BuildFindingPayload] = Field(default_factory=list)


class BuildFixPayload(_Payload):
    """One finding was applied (or refused) by the fix node."""

    round: int = Field(ge=1)
    section: str
    issue: str
    ok: bool
    detail: str | None = None


class BuildFinishPayload(_Payload):
    """What remains after the last round: the honest end of a build.

    ``remaining`` lists blocking findings with no successful fix. A build with
    remaining findings still succeeds, and is marked ``degraded``; the page is
    delivered and the report says what a reader must not trust.

    ``not_checked`` (additive, phase 35) names the checks that never ran. A
    skipped check is not a pass, so a build with any skipped check reports
    ``checks_ok=False`` and is ``degraded``; the reason lives on the matching
    ``build.check`` event.
    """

    rounds: int = Field(default=0, ge=0)
    remaining: list[BuildFindingPayload] = Field(default_factory=list)
    checks_ok: bool = True
    not_checked: list[str] = Field(default_factory=list)
    # Additive in phase 40: what the page format could not deliver, the design
    # that was compiled, and the page's path on disk. The dashboard shows the
    # unmet list and the path, and a run with any entry is degraded.
    unmet: list[BuildUnmetPayload] = Field(default_factory=list)
    design: BuildDesignPayload = Field(default_factory=BuildDesignPayload)
    workspace: str = ""


class ProgressPayload(_Payload):
    phase: str
    done: int = Field(ge=0)
    total: int = Field(ge=0)
    label: str


class ComputerCapturePayload(_Payload):
    """One screenshot the run took, and the desktop it saw through the window list.

    ``name`` is a file name inside ``<capture_dir>/<run_id>/`` and never a path.
    The digest addresses the PNG bytes, so the API can serve a capture and a
    reader can tell two captures of the same name apart.

    ``left``/``top`` are the virtual desktop's origin for this capture. The
    image covers every monitor, so a reader mapping a normalised action point
    back to pixels needs the origin as well as the size: on a layout with a
    screen left of the primary, 0.25 is -960 px, not 0.25 of the primary.
    """

    name: str
    left: int = 0
    top: int = 0
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    bytes: int = Field(ge=0)
    sha256: str = ""
    focused: str = ""
    windows: list[str] = Field(default_factory=list)


class ComputerDecisionPayload(_Payload):
    """One model decision about the desktop.

    ``ok=False`` is a decision code refused before any action: the reason is a
    typed value (``unknown_target``, ``unknown_element``, ...), and no action
    event follows. ``actions`` counts the accepted actions, not the refused
    ones.
    """

    observation: int = Field(ge=0)
    done: bool = False
    summary: str = ""
    actions: int = Field(default=0, ge=0)
    ok: bool = True
    reason: str = ""


class ActionRequestedPayload(_Payload):
    """One desktop action is about to run.

    Coordinates are the normalised 0..1 pair the decision named and the capture
    size they were computed against, so a reader can reconstruct the pixel point
    without trusting a second observation. ``index`` is 1-based within the run.
    """

    index: int = Field(ge=1)
    action: str
    target: str = ""
    x: float | None = Field(default=None, ge=0, le=1)
    y: float | None = Field(default=None, ge=0, le=1)
    capture_width: int | None = Field(default=None, ge=1)
    capture_height: int | None = Field(default=None, ge=1)


class ActionCompletedPayload(_Payload):
    """The outcome of one desktop action: the audit's second half."""

    index: int = Field(ge=1)
    action: str
    target: str = ""
    ok: bool
    outcome: Literal["ok", "refused", "unsupported", "failed"]
    error: str | None = None
    duration_ms: int = Field(default=0, ge=0)


class ComputerFinishPayload(_Payload):
    """Why a computer run stopped, and what it spent.

    ``reason`` is the run's own word: ``done`` (the model said so), ``budget``
    (the action budget was spent), ``cancelled`` (the person or Escape asked),
    ``refused`` (a resolution change or a missing backend stopped it) or
    ``error``. A budget stop is never silent: this event and the state's
    ``computer_stop_reason`` both carry it.
    """

    reason: str
    actions: int = Field(ge=0)
    budget: int = Field(ge=0)
    done: bool = False
    detail: str = ""


class ReplayStartedPayload(_Payload):
    original_run_id: str
    start_node: str
    responses: int = Field(default=0, ge=0)


class ReplayFinishedPayload(_Payload):
    original_run_id: str
    ok: bool
    status: str
    claims_total: int = Field(default=0, ge=0)
    claims_matched: int = Field(default=0, ge=0)
    verdicts_total: int = Field(default=0, ge=0)
    verdicts_matched: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    detail: str | None = None


# ---------------------------------------------------------------------------
# Event envelope
# ---------------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_ts(value: datetime) -> str:
    """Canonical trace timestamp: UTC ISO-8601 with microseconds and ``Z``."""
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


_SECONDS_PER_MINUTE: Final = 60
_SECONDS_PER_HOUR: Final = 3_600
_SECONDS_PER_DAY: Final = 86_400


def age_words(seconds: float) -> str:
    """How old a capture is, in the words a person reads (phase 15).

    ``0`` is ``now``: a page captured by this run. Everything else is rounded
    down to the largest whole unit, because "2 days ago" is the fact and "1.9
    days ago" is a precision nobody asked for. A negative age — a clock that
    went backwards between capture and lookup — reads as ``now`` rather than as
    a capture from the future.
    """
    total = int(max(0.0, float(seconds)))
    if total == 0:
        return "now"
    if total < _SECONDS_PER_MINUTE:
        return f"{total} second{'s' if total != 1 else ''} ago"
    if total < _SECONDS_PER_HOUR:
        minutes = total // _SECONDS_PER_MINUTE
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    if total < _SECONDS_PER_DAY:
        hours = total // _SECONDS_PER_HOUR
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = total // _SECONDS_PER_DAY
    return f"{days} day{'s' if days != 1 else ''} ago"


class RunEvent(BaseModel):
    """The envelope every event shares. Subclasses pin ``kind`` and ``payload``.

    :func:`parse_event` returns this type for every line, including unknown
    kinds (:class:`UnknownEvent`). Narrow with ``isinstance`` against a concrete
    class such as ``ModelResponseEvent`` to get the typed payload.
    """

    model_config = ConfigDict(extra="allow")

    run_id: str = Field(min_length=1)
    seq: int = Field(ge=1)
    ts: datetime
    kind: str = Field(min_length=1)
    payload: Any = Field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    @field_validator("ts")
    @classmethod
    def _require_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("ts must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_serializer("ts")
    def _serialize_ts(self, value: datetime) -> str:
        return format_ts(value)

    def ts_iso(self) -> str:
        """The event's timestamp in the canonical trace format."""
        return format_ts(self.ts)

    def typed_payload(self) -> BaseModel | None:
        """The payload as its declared model, or ``None`` for an unknown kind."""
        return self.payload if isinstance(self.payload, BaseModel) else None

    def to_json_line(self) -> str:
        """The exact JSON written to the JSONL trace, without the newline."""
        return self.model_dump_json()


class RunStartedEvent(RunEvent):
    kind: Literal["run.started"] = "run.started"
    payload: RunStartedPayload


class RunFinishedEvent(RunEvent):
    kind: Literal["run.finished"] = "run.finished"
    payload: RunFinishedPayload


class RunFailedEvent(RunEvent):
    kind: Literal["run.failed"] = "run.failed"
    payload: RunFailedPayload


class RunCancelledEvent(RunEvent):
    kind: Literal["run.cancelled"] = "run.cancelled"
    payload: RunCancelledPayload


class RunResumedEvent(RunEvent):
    kind: Literal["run.resumed"] = "run.resumed"
    payload: RunResumedPayload


class PhaseStartedEvent(RunEvent):
    kind: Literal["phase.started"] = "phase.started"
    payload: PhaseStartedPayload


class PhaseFinishedEvent(RunEvent):
    kind: Literal["phase.finished"] = "phase.finished"
    payload: PhaseFinishedPayload


class ModelRequestEvent(RunEvent):
    kind: Literal["model.request"] = "model.request"
    payload: ModelRequestPayload


class ModelResponseEvent(RunEvent):
    kind: Literal["model.response"] = "model.response"
    payload: ModelResponsePayload


class ModelRetryEvent(RunEvent):
    kind: Literal["model.retry"] = "model.retry"
    payload: ModelRetryPayload


class ModelFailureEvent(RunEvent):
    kind: Literal["model.failure"] = "model.failure"
    payload: ModelFailurePayload


class ModelSkipEvent(RunEvent):
    kind: Literal["model.skip"] = "model.skip"
    payload: ModelSkipPayload


class ToolCallEvent(RunEvent):
    kind: Literal["tool.call"] = "tool.call"
    payload: ToolCallPayload


class ToolResultEvent(RunEvent):
    kind: Literal["tool.result"] = "tool.result"
    payload: ToolResultPayload


class SourceCapturedEvent(RunEvent):
    kind: Literal["source.captured"] = "source.captured"
    payload: SourceCapturedPayload


class SourceAnalysedEvent(RunEvent):
    kind: Literal["source.analysed"] = "source.analysed"
    payload: SourceAnalysedPayload


class SourceUnanalysedEvent(RunEvent):
    kind: Literal["source.unanalysed"] = "source.unanalysed"
    payload: SourceUnanalysedPayload


class SourceReusedEvent(RunEvent):
    kind: Literal["source.reused"] = "source.reused"
    payload: SourceReusedPayload


class SourceCacheMissedEvent(RunEvent):
    kind: Literal["source.cache_missed"] = "source.cache_missed"
    payload: SourceCacheMissedPayload


class SourceFetchRetryEvent(RunEvent):
    kind: Literal["source.fetch_retry"] = "source.fetch_retry"
    payload: SourceFetchRetryPayload


class CacheBypassedEvent(RunEvent):
    kind: Literal["cache.bypassed"] = "cache.bypassed"
    payload: CacheBypassedPayload


class ClaimExtractedEvent(RunEvent):
    kind: Literal["claim.extracted"] = "claim.extracted"
    payload: ClaimExtractedPayload


class FollowUpInheritedPayload(_Payload):
    """What one follow-up took from its parent, once its own fetches are known.

    Phase 32: ``reused`` is the number of parent captures that contained the
    question's terms and passed the cache policy; ``fetched`` is what the child
    captured itself; ``skips`` counts the parent captures it did not reuse, by
    reason (``not_relevant``, ``stale``, ``unreadable``, ``missing``,
    ``corrupt``, ``challenge``, ``already_held``). ``overflow`` is matched
    captures past the inheritance cap, counted rather than dropped silently.
    """

    parent_run_id: str
    considered: int = Field(default=0, ge=0)
    matched: int = Field(default=0, ge=0)
    reused: int = Field(default=0, ge=0)
    fetched: int = Field(default=0, ge=0)
    overflow: int = Field(default=0, ge=0)
    skips: dict[str, int] = Field(default_factory=dict)


class FollowUpClaimsDroppedPayload(_Payload):
    """Claims a follow-up extracted but refused because its parent held them.

    The claim id is a function of the capture and the sentence, and an inherited
    capture keeps the parent's id, so this is where "never inherit a claim" is
    enforced: the refused claim never enters the child's ledger.
    """

    parent_run_id: str
    source_id: str = ""
    count: int = Field(ge=0)


class FollowUpInheritedEvent(RunEvent):
    kind: Literal["follow_up.inherited"] = "follow_up.inherited"
    payload: FollowUpInheritedPayload


class FollowUpClaimsDroppedEvent(RunEvent):
    kind: Literal["follow_up.claims_dropped"] = "follow_up.claims_dropped"
    payload: FollowUpClaimsDroppedPayload


class ClaimReattachedEvent(RunEvent):
    kind: Literal["claim.reattached"] = "claim.reattached"
    payload: ClaimReattachedPayload


class ClaimsReusedEvent(RunEvent):
    kind: Literal["claims.reused"] = "claims.reused"
    payload: ClaimsReusedPayload


class ExtractionRetriedEvent(RunEvent):
    kind: Literal["extraction.retried"] = "extraction.retried"
    payload: ExtractionRetriedPayload


class ClaimVerdictEvent(RunEvent):
    kind: Literal["claim.verdict"] = "claim.verdict"
    payload: ClaimVerdictPayload


class ClaimConflictEvent(RunEvent):
    kind: Literal["claim.conflict"] = "claim.conflict"
    payload: ClaimConflictPayload


class BreadthQueryEvent(RunEvent):
    kind: Literal["breadth.query"] = "breadth.query"
    payload: BreadthQueryPayload


class BreadthResultEvent(RunEvent):
    kind: Literal["breadth.result"] = "breadth.result"
    payload: BreadthResultPayload


class SearchFallbackEvent(RunEvent):
    kind: Literal["search.fallback"] = "search.fallback"
    payload: SearchFallbackPayload


class SearchProviderEvent(RunEvent):
    kind: Literal["search.provider"] = "search.provider"
    payload: SearchProviderPayload


class SearchUnavailableEvent(RunEvent):
    kind: Literal["search.unavailable"] = "search.unavailable"
    payload: SearchUnavailablePayload


class SearchHealthEvent(RunEvent):
    kind: Literal["search.health"] = "search.health"
    payload: SearchHealthPayload


class SearchRetryEvent(RunEvent):
    kind: Literal["search.retry"] = "search.retry"
    payload: SearchRetryPayload


class PlanQueriesEvent(RunEvent):
    kind: Literal["plan.queries"] = "plan.queries"
    payload: PlanQueriesPayload


class SearchShapedRetryEvent(RunEvent):
    kind: Literal["search.shaped_retry"] = "search.shaped_retry"
    payload: SearchShapedRetryPayload


class SearchShapedRetryResultEvent(RunEvent):
    kind: Literal["search.shaped_retry.result"] = "search.shaped_retry.result"
    payload: SearchShapedRetryResultPayload


class AnswerDeltaEvent(RunEvent):
    kind: Literal["answer.delta"] = "answer.delta"
    payload: AnswerDeltaPayload


class AnswerFinalEvent(RunEvent):
    kind: Literal["answer.final"] = "answer.final"
    payload: AnswerFinalPayload


class AnswerCompletenessEvent(RunEvent):
    kind: Literal["answer.completeness"] = "answer.completeness"
    payload: AnswerCompletenessPayload


class BuildFileEvent(RunEvent):
    kind: Literal["build.file"] = "build.file"
    payload: BuildFilePayload


class BuildCheckEvent(RunEvent):
    kind: Literal["build.check"] = "build.check"
    payload: BuildCheckPayload


class BuildPlanEvent(RunEvent):
    kind: Literal["build.plan"] = "build.plan"
    payload: BuildPlanPayload


class BuildReviewEvent(RunEvent):
    kind: Literal["build.review"] = "build.review"
    payload: BuildReviewPayload


class BuildFixEvent(RunEvent):
    kind: Literal["build.fix"] = "build.fix"
    payload: BuildFixPayload


class BuildFinishEvent(RunEvent):
    kind: Literal["build.finish"] = "build.finish"
    payload: BuildFinishPayload


class ProgressEvent(RunEvent):
    kind: Literal["progress"] = "progress"
    payload: ProgressPayload


class ComputerCaptureEvent(RunEvent):
    kind: Literal["computer.capture"] = "computer.capture"
    payload: ComputerCapturePayload


class ComputerDecisionEvent(RunEvent):
    kind: Literal["computer.decision"] = "computer.decision"
    payload: ComputerDecisionPayload


class ActionRequestedEvent(RunEvent):
    kind: Literal["action.requested"] = "action.requested"
    payload: ActionRequestedPayload


class ActionCompletedEvent(RunEvent):
    kind: Literal["action.completed"] = "action.completed"
    payload: ActionCompletedPayload


class ComputerFinishEvent(RunEvent):
    kind: Literal["computer.finish"] = "computer.finish"
    payload: ComputerFinishPayload


class ReplayStartedEvent(RunEvent):
    kind: Literal["replay.started"] = "replay.started"
    payload: ReplayStartedPayload


class ReplayFinishedEvent(RunEvent):
    kind: Literal["replay.finished"] = "replay.finished"
    payload: ReplayFinishedPayload


KnownEvent = Annotated[
    RunStartedEvent
    | RunFinishedEvent
    | RunFailedEvent
    | RunCancelledEvent
    | RunResumedEvent
    | PhaseStartedEvent
    | PhaseFinishedEvent
    | ModelRequestEvent
    | ModelResponseEvent
    | ModelRetryEvent
    | ModelFailureEvent
    | ModelSkipEvent
    | ToolCallEvent
    | ToolResultEvent
    | SourceCapturedEvent
    | SourceAnalysedEvent
    | SourceUnanalysedEvent
    | SourceReusedEvent
    | SourceCacheMissedEvent
    | SourceFetchRetryEvent
    | CacheBypassedEvent
    | ClaimExtractedEvent
    | FollowUpInheritedEvent
    | FollowUpClaimsDroppedEvent
    | ClaimReattachedEvent
    | ClaimsReusedEvent
    | ExtractionRetriedEvent
    | ClaimVerdictEvent
    | ClaimConflictEvent
    | BreadthQueryEvent
    | BreadthResultEvent
    | SearchFallbackEvent
    | SearchProviderEvent
    | SearchUnavailableEvent
    | SearchHealthEvent
    | SearchRetryEvent
    | PlanQueriesEvent
    | SearchShapedRetryEvent
    | SearchShapedRetryResultEvent
    | AnswerDeltaEvent
    | AnswerFinalEvent
    | AnswerCompletenessEvent
    | BuildFileEvent
    | BuildCheckEvent
    | BuildPlanEvent
    | BuildReviewEvent
    | BuildFixEvent
    | BuildFinishEvent
    | ProgressEvent
    | ComputerCaptureEvent
    | ComputerDecisionEvent
    | ActionRequestedEvent
    | ActionCompletedEvent
    | ComputerFinishEvent
    | ReplayStartedEvent
    | ReplayFinishedEvent,
    Field(discriminator="kind"),
]
"""The discriminated union over ``kind``: one event class per kind."""


class UnknownEvent(RunEvent):
    """An event whose kind this build does not know.

    The payload and any extra fields are preserved verbatim, so re-serialising
    it reproduces what was read. Readers treat it as opaque and never fail.
    """

    payload: dict[str, Any] = Field(default_factory=dict)


def _build_event_types() -> dict[str, type[RunEvent]]:
    registry: dict[str, type[RunEvent]] = {}
    for model in get_args(get_args(KnownEvent)[0]):
        default = model.model_fields["kind"].default
        if not isinstance(default, str):
            raise ContractError(f"{model.__name__} has no literal kind default")
        registry[default] = model
    return registry


_EVENT_TYPES: Final[dict[str, type[RunEvent]]] = _build_event_types()

EVENT_KINDS: Final[tuple[str, ...]] = tuple(_EVENT_TYPES)


def event_type(kind: str) -> type[RunEvent] | None:
    """Return the event class declared for ``kind``, or ``None`` if unknown."""
    return _EVENT_TYPES.get(kind)


def payload_type(kind: str) -> type[_Payload] | None:
    """Return the payload model declared for ``kind``, or ``None`` if unknown."""
    model = _EVENT_TYPES.get(kind)
    if model is None:
        return None
    annotation = model.model_fields["payload"].annotation
    return annotation if isinstance(annotation, type) else None


def build_event(
    *,
    run_id: str,
    seq: int,
    kind: str,
    payload: Mapping[str, Any] | None = None,
    ts: datetime | None = None,
) -> RunEvent:
    """Build a validated event. This is the write path used by the trace."""
    cls = _EVENT_TYPES.get(kind)
    if cls is None:
        raise UnknownEventKindError(kind)
    try:
        return cls(
            run_id=run_id,
            seq=seq,
            ts=ts or utc_now(),
            kind=kind,
            payload=dict(payload or {}),
        )
    except ValidationError as exc:
        raise PayloadContractError(kind, str(exc)) from exc


def parse_event(raw: str | bytes | Mapping[str, Any]) -> RunEvent:
    """Parse one event from its JSON line or already-decoded mapping.

    Unknown kinds come back as :class:`UnknownEvent`. A known kind whose
    payload no longer matches the contract raises :class:`PayloadContractError`;
    readers that must survive corrupt data (the trace store) handle that as a
    truncated tail.
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    data: Any = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if not isinstance(data, dict):
        raise ContractError(f"event must be an object, got {type(data).__name__}")
    raw_kind = data.get("kind")
    kind = raw_kind if isinstance(raw_kind, str) else ""
    cls = _EVENT_TYPES.get(kind)
    if cls is None:
        return UnknownEvent.model_validate(data)
    try:
        return cls.model_validate(data)
    except ValidationError as exc:
        raise PayloadContractError(kind, str(exc)) from exc
