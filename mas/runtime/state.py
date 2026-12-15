"""The typed state a run carries between nodes, and the one it persists.

A run is an ordered list of nodes over one :class:`RunState`. The state is a
plain pydantic object that round-trips through JSON, so the same value can live
in memory, in one SQLite column and in a test without translation.

**Claims are ids, not copies.** ``claims`` holds ``c_...`` identifiers; the
evidence itself — the claim text, its quote and every verdict version — stays in
the run's append-only ledger. Embedding the records would duplicate the only
record that is allowed to be authoritative, and a challenge that appends a
version would leave every older state snapshot disagreeing with the ledger. The
state is the index; the ledger is the evidence.

**Older states still load.** Extra fields are preserved by pydantic
(``extra="allow"``), and every field except the run id has a default, so a state
written by a later build reads here with its unknown fields intact, and a state
written before a field existed fills in the default.

Timestamps are the canonical trace strings (UTC ISO-8601 with ``Z``) for the same
reason the ledger uses them: one format everywhere, sortable as text, and no
naive/aware mismatch waiting in a comparison.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.writer import Answer
from mas.contracts import age_words, format_ts, new_run_id, utc_now
from mas.ledger.models import Claim, ConflictRecord
from mas.runtime.completeness import CompletenessReport, FidelityReport
from mas.runtime.consistency import QualitativeReport
from mas.runtime.contested import ContestedReport
from mas.settings import COMPUTER_DEFAULT_MAX_ACTIONS, COMPUTER_MAX_ACTIONS_CAP
from mas.supervisor import CallRecord
from mas.tools.provider_health import ProviderDeferral
from mas.tools.search import SearchAttempt, SearchOutcome, SearchState

RunStatus = Literal["queued", "running", "interrupted", "succeeded", "failed", "cancelled"]
AnalysisState = Literal["pending", "analysed", "unanalysed"]
"""What happened to a captured source's analysis.

``pending`` is a page captured but not yet read; ``analysed`` is an extract call
that finished (even with zero claims); ``unanalysed`` is a page the run could not
read, with the reason on the same source. A source that failed to fetch keeps
``pending`` and is counted as failed, not as an unanalysed capture.
"""
"""Every state a run can be in, including the two the API adds.

``queued`` and ``interrupted`` are additive to the phase-3 contract and exist
because an HTTP API creates runs before it can promise to execute them:

* ``queued`` - the API has created the run and its trace but its worker has not
  started it yet. It is an honest state for a bounded queue, and it is not
  terminal: the worker moves it to ``running`` or ``cancelled``.
* ``interrupted`` - no live process is writing the run any more, and it has no
  terminal event. Marking it ``running`` would make ``GET /runs`` lie forever;
  marking it ``failed`` would claim the run failed when it may simply have been
  killed. Resume is a separate, explicit action: the dashboard button, the CLI
  and ``POST /runs/{id}/resume`` ask for it, and nothing resumes a run behind a
  person's back.

``running`` is no longer the only non-terminal state: ``queued`` is not terminal
either. The four terminal states are ``succeeded``, ``failed``, ``cancelled`` and
``interrupted``, and each of them means "nothing will write this run again".
"""

TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    {"interrupted", "succeeded", "failed", "cancelled"}
)

RESUMABLE_STATUSES: Final[frozenset[str]] = frozenset(
    {"queued", "running", "interrupted", "failed"}
)
"""Every status a resume may start from.

``failed`` belongs here because a run that stopped mid-graph has finished nodes
behind it and a provider that ran out of retries in front of it: re-running the
whole thing throws away captures that are still on disk. ``succeeded`` and
``cancelled`` do not: a finished run has nothing left to do, and a cancelled run
is a decision the person made, so resuming it would quietly undo that decision.
"""


def now_ts() -> str:
    """The canonical UTC timestamp string used by the state."""
    return format_ts(utc_now())


class SourceRef(BaseModel):
    """One capture this run may use, or one URL it tried and could not use.

    A source that failed to fetch is still in the list, with ``error`` set. That
    is deliberate: "the search returned five URLs and three of them would not
    load" is a fact about the run, and dropping them would make the run look
    better than it was.
    """

    model_config = ConfigDict(extra="allow")

    source_id: str
    url: str = ""
    final_url: str = ""
    title: str = ""
    """The document's declared title, when its format carried one (additive)."""
    sha256: str = ""
    status: int = 0
    extractor_version: str = ""
    chars: int = 0
    error: str | None = None
    extract_error: str | None = None
    # Phase 13: a captured page is analysed or explicitly not, never silently
    # neither. ``analysis`` defaults to pending so a state written by an older
    # build reads as "not yet read" rather than as a finished analysis.
    analysis: AnalysisState = "pending"
    analysis_claims: int = Field(default=0, ge=0)
    analysis_reason: str = ""
    """The short word a person reads: deadline, timeout, auth, snapshot, ..."""
    analysis_error: str = ""
    """The exception text, kept for the trace reader and the API detail."""
    # Phase 15: where this capture came from in time. ``reused`` is true when the
    # run took the page from the cache instead of the network, and ``age_s`` is
    # then the age of the capture; a fresh capture is age 0 by construction, and
    # an uncaptured (failed) source has no age at all.
    reused: bool = False
    age_s: int | None = Field(default=None, ge=0)
    fetched_at: str = ""
    """The capture's own timestamp: for a reused page, not this run's clock."""
    requested_url: str = ""
    """The URL the run asked for, when the capture landed somewhere else."""
    unused: bool = False
    """True when this capture was not analysed and no claim was drawn from it.

    Phase 31: a capture the answer never needed is an unused capture, not a
    degraded run. The flag is recomputed by ``refresh_analysis`` from the
    claims the run actually has, so it is a statement about the evidence, not
    about which node fetched the page.
    """
    inherited_from: str = ""
    """The parent run whose capture this is, on a follow-up (phase 32).

    Empty on every capture this run made itself. A non-empty value means the
    page was not fetched at all: the follow-up inherited the parent's capture,
    keeps its ``source_id`` and ``sha256``, and says whose run it came from so
    a reader can tell inherited evidence from new evidence without trusting
    prose.
    """

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.sha256)

    @property
    def captured_ago(self) -> str:
        """The capture's age in words: ``now``, ``2 days ago``, ``(not captured)``."""
        if not self.ok:
            return ""
        if not self.reused:
            return "now"
        return age_words(self.age_s or 0)


