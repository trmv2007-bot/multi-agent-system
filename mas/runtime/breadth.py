"""Breadth: one bounded second look at the claims nobody corroborates yet.

Phase 9's live runs did not reproduce the 7.1% / 7.4% disagreement because the
search returned only the page that says 7.1%. A conflict detector cannot flag a
number it never captured; detection coverage was not the bottleneck, retrieval
breadth was. This module is the retrieval half.

The pass is deliberately small and deliberate about its own limits:

* **Selection is deterministic.** It reads the supported claims, counts the
  signature groups the consistency module already uses, and picks at most two:
  first a numeric claim whose group has exactly one member (a figure nobody
  corroborates), then a strongly worded claim (``first``, ``only``, ``never``,
  superlatives) that only one source asserts. Inside a priority the claim whose
  words, year and metric appear in the question sorts first, then claim id, so
  the same ledger and question always pick the same claims.
* **Two queries per selected claim, no more.** One repeats the claim's subject,
  metric and period; one asks for a disagreement (``different figure`` for a
  number, ``disputed`` for a strong statement).
* **Two fetches per run, no more.** Results are deduplicated by a normalised
  URL against every URL this run already captured, so a search that keeps
  returning the same page costs nothing. Redirects that land on a captured
  page are not extracted twice.
* **No new machinery for evidence.** A new page goes through the same
  ``extract_claims`` and ``validate_claim`` path as a gathered source, so the
  wider claim set reaches consistency, the numeric detector and the qualitative
  detector only after the same quote and verdict checks every other claim has.
  The pass makes no extra model call of its own; the one extract call per page
  and the bounded validate calls behind it are the existing path.
* **Failure is a note, never a run failure.** A search error, a 404, a page
  that will not extract or a claim that will not validate is counted and named
  in the notes, and the run continues to consistency with whatever evidence it
  has.
* **The pass ceiling bounds retrieval, not the page's read (phase 13).** The
  45 s ceiling is the pass's allowance for queries and fetches, itself capped by
  what the run can spare after every captured source keeps its analysis share.
  A page the pass captures is extracted and its claims validated on that page's
  own share, so a page cannot be fetched inside the ceiling and then left
  unread because the ceiling ran out — the phase-12 failure.

The node writes :class:`~mas.runtime.state.BreadthReport` on the run state and
emits ``breadth.query`` and ``breadth.result``. ``skipped (reason)`` and
``no_new_sources`` are honest outcomes: the pass did its job by saying what it
could not find.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal, cast
from urllib.parse import urlsplit

from mas.agents.context import AgentContext
from mas.agents.extractor import extract_claims
from mas.agents.validator import validate_claim
from mas.contracts import age_words, format_ts, new_source_id
from mas.ledger.cache import normalise_url
from mas.ledger.models import Claim, SnapshotText
from mas.ledger.snapshots import SnapshotError
from mas.ledger.store import LedgerError
from mas.runtime.analysis import mark_analysed, mark_unanalysed
from mas.runtime.consistency import Signature, parse_signature
from mas.runtime.engine import NodeResult, RunContext
from mas.runtime.queries import (
    MAX_QUERY_CHARS,
    MAX_QUERY_WORDS,
    QueryPair,
    head_words,
    shape_pair,
)
from mas.runtime.reservation import (
    REASON_DEADLINE,
    analysis_failure_reason,
    analysis_reservation,
    source_analysis_budget_s,
)
from mas.runtime.searching import record_search, record_shaped_substitution
from mas.runtime.state import (
    BreadthQueryRecord,
    BreadthReport,
    BreadthTargetOutcome,
    RunState,
    SourceRef,
    in_run_order,
)
from mas.supervisor import SupervisorError
from mas.tools import ToolError
from mas.tools.fetch import FetchError, FetchResult, is_challenge_text
from mas.tools.search import SearchAttempt, SearchOutcome

MAX_TARGETS: Final = 2
"""How many claims one run may widen. The phase's hard cap."""
MAX_FETCHES: Final = 2
"""How many new pages one run may fetch. The phase's hard cap."""
QUERIES_PER_TARGET: Final = 2
MAX_RESULTS: Final = 4
HTTP_ERROR_THRESHOLD: Final = 400
MIN_ATTEMPT_S: Final = 5.0
_ANNOUNCED_MISSES: Final = frozenset({"stale", "corrupt", "missing", "challenge"})
"""Why a miss is worth a trace event. An unseen URL is the ordinary first fetch."""

FETCH_RETRY_MIN_REMAINING_S: Final = 30.0
"""A second fetch is worth one tool timeout only when the run has this much left."""

_DEFAULT_PORTS: Final[dict[str, int]] = {"http": 80, "https": 443}

_STRONG_RE: Final = re.compile(
    r"\b(?:first|only|never|always|every|none|no\s+other|"
    r"highest|lowest|largest|biggest|smallest|fastest|slowest|"
    r"best|worst|most|least|record|records|recorded|unprecedented|"
    r"unmatched|unrivalled|unrivaled|exclusive|exclusively|sole|solely|"
    r"world['\u2019]?s|ever)\b",
    re.IGNORECASE,
)
"""The words that make a claim worth checking. Deliberately small: a word list
that matches everything would spend the two fetches on ordinary prose."""

_STOP_WORDS: Final = frozenset(
    {
        "about",
        "after",
        "again",
        "against",
        "almost",
        "along",
        "also",
        "although",
        "among",
        "another",
        "around",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "could",
        "during",
        "each",
        "from",
        "have",
        "having",
        "into",
        "itself",
        "more",
        "most",
        "much",
        "must",
        "never",
        "only",
        "other",
        "over",
        "same",
        "should",
        "since",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "until",
        "very",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "with",
        "would",
        "your",
    }
)

_QUESTION_WORDS: Final = frozenset(
    {
        "and",
        "are",
        "did",
        "does",
        "for",
        "from",
        "how",
        "into",
        "much",
        "the",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
    }
)

