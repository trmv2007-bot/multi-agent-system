"""What a follow-up may take from its parent: captured pages, never claims.

A follow-up is a new run whose question is asked against a previous run's
captured evidence. The reuse is deliberately narrow:

* **Sources are inherited as candidates, not handed over.** A parent capture is
  eligible only when its own text contains every significant term of the new
  question and its capture is still inside the cache policy (inside the
  window, object still hashes to its address, not a browser challenge). The
  source keeps the parent's ``source_id`` and ``sha256``, so the child's
  evidence cites the exact capture it read, and ``inherited_from`` names the
  parent run. Everything else is searched and fetched by the child as usual.
* **Claims are never inherited.** The child's extract node re-reads every
  inherited page itself (no extraction-record reuse for a capture the parent
  holds) and every claim is validated by the child's own validator. On top of
  that, :func:`claim_exclusions` gives the extractor the parent's claim ids to
  refuse: a claim id is derived from ``(source_id, text)``, and an inherited
  capture keeps the parent's id, so re-extracting the parent's sentence would
  otherwise reproduce the parent's claim id. Refusing it is the structural
  guarantee that no sentence of a follow-up answer can cite a claim the parent
  held. A fact the child re-derives from a *new* capture is a different claim
  id and is allowed.
* **The parent's question is plan context, not evidence.** "what about 2025?"
  is unanswerable alone, so the planner sees the previous question to build a
  real query. Nothing from the parent's answer enters the child's evidence.

The term rule is conservative on purpose: every significant term must appear
in the page's own words. A page that matches only half the question is not
"what still answers" - inheriting it would spend a source slot on evidence the
child did not ask for.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Final

from mas.contracts import utc_now
from mas.ledger.cache import normalise_url, parse_ts
from mas.ledger.snapshots import SnapshotError
from mas.runtime.engine import RunNotFoundError, RunStateError
from mas.runtime.state import FollowUpReport, RunState, SourceRef
from mas.tools.fetch import is_challenge_text

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the import graph acyclic
    from mas.runtime.engine import RunContext

TERM_MIN_CHARS: Final = 3
"""Shorter tokens are articles, initials and units; they do not select a page."""

STEM_MIN_CHARS: Final = 5
"""Two words this long that start with the same five letters are one term.

This is a filter, not a stemmer: it lets ``employ`` select a page that says
``employs`` and ``report`` one that says ``reported``. A shorter root would
over-match (``art`` in ``article``), and an exact match would miss the
inflection that makes the page the right one.
"""

STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "about",
        "according",
        "after",
        "again",
        "against",
        "also",
        "among",
        "and",
        "any",
        "are",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "can",
        "could",
        "did",
        "does",
        "doing",
        "done",
        "during",
        "each",
        "few",
        "for",
        "from",
        "had",
        "has",
        "have",
        "here",
        "how",
        "into",
        "its",
        "just",
        "less",
        "like",
        "made",
        "many",
        "may",
        "might",
        "more",
        "most",
        "much",
        "must",
        "near",
        "need",
        "neither",
        "nor",
        "not",
        "now",
        "off",
        "once",
        "only",
        "onto",
        "other",
        "our",
        "out",
        "over",
        "own",
        "per",
        "put",
        "said",
        "same",
        "say",
        "says",
        "see",
        "she",
        "should",
        "since",
        "some",
        "still",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "too",
        "under",
        "until",
        "very",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "whose",
        "why",
        "will",
        "with",
        "within",
        "without",
        "would",
        "you",
        "your",
    }
)
"""Question words and function words: a page cannot be selected by these."""

_WORD_RE: Final = re.compile(r"[a-z0-9]+")


class FollowUpError(Exception):
    """A follow-up cannot be resolved or inherited, with the sentence why.

    Raised at submit time (so the CLI and the API refuse before a run exists)
    and again at graph build time (so a state that names a parent the ledger no
    longer has fails the run with the same words instead of silently becoming a
    normal run).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class ParentCapture:
    """One usable capture of the parent run, as the child may inherit it."""

    source_id: str
    url: str
    final_url: str
    title: str
    sha256: str
    chars: int
    status: int
    extractor_version: str
    fetched_at: str


@dataclass(frozen=True)
class FollowUp:
    """The parent a follow-up stands on: its question, captures and claim ids."""

    run_id: str
    question: str
    captures: tuple[ParentCapture, ...]
    claim_ids: frozenset[str]
    source_ids: frozenset[str]

    def capture_for(self, source_id: str) -> ParentCapture | None:
        for capture in self.captures:
            if capture.source_id == source_id:
                return capture
        return None