class BuildSection(BaseModel):
    """One planned section of a build, and how far it got.

    The fragment on disk under ``sections/<name>.html`` is the authority; this
    is the plan plus the last known status, so a resumed run and a finished
    run's API detail agree without re-reading the trace.
    """

    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    heading: str = ""
    brief: str = ""
    status: Literal["pending", "drafted", "fixed"] = "pending"
    chars: int = Field(default=0, ge=0)


class BuildCheck(BaseModel):
    """One deterministic check's last result.

    ``skipped`` is a value of its own, never a pass: a check that could not run
    has no verdict on the page.
    """

    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    status: Literal["passed", "failed", "skipped"]
    excerpt: str = ""
    reason: str = ""

    @property
    def ok(self) -> bool:
        """Passed, and only passed: a skipped check did not judge the page."""
        return self.status == "passed"


class BreadthTargetOutcome(BaseModel):
    """What the wider search found for one claim it chose to widen (phase 14).

    ``corroborated`` means a second source now supports the same figure;
    ``no_new_sources`` means the pass searched and came back with nothing that
    corroborates it, which is what makes the figure single-source *on the
    record* rather than by assumption; ``not_reached`` means the pass never got
    as far as searching, so it says nothing about the claim either way.
    """

    model_config = ConfigDict(extra="allow")

    claim_id: str
    reason: str = ""
    """Why the claim was picked: ``uncorroborated_numeric`` or ``strong_single_source``."""
    outcome: Literal["corroborated", "no_new_sources", "not_reached"] = "no_new_sources"
    corroborating: list[str] = Field(default_factory=list)
    """Claim ids from other sources that now support the same figure."""
    sources: int = Field(default=0, ge=0)
    """How many distinct captured sources support the figure after the pass."""


class BreadthQueryRecord(BaseModel):
    """One query the pass built, whether it was sent, and what shaping did.

    ``asked`` is the claim-built text the query came from — the signature's
    subject, metric and period, or the strong claim's own words — and ``query``
    is what the shaper made of it. ``shaped`` says they differ, ``dropped``
    says the query was not sent at all, and ``words``/``chars`` are the budget
    accounting a reader can check without re-running the shaper.
    """

    model_config = ConfigDict(extra="allow")

    claim_id: str
    query: str
    kind: Literal["base", "adversarial"] = "base"
    asked: str = ""
    shaped: bool = False
    dropped: bool = False
    drop_reason: str = ""
    words: int = Field(default=0, ge=0)
    chars: int = Field(default=0, ge=0)