_STRONG_NOISE: Final = frozenset(
    {
        "the",
        "a",
        "an",
        "was",
        "were",
        "is",
        "are",
        "be",
        "been",
        "has",
        "have",
        "had",
        "ever",
        "recorded",
        "record",
        "first",
        "only",
        "never",
        "always",
        "highest",
        "lowest",
        "largest",
        "biggest",
        "smallest",
        "fastest",
        "best",
        "worst",
        "most",
        "least",
        "unprecedented",
        "exclusive",
        "exclusively",
        "sole",
        "solely",
    }
)

Reason = Literal["uncorroborated_numeric", "strong_single_source"]


@dataclass(frozen=True)
class BreadthTarget:
    """One claim worth a second look, and why it was picked."""

    claim: Claim
    signature: Signature | None
    reason: Reason


@dataclass(frozen=True)
class BreadthSelection:
    """The deterministic pick, with the overflow counted."""

    targets: tuple[BreadthTarget, ...]
    overflow: int


def select_breadth_targets(
    claims: Sequence[Claim], *, limit: int = MAX_TARGETS, question: str = ""
) -> BreadthSelection:
    """Pick at most ``limit`` claims worth a second look, deterministically.

    Priority one is a numeric claim whose signature group has exactly one
    member: nobody else in the captured evidence reports that figure for that
    subject, metric, period and unit. Priority two is a strongly worded claim
    that only one source asserts.

    Inside a priority, a claim whose words, year and metric appear in the
    question sorts first, then claim id. The question is what makes "worth a
    second look" mean something: a run about US electric vehicle sales should
    widen the BEV share figure before a Tesla segment share. The tie-break is
    code, not a model call, and the same supported set and question always
    produce the same pick.
    """
    ordered = sorted(claims, key=lambda claim: claim.claim_id)
    signatures: dict[str, Signature | None] = {
        claim.claim_id: parse_signature(claim.text, claim_id=claim.claim_id) for claim in ordered
    }
    group_counts: dict[tuple[str, str, str, str], int] = {}
    for signature in signatures.values():
        if signature is not None:
            key = signature.group_key
            group_counts[key] = group_counts.get(key, 0) + 1

    numeric: list[BreadthTarget] = []
    strong: list[BreadthTarget] = []
    for claim in ordered:
        signature = signatures.get(claim.claim_id)
        if signature is not None and group_counts.get(signature.group_key, 0) == 1:
            numeric.append(
                BreadthTarget(claim=claim, signature=signature, reason="uncorroborated_numeric")
            )
        elif _is_strong(claim.text) and _single_source(claim, ordered, signatures):
            strong.append(
                BreadthTarget(claim=claim, signature=signature, reason="strong_single_source")
            )

    def relevance(target: BreadthTarget) -> int:
        return _relevance(target, question)

    numeric.sort(key=lambda target: (-relevance(target), target.claim.claim_id))
    strong.sort(key=lambda target: (-relevance(target), target.claim.claim_id))
    eligible = [*numeric, *strong]
    selected = tuple(eligible[: max(0, limit)])
    return BreadthSelection(targets=selected, overflow=max(0, len(eligible) - len(selected)))


def _is_strong(text: str) -> bool:
    return bool(_STRONG_RE.search(text))


def target_outcomes(
    targets: Sequence[BreadthTarget],
    supported: Sequence[Claim],
    *,
    searched: bool,
) -> list[BreadthTargetOutcome]:
    """What the pass found for each claim it chose, per claim, on the record.

    This is the difference between "single-source by assumption" and
    "single-source after looking": a targeted claim that a second source now
    supports is ``corroborated``; one the pass searched for and could not
    corroborate is ``no_new_sources``; one the pass never got to is
    ``not_reached``, which says nothing about the figure either way.
    """
    signatures = {
        claim.claim_id: parse_signature(claim.text, claim_id=claim.claim_id) for claim in supported
    }
    outcomes: list[BreadthTargetOutcome] = []
    for target in targets:
        corroborating: list[str] = []
        sources = {target.claim.source_id}
        signature = signatures.get(target.claim.claim_id)
        tokens = _content_tokens(target.claim.text)
        for other in supported:
            if other.claim_id == target.claim.claim_id or other.source_id in sources:
                continue
            other_signature = signatures.get(other.claim_id)
            supports = (
                other_signature is not None
                and signature is not None
                and other_signature.group_key == signature.group_key
            )
            if not supports and signature is None:
                supports = bool(tokens & _content_tokens(other.text))
            if supports:
                corroborating.append(other.claim_id)
                sources.add(other.source_id)
        if corroborating:
            outcome: Literal["corroborated", "no_new_sources", "not_reached"] = "corroborated"
        elif searched:
            outcome = "no_new_sources"
        else:
            outcome = "not_reached"
        outcomes.append(
            BreadthTargetOutcome(
                claim_id=target.claim.claim_id,
                reason=target.reason,
                outcome=outcome,
                corroborating=corroborating,
                sources=len(sources),
            )
        )
    return outcomes


def _single_source(
    claim: Claim,
    claims: Sequence[Claim],
    signatures: dict[str, Signature | None],
) -> bool:
    """True when no other source asserts the same thing.

    A parsed signature is the clean case: compare group keys and count distinct
    sources. A strong claim with no number has no signature, so the fallback is
    lexical: a different source sharing a content word of five letters or more
    corroborates the topic, and the claim is not single-source.
    """
    signature = signatures.get(claim.claim_id)
    if signature is not None:
        sources: set[str] = set()
        for other in claims:
            other_signature = signatures.get(other.claim_id)
            if other_signature is not None and other_signature.group_key == signature.group_key:
                sources.add(other.source_id)
        return len(sources) <= 1
    tokens = _content_tokens(claim.text)
    for other in claims:
        if other.claim_id == claim.claim_id or other.source_id == claim.source_id:
            continue
        if tokens & _content_tokens(other.text):
            return False
    return True