def words(text: str) -> tuple[str, ...]:
    """Lower-case alphanumeric tokens, in the order they appear."""
    return tuple(_WORD_RE.findall((text or "").casefold()))


def question_terms(question: str) -> tuple[str, ...]:
    """The tokens a parent page must contain to be inherited for ``question``.

    Order-free, deduplicated, every token at least :data:`TERM_MIN_CHARS` long
    and not a stopword. Numbers are kept: a year is the most selective term a
    follow-up usually has.
    """
    terms: list[str] = []
    for token in words(question):
        if len(token) < TERM_MIN_CHARS or token in STOPWORDS:
            continue
        if token not in terms:
            terms.append(token)
    return tuple(terms)


def same_term(left: str, right: str) -> bool:
    """True when two words name the same term: equal, or a shared five-letter root."""
    if left == right:
        return True
    if len(left) < STEM_MIN_CHARS or len(right) < STEM_MIN_CHARS:
        return False
    return left[:STEM_MIN_CHARS] == right[:STEM_MIN_CHARS]


def contains_terms(text: str, terms: Sequence[str]) -> bool:
    """True when every term appears in ``text`` as a word (inflections count)."""
    if not terms:
        return False
    present = set(words(text))
    return all(any(same_term(term, token) for token in present) for term in terms)


def resolve_follow_up(
    load_state: Callable[[str], RunState],
    parent_run_id: str,
) -> FollowUp:
    """The parent a follow-up may stand on, or :class:`FollowUpError`.

    ``load_state`` is the run store's reader, passed as a function so this
    module does not depend on the store's lifecycle and a test can hand in a
    dictionary. The refusals are the ones a person can act on: no such run,
    a run of another mode, or a run still writing.
    """
    parent_id = (parent_run_id or "").strip()
    if not parent_id:
        raise FollowUpError("a follow-up needs the run id it follows up on")
    try:
        parent = load_state(parent_id)
    except (RunNotFoundError, RunStateError):
        raise FollowUpError(
            f"there is no run {parent_id} in this state directory to follow up on"
        ) from None
    if parent.mode != "research":
        raise FollowUpError(
            f"run {parent_id} is a {parent.mode} run; a follow-up needs a research run"
        )
    if parent.status in {"queued", "running"}:
        raise FollowUpError(
            f"run {parent_id} is still {parent.status}; a follow-up needs the captures "
            "a finished run holds"
        )
    captures = tuple(
        ParentCapture(
            source_id=source.source_id,
            url=source.url,
            final_url=source.final_url,
            title=source.title,
            sha256=source.sha256,
            chars=source.chars,
            status=source.status,
            extractor_version=source.extractor_version,
            fetched_at=source.fetched_at,
        )
        for source in parent.sources
        if source.ok
    )
    return FollowUp(
        run_id=parent.run_id,
        question=parent.question,
        captures=captures,
        claim_ids=frozenset(parent.claims),
        source_ids=frozenset(capture.source_id for capture in captures)
        | frozenset(source.source_id for source in parent.sources if source.ok),
    )


def claim_exclusions(ctx: RunContext) -> frozenset[str]:
    """The claim ids the extractor must refuse: the parent's own claims.

    Empty on a normal run. On a follow-up this is what makes "never inherit a
    claim" true without trusting the writer: the claim id is a function of the
    capture and the sentence, and an inherited capture is the parent's, so a
    re-extracted parent sentence would otherwise carry the parent's id.
    """
    return ctx.follow_up.claim_ids if ctx.follow_up is not None else frozenset()


def _now() -> datetime:
    return utc_now()


def _age_s(fetched_at: str, now: datetime) -> int | None:
    parsed = parse_ts(fetched_at)
    if parsed is None:
        return None
    return max(0, int((now - parsed).total_seconds()))


def _count(report: FollowUpReport, reason: str) -> None:
    report.skips[reason] = report.skips.get(reason, 0) + 1