class BreadthReport(BaseModel):
    """What the bounded second look did, including the honest non-outcomes.

    ``status`` is the word a reader needs: ``widened`` means at least one new
    claim entered the run; ``no_new_sources`` means the wider search ran and
    found nothing new; ``skipped`` means it did not start or stopped early for a
    stated reason; ``not_needed`` means no claim qualified; ``disabled`` means
    the setting kept the node out of the graph.

    The four values the phase promises are ``queries``, ``fetched``,
    ``new_claims`` and ``skipped_reason``. The rest are the counts behind the
    caps and failures, so an overflow or a bad page is visible rather than
    silently dropped.
    """

    model_config = ConfigDict(extra="allow")

    status: Literal["disabled", "not_needed", "skipped", "no_new_sources", "widened"] = "disabled"
    queries: list[str] = Field(default_factory=list)
    fetched: int = Field(default=0, ge=0)
    new_claims: int = Field(default=0, ge=0)
    skipped_reason: str = ""
    targets: list[str] = Field(default_factory=list)
    overflow: int = Field(default=0, ge=0)
    """Eligible claims past the two-claim cap, counted rather than dropped."""
    fetch_attempts: int = Field(default=0, ge=0)
    fetch_overflow: int = Field(default=0, ge=0)
    """New URLs past the two-fetch cap, counted rather than dropped."""
    fetch_refused: int = Field(default=0, ge=0)
    """URLs the analysis reservation kept the pass from fetching, counted."""
    fetch_failures: int = Field(default=0, ge=0)
    search_failures: int = Field(default=0, ge=0)
    extract_failures: int = Field(default=0, ge=0)
    validation_failures: int = Field(default=0, ge=0)
    reused: int = Field(default=0, ge=0)
    """Pages the pass took from the cache instead of the network (phase 15).

    A subset of ``fetched``: the page still entered the run and is still read,
    it just cost no request. Counted apart so a run can say how much of its
    evidence was already in the ledger.
    """
    extract_skipped: int = Field(default=0, ge=0)
    """Pages fetched but not extracted because the wall-clock ceiling arrived."""
    validation_skipped: int = Field(default=0, ge=0)
    """Claims left unvalidated because the pass ran out of its wall-clock ceiling."""
    target_outcomes: list[BreadthTargetOutcome] = Field(default_factory=list)
    """One record per targeted claim: what the pass found for that figure."""
    query_records: list[BreadthQueryRecord] = Field(default_factory=list)
    """Every query the plan built, with what shaping did to it (phase 20).

    The base and the adversarial variant per target, the claim-built text each
    came from, and a dropped variant with its reason: "which queries were
    shaped, and which were dropped for budget" is answered here rather than by
    re-running the shaper against a trace.
    """

    def line(self) -> str:
        """The one line the CLI and the dashboard show, or ``""`` for no line."""
        if self.status in {"disabled", "not_needed"}:
            return ""
        if self.status == "skipped":
            return f"widened the search: skipped ({self.skipped_reason or 'no reason'})"
        if self.status == "no_new_sources":
            return "widened the search: nothing new"
        pages = f"{self.fetched} {'page' if self.fetched == 1 else 'pages'}"
        claims = f"{self.new_claims} new {'claim' if self.new_claims == 1 else 'claims'}"
        return f"widened the search: {pages}, {claims}"


class FollowUpReport(BaseModel):
    """What a follow-up took from its parent, and what it refused to take.

    Phase 32: a follow-up reuses the parent's *captures*, never its claims. The
    report is the sentence a reader can check: how many of the parent's
    captures were considered and reused, how many pages the child fetched
    itself, and how many claims it validated on its own evidence.

    ``matched`` counts the parent captures whose text contains the new
    question's significant terms; ``reused`` is the subset that also passed the
    cache policy (inside the window, object verified, not a challenge page).
    ``skipped`` keeps the count per reason, so a page that was not reused says
    why instead of vanishing. ``claims_dropped`` counts claims the child
    extracted but refused because the parent already held that exact claim -
    the structural guarantee that an answer never carries the previous turn's
    claims.
    """

    model_config = ConfigDict(extra="allow")

    parent_run_id: str
    parent_question: str = ""
    parent_claims: int = Field(default=0, ge=0)
    considered: int = Field(default=0, ge=0)
    matched: int = Field(default=0, ge=0)
    reused: int = Field(default=0, ge=0)
    fetched: int = Field(default=0, ge=0)
    overflow: int = Field(default=0, ge=0)
    skips: dict[str, int] = Field(default_factory=dict)
    claims_dropped: int = Field(default=0, ge=0)
    claims_validated: int = Field(default=0, ge=0)

    def line(self) -> str:
        """The one line the CLI, the API and the finish note carry."""
        if self.considered:
            inherited = (
                f"{self.reused} of {self.considered} parent source"
                f"{'' if self.considered == 1 else 's'} reused"
            )
        else:
            inherited = "the parent run captured no source"
        line = (
            f"follow-up of {self.parent_run_id}: {inherited}, "
            f"{self.fetched} fetched, {self.claims_validated} claim"
            f"{'' if self.claims_validated == 1 else 's'} validated"
        )
        if self.claims_dropped:
            line += (
                f", {self.claims_dropped} claim"
                f"{'' if self.claims_dropped == 1 else 's'} the parent held "
                "not carried over"
            )
        return line