def _relevance(target: BreadthTarget, question: str) -> int:
    """How much a claim looks like the question, in three deterministic parts."""
    if not question:
        return 0
    asked = {
        token
        for token in re.findall(r"[a-z]{3,}", question.casefold())
        if token not in _QUESTION_WORDS
    }
    if not asked:
        return 0
    claim_words = set(re.findall(r"[a-z]{3,}", target.claim.text.casefold()))
    score = min(3, len(asked & claim_words))
    signature = target.signature
    if signature is not None:
        years = set(re.findall(r"\b(?:19|20)\d{2}\b", question))
        period_years = set(re.findall(r"(?:19|20)\d{2}", signature.period))
        if years & period_years:
            score += 2
        if signature.metric.casefold() in asked:
            score += 1
    return score


def _content_tokens(text: str) -> set[str]:
    return {
        token for token in re.findall(r"[a-z]{5,}", text.casefold()) if token not in _STOP_WORDS
    }


SITE_STAGES: Final[tuple[int | None, ...]] = (3, 6, None)
"""The per-site page ceilings one deep run's rounds apply, in order.

A deep run that let the first site fill its cap would be one page read a
hundred times. Each round takes at most three pages from one site, the next at
most six, and the rounds after that take whatever is left - always one page per
site in turn, so no publisher runs ahead of another. The stages exist because a
search that returns few distinct sites must still be able to reach the cap
instead of stopping at three pages per site.
"""

_TWO_PART_SUFFIXES: Final = frozenset(
    {"co", "com", "org", "net", "ac", "gov", "edu", "sch", "nhs", "or", "ne", "go"}
)
"""The second labels of a two-part suffix, so ``co.uk`` stays with its site."""

_SHORT_TLD_CHARS: Final = 2
"""A country suffix is two letters; only those can hide a two-part suffix."""


def site_key(url: str) -> str:
    """The site a URL belongs to, for "is this the same publisher?".

    The registered domain, read from the host: ``www`` and other subdomains do
    not make a second site, and a two-part suffix (``example.co.uk``) is kept
    with its own label so every British site does not collapse into one. No
    public-suffix list is consulted; the fallback is the last two labels, and
    the only mistake that is possible is reading one publisher as two, never
    two publishers as one.
    """
    host = urlsplit(url).hostname or ""
    host = host.casefold().strip(".")
    if not host:
        return (url or "").casefold()
    labels = host.split(".")
    if len(labels) <= _SHORT_TLD_CHARS:
        return host
    if len(labels[-1]) == _SHORT_TLD_CHARS and labels[-2] in _TWO_PART_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def spread_by_site(
    urls: Sequence[str],
    *,
    counts: dict[str, int],
    allowance: int | None,
) -> tuple[list[str], int]:
    """Order ``urls`` one site at a time, and count what the allowance held back.

    ``counts`` is the run's own tally of pages taken from each site; it is
    updated here, before the fetch, because the caller fetches in the returned
    order. A caller whose fetch fails puts the page back with
    :func:`release_site`, so a dead link does not count against its publisher.

    The order is round-robin over the sites in the order they first appeared,
    and within one site it is the input order (which is the query interleave).
    A URL whose site is already at ``allowance`` is held back and returned in
    the count, never dropped: the next round, with its higher allowance, is
    where it belongs.

    The caller passes the pages the run does **not** already hold; this orders
    them, it does not filter them. Calling it twice with the same list would
    hand the same page back twice, which is why the gather node removes what it
    captured from the pool before the next round.
    """
    groups: dict[str, list[str]] = {}
    order: list[str] = []
    for url in urls:
        key = site_key(url)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(url)
    eligible = [key for key in order if allowance is None or counts.get(key, 0) < allowance]
    ordered: list[str] = []
    depth = 0
    while True:
        added = False
        for key in eligible:
            hits = groups[key]
            if depth >= len(hits):
                continue
            if allowance is not None and counts.get(key, 0) >= allowance:
                continue
            ordered.append(hits[depth])
            counts[key] = counts.get(key, 0) + 1
            added = True
        if not added:
            break
        depth += 1
    return ordered, len(urls) - len(ordered)


def release_site(counts: dict[str, int], url: str) -> None:
    """Give a failed fetch's page back to its site's tally."""
    key = site_key(url)
    if counts.get(key):
        counts[key] -= 1


SUFFIX_DIFFERENT_FIGURE: Final = "different figure"
SUFFIX_DISPUTED: Final = "disputed"
"""The two tested disagreement suffixes: one for a number, one for a claim."""
HEAD_WORDS: Final = 2
"""How many words of a subject phrase a budget cut must leave alone."""


def build_breadth_queries(target: BreadthTarget) -> list[str]:
    """The queries for one claim: the shaped base, then the disagreement.

    Both fit the shaper's budget, because a query that does not is challenged by
    every provider and buys nothing. The adversarial variant is dropped when the
    budget cannot hold its suffix, and :func:`breadth_query_plan` records it.
    """
    text, keep = _claimed_text(target)
    return shape_pair(text, _suffix(target), keep=keep).queries()


def breadth_query_plan(targets: Sequence[BreadthTarget]) -> list[BreadthQueryRecord]:
    """Every query the pass builds for these claims, with what shaping did to it.

    The base and the adversarial variant per target, deduplicated by query text
    across targets. A variant the budget could not hold is still a record: it is
    reported as ``dropped`` with its reason, so a person can see that the pass
    asked for a disagreement and lost it rather than that it never tried.
    """
    records: list[BreadthQueryRecord] = []
    seen: set[str] = set()
    for target in targets:
        text, keep = _claimed_text(target)
        suffix = _suffix(target)
        asked = " ".join(text.split())
        pair = shape_pair(text, suffix, keep=keep)
        for record in _pair_records(target.claim.claim_id, asked, suffix, pair):
            key = record.query.casefold()
            if not record.dropped and key in seen:
                continue
            seen.add(key)
            records.append(record)
    return records