def inherit(state: RunState, ctx: RunContext, follow_up: FollowUp) -> FollowUpReport:
    """Add every parent capture that still answers this question, or say why not.

    Runs before the child's own search, so inherited pages are part of the
    run's evidence from the first capture onward. A capture is used only when
    it is inside the cache policy; a stale, unreadable, corrupt or challenged
    page is counted as a skip and never cited. The number of inherited pages is
    capped at the run's own source budget, and pages past the cap are counted
    rather than silently dropped.
    """
    now = _now()
    terms = question_terms(state.question)
    report = FollowUpReport(
        parent_run_id=follow_up.run_id,
        parent_question=follow_up.question,
        parent_claims=len(follow_up.claim_ids),
        considered=len(follow_up.captures),
    )
    if ctx.cache is None:
        # The cache's switch is off, and its meaning is that no capture is
        # reused: the follow-up keeps the parent's question as context and
        # fetches every page itself, rather than inheriting behind the switch.
        if follow_up.captures:
            report.skips["cache_off"] = len(follow_up.captures)
        state.note(
            "follow-up: the capture cache is off for this run, so nothing is inherited "
            "from the parent; every page is fetched from the network"
        )
        return report
    if not terms:
        report.skips["no_terms"] = len(follow_up.captures)
        state.note(
            "follow-up: the question has no significant term to match against the "
            "parent's captures, so every page is searched and fetched"
        )
        return report
    held = inherited_urls(state)
    limit = max(1, ctx.max_sources)
    for capture in follow_up.captures:
        reason, text = _candidate(state, ctx, capture, terms=terms, held=held, now=now)
        if reason is not None:
            _count(report, reason)
            continue
        report.matched += 1
        if report.reused >= limit:
            report.overflow += 1
            continue
        problem = _policy_problem(ctx, capture, text)
        if problem is not None:
            _count(report, problem)
            continue
        _add_inherited(state, ctx, follow_up, capture, text, now=now)
        report.reused += 1
    return report


def _candidate(  # noqa: PLR0913 - each argument is one fact the check needs
    state: RunState,
    ctx: RunContext,
    capture: ParentCapture,
    *,
    terms: Sequence[str],
    held: set[str],
    now: datetime,
) -> tuple[str | None, str]:
    """``(skip reason, text)`` for one parent capture: ``reason`` is None when usable."""
    key = normalise_url(capture.url) or normalise_url(capture.final_url)
    if capture.source_id in captured_ids(state) or (key and key in held):
        return "already_held", ""
    age = _age_s(capture.fetched_at, now)
    if age is None or age > ctx.settings.cache.max_age_s:
        return "stale", ""
    try:
        text = ctx.snapshots.get(capture.sha256)
    except (OSError, SnapshotError):
        return "unreadable", ""
    if not contains_terms(text, terms):
        return "not_relevant", ""
    return None, text


def _policy_problem(ctx: RunContext, capture: ParentCapture, text: str) -> str | None:
    """Why the cache policy refuses this capture, or None when it accepts it."""
    cache = ctx.cache
    if cache is not None:
        problem = cache.verify_object(capture.sha256)
        if problem is not None:
            return "missing" if problem == "missing" else "corrupt"
    if is_challenge_text(text, capture.title):
        return "challenge"
    return None


def _add_inherited(  # noqa: PLR0913 - one argument per field it records
    state: RunState,
    ctx: RunContext,
    follow_up: FollowUp,
    capture: ParentCapture,
    text: str,
    *,
    now: datetime,
) -> None:
    """Record one inherited capture as this run's source, with its parent named."""
    del text
    age = _age_s(capture.fetched_at, now) or 0
    source = SourceRef(
        source_id=capture.source_id,
        url=capture.url,
        final_url=capture.final_url,
        title=capture.title,
        sha256=capture.sha256,
        status=capture.status,
        extractor_version=capture.extractor_version,
        chars=capture.chars,
        reused=True,
        age_s=age,
        fetched_at=capture.fetched_at,
        inherited_from=follow_up.run_id,
    )
    state.add_source(source)
    ctx.emit(
        "source.reused",
        {
            "url": capture.url,
            "sha256": capture.sha256,
            "age_s": age,
            "source_id": capture.source_id,
            "inherited_from": follow_up.run_id,
        },
    )


def inherited_urls(state: RunState) -> set[str]:
    """The normalised URLs this run already holds, inherited or fetched."""
    urls: set[str] = set()
    for source in state.sources:
        for value in (source.url, source.final_url):
            key = normalise_url(value)
            if key:
                urls.add(key)
    return urls


def captured_ids(state: RunState) -> frozenset[str]:
    """The capture ids in this run's own state."""
    return frozenset(source.source_id for source in state.sources)