class Counters(BaseModel):
    """Everything the CLI and the report need without re-reading the trace."""

    model_config = ConfigDict(extra="allow")

    model_calls: int = Field(default=0, ge=0)
    retries: int = Field(default=0, ge=0)
    sources_fetched: int = Field(default=0, ge=0)
    sources_failed: int = Field(default=0, ge=0)
    sources_reused: int = Field(default=0, ge=0)
    """Captured sources this run took from the cache instead of the network."""
    claims_requested: int = Field(default=0, ge=0)
    claims_extracted: int = Field(default=0, ge=0)
    claims_reused: int = Field(default=0, ge=0)
    """Claims this run read from an earlier extraction instead of the model (phase 16)."""
    claims_rejected: int = Field(default=0, ge=0)
    extract_failures: int = Field(default=0, ge=0)
    extractions_reused: int = Field(default=0, ge=0)
    """Sources whose extraction was reused whole this run (phase 16)."""
    extractions_retried: int = Field(default=0, ge=0)
    """Zero-claim extractions that got the coverage floor's one retry (phase 16)."""
    fetch_refusals: int = Field(default=0, ge=0)
    """Pages a reservation kept the run from fetching; counted, never captured."""
    sources_analysed: int = Field(default=0, ge=0)
    sources_unanalysed: int = Field(default=0, ge=0)
    sources_unused: int = Field(default=0, ge=0)
    """Captures no claim was drawn from; they did not thin the answer (phase 31)."""
    validations_failed: int = Field(default=0, ge=0)
    verdicts: dict[str, int] = Field(default_factory=dict)
    # Cross-claim consistency (additive; a run with fewer than two supported
    # claims leaves these at zero).
    signatures: int = Field(default=0, ge=0)
    unsigned_claims: int = Field(default=0, ge=0)
    conflicts: int = Field(default=0, ge=0)
    conflict_violations: int = Field(default=0, ge=0)
    # The qualitative pass (additive; zero when there was no candidate pair).
    qualitative_candidates: int = Field(default=0, ge=0)
    qualitative_judged: int = Field(default=0, ge=0)
    qualitative_leftover: int = Field(default=0, ge=0)
    qualitative_conflicts: int = Field(default=0, ge=0)
    ambiguity_failures: int = Field(default=0, ge=0)
    """Ambiguity label calls that failed and fell back to ``same_quantity``."""

    def count_verdict(self, verdict: str) -> None:
        self.verdicts[verdict] = self.verdicts.get(verdict, 0) + 1

    def count_extraction(
        self,
        *,
        requested: int,
        kept: int,
        rejected: int,
        reused: bool,
        retried: bool,
    ) -> None:
        """Add one source's extraction to the counters, keeping reuse separate.

        ``claims_extracted`` is fresh claims only, so the run summary can say
        "3 extracted, 8 reused" and a reused claim is never counted as one this
        run paid for. A retry is counted once, on the extraction, not per call.
        """
        self.claims_requested += requested
        self.claims_rejected += rejected
        if reused:
            self.claims_reused += kept
            self.extractions_reused += 1
        else:
            self.claims_extracted += kept
        if retried:
            self.extractions_retried += 1


class SearchQueryRecord(BaseModel):
    """One query's trip through the provider chain.

    ``provider`` is the one that served the result set or the valid empty page;
    it stays empty when every provider failed. ``attempts`` keeps every try,
    including the ones that only explain why the next provider ran, and
    ``state`` is the one word the run and the CLI read.
    """

    model_config = ConfigDict(extra="allow")

    query: str
    provider: str = ""
    state: SearchState = "ok"
    results: int = Field(default=0, ge=0)
    attempts: list[SearchAttempt] = Field(default_factory=list)
    rotated: bool = False
    retries: int = Field(default=0, ge=0)
    shaped_retry: bool = False
    """True when this record is the shaper's short fallback for a blocked plan.

    It is a different query, so it gets its own record; the flag is what lets
    the run and the CLI say the blocked planned query was retried in a shape
    the engines answer, instead of reporting a dead end. Phase 20 uses it for
    breadth too: a claim-built query over the budget is replaced by its shaped
    form before a request is spent, so the record that served is the fallback.
    """

    deferred: list[ProviderDeferral] = Field(default_factory=list)
    """Providers this pass tried last because they challenged inside a cooldown."""
    urls: list[str] = Field(default_factory=list)
    """The pages this query returned, in rank order, after cross-query dedupe.

    Phase 30 needs it: the contrary query's own pages are what decide whether
    the missing side was refused or simply not there, and a flat URL list cannot
    tell one query's refusals from another's.
    """


class SearchProviderCount(BaseModel):
    """One provider's share of a run's searches, failures included."""

    model_config = ConfigDict(extra="allow")

    provider: str
    attempts: int = Field(default=0, ge=0)
    served: int = Field(default=0, ge=0)
    empty: int = Field(default=0, ge=0)
    failures: int = Field(default=0, ge=0)


class SearchDeferral(BaseModel):
    """One provider the chain tried last this run, and why (phase 20).

    Aggregated over the run's chain passes so the search line can say the
    ordering was not arbitrary, and so a person can see that a provider was
    moved rather than skipped: ``passes`` counts the queries whose pass put it
    at the back, and ``reason`` is the memory's own sentence about the cooldown.
    """

    model_config = ConfigDict(extra="allow")

    provider: str
    passes: int = Field(default=0, ge=0)
    reason: str = ""