def _pair_records(
    claim_id: str, asked: str, suffix: str, pair: QueryPair
) -> list[BreadthQueryRecord]:
    """The base and adversarial records for one claim, dropped variant included."""
    base = BreadthQueryRecord(
        claim_id=claim_id,
        query=pair.base,
        kind="base",
        asked=asked,
        shaped=pair.base != asked,
        words=len(pair.base.split()),
        chars=len(pair.base),
    )
    records = [base]
    adversarial_asked = f"{asked} {suffix}".strip()
    if pair.adversarial:
        records.append(
            BreadthQueryRecord(
                claim_id=claim_id,
                query=pair.adversarial,
                kind="adversarial",
                asked=adversarial_asked,
                shaped=pair.adversarial != adversarial_asked,
                words=len(pair.adversarial.split()),
                chars=len(pair.adversarial),
            )
        )
    elif pair.suffix_dropped:
        records.append(
            BreadthQueryRecord(
                claim_id=claim_id,
                query=adversarial_asked,
                kind="adversarial",
                asked=adversarial_asked,
                dropped=True,
                drop_reason="budget",
                words=len(adversarial_asked.split()),
                chars=len(adversarial_asked),
            )
        )
    return records


def _suffix(target: BreadthTarget) -> str:
    if target.reason == "uncorroborated_numeric":
        return SUFFIX_DIFFERENT_FIGURE
    return SUFFIX_DISPUTED


def _claimed_text(target: BreadthTarget) -> tuple[str, tuple[str, ...]]:
    """The claim-built query text, and the words a budget cut must leave for last.

    A numeric claim has a parsed signature, so the query is built from it rather
    than from the claim sentence: the subject in the writer's words, the metric
    and the period. The subject's head words, the metric and the period label
    are protected — they are what the query is about, and a cut that removes
    "share" or "2Q24" leaves a query for a different fact.

    A strong claim has no figure and no signature, so its own words are the only
    text there is; the shaper is what keeps those short.
    """
    signature = target.signature
    if signature is None:
        text = _strong_subject(target.claim.text)
        return text, head_words(text, HEAD_WORDS)
    subject = signature.subject_label.strip() or signature.subject
    parts = [subject]
    words = {word.casefold() for word in subject.split()}
    if signature.metric and signature.metric.casefold() not in words:
        parts.append(signature.metric)
    period = signature.period_label or signature.period
    parts.append(period)
    keep = (
        *head_words(subject, HEAD_WORDS),
        *signature.metric.split(),
        *period.split(),
    )
    return " ".join(parts), keep


def _strong_subject(text: str) -> str:
    """The claim's words without the strong verb or the sentence punctuation."""
    words = [
        word
        for word in re.findall(r"[A-Za-z0-9$%.,'-]+", text)
        if word.casefold() not in _STRONG_NOISE
    ]
    subject = " ".join(words).strip(" .,")
    return subject or " ".join(text.split())


def capture_page(
    state: RunState, ctx: RunContext, url: str, *, prefix: str
) -> tuple[SourceRef, str | None]:
    """Fetch, check and snapshot one URL; return the source and an error or ``None``.

    The gather node and the breadth node must treat a page the same way: an
    HTTP error, an empty body or a failed extractor is a recorded source with an
    error, never an exception; only transport failures raise as ``ToolError``,
    and this function turns those into an error source too. The note carries
    the caller's prefix so the trace says which phase tried.

    Phase 15: the cache is consulted before the fetch, here rather than in each
    caller, because "can this run reuse that page?" must have one answer for
    gather and breadth both. A hit reuses the earlier capture — its source id,
    its object, its timestamp — so the evidence cites when the page was read,
    not when this run started. A stale, missing or corrupt capture is a miss and
    the fetch happens; only those three are announced, because an unseen URL is
    the ordinary case and not news.
    """
    hit = _reuse(state, ctx, url, prefix=prefix)
    if hit is not None:
        return hit, None
    try:
        result = _fetch_with_retry(state, ctx, url, prefix=prefix)
    except ToolError as exc:
        source = SourceRef(source_id=new_source_id(), url=url, error=f"{exc.kind}: {exc}")
        state.add_source(source)
        state.note(f"{prefix}: fetch failed for {url}: {exc.kind}")
        return source, f"{exc.kind}: {exc}"
    if not isinstance(result, FetchResult):  # pragma: no cover - a bug in a fake
        source = SourceRef(
            source_id=new_source_id(), url=url, error="the fetch tool returned a bad value"
        )
        state.add_source(source)
        return source, "the fetch tool returned a bad value"
    if result.challenge or is_challenge_text(result.text, result.title):
        reason = "a browser challenge page, not the document"
        source = SourceRef(source_id=new_source_id(), url=url, status=result.status, error=reason)
        state.add_source(source)
        state.note(f"{prefix}: {url} was not usable ({reason})")
        return source, reason
    if result.status >= HTTP_ERROR_THRESHOLD or not result.text.strip() or not result.extractor_ok:
        reason = (
            f"http {result.status}"
            if result.status >= HTTP_ERROR_THRESHOLD
            else "the text could not be extracted"
            if not result.extractor_ok
            else "the page had no text"
        )
        source = SourceRef(source_id=new_source_id(), url=url, status=result.status, error=reason)
        state.add_source(source)
        state.note(f"{prefix}: {url} was not usable ({reason})")
        return source, reason
    snapshot = ctx.snapshots.put(result, trace=ctx.trace, run_id=ctx.run_id)
    source = SourceRef(
        source_id=snapshot.source_id,
        url=result.url,
        final_url=result.final_url,
        title=result.title,
        sha256=snapshot.sha256,
        status=result.status,
        extractor_version=result.extractor_version,
        chars=snapshot.chars,
        fetched_at=format_ts(result.fetched_at),
        age_s=0,
    )
    state.add_source(source)
    return source, None