class SearchReport(BaseModel):
    """What the search chain did for this run, per query and per provider.

    A run with no search (a build, or a replay that never gathers) leaves this
    empty. The block is additive: an older state without it loads with the
    defaults, and a reader that does not know it ignores it.
    """

    model_config = ConfigDict(extra="allow")

    queries: list[SearchQueryRecord] = Field(default_factory=list)
    providers: list[SearchProviderCount] = Field(default_factory=list)
    deferred: list[SearchDeferral] = Field(default_factory=list)
    """Providers tried last by the health memory, with the cooldown that moved them."""
    attempts: int = Field(default=0, ge=0)
    rotations: int = Field(default=0, ge=0)
    retries: int = Field(default=0, ge=0)
    shaped_retries: int = Field(default=0, ge=0)
    served: int = Field(default=0, ge=0)
    no_results: int = Field(default=0, ge=0)
    unavailable: int = Field(default=0, ge=0)

    def record_urls(self, query: str, urls: Sequence[str]) -> None:
        """Attach the pages a query returned to that query's own record."""
        for item in self.queries:
            if item.query == query:
                item.urls = list(urls)
                return

    def count_for(self, provider: str) -> SearchProviderCount:
        for item in self.providers:
            if item.provider == provider:
                return item
        item = SearchProviderCount(provider=provider)
        self.providers.append(item)
        return item

    def record(
        self,
        outcome: SearchOutcome,
        *,
        retry: bool = False,
        shaped_retry: bool = False,
    ) -> SearchQueryRecord:
        """Fold one chain pass into the query's record and the provider counts.

        A whole-chain retry is the same query, not a second one: its attempts are
        appended, so the state still answers "which provider served this query"
        with one record. A shaped retry is a different, shorter query, so it is
        its own record with ``shaped_retry`` set. Aggregates are recomputed from
        the records, which keeps a query that failed and then succeeded counted
        as served once.
        """
        record = next((item for item in self.queries if item.query == outcome.query), None)
        if record is None:
            record = SearchQueryRecord(query=outcome.query)
            self.queries.append(record)
        record.provider = outcome.provider or record.provider
        record.state = outcome.state
        record.results = len(outcome.results)
        record.rotated = record.rotated or outcome.rotated
        record.attempts.extend(outcome.attempts)
        record.shaped_retry = record.shaped_retry or shaped_retry
        record.deferred = [*record.deferred, *outcome.deferred]
        if retry:
            record.retries += 1
            self.retries += 1
        if shaped_retry:
            self.shaped_retries += 1
        for deferral in outcome.deferred:
            aggregate = next(
                (item for item in self.deferred if item.provider == deferral.provider), None
            )
            if aggregate is None:
                aggregate = SearchDeferral(provider=deferral.provider)
                self.deferred.append(aggregate)
            aggregate.passes += 1
            aggregate.reason = deferral.reason
        for attempt in outcome.attempts:
            count = self.count_for(attempt.provider)
            count.attempts += 1
            if attempt.state == "ok":
                count.served += 1
            elif attempt.state == "no_results":
                count.empty += 1
            else:
                count.failures += 1
        self.attempts += len(outcome.attempts)
        self.rotations = sum(1 for item in self.queries if item.rotated)
        self.served = sum(1 for item in self.queries if item.state == "ok")
        self.no_results = sum(1 for item in self.queries if item.state == "no_results")
        self.unavailable = sum(1 for item in self.queries if item.state == "search_unavailable")
        return record

    def line(self) -> str:
        """The one line the CLI and the dashboard show, or ``""``."""
        if not self.queries:
            return ""
        count = len(self.queries)
        parts = [f"{count} quer{'y' if count == 1 else 'ies'}"]
        served_by = [f"{item.provider} {item.served}" for item in self.providers if item.served]
        if served_by:
            parts.append("served by " + ", ".join(served_by))
        if self.no_results:
            parts.append(f"{self.no_results} no result(s)")
        if self.unavailable:
            parts.append(f"{self.unavailable} blocked")
        if self.rotations:
            parts.append(f"{self.rotations} rotation(s)")
        if self.retries:
            parts.append(f"{self.retries} chain retried")
        if self.shaped_retries:
            parts.append(f"{self.shaped_retries} shaped retry")
        if self.deferred:
            names = ", ".join(item.provider for item in self.deferred)
            parts.append(f"deprioritised {names}")
        return ", ".join(parts)

    def blocked_line(self) -> str:
        """The providers tried for blocked queries and the reason each gave."""
        reasons: dict[str, str] = {}
        for query in self.queries:
            if query.state != "search_unavailable":
                continue
            for attempt in query.attempts:
                reasons.setdefault(attempt.provider, attempt.detail or attempt.state)
        return "; ".join(f"{provider}: {reason}" for provider, reason in reasons.items())

    def empty_reason(self) -> str:
        """The sentence a zero-source answer uses instead of "no evidence".

        A blocked search and a search that ran and found nothing are different
        facts, and the answer says which one happened.
        """
        blocked = sum(1 for item in self.queries if item.state == "search_unavailable")
        if blocked:
            text = (
                f"the search was blocked for {blocked} of {len(self.queries)} queries "
                f"({self.blocked_line()});"
            )
            others = len(self.queries) - blocked
            if others and self.no_results == others:
                text += " the other query(s) returned no results,"
            return (
                f"{text} so no source could be captured; this is not a finding that "
                "the question has no answer"
            )
        if self.queries and self.no_results == len(self.queries):
            return (
                "the search ran and returned no results for every query, so no source "
                "was captured; the run did not guess"
            )
        return ""