def _is_timeout(exc: ToolError) -> bool:
    """True when the clock stopped the fetch, at the tool or the transport layer.

    The registry reports its own deadline as ``kind="timeout"``; an httpx read
    timeout inside the tool is wrapped as ``failed`` with the ``FetchError``
    chained, so both are checked. Nothing else is retried: DNS, TLS and
    connection failures are about the address, and repeating them spends the
    run for the same answer.
    """
    if exc.kind == "timeout":
        return True
    cause = exc.__cause__
    return isinstance(cause, FetchError) and cause.kind == "timeout"


def _fetch_with_retry(state: RunState, ctx: RunContext, url: str, *, prefix: str) -> FetchResult:
    """One fetch, and one bounded second attempt when it timed out.

    A timeout says nothing about the page: the same URL a moment later is a
    different request. So it gets exactly one more try, and only when the run
    can still pay for another tool timeout; a second timeout is recorded as
    the failure it is. Both the trace event and the state note name the retry,
    so a run that took one never looks like a run that did not.
    """
    payload = {"url": url}
    try:
        return cast(
            FetchResult,
            ctx.registry.call(
                "fetch",
                payload,
                trace=ctx.trace,
                run_id=ctx.run_id,
                permissions=ctx.permissions,
            ),
        )
    except ToolError as exc:
        if not _is_timeout(exc) or ctx.budget.remaining_s() < FETCH_RETRY_MIN_REMAINING_S:
            raise
        ctx.emit("source.fetch_retry", {"url": url, "reason": exc.kind})
        state.note(f"{prefix}: {url} timed out; retrying once")
        result = cast(
            FetchResult,
            ctx.registry.call(
                "fetch",
                payload,
                trace=ctx.trace,
                run_id=ctx.run_id,
                permissions=ctx.permissions,
            ),
        )
        state.note(f"{prefix}: the retry of {url} succeeded after a timeout")
        return result


def _reuse(state: RunState, ctx: RunContext, url: str, *, prefix: str) -> SourceRef | None:
    """The cached capture of ``url`` as a source for this run, or ``None``.

    ``None`` covers both "no cache for this run" and "the cache has nothing
    usable", because the caller does the same thing either way: fetch. What must
    not happen is a hit that cannot be read: ``lookup_detail`` verifies the
    object's hash before it answers, so a damaged object is a miss here and a
    fetch below, never a citation of bytes nobody can check.
    """
    cache = ctx.cache
    if cache is None or state.fresh:
        return None
    max_age_s = ctx.settings.cache.max_age_s
    hit, reason = cache.lookup_detail(url, max_age_s=max_age_s)
    if hit is None:
        if reason in _ANNOUNCED_MISSES:
            ctx.emit(
                "source.cache_missed",
                {"url": url, "reason": reason, "age_s": None},
            )
            state.note(
                f"{prefix}: the cached capture of {url} was not usable ({reason}); fetched again"
            )
        return None
    source = SourceRef(
        source_id=hit.source_id,
        url=hit.requested_url or url,
        requested_url=url,
        final_url=hit.final_url,
        title=hit.title,
        sha256=hit.sha256,
        status=hit.status,
        extractor_version=hit.extractor_version,
        chars=hit.chars,
        reused=True,
        age_s=hit.age_s,
        fetched_at=format_ts(hit.fetched_at),
    )
    state.add_source(source)
    ctx.emit(
        "source.reused",
        {
            "url": url,
            "sha256": hit.sha256,
            "age_s": hit.age_s,
            "source_id": hit.source_id,
        },
    )
    state.note(f"{prefix}: reused the capture of {url} from {age_words(hit.age_s)}")
    return source


def breadth_queries(targets: Sequence[BreadthTarget]) -> list[tuple[str, str]]:
    """The ordered ``(claim_id, query)`` plan, deduplicated by query text.

    The records carry the shaping facts; this is the pair list the search loop
    and a caller that only wants the queries read.
    """
    return [
        (record.claim_id, record.query)
        for record in breadth_query_plan(targets)
        if not record.dropped
    ]


class BreadthNode:
    """Widen the search where a figure is uncorroborated, and then stop."""

    name = "breadth"

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        report = BreadthReport(status="skipped")
        state.breadth = report
        if not ctx.breadth_enabled:
            report.status = "disabled"
            return NodeResult(state, label="disabled")

        remaining = ctx.budget.remaining_s()
        if remaining < ctx.breadth_min_remaining_s:
            report.skipped_reason = "budget"
            state.note(f"breadth: skipped (budget): {remaining:.0f}s left in the run")
            self._emit_result(ctx, found=0, report=report)
            ctx.sync_counters(state)
            return NodeResult(state, label="skipped (budget)")

        # The pass may spend what the run's remaining time has left after the
        # sources already captured keep their analysis share. Its own 45 s
        # ceiling is one term in that arithmetic, never a second clock beside it.
        reservation = analysis_reservation(ctx, state)
        spare = remaining - reservation.required_s
        if spare <= 0:
            report.skipped_reason = "reservation"
            state.note(
                f"breadth: skipped (reservation): {reservation.pending} captured "
                f"source(s) still need {reservation.required_s:.0f}s of the "
                f"{remaining:.0f}s left, so the pass does not start"
            )
            self._emit_result(ctx, found=0, report=report)
            ctx.sync_counters(state)
            return NodeResult(state, label="skipped (reservation)")
        ceiling = min(ctx.breadth_max_seconds, spare)

        supported = in_run_order(ctx.ledger.supported_claims(), state)
        selection = select_breadth_targets(supported, question=state.question)
        report.targets = [target.claim.claim_id for target in selection.targets]
        report.overflow = selection.overflow
        if not selection.targets:
            report.status = "not_needed"
            state.note("breadth: no uncorroborated claim worth a second look")
            self._emit_result(ctx, found=0, report=report)
            ctx.sync_counters(state)
            return NodeResult(state, label="nothing to widen")

        captured = {
            normalise_url(source.final_url or source.url)
            for source in state.sources
            if source.final_url or source.url
        }
        started = ctx.clock()
        plan = self._plan(state, selection.targets, report)
        new_urls = self._search_queries(
            state=state,
            ctx=ctx,
            report=report,
            plan=plan,
            captured=captured,
            started=started,
            ceiling=ceiling,
        )

        self._fetch_new_pages(
            state=state,
            ctx=ctx,
            report=report,
            new_urls=new_urls,
            captured=captured,
            started=started,
            ceiling=ceiling,
        )

        if not report.queries:
            # Nothing was searched: the budget or the ceiling stopped the pass
            # before its first query, so this is a skip, not a result.
            report.status = "skipped"
            report.skipped_reason = report.skipped_reason or "budget"
            state.note(f"breadth: skipped ({report.skipped_reason})")
        elif report.skipped_reason == "reservation" and not report.new_claims:
            # The search ran but the arithmetic refused the fetch: no page was
            # captured, so this is a skip with a reason, not "nothing new".
            report.status = "skipped"
            state.note(f"breadth: skipped ({report.skipped_reason})")
        elif report.new_claims:
            report.status = "widened"
            state.note(f"breadth: {report.line()}")
        else:
            report.status = "no_new_sources"
            state.note("breadth: no_new_sources")
        if report.skipped_reason and report.status != "skipped":
            state.note(f"breadth: stopped early ({report.skipped_reason})")
        self._record_outcomes(state, ctx, report, selection.targets)
        self._emit_result(ctx, found=len(new_urls), report=report)
        ctx.sync_counters(state)
        return NodeResult(state, label=report.line() or "no new sources")

    @staticmethod
    def _plan(
        state: RunState, targets: Sequence[BreadthTarget], report: BreadthReport
    ) -> list[BreadthQueryRecord]:
        """Build the pass's queries, put them on the report, and say how shaping went."""
        plan = breadth_query_plan(targets)
        report.query_records = plan
        _note_shaping(state, plan)
        return plan

    @staticmethod
    def _record_outcomes(
        state: RunState,
        ctx: RunContext,
        report: BreadthReport,
        targets: Sequence[BreadthTarget],
    ) -> None:
        """Say, per targeted claim, whether the pass corroborated it or not.

        A claim the pass chose is only "single-source, checked" when the search
        actually ran for it; a pass that stopped before its first query records
        ``not_reached`` and says nothing about the figure either way.
        """
        report.target_outcomes = target_outcomes(
            targets,
            in_run_order(ctx.ledger.supported_claims(), state),
            searched=bool(report.queries),
        )
        searched_for = [
            item.claim_id for item in report.target_outcomes if item.outcome == "no_new_sources"
        ]
        if report.status == "no_new_sources" and searched_for:
            state.note(
                f"breadth: {len(searched_for)} claim(s) targeted and not corroborated "
                f"({', '.join(searched_for)}); breadth: no_new_sources for these claims"
            )

    def _search_queries(  # noqa: PLR0913 - the pass's inputs are explicit
        self,
        *,
        state: RunState,
        ctx: RunContext,
        report: BreadthReport,
        plan: Sequence[BreadthQueryRecord],
        captured: set[str],
        started: float,
        ceiling: float,
    ) -> list[str]:
        """Run the query plan in order and return new candidate URLs after dedupe.

        A shaped query is announced before it is sent, in phase 19's own
        ``search.shaped_retry`` shape: ``query`` is the claim-built text, the
        one every provider would challenge, and ``shaped_query`` is what the
        chain is about to receive. The record's ``shaped_retry`` flag then marks
        the served query as the fallback it is.
        """
        new_urls: list[str] = []
        seen_urls = set(captured)
        for record in plan:
            if record.dropped:
                continue
            query = record.query
            stop = _stop_reason(ctx, started, ceiling)
            if stop:
                report.skipped_reason = stop
                break
            _announce_shaped(ctx, record)
            report.queries.append(query)
            ctx.emit(
                "breadth.query",
                {
                    "query": query,
                    "claim_id": record.claim_id,
                    "asked": record.asked,
                    "shaped": record.shaped,
                },
            )
            outcome = self._search_one(state=state, ctx=ctx, report=report, record=record)
            if outcome is None:
                continue
            if outcome.state == "search_unavailable":
                report.search_failures += 1
                tried = "; ".join(
                    f"{attempt.provider}: {attempt.detail or attempt.state}"
                    for attempt in outcome.attempts
                )
                state.note(
                    f"breadth: every search provider was blocked for {query!r} "
                    f"({tried}); this is not a finding that nothing exists"
                )
                continue
            if outcome.state == "no_results":
                state.note(f"breadth: no results for {query!r}")
                continue
            for hit in outcome.results:
                if not hit.url.startswith(("http://", "https://")):
                    continue
                key = normalise_url(hit.url)
                if key in seen_urls:
                    continue
                seen_urls.add(key)
                new_urls.append(hit.url)
        return new_urls

    @staticmethod
    def _search_one(
        *,
        state: RunState,
        ctx: RunContext,
        report: BreadthReport,
        record: BreadthQueryRecord,
    ) -> SearchOutcome | None:
        """One chain pass, or ``None`` when the call itself failed.

        A tool-level failure (timeout, denial, invalid input) has no provider
        attempts to report, so it is recorded as one synthetic failed attempt:
        the run still knows the search did not happen.
        """
        query = record.query
        try:
            outcome = ctx.registry.call(
                "search",
                {"query": query, "max_results": MAX_RESULTS},
                trace=ctx.trace,
                run_id=ctx.run_id,
                permissions=ctx.permissions,
            )
        except ToolError as exc:
            report.search_failures += 1
            state.note(f"breadth: search failed for {query!r}: {exc.kind}: {exc}")
            record_search(
                state,
                ctx,
                SearchOutcome(
                    query=query,
                    provider="",
                    results=(),
                    state="search_unavailable",
                    attempts=(
                        SearchAttempt(
                            provider="search-chain",
                            state="error",
                            detail=f"{exc.kind}: {exc}",
                        ),
                    ),
                ),
                shaped_retry=record.shaped,
            )
            return None
        if not isinstance(outcome, SearchOutcome):
            report.search_failures += 1
            state.note(f"breadth: the search tool returned {type(outcome).__name__}")
            return None
        record_search(state, ctx, outcome, shaped_retry=record.shaped)
        return outcome

    def _fetch_new_pages(  # noqa: PLR0913 - the linear fetch/record path
        self,
        *,
        state: RunState,
        ctx: RunContext,
        report: BreadthReport,
        new_urls: Sequence[str],
        captured: set[str],
        started: float,
        ceiling: float,
    ) -> None:
        attempted = 0
        for index, url in enumerate(new_urls):
            if attempted >= MAX_FETCHES:
                report.fetch_overflow = len(new_urls) - attempted
                break
            stop = _stop_reason(ctx, started, ceiling)
            if stop:
                report.skipped_reason = stop
                break
            current = {
                normalise_url(source.final_url or source.url)
                for source in state.sources
                if source.final_url or source.url
            }
            if normalise_url(url) in current:
                state.note(f"breadth: {url} was captured while the pass ran; not fetched again")
                continue
            # The page this fetch would add keeps its analysis share before the
            # request is made. A fetch that would leave it unreadable is never
            # started, so no capture exists that nothing can analyse.
            reservation = analysis_reservation(ctx, state, incoming=1)
            remaining = ctx.budget.remaining_s()
            if not reservation.fits(remaining):
                refused = len(new_urls) - index
                report.fetch_refused = refused
                report.skipped_reason = "reservation"
                state.counters.fetch_refusals += refused
                state.note(
                    f"breadth: stopped before fetching {url} "
                    f"({reservation.describe(remaining)}); {refused} page(s) not fetched"
                )
                break
            attempted += 1
            report.fetch_attempts += 1
            try:
                source, error = capture_page(state, ctx, url, prefix="breadth")
            except (SnapshotError, OSError, LedgerError) as exc:
                report.fetch_failures += 1
                state.note(f"breadth: could not store {url}: {type(exc).__name__}: {exc}")
                continue
            if error is not None:
                report.fetch_failures += 1
                continue
            report.fetched += 1
            if source.reused:
                report.reused += 1
            if normalise_url(source.final_url or source.url) in captured:
                self._mirror_existing(state, ctx, source)
                continue
            self._read_new_page(
                state=state,
                ctx=ctx,
                report=report,
                source=source,
                started=started,
                ceiling=ceiling,
            )
        state.refresh_analysis()

    def _read_new_page(  # noqa: PLR0913 - the page's inputs are explicit
        self,
        *,
        state: RunState,
        ctx: RunContext,
        report: BreadthReport,
        source: SourceRef,
        started: float,
        ceiling: float,
    ) -> None:
        """Read one captured page on its reservation, then validate its claims.

        The page's share covers the whole read: the extract call and the
        validation of the claims it produced. That is the phase-13 correction to
        phase 11 — the 45 s pass ceiling bounds retrieval, but a page the pass
        chose to capture is read and checked on the share the run reserved for
        it. Phase 12's failure survived the first half of this fix: the page was
        analysed, but the pass ceiling then left three of its four claims
        unvalidated, so the figure that should have conflicted never reached the
        detector.
        """
        del started, ceiling
        url = source.url
        left = source_analysis_budget_s(ctx)
        if left < MIN_ATTEMPT_S:
            report.extract_skipped += 1
            mark_unanalysed(
                state,
                ctx,
                source,
                reason=REASON_DEADLINE,
                detail=f"{left:.1f}s left after the fetch, below the floor",
            )
            state.note(f"breadth: extraction skipped for {url} (deadline: {left:.1f}s left)")
            return
        agent = _analysis_agent(ctx)
        extract_started = ctx.clock()
        try:
            claims = self._extract_source(state, ctx, source, agent)
        except (SupervisorError, OSError, SnapshotError, LedgerError) as exc:
            report.extract_failures += 1
            mark_unanalysed(
                state,
                ctx,
                source,
                reason=analysis_failure_reason(exc, agent.budget),
                detail=str(exc),
            )
            state.note(f"breadth: extraction failed for {url}: {type(exc).__name__}: {exc}")
            return
        mark_analysed(
            state,
            ctx,
            source,
            claims=len(claims),
            seconds=ctx.clock() - extract_started,
        )
        report.new_claims += len(claims)
        failed, skipped, reason = self._validate_claims(state, ctx, agent, claims)
        report.validation_skipped += skipped
        if reason:
            report.skipped_reason = report.skipped_reason or reason
        if failed:
            report.validation_failures += failed
            state.note(f"breadth: validation failed for {failed} claim(s) from {url}")
        if skipped:
            state.note(
                f"breadth: {skipped} claim(s) from {url} left unvalidated ({reason or 'ceiling'})"
            )

    @staticmethod
    def _mirror_existing(state: RunState, ctx: RunContext, source: SourceRef) -> None:
        """A redirect landed on a page the run already read: copy, do not re-read.

        The capture is real, and its content was already analysed under another
        source id. Recording it analysed with that count is honest; recording it
        unanalysed would make a dedupe look like a budget failure.
        """
        key = normalise_url(source.final_url or source.url)
        same = next(
            (
                other
                for other in state.sources
                if other.source_id != source.source_id
                and other.analysis == "analysed"
                and normalise_url(other.final_url or other.url) == key
            ),
            None,
        )
        if same is None:
            state.note(
                f"breadth: {source.url} points at a page the run already captured; "
                "not extracted again"
            )
            return
        mark_analysed(state, ctx, source, claims=same.analysis_claims)
        state.note(
            f"breadth: {source.url} is the same page as {same.source_id}; recorded "
            "analysed with that page's claims instead of a second extract"
        )

    @staticmethod
    def _extract_source(
        state: RunState, ctx: RunContext, source: SourceRef, agent: AgentContext
    ) -> list[Claim]:
        text = ctx.snapshots.get(source.sha256)
        outcome = extract_claims(
            agent,
            state.question,
            SnapshotText(source_id=source.source_id, sha256=source.sha256, text=text),
            max_claims=ctx.max_claims_per_source,
        )
        state.add_claims([claim.claim_id for claim in outcome.claims], source_id=source.source_id)
        state.counters.count_extraction(
            requested=outcome.requested,
            kept=outcome.kept,
            rejected=outcome.rejected_count,
            reused=outcome.reused,
            retried=outcome.retried,
        )
        return list(outcome.claims)

    @staticmethod
    def _validate_claims(
        state: RunState, ctx: RunContext, agent: AgentContext, claims: Sequence[Claim]
    ) -> tuple[int, int, str]:
        """Validate the page's claims inside the rest of its own share."""
        failed = 0
        skipped = 0
        reason = ""
        budget = agent.budget
        for index, claim in enumerate(claims):
            if budget is not None and budget.stopped():
                reason = "cancelled"
                skipped = len(claims) - index
                break
            if budget is not None and budget.remaining_s() < MIN_ATTEMPT_S:
                reason = "budget"
                skipped = len(claims) - index
                break
            try:
                text = ctx.snapshots.get(claim.source_sha256)
                validate_claim(
                    agent,
                    claim,
                    SnapshotText(
                        source_id=claim.source_id,
                        sha256=claim.source_sha256,
                        text=text,
                    ),
                )
            except (SupervisorError, OSError, SnapshotError, LedgerError):
                failed += 1
        state.counters.validations_failed += failed
        summary = ctx.ledger.summary()
        state.counters.verdicts = dict(summary.by_verdict)
        return failed, skipped, reason

    @staticmethod
    def _emit_result(ctx: RunContext, *, found: int, report: BreadthReport) -> None:
        ctx.emit(
            "breadth.result",
            {
                "found": found,
                "fetched": report.fetched,
                "skipped_reason": report.skipped_reason,
                "refused": report.fetch_refused,
            },
        )