class DegradedCause(BaseModel):
    """One reason a run that produced an answer is marked ``degraded``.

    ``code`` is the stable word a trace and a test assert on
    (``search_rotated``, ``source_unanalysed``, ``validation_failed``,
    ``consistency_check_failed``, ``numeric_repaired``,
    ``numeric_citation_stripped``). ``label`` is the sentence a person reads in
    the CLI status row. A finding (a period flag, a conflict, an uncited
    sentence) never appears here: it is a fact about the answer, not a failed
    step the run had to work around.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    label: str
    detail: str = ""


class WriteReservation(BaseModel):
    """What the run held for the writer, and what it cost the phases before it.

    Phase 29: the writer is the only phase whose failure leaves no answer at
    all, so the run takes its slice of the clock before extract or validate can
    spend it. ``reserved_s`` is the slice actually held; ``earlier_budget_s`` is
    what the extract/validate/consistency phases had while it was held (the
    run's deadline less the slice), so the report can say what the guarantee
    cost them. ``released_at_s`` is ``None`` when the run ended before the
    write; ``met`` is false when the writer started with less than the slice
    because a call had overrun its own timeout.
    """

    model_config = ConfigDict(extra="allow")

    reserved_s: float = Field(default=0.0, ge=0)
    deadline_s: float = Field(default=0.0, ge=0)
    earlier_budget_s: float = Field(default=0.0, ge=0)
    taken_at_s: float = Field(default=0.0, ge=0)
    released_at_s: float | None = Field(default=None, ge=0)
    released_s: float = Field(default=0.0, ge=0)
    remaining_s: float = Field(default=0.0, ge=0)
    met: bool = True

    def line(self) -> str:
        """The one row the run's report shows, in the words a reader needs."""
        if not self.met:
            return (
                f"{self.reserved_s:.0f}s held for the writer, but only "
                f"{self.remaining_s:.1f}s was left at the write; the run failed "
                "before writing"
            )
        if self.released_at_s is None:
            return (
                f"{self.reserved_s:.0f}s held for the writer at "
                f"{self.taken_at_s:.0f}s; the run ended before the write used it"
            )
        return (
            f"{self.reserved_s:.0f}s held for the writer at {self.taken_at_s:.0f}s; "
            f"released at {self.released_at_s:.0f}s with {self.remaining_s:.0f}s left; "
            f"the phases before the write had {self.earlier_budget_s:.0f}s of the "
            f"run's {self.deadline_s:.0f}s clock"
        )


class RunState(BaseModel):
    """Everything a run knows after its last completed node."""

    model_config = ConfigDict(extra="allow")

    run_id: str = Field(min_length=1)
    mode: str = "research"
    question: str = ""
    follow_up_of: str = ""
    """The run this one follows up on, empty on every other run (phase 32).

    It is on the state, not on the request, for the same reason ``fresh`` is:
    a resume must keep the decision the run started with, and the state is the
    only record that survives a restart. A follow-up validates its own claims
    and cites only those; the id says where its candidate captures came from.
    """
    follow_up: FollowUpReport | None = None
    """What the follow-up inherited and refused to inherit (phase 32)."""
    phase: str = "created"
    status: RunStatus = "running"
    sources: list[SourceRef] = Field(default_factory=list)
    claims: list[str] = Field(default_factory=list)
    claim_sources: dict[str, str] = Field(default_factory=dict)
    """Which source each claim was drawn from, for the claims this run recorded.

    Additive in phase 31. It answers one question without opening the ledger:
    did any claim the run holds come from this capture? A capture no claim came
    from is an unused capture, not a degraded run. A state written by an older
    build leaves this empty; the source's own ``analysis_claims`` is the
    fallback for that case.
    """
    answer: Answer | None = None
    error: str | None = None
    counters: Counters = Field(default_factory=Counters)
    started_at: str = Field(default_factory=now_ts)
    updated_at: str = Field(default_factory=now_ts)
    completed_nodes: list[str] = Field(default_factory=list)
    cancel_requested: bool = False
    resumes: int = Field(default=0, ge=0)
    """How many times this run was continued after it stopped (phase 39).

    Counted on the state, not inferred from the trace, so ``GET /runs`` and a
    summary can say "resumed twice" without reading the events. A fresh run is
    zero, and a resume increments it before the node it continues from starts.
    """
    resumed_from: str = ""
    """The node the last resume began at; empty on a run that was never resumed."""
    resumed_after: str = ""
    """The status the run was in when its last resume was accepted.

    The API flips a resumed run to ``queued`` while it waits for a worker, so by
    the time the engine starts it the state no longer says what it was. This
    records that, and the trace's ``run.resumed`` and the run's note read it, so
    a person sees "resumed after it failed at validate" rather than "resumed
    after it was queued".
    """
    max_sources: int = Field(default=0, ge=0)
    """The source cap this run was submitted with (phase 39), or 0 when it was
    never recorded. It is on the state for the same reason ``fresh`` is: a
    resume must continue the run that was started, not a differently sized one.
    """
    degraded: bool = False
    degraded_causes: list[DegradedCause] = Field(default_factory=list)
    """Why ``degraded`` is true, one entry per failed-and-worked-around step.

    Empty when ``degraded`` is false. Kept as records rather than a bool so the
    CLI summary, the terminal trace event and the regression tests read the same
    cause instead of three different guesses.
    """
    fidelity: FidelityReport | None = None
    """What the numeric check found and what the one repair call did (phase 22)."""
    model_calls: list[CallRecord] = Field(default_factory=list)
    """Every model call that retried, skipped a link, fell back or gave up.

    Empty when every role's first link answered first time. Phase 23: a run
    that ends with no answer must say which role, which links, which error
    class and whether the link was retried, without a reader opening the trace.
    """
    write_reservation: WriteReservation | None = None
    """The writer's slice of the clock: what was held, and what the earlier
    phases could spend while it was held (phase 29). ``None`` on a run whose
    graph has no writer, or one that never took the hold."""
    partial: bool = False
    """True when a captured source was not analysed.

    Kept separate from ``outcome`` on purpose: ``outcome`` stays the conflict
    qualifier it has been since phase 8 (``succeeded (conflicted)`` or empty),
    so an existing reader keeps its meaning. A partial run is still a succeeded
    run; the summary line, not the outcome string, is where ``partial`` is said.
    """
    notes: list[str] = Field(default_factory=list)
    queries: list[str] = Field(default_factory=list)
    # Phase 19: which path produced ``queries`` — ``planned`` when the model's
    # own queries fit the budget, ``shaped_after_plan_failure`` when it failed
    # or returned nothing, ``shaped_for_budget`` when a planned query was too
    # long for the engines. Empty on a run that never planned (a build).
    plan_path: str = ""
    # Phase 18: how the provider chain answered this run's queries. Additive,
    # and empty on a run that never searched (build, replay, a preview).
    search: SearchReport = Field(default_factory=SearchReport)
    # Cross-claim consistency (additive). ``conflicts`` is the detector's
    # record, ``conflicted`` is the qualifier on a succeeded run, and
    # ``outcome`` carries it as the words a person reads.
    conflicts: list[ConflictRecord] = Field(default_factory=list)
    conflicted: bool = False
    outcome: str = ""
    # What the one qualitative judgment did, including a skip or a failure.
    qualitative: QualitativeReport | None = None
    # What the bounded second look did (phase 11). ``None`` when the setting
    # kept the node out of the graph, which is how a disabled run stays the
    # pre-phase run.
    breadth: BreadthReport | None = None
    contested: ContestedReport | None = None
    """The question's shape, the contrary search and the side split (phase 30).

    ``None`` on a run that never planned. The shape and the contrary query are
    written by the plan node; the split is written by the write node, once the
    supported claims exist.
    """
    # Answer completeness (phase 14, additive). ``conclusion`` is the one word a
    # reader needs: resolved means every detected disagreement was presented in
    # full, unresolved means at least one was omitted or lost a citation. Empty
    # when the run detected no disagreement, because there is nothing to conclude.
    completeness: CompletenessReport | None = None
    conclusion: str = ""
    # Phase 15: the run refused the cache on purpose (--fresh / {"fresh": true}).
    # Recorded in the state because the bypass is a property of *this run*, and a
    # resumed run has to keep it: a resume that quietly started reusing captures
    # would be a different experiment from the one that was started.
    fresh: bool = False
    # Build mode (additive; a research run leaves these at their defaults).
    build_title: str = ""
    build_sections: list[BuildSection] = Field(default_factory=list)
    build_checks: list[BuildCheck] = Field(default_factory=list)
    build_page: str = ""
    build_check_command: str | None = None
    build_check_timeout_s: float = Field(default=10.0, gt=0)
    build_rounds: int = Field(default=0, ge=0)
    # Computer mode (additive; every other mode leaves these at their defaults).
    # ``allow_computer`` is the permission the run was created with, recorded in
    # the state as well as in run.started so a resume cannot silently gain it.
    allow_computer: bool = False
    computer_max_actions: int = Field(
        default=COMPUTER_DEFAULT_MAX_ACTIONS, ge=0, le=COMPUTER_MAX_ACTIONS_CAP
    )
    computer_actions: int = Field(default=0, ge=0)
    computer_stop_reason: str = ""
    computer_done: bool = False
    computer_capture: str = ""

    @classmethod
    def new(
        cls,
        question: str,
        *,
        mode: str = "research",
        run_id: str | None = None,
    ) -> RunState:
        """A fresh state for a new run."""
        return cls(run_id=run_id or new_run_id(), mode=mode, question=question)

    def touch(self) -> None:
        self.updated_at = now_ts()

    def note(self, message: str) -> None:
        self.notes.append(message)

    def add_source(self, source: SourceRef) -> None:
        self.sources.append(source)
        if source.error is None:
            self.counters.sources_fetched += 1
        else:
            self.counters.sources_failed += 1

    def add_claims(self, claim_ids: list[str], *, source_id: str = "") -> None:
        """Record claims this run holds, and the source each was drawn from."""
        for claim_id in claim_ids:
            if claim_id not in self.claims:
                self.claims.append(claim_id)
            if source_id:
                self.claim_sources[claim_id] = source_id

    def source(self, source_id: str) -> SourceRef | None:
        for item in self.sources:
            if item.source_id == source_id:
                return item
        return None

    def analysis_counts(self) -> tuple[int, int, int]:
        """``(captured, analysed, unanalysed)`` over the sources that were read."""
        captured = [source for source in self.sources if source.ok]
        analysed = sum(1 for source in captured if source.analysis == "analysed")
        return len(captured), analysed, len(captured) - analysed

    def analysis_line(self) -> str:
        """The one source line the CLI and the API summary show.

        ``3 captured, 2 analysed, 1 unanalysed (deadline)`` is the shape; the
        reasons are the distinct short words the sources recorded. A capture no
        claim was drawn from is an **unused** capture, named separately: it was
        not read, but nothing the answer needed went missing (phase 31). A
        failed fetch is appended separately: it is not a captured source.
        """
        captured, analysed, _ = self.analysis_counts()
        line = f"{captured} captured, {analysed} analysed"
        unanalysed = [
            source
            for source in self.sources
            if source.ok and source.analysis != "analysed" and not source.unused
        ]
        unused = [
            source
            for source in self.sources
            if source.ok and source.analysis != "analysed" and source.unused
        ]
        if unanalysed:
            line += f", {len(unanalysed)} unanalysed{_reason_suffix(unanalysed)}"
        if unused:
            line += f", {len(unused)} unused{_reason_suffix(unused)}"
        failed = sum(1 for source in self.sources if not source.ok)
        if failed:
            line += f", {failed} failed"
        return line

    def refresh_analysis(self) -> None:
        """Recompute the analysis counters, the unused flag and ``partial``."""
        captured, analysed, unanalysed = self.analysis_counts()
        sources = [source for source in self.sources if source.ok]
        needed = set(self.claim_sources.values()) | {
            source.source_id for source in sources if source.analysis_claims > 0
        }
        for source in sources:
            source.unused = source.analysis == "unanalysed" and source.source_id not in needed
        self.counters.sources_fetched = captured
        self.counters.sources_analysed = analysed
        self.counters.sources_unanalysed = unanalysed
        self.counters.sources_unused = sum(1 for source in sources if source.unused)
        self.counters.sources_reused = sum(
            1 for source in self.sources if source.ok and source.reused
        )
        self.partial = unanalysed > 0


def in_run_order(claims: Sequence[Claim], state: RunState) -> list[Claim]:
    """The claims in the order this run recorded them on its own state.

    The ledger keeps insertion order, and under a concurrent extract two pages
    enter it in whichever order the provider answers. The state's ``claims``
    list is filled in source order by the node that read them, so it is the
    deterministic order a prompt (and replay's prompt-hash matching) must use.
    A serial run's two orders are the same, so this is a no-op there.
    """
    rank = {claim_id: index for index, claim_id in enumerate(state.claims)}
    return sorted(claims, key=lambda claim: rank.get(claim.claim_id, len(rank)))


def status_line(state: RunState) -> str:
    """The status row: the outcome, then ``partial`` and a named ``degraded``.

    ``degraded`` is never printed bare. A reader who sees the word is owed the
    cause, so the line carries the same labels the state's ``degraded_causes``
    records: a provider rotation, an unanalysed source, a failed validation, a
    failed consistency label, or a numeric repair.

    It lives beside :class:`RunState` rather than in the CLI because the CLI, the
    API and the one-file export all print the same sentence about a run (phase
    33); three renderers must not each invent their own words.
    """
    text = state.outcome or state.status
    qualifiers: list[str] = []
    if state.partial:
        qualifiers.append("partial")
    if state.status == "failed":
        roles = sorted({record.role for record in state.model_calls if record.outcome == "failed"})
        if roles:
            qualifiers.append(f"no link left for {', '.join(roles)}")
    if state.degraded:
        labels = "; ".join(cause.label for cause in state.degraded_causes)
        qualifiers.append(f"degraded: {labels}" if labels else "degraded")
    if qualifiers:
        text += f" ({', '.join(qualifiers)})"
    return text


def _reason_suffix(sources: Sequence[SourceRef]) -> str:
    """The distinct analysis reasons in one parenthesised suffix, or empty."""
    reasons = sorted({source.analysis_reason for source in sources if source.analysis_reason})
    return f" ({', '.join(reasons)})" if reasons else ""


__all__ = [
    "TERMINAL_STATUSES",
    "AnalysisState",
    "BreadthReport",
    "BreadthTargetOutcome",
    "BuildCheck",
    "BuildSection",
    "Counters",
    "DegradedCause",
    "FollowUpReport",
    "RunState",
    "RunStatus",
    "SearchProviderCount",
    "SearchQueryRecord",
    "SearchReport",
    "SourceRef",
    "now_ts",
    "status_line",
]