def _announce_shaped(ctx: RunContext, record: BreadthQueryRecord) -> None:
    """Say, before the request, that this query is a shaped form of the plan.

    Phase 19's event, with the same fields: ``query`` is what the claim built
    and ``shaped_query`` is what the chain receives. Breadth never spends a
    request on the over-budget text, so the reason is the budget, not a
    provider.
    """
    if not record.shaped:
        return
    record_shaped_substitution(
        ctx,
        query=record.asked,
        shaped_query=record.query,
        reason=(
            "the claim-built query was over the search budget of "
            f"{MAX_QUERY_WORDS} words and {MAX_QUERY_CHARS} characters"
        ),
    )


def _note_shaping(state: RunState, plan: Sequence[BreadthQueryRecord]) -> None:
    """Say on the run how much of the plan the budget reshaped.

    Two facts a person needs to read the pass honestly: how many queries are not
    the text the claim built (the shaper made them fit), and how many were not
    sent at all because the suffix could not fit. Silence would make a dropped
    disagreement look like a pass that never asked.
    """
    shaped = sum(1 for record in plan if record.shaped)
    dropped = [record for record in plan if record.dropped]
    parts: list[str] = []
    if shaped:
        parts.append(f"{shaped} shaped from the claim's own words")
    if dropped:
        parts.append(
            f"{len(dropped)} dropped for the {MAX_QUERY_WORDS}-word/{MAX_QUERY_CHARS}-char budget"
        )
    if parts:
        state.note("breadth: " + ", ".join(parts))


def _analysis_agent(ctx: RunContext) -> AgentContext:
    """The budget one captured page's analysis gets: its own reserved share.

    Deliberately not the pass ceiling. Phase 12's failure was exactly this: the
    pass had fetched a page and then had only the few seconds left under its
    ceiling to read it, so a 45 s pass guaranteed an unread page. A page that
    was fetched under the reservation has at least one attempt's worth of time
    to be read, and the reservation gate is what guarantees it existed.
    """
    left = source_analysis_budget_s(ctx)
    budget = replace(
        ctx.budget,
        deadline_s=max(0.05, left),
        attempt_timeout_s=max(0.05, min(ctx.budget.attempt_timeout_s, left)),
        max_attempts_per_run=max(1, ctx.budget.attempts_left()),
    )
    return replace(ctx.agent(), budget=budget)


def _stop_reason(ctx: RunContext, started: float, ceiling: float) -> str:
    """``budget``, ``ceiling``, ``cancelled`` or empty when the pass may continue."""
    if ctx.budget.stopped():
        return "cancelled"
    if ctx.budget.remaining_s() < MIN_ATTEMPT_S:
        return "budget"
    if ctx.clock() - started >= ceiling:
        return "ceiling"
    return ""


__all__ = [
    "MAX_FETCHES",
    "MAX_TARGETS",
    "QUERIES_PER_TARGET",
    "SITE_STAGES",
    "BreadthNode",
    "BreadthSelection",
    "BreadthTarget",
    "breadth_queries",
    "breadth_query_plan",
    "build_breadth_queries",
    "capture_page",
    "normalise_url",
    "release_site",
    "select_breadth_targets",
    "site_key",
    "spread_by_site",
    "target_outcomes",
]
