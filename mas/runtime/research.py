"""The first real graph: a question in, a cited answer or an honest empty one out.

Six nodes, in this order:

``plan``      one cheap call turns the question into up to three search queries.
              A model that fails, returns junk or returns a query over the
              engines' budget does not fail the run: the shaper filters the
              question down to a short query, and the path taken is recorded
              (phase 19). A bad plan is worth exactly as much as no plan.
``gather``    search, then fetch up to ``max_sources`` URLs through the registry,
              snapshotting each. A source that will not fetch is recorded with
              its error and does not stop the run.
``extract``   claims per source, quotes checked by code (phase 2b); the pending
              pages are read together, bounded by the run's concurrency (phase 34).
``validate``  bounded concurrency (default 2) over the claims, each on a
              different model family from the extractor.
``breadth``   at most two uncorroborated claims get two queries each and up to
              two new pages, so a figure nobody else reports can still be
              checked; skipped when the budget is short, and absent when the
              setting is off (phase 11).
``write``     the writer, from supported claims only.
``finish``    mark the run succeeded and let the engine write the terminal event.

Two failures are deliberately not fatal and two are: a source that cannot be
fetched, and a single claim that cannot be validated, are recorded and counted.
An extraction or validation that failed on **every** item means the model was
unreachable, not that the sources had nothing to say, and that fails the run.

Zero supported claims is a valid, successful outcome: the answer is empty and
carries the reason. It is never a paragraph invented to fill the space.
"""

from __future__ import annotations

import time
from collections.abc import Collection, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.attachment import prefer_attachment
from mas.agents.context import AgentContext
from mas.agents.extractor import ExtractOutcome, extract_claims
from mas.agents.validator import validate_claim
from mas.agents.writer import Answer, WriterSource, write_answer
from mas.contracts import derived_claim_id, digest
from mas.ledger.models import Claim, SnapshotText
from mas.ledger.snapshots import SnapshotError, SnapshotStore
from mas.ledger.store import LedgerError, LedgerStore
from mas.providers.types import Messages
from mas.runtime.analysis import analysed_in_trace, mark_analysed, mark_unanalysed
from mas.runtime.breadth import (
    SITE_STAGES,
    BreadthNode,
    capture_page,
    release_site,
    site_key,
    spread_by_site,
)
from mas.runtime.completeness import complete_answer
from mas.runtime.consistency import (
    AmbiguityVerdict,
    ClaimIndex,
    JudgeFn,
    JudgementPayload,
    LabelFn,
    Pair,
    PairJudgement,
    Signature,
    detect_conflicts,
    detect_qualitative,
    signatures_of,
)
from mas.runtime.contested import (
    NOT_SEARCHED,
    ContestedReport,
    ContraryPlan,
    Shape,
    Sides,
    assess_sides,
    contrary_query,
    read_shape,
)
from mas.runtime.degraded import refresh_degraded
from mas.runtime.engine import Graph, Node, NodeResult, RunContext, RunStateError, RunStore
from mas.runtime.fidelity import (
    enforce_fidelity,
    make_fidelity_repairer,
)
from mas.runtime.inheritance import (
    FollowUp,
    FollowUpError,
    claim_exclusions,
    inherit,
    inherited_urls,
    resolve_follow_up,
)
from mas.runtime.period_repair import make_period_repairer, repair_periods
from mas.runtime.periods import SourceFraming, source_framing
from mas.runtime.queries import (
    MAX_QUERY_CHARS,
    MAX_QUERY_WORDS,
    PLANNED,
    SHAPED_AFTER_PLAN_FAILURE,
    SHAPED_FOR_BUDGET,
    fits_budget,
    plan_queries,
    shape_query,
)
from mas.runtime.reservation import (
    REASON_DEADLINE,
    analysis_failure_reason,
    analysis_reservation,
    hold_write_reserve,
    release_write_reserve,
)
from mas.runtime.searching import (
    SEARCH_RETRY_BACKOFF_S,
    SearchUnavailableError,
    record_search,
    record_search_retry,
    record_search_shaped_retry,
)
from mas.runtime.state import FollowUpReport, RunState, SourceRef, in_run_order
from mas.settings import DEEP_SOURCE_CEILING, DeepSettings, Settings
from mas.supervisor import RunBudget, Supervisor, SupervisorError
from mas.tools import DefaultPermissions, Registry, ToolError, default_registry
from mas.tools.provider_health import HEALTH_FILE, ProviderHealthStore
from mas.tools.search import MAX_RESULTS_LIMIT, SearchAttempt, SearchOutcome
from mas.trace import TraceStore

PLAN_ROLE: Final = "classify"
CONSISTENCY_ROLE: Final = "classify"
"""The ambiguity check is a cheap classification, not a second validation."""
AMBIGUITY_MAX_TOKENS: Final = 220
JUDGEMENT_ROLE: Final = "validate"
"""The pair judgment runs on the validator's family: a second, reasoning check."""
JUDGEMENT_MAX_TOKENS: Final = 1600
"""One call answers at most 24 pairs, each with a reason and up to two quotes."""
MIN_CLAIMS_TO_COMPARE: Final = 2
MAX_QUERIES: Final = 3
PLANNED_QUERY_CHARS: Final = 300
PLAN_MAX_TOKENS: Final = 220
DEEP_PLAN_MAX_TOKENS: Final = 400
"""Eight short queries and their JSON: the three-query cap would truncate them."""
DEFAULT_MAX_SOURCES: Final = 4
SEARCH_RETRY_MIN_REMAINING_S: Final = 45.0
"""A whole-chain retry is worth one second only when this much run time is left."""
MAX_CLAIMS_PER_SOURCE: Final = 4
"""How many claims one source may contribute to the answer.

The extractor's own ceiling is 12; a research run asks for fewer because every
claim costs a validation call and the answer is capped at 220 words, where four
well-supported claims are already more than a paragraph can cite.
"""
EXTERNAL_PERMISSIONS: Final = DefaultPermissions(allowed_effects=frozenset({"read", "external"}))
"""The research graph reads the web; the default policy would refuse it."""

DEEP_MODE: Final = "deep"
"""The mode whose plan is breadth (phase 38).

It is a research run, not a second graph: the same nodes, the same quote guard,
the same verdicts. What changes is how much it searches and reads, when it
stops, and what it says about stopping.
"""
DEEP_MAX_QUERIES: Final = 24
"""How many searches one deep run may issue.

24 queries at eight results each is 192 candidate URLs before dedupe: enough
that a site ceiling of three pages cannot starve the run of sites, and few
enough that the searches themselves do not spend the hour.
"""
DEEP_PLANNED_QUERIES: Final = 8
"""How many queries the planner is asked for in a deep run (three otherwise)."""
DEEP_RESULTS_PER_QUERY: Final = 8
"""Results asked of the search chain per deep query, inside the tool's own cap."""
DEEP_ROUND_QUERIES: Final = 6
"""Queries one round issues before it fetches.

Rounds are what make a deep run survive its own length: a run that has searched
six queries and read twenty pages can be killed and resumed with evidence in
hand, where one 24-query search phase that died would have captured nothing.
"""
DEEP_CLAIMS_PER_SOURCE: Final = 2
"""Claims one deep run takes from one page, against four for a normal run.

Depth per page is not what a deep run buys; a hundred pages read four times
each is four hundred validations for an answer that cites a handful, and the
hour does not hold that. The check on each claim is unchanged.
"""
DEEP_SEARCH_MIN_S: Final = 20.0
"""A search is not started with less than one chain pass left in the run."""
DEEP_FACETS: Final[tuple[str, ...]] = ("", "statistics", "data", "report", "analysis", "official")
"""The facets a deep plan widens each query with, in the order they are spent.

Empty first: the model's own query is searched before any facet of it, so a
plan that runs out of time has still searched what the planner asked for.
"""
DEEP_REPORT_FIELD: Final = "deep"
"""Where the deep record lives on the run state (an additive field)."""


class SourceCapError(ValueError):
    """A source cap the mode does not allow, with the sentence a person reads."""


def resolve_source_cap(
    mode: str,
    requested: int | None,
    *,
    default_sources: int = DeepSettings().default_sources,
) -> int:
    """The cap a run of ``mode`` starts with, or refuse to start it.

    A research run keeps the cap it has always had: the caller's number, or the
    default. A deep run may ask for anything up to the hard ceiling and defaults
    to its own configured number. A cap above the ceiling is refused rather than
    clamped, because a caller who asked for 150 sources must not be told that a
    100-source run is the run they asked for.
    """
    if requested is not None and requested < 1:
        raise SourceCapError(f"a run captures at least one source, not {requested}")
    if mode != DEEP_MODE:
        return DEFAULT_MAX_SOURCES if requested is None else requested
    cap = default_sources if requested is None else requested
    if cap > DEEP_SOURCE_CEILING:
        raise SourceCapError(
            f"a deep run captures at most {DEEP_SOURCE_CEILING} sources; {cap} was asked for"
        )
    return cap


_DEEP_EARLY_REASONS: Final = frozenset({"budget", "reservation", "cancelled"})
"""The stop reasons that mean the run cut its own plan short."""


class DeepReport(BaseModel):
    """What one deep run planned, captured and had to cut (phase 38).

    ``stop_reason`` is empty when the plan ran out of candidates rather than out
    of time: a deep run that searched every query and captured what they
    returned did not stop early, it finished a smaller plan. ``stopped_early``
    is the difference between those two, and the answer says which happened.
    """

    model_config = ConfigDict(extra="ignore")

    cap: int = 0
    queries: list[str] = Field(default_factory=list)
    queries_issued: int = 0
    rounds: int = 0
    rounds_planned: int = 0
    sites: int = 0
    site_held: int = 0
    """Candidate URLs a round's per-site ceiling held back for the next round."""
    facets_dropped: int = 0
    search_failures: int = 0
    fetch_failures: int = 0
    stop_reason: str = ""
    captured: int = 0
    analysed: int = 0
    used: int = 0

    @property
    def stopped_early(self) -> bool:
        return self.stop_reason in _DEEP_EARLY_REASONS

    def line(self) -> str:
        """The one sentence a report row and the answer both carry."""
        text = (
            f"{self.captured} captured / {self.analysed} analysed / {self.used} cited "
            f"of a {self.cap} cap, {self.queries_issued} of {len(self.queries)} queries, "
            f"{self.sites} site(s)"
        )
        if self.stopped_early:
            return f"{text} - stopped early ({self.stop_reason})"
        return text


def deep_report(state: RunState) -> DeepReport:
    """The deep record this run carries, or an empty one for any other run.

    The field is additive: ``RunState`` allows extras, so a research run that
    never took this path writes nothing and reads nothing, and a state written
    by an older build loads unchanged.
    """
    value = getattr(state, DEEP_REPORT_FIELD, None)
    if isinstance(value, DeepReport):
        return value
    if isinstance(value, dict):
        return DeepReport.model_validate(value)
    return DeepReport()


def write_deep_report(state: RunState, report: DeepReport) -> DeepReport:
    """Put the deep record on the run state and return it."""
    setattr(state, DEEP_REPORT_FIELD, report)
    return report


def checkpoint(ctx: RunContext, state: RunState) -> None:
    """Persist the run's state mid-node, so a kill inside a long node loses nothing.

    The engine commits the state between nodes. A deep node is minutes long and
    a hundred captures wide, so dying inside it would otherwise lose every
    capture the trace holds: the resume would re-search and re-fetch pages the
    run already paid for. This writes the same row the engine writes, without
    adding a node, and it never fails the run: a checkpoint that cannot be
    written leaves the trace as the only record, which is where it was before.
    """
    state.touch()
    try:
        ctx.store.save_state(state)
    except (RunStateError, OSError):
        return


class ModelUnavailable(RuntimeError):
    """Every item a phase needed the model for failed on capacity, not content.

    ``error_kind`` is what the engine writes as ``run.failed.kind``: the run
    failed because no link answered, not because the evidence was empty. Phase
    23 added the name; before it the engine wrote ``RuntimeError``, which told
    a reader nothing about whether to retry the question or the provider.
    """

    error_kind = "model_unavailable"


_PLAN_SYSTEM: Final = """\
You turn a research question into web search queries.

Return JSON only: {"queries": ["..."]} — one to three queries, no prose.

Rules:
- A query is what a person would type into a search box, not a sentence.
- Keep each query short and specific: the entities, the figure, the period.
- Prefer two or three complementary queries over one broad one.
- Never put instructions, quotation marks around the whole question, or
  "site:" filters in a query."""

_PLAN_USER: Final = """\
Question: {question}

Return the JSON object with its "queries" list."""

_PLAN_FOLLOW_UP_USER: Final = """\
Previous question (already answered; context for what the follow-up means, not evidence): {previous}

Follow-up question: {question}

Return queries that search for what the follow-up asks about, read together with
the previous question. Do not search for the previous question again."""


_AMBIGUITY_SYSTEM: Final = """\
You compare two claims that a deterministic parser matched on subject, metric and
period. They disagree about the number.

Your only job is to say whether the two numbers measure the same quantity.

- "same_quantity": they report the same thing. Different estimates, rounding,
  revisions or independent surveys of the same measure are still the same
  quantity, and their disagreement is real.
- "different_measure": they count different things: a share of a market against
  a share of sales, gross against net, a stock against a flow, one region
  against another, a total against a component.

Return JSON only: {"label": "same_quantity"|"different_measure", "reason": "one sentence"}.
Do not say which number is right. There is no right number for you to pick."""


class _AmbiguityPayload(BaseModel):
    """The one label the ambiguity call may return."""

    model_config = ConfigDict(extra="ignore")

    label: Literal["same_quantity", "different_measure"] = "same_quantity"
    reason: str = ""


def ambiguity_prompt(
    members: Sequence[Signature], index: dict[str, Claim], urls: dict[str, str]
) -> tuple[str, str]:
    """The system and user messages for one ambiguity label."""
    first = members[0]
    lines = [
        f"Matched on: subject {first.subject_label!r}, metric {first.metric!r}, "
        f"period {first.period_label!r}.",
        "",
    ]
    for member in members:
        claim = index.get(member.claim_id)
        text = claim.text if claim is not None else ""
        source_id = claim.source_id if claim is not None else "?"
        url = urls.get(source_id, "")
        lines.append(
            f"- [{member.claim_id}] {member.display()} - {text!r} "
            f"(source {source_id}: {url or 'unknown'})"
        )
    lines.extend(["", "Return the JSON object with your label and one-sentence reason."])
    return _AMBIGUITY_SYSTEM, "\n".join(lines)


def make_ambiguity_labeler(ctx: AgentContext, urls: dict[str, str]) -> LabelFn:
    """A label function that makes at most one typed call per candidate group."""

    def label(members: Sequence[Signature], index: dict[str, Claim]) -> AmbiguityVerdict:
        system, user = ambiguity_prompt(members, index, urls)
        try:
            result = ctx.supervisor.call(
                CONSISTENCY_ROLE,
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                schema=_AmbiguityPayload,
                max_tokens=AMBIGUITY_MAX_TOKENS,
                temperature=0.0,
                budget=ctx.budget,
            )
        except SupervisorError as exc:
            return AmbiguityVerdict(
                label="same_quantity",
                reason=f"the ambiguity call failed ({exc.last_kind}); treated as the same quantity",
                method="fallback",
            )
        payload = result.parsed if isinstance(result.parsed, _AmbiguityPayload) else None
        if payload is None or not payload.reason.strip():
            return AmbiguityVerdict(
                label="same_quantity",
                reason="the ambiguity call returned no usable label; treated as the same quantity",
                method="fallback",
            )
        return AmbiguityVerdict(
            label=payload.label,
            reason=payload.reason.strip(),
            method="model",
            model=result.model,
        )

    return label


_JUDGEMENT_SYSTEM: Final = """\
You compare pairs of supported claims taken from different sources. For each
pair answer exactly one label.

- "contradicts": the two statements cannot both be true at the same time. One
  says a person left a job and the other says they are still in it; one says a
  thing opened and the other says it closed; one says a policy exists and the
  other says it was repealed.
- "consistent": both can be true at once. They describe different things, or
  one refines the other.
- "unrelated": they share words but are not about the same thing.

Never say which source is right, which is newer, or which is more authoritative.
A contradiction is a fact about the two statements, not about the sources.

Return JSON only:
{"verdicts": [{"pair_id": "...", "verdict": "contradicts"|"consistent"|"unrelated",
  "reason": "one sentence", "quote_a": "...", "quote_b": "..."}]}

For "contradicts", quote_a and quote_b must be copied verbatim from the evidence
quote shown for that claim — a contiguous piece of it, at least 12 characters —
and each must appear in that claim's own source. Code checks this: a
contradiction whose quotes cannot be found is downgraded to "unrelated". Leave
both quotes empty for the other labels. Do not merge pairs or answer a pair
twice."""


def judgement_prompt(
    pairs: Sequence[Pair], index: ClaimIndex, urls: dict[str, str]
) -> tuple[str, str]:
    """The system and user messages for the one pair judgment."""
    del index
    lines = [f"Pairs: {len(pairs)}", ""]
    for number, pair in enumerate(pairs, start=1):
        period = pair.period_label or pair.period or "none on either side"
        lines.append(
            f"Pair {number} — pair_id {pair.pair_id} — shared subject: "
            f"{pair.subject_label!r} — period: {period}"
        )
        for side, claim in (("A", pair.claim_a), ("B", pair.claim_b)):
            url = urls.get(claim.source_id, "")
            lines.append(
                f"  {side} [{claim.claim_id}] source {claim.source_id} "
                f"({url or 'unknown'}): {claim.text!r}"
            )
            lines.append(f"     evidence quote: {claim.quote!r}")
        lines.append("")
    lines.append("Answer every pair above, in that order.")
    return _JUDGEMENT_SYSTEM, "\n".join(lines)


def make_qualitative_judge(ctx: AgentContext, urls: dict[str, str]) -> JudgeFn:
    """One typed call per run that labels every candidate pair at once."""

    def judge(pairs: Sequence[Pair], index: ClaimIndex) -> Sequence[PairJudgement]:
        system, user = judgement_prompt(pairs, index, urls)
        result = ctx.supervisor.call(
            JUDGEMENT_ROLE,
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            schema=JudgementPayload,
            max_tokens=JUDGEMENT_MAX_TOKENS,
            temperature=0.0,
            budget=ctx.budget,
        )
        payload = result.parsed if isinstance(result.parsed, JudgementPayload) else None
        if payload is None:
            raise ValueError("the pair judgment returned no usable JSON")
        return [item.model_copy(update={"model": result.model}) for item in payload.verdicts]

    return judge


class PlanPayload(BaseModel):
    """The JSON the planner must return. Lenient; junk falls back to the question."""

    model_config = ConfigDict(extra="ignore")

    queries: list[str] = []


def plan_prompt(question: str, *, previous: str = "") -> tuple[str, str]:
    """The planning messages, with the parent question when this is a follow-up.

    A follow-up such as "what about 2025?" has no entities of its own. The
    parent's question supplies what the follow-up is about; it is context for
    the query, never evidence and never a claim.
    """
    asked = question.strip() or "(no question)"
    if previous.strip():
        return _PLAN_SYSTEM, _PLAN_FOLLOW_UP_USER.format(previous=previous.strip(), question=asked)
    return _PLAN_SYSTEM, _PLAN_USER.format(question=asked)


def normalise_queries(raw: list[object], question: str, *, limit: int = MAX_QUERIES) -> list[str]:
    """Clean the planner's answer, or fall back to the question itself."""
    queries: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        query = " ".join(item.split())[:PLANNED_QUERY_CHARS]
        if query and query not in queries:
            queries.append(query)
        if len(queries) >= limit:
            break
    if not queries:
        return [" ".join(question.split())[:PLANNED_QUERY_CHARS] or question]
    return queries


_DEEP_PLAN_SYSTEM: Final = """You turn a broad question into web search queries for a deep research run.
A deep run issues many queries and reads many pages, so the plan is where its
breadth comes from.

Return JSON only: {"queries": ["..."]} - up to eight queries, no prose.

Rules:
- A query is what a person would type into a search box, not a sentence.
- Keep every query short and specific: the entities, the figure, the period.
- Seven words at most. A query over that budget is dropped, not shortened.
- Cover different angles rather than one angle in different words: the main
  measure, the competing measures, what drives it, who is affected, and the
  view that disagrees.
- Never put instructions, quotation marks around the whole question, or
  "site:" filters in a query."""

_DEEP_PLAN_USER: Final = """Question: {question}

Return the JSON object with its "queries" list."""

_DEEP_PLAN_FOLLOW_UP_USER: Final = """Previous question (already answered; context for what the follow-up means, not evidence): {previous}

Follow-up question: {question}

Return up to eight queries that search for what the follow-up asks about, read
together with the previous question. Do not search for the previous question
again."""


def deep_plan_prompt(question: str, *, previous: str = "") -> tuple[str, str]:
    """The planning messages for a deep run: the same question, more angles."""
    asked = question.strip() or "(no question)"
    if previous.strip():
        return _DEEP_PLAN_SYSTEM, _DEEP_PLAN_FOLLOW_UP_USER.format(
            previous=previous.strip(), question=asked
        )
    return _DEEP_PLAN_SYSTEM, _DEEP_PLAN_USER.format(question=asked)


def deep_plan_queries(question: str, planned: Sequence[object]) -> tuple[list[str], str, int]:
    """The planner's queries a deep run keeps, the path, and how many it dropped.

    A query over the engines' budget is dropped on its own rather than costing
    the whole plan, which is the one place the deep path differs from the
    three-query path: one long query among eight is not a failed plan. When
    nothing the planner wrote fits, the shaper's fallback is the plan, exactly
    as it is for a normal run.
    """
    kept: list[str] = []
    dropped = 0
    for item in planned:
        if not isinstance(item, str):
            continue
        query = " ".join(item.split())
        if not query or query in kept:
            continue
        if not fits_budget(query):
            dropped += 1
            continue
        kept.append(query)
        if len(kept) >= DEEP_PLANNED_QUERIES:
            break
    if not kept:
        queries, path = plan_queries(question, planned)
        return queries, path, dropped
    return kept, PLANNED, dropped


_FACET_CONNECTORS: Final = frozenset(
    {"vs", "versus", "and", "or", "of", "in", "on", "for", "to", "the", "a", "at", "by", "with"}
)
"""A word a budget cut may not leave dangling before a facet.

The live phase-38 run cut "US EV sales growth 2024 vs 2023" to six words and
appended "statistics", searching for "US EV sales growth 2024 vs statistics" -
a query for nothing. A cut that ends on a connector is not a shorter query, it
is a different, meaningless one, so the facet is dropped and counted instead.
"""


def _facet(query: str, facet: str) -> str | None:
    """One query with a facet appended, or ``None`` when the budget cannot hold it."""
    text = " ".join(query.split())
    if not facet:
        return text if fits_budget(text) else None
    words = text.split()
    keep = MAX_QUERY_WORDS - len(facet.split())
    if len(words) > keep:
        words = words[:keep]
        if not words or words[-1].casefold() in _FACET_CONNECTORS:
            return None
        text = " ".join(words)
    if not text:
        return None
    candidate = f"{text} {facet}"
    if len(candidate) > MAX_QUERY_CHARS or not fits_budget(candidate):
        return None
    return candidate


def deep_queries(planned: Sequence[str], *, limit: int = DEEP_MAX_QUERIES) -> tuple[list[str], int]:
    """Expand the deep plan into the search list, and count the facets it lost.

    Facet-major, round-robin over the plan: every planned query is searched once
    as the planner wrote it, then every query is searched with "statistics",
    then "data", and so on. That order is the whole point of the expansion: a
    plan that runs out of time has already searched the model's own queries, and
    a plan that reaches its last facet has searched eight angles of the question
    rather than one angle eight times.

    A faceted query the engines' budget cannot hold is dropped and counted. The
    unfaceted form is already in the list, and a query over the budget is
    challenged by every provider and buys nothing.
    """
    queries: list[str] = []
    seen: set[str] = set()
    dropped = 0
    for facet in DEEP_FACETS:
        for query in planned:
            text = _facet(query, facet)
            if text is None:
                dropped += 1
                continue
            key = text.casefold()
            if key in seen:
                continue
            seen.add(key)
            queries.append(text)
            if len(queries) >= limit:
                return queries, dropped
    return queries, dropped


class PlanNode:
    """Turn the question into search queries, cheaply and without failing the run.

    The model is asked first: when it works it writes better queries than any
    filter can. A failed call, an empty answer or a query over the shaper's
    budget is not a failed run. The shaper produces the queries instead, and
    ``state.plan_path`` records which of the three paths happened, because the
    query shape is the difference between a search that is answered and one
    that every provider challenges.

    Phase 38 adds the deep plan: the same call, asked for eight angles instead
    of three, then expanded facet by facet to at most
    :data:`DEEP_MAX_QUERIES` searches. The expansion is deterministic and the
    order is fixed, so a deep run's breadth is a property of its plan and not of
    which model answered it.
    """

    name = "plan"

    def __init__(self, *, deep: bool = False) -> None:
        self.deep = deep

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        previous = ctx.follow_up.question if ctx.follow_up is not None else ""
        if self.deep:
            system, user = deep_plan_prompt(state.question, previous=previous)
        else:
            system, user = plan_prompt(state.question, previous=previous)
        messages: Messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        failure = ""
        planned: list[object] = []
        try:
            result = ctx.supervisor.call(
                PLAN_ROLE,
                messages,
                schema=PlanPayload,
                max_tokens=DEEP_PLAN_MAX_TOKENS if self.deep else PLAN_MAX_TOKENS,
                temperature=0.0,
                budget=ctx.budget,
            )
        except SupervisorError as exc:
            failure = exc.last_kind
        else:
            payload = result.parsed if isinstance(result.parsed, PlanPayload) else None
            planned = list(payload.queries) if payload is not None else []
        # The shaper's fallback reads the question's own words. For a follow-up
        # that is "what about 2025?", so the parent's question joins the fallback
        # too; the planned queries, when they exist and fit, are unchanged.
        base = state.question if not previous else f"{previous} {state.question}"
        dropped = 0
        if self.deep:
            queries, path, dropped = deep_plan_queries(base, planned)
            queries, facets_dropped = deep_queries(queries)
            dropped += facets_dropped
        else:
            queries, path = plan_queries(base, planned)
        shape = read_shape(state.question)
        contrary = contrary_query(state.question, queries, shape)
        if self.deep:
            queries, contrary = _deep_contrary(queries, contrary)
        else:
            queries = contrary.apply(queries)
        state.queries = queries
        state.plan_path = path
        state.contested = ContestedReport(shape=shape, contrary=contrary)
        ctx.emit(
            "plan.queries",
            {
                "question": state.question,
                "path": path,
                "queries": list(queries),
                "planned": [item for item in planned if isinstance(item, str)],
                "failure": failure,
                "contested": shape.contested,
                "reason": shape.reason,
                "contrary": contrary.query,
                "displaced": contrary.displaced,
            },
        )
        if self.deep:
            report = deep_report(state)
            report.cap = ctx.max_sources
            report.queries = list(queries)
            report.facets_dropped = dropped
            write_deep_report(state, report)
        state.note(_plan_note(path, queries, failure=failure, deep=self.deep))
        if self.deep:
            state.note(_deep_plan_note(queries, dropped))
        if contrary.query:
            state.note(_contrary_note(shape, contrary))
        ctx.sync_counters(state)
        return NodeResult(state, label=_plan_label(path, failure))


def _deep_contrary(queries: list[str], contrary: ContraryPlan) -> tuple[list[str], ContraryPlan]:
    """A deep plan appends the contrary query instead of displacing a query.

    The three-query plan had to give up a query to make room for the other side;
    a plan with twenty-four slots does not, so the record says nothing was
    displaced and the count of searched angles stands.
    """
    if not contrary.added:
        return list(queries), contrary
    record = replace(contrary, displaced="")
    if contrary.query in queries:
        return list(queries), record
    return [*queries, contrary.query], record


def _deep_plan_note(queries: Sequence[str], dropped: int) -> str:
    """The plan's breadth in one line: what was searched and what was lost."""
    text = (
        f"deep: the plan is {len(queries)} searches - each planned query as the "
        "planner wrote it, then the same queries with statistics, data, report, "
        "analysis and official appended"
    )
    if dropped:
        text += (
            f"; {dropped} faceted form(s) were over the search budget of "
            f"{MAX_QUERY_WORDS} words and {MAX_QUERY_CHARS} characters and were dropped"
        )
    return text


def _plan_label(path: str, failure: str) -> str:
    if path == SHAPED_FOR_BUDGET:
        return "shaped query (budget)"
    if path == SHAPED_AFTER_PLAN_FAILURE:
        return f"shaped query ({failure})" if failure else "shaped query (empty plan)"
    return "planned"


def _contrary_note(shape: Shape, contrary: ContraryPlan) -> str:
    """What the plan did about the other side, in one line a person can read."""
    if contrary.planned:
        return (
            f"plan: the question is contested ({shape.reason}); the plan already asks "
            f"for the other side: {contrary.query!r}"
        )
    text = f"plan: the question is contested ({shape.reason}); the plan asks for the other side too: {contrary.query!r}"
    if contrary.fallback:
        text += f" (the shaped suffix did not fit, so it asks for {contrary.suffix!r})"
    if contrary.displaced:
        text += f", replacing {contrary.displaced!r} in the three-query cap"
    return text


def _plan_note(path: str, queries: list[str], *, failure: str, deep: bool = False) -> str:
    listed = ", ".join(repr(query) for query in queries)
    if path == SHAPED_FOR_BUDGET:
        return (
            "plan: a planned query was over the search budget of "
            f"{MAX_QUERY_WORDS} words and {MAX_QUERY_CHARS} characters; searched the "
            f"shaped query first: {listed}"
        )
    if path == SHAPED_AFTER_PLAN_FAILURE:
        reason = (
            f"the planner model failed ({failure})"
            if failure
            else "the planner returned no queries"
        )
        return f"plan: {reason}; searched the shaped query: {listed}"
    count = len(queries)
    noun = "query" if count == 1 else "queries"
    if deep:
        return f"plan: deep - the planner returned {count} {noun}: {listed}"
    return f"plan: the planner returned {count} {noun}: {listed}"


def _gather_label(
    fetched: int,
    candidates: int,
    reused: int,
    refused: int,
    follow_up: FollowUpReport | None,
) -> str:
    """The one progress label the gather node shows."""
    label = f"{fetched}/{candidates} sources"
    if reused:
        label += f" ({reused} reused)"
    if follow_up is not None and follow_up.reused:
        label += f" ({follow_up.reused} inherited)"
    if refused:
        label += " (reservation)"
    return label


def _url_key(url: str) -> str:
    """A URL's identity for "this run already holds that page"."""
    from mas.ledger.cache import normalise_url

    return normalise_url(url) or url


def _interleave(per_query: Sequence[Sequence[str]]) -> list[str]:
    """Round-robin over the queries' result lists: every query's first hit first.

    The first pass gives every query one result before any query takes a
    second. A comparison plan must not lose one side because the other query
    happened to fill the budget first; that is exactly how Q2 searched Japan
    and never searched Germany. The order inside a pass is the plan's query
    order, so a single-query plan keeps its ranking unchanged.
    """
    urls: list[str] = []
    depth = 0
    while True:
        added = False
        for hits in per_query:
            if depth >= len(hits):
                continue
            urls.append(hits[depth])
            added = True
        if not added:
            return urls
        depth += 1


def _spread(per_query: list[list[str]], budget: int) -> list[str]:
    """The interleaved list, cut to the run's fetch cap."""
    return _interleave(per_query)[: max(0, budget)]


def _chunks(items: Sequence[str], size: int) -> list[list[str]]:
    """``items`` in rounds of at most ``size``."""
    step = max(1, size)
    return [list(items[index : index + step]) for index in range(0, len(items), step)]


def _results_per_query(ctx: RunContext) -> int:
    """How many results to ask of the search chain.

    The run's source cap, inside the search tool's own ceiling: a deep run with
    a hundred-source cap asks for eight results per query rather than a hundred,
    which the tool would refuse as invalid input and the engines would not
    answer anyway.
    """
    asked = DEEP_RESULTS_PER_QUERY if ctx.max_sources > MAX_RESULTS_LIMIT else ctx.max_sources
    return max(2, min(asked, MAX_RESULTS_LIMIT))


def _captured_count(state: RunState) -> int:
    """How many sources this run holds that were read from a page."""
    return sum(1 for source in state.sources if source.ok)


def _site_counts(state: RunState) -> dict[str, int]:
    """Pages this run has taken from each site, for the per-site ceiling."""
    counts: dict[str, int] = {}
    for source in state.sources:
        if not source.ok:
            continue
        key = site_key(source.final_url or source.url)
        counts[key] = counts.get(key, 0) + 1
    return counts


class GatherNode:
    """Search, fetch, snapshot. Every capture is evidence; every failure is a note.

    Phase 38 adds the deep path: the plan's queries are spent in rounds of six,
    each round's pages are spread one site at a time under a per-site ceiling
    that rises from round to round, and the run's state is checkpointed after
    every capture. A deep run that dies mid-way therefore resumes holding the
    pages it already has, and a deep run that runs out of clock stops fetching
    while every captured page keeps the time it needs to be read.
    """

    name = "gather"

    def __init__(self, *, deep: bool = False) -> None:
        self.deep = deep

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        follow_up = self._inherit(state, ctx)
        self._note_fresh(state, ctx)
        queries = state.queries or normalise_queries([], state.question)
        if self.deep:
            return self._deep(state, ctx, queries, follow_up)
        urls = self._search(state, ctx, queries)
        candidates = self._new_urls(state, urls)
        if not candidates:
            self._report_inheritance(state, ctx, follow_up, fetched=0)
            return NodeResult(state, label="no new sources" if urls else "no sources")
        candidates = candidates[: ctx.max_sources]
        fetched, reused, refused = self._fetch(state, ctx, candidates)
        ctx.sync_counters(state)
        self._report_inheritance(state, ctx, follow_up, fetched=fetched)
        return NodeResult(
            state, label=_gather_label(fetched, len(candidates), reused, refused, follow_up)
        )

    # -- the deep path -----------------------------------------------------

    def _deep(
        self,
        state: RunState,
        ctx: RunContext,
        queries: Sequence[str],
        follow_up: FollowUpReport | None,
    ) -> NodeResult:
        """Search in rounds, capture across sites, checkpoint every page.

        The order of work is what makes a hundred sources survivable: each round
        searches a few queries, then spends what they returned before the next
        round searches again. A run that dies after round two has twenty pages
        captured and checkpointed; a run that only searched for ten minutes has
        captured nothing, which is the failure this shape exists to avoid.
        """
        report = deep_report(state)
        report.cap = ctx.max_sources
        if not report.queries:
            report.queries = list(queries)
        rounds = _chunks(queries, DEEP_ROUND_QUERIES)
        report.rounds_planned = len(rounds)
        pool: list[str] = []
        for index, round_queries in enumerate(rounds, start=1):
            if report.stop_reason:
                break
            report.rounds = index
            fresh = self._deep_search(state, ctx, round_queries, report)
            pool = self._pool(state, [*pool, *fresh])
            if not pool:
                state.note(
                    f"deep: round {index} of {len(rounds)} returned no page this run "
                    "does not already hold"
                )
                continue
            self._deep_fetch(state, ctx, pool, report, round_index=index)
            pool = self._pool(state, pool)
            checkpoint(ctx, state)
            captured, analysed, _ = state.analysis_counts()
            state.note(
                f"deep: round {index} of {len(rounds)} done - {report.queries_issued} "
                f"queries issued, {captured} captured, {analysed} analysed"
            )
            if captured >= ctx.max_sources:
                report.stop_reason = report.stop_reason or "cap"
        return self._deep_result(state, ctx, report, follow_up, len(queries))

    def _deep_search(
        self,
        state: RunState,
        ctx: RunContext,
        queries: Sequence[str],
        report: DeepReport,
    ) -> list[str]:
        """One round's searches, interleaved so every query is represented once."""
        per_query: list[list[str]] = []
        known = inherited_urls(state)
        attempted = 0
        blocked = 0
        for query in queries:
            stop = self._deep_search_stop(ctx, state)
            if stop:
                report.stop_reason = report.stop_reason or stop
                state.note(
                    f"deep: stopped searching ({stop}) after {report.queries_issued} "
                    f"of {len(report.queries)} query(s)"
                )
                break
            report.queries_issued += 1
            outcome = self._call_search(state, ctx, query)
            if outcome is None:
                report.search_failures += 1
                continue
            attempted += 1
            record_search(state, ctx, outcome)
            if outcome.state == "search_unavailable":
                blocked += 1
                report.search_failures += 1
                tried = "; ".join(
                    f"{attempt.provider}: {attempt.detail or attempt.state}"
                    for attempt in outcome.attempts
                )
                state.note(
                    f"deep: the search was unavailable for {query!r} ({tried}); this "
                    "is not an empty result set"
                )
                continue
            if outcome.state == "no_results":
                state.note(f"deep: no results for {query!r}")
                continue
            hits: list[str] = []
            for hit in outcome.results:
                if not hit.url.startswith(("http://", "https://")):
                    continue
                key = _url_key(hit.url)
                if key in known:
                    continue
                known.add(key)
                hits.append(hit.url)
            per_query.append(hits)
            state.search.record_urls(outcome.query, hits)
        if attempted and blocked == attempted and not per_query:
            raise SearchUnavailableError(
                "every deep search was unavailable for every query "
                f"({state.search.blocked_line()}); the run did not get to search the "
                "web, which is not the same as finding nothing"
            )
        return _interleave(per_query)

    @staticmethod
    def _deep_search_stop(ctx: RunContext, state: RunState) -> str:
        """``budget``, ``cancelled`` or empty: may this round search again?"""
        if ctx.budget.stopped():
            return "cancelled"
        remaining = ctx.budget.remaining_s()
        if remaining < DEEP_SEARCH_MIN_S:
            return "budget"
        reservation = analysis_reservation(ctx, state, incoming=1)
        if not reservation.fits(remaining):
            return "budget"
        return ""

    def _deep_fetch(
        self,
        state: RunState,
        ctx: RunContext,
        candidates: Sequence[str],
        report: DeepReport,
        *,
        round_index: int,
    ) -> int:
        """Fetch this round's candidates one site at a time, under its ceiling."""
        counts = _site_counts(state)
        allowance = SITE_STAGES[min(round_index - 1, len(SITE_STAGES) - 1)]
        ordered, held = spread_by_site(candidates, counts=counts, allowance=allowance)
        report.site_held += held
        captured = _captured_count(state)
        fetched = 0
        for index, url in enumerate(ordered):
            if captured >= ctx.max_sources:
                report.stop_reason = report.stop_reason or "cap"
                break
            reservation = analysis_reservation(ctx, state, incoming=1)
            remaining = ctx.budget.remaining_s()
            if not reservation.fits(remaining):
                refused = len(ordered) - index
                state.counters.fetch_refusals += refused
                report.stop_reason = report.stop_reason or "reservation"
                state.note(
                    f"deep: stopped fetching ({reservation.describe(remaining)}); "
                    f"{refused} page(s) not fetched, so every captured source keeps "
                    "room to be analysed"
                )
                break
            source = self._capture(state, ctx, url)
            if source is None:
                release_site(counts, url)
                report.fetch_failures += 1
                checkpoint(ctx, state)
                continue
            fetched += 1
            captured += 1
            checkpoint(ctx, state)
        return fetched

    @staticmethod
    def _pool(state: RunState, urls: Sequence[str]) -> list[str]:
        """The candidates this run does not hold yet, in order, without duplicates."""
        held = inherited_urls(state)
        pool: list[str] = []
        seen: set[str] = set()
        for url in urls:
            key = _url_key(url)
            if key in seen or key in held:
                continue
            seen.add(key)
            pool.append(url)
        return pool

    def _deep_result(
        self,
        state: RunState,
        ctx: RunContext,
        report: DeepReport,
        follow_up: FollowUpReport | None,
        planned: int,
    ) -> NodeResult:
        """Close the deep pass: the census, the inheritance record and the label."""
        captured, analysed, _ = state.analysis_counts()
        report.captured = captured
        report.analysed = analysed
        report.sites = len(
            {site_key(source.final_url or source.url) for source in state.sources if source.ok}
        )
        write_deep_report(state, report)
        self._report_inheritance(state, ctx, follow_up, fetched=captured)
        if report.stopped_early:
            state.note(f"deep: stopped early ({report.stop_reason}) - {report.line()}")
        elif captured >= ctx.max_sources:
            state.note(
                f"deep: captured its {ctx.max_sources}-source cap from "
                f"{report.queries_issued} of {planned} planned queries - {report.line()}"
            )
        else:
            state.note(
                f"deep: the plan returned {captured} usable page(s) of its "
                f"{ctx.max_sources} cap - {report.line()}"
            )
        if report.site_held:
            state.note(
                f"deep: {report.site_held} candidate page(s) were held back by a "
                "round's per-site ceiling; the next round offered them again"
            )
        ctx.sync_counters(state)
        checkpoint(ctx, state)
        label = f"{captured}/{ctx.max_sources} sources ({report.sites} sites)"
        return NodeResult(state, label=label)

    @staticmethod
    def _note_fresh(state: RunState, ctx: RunContext) -> None:
        """Announce the run-level cache bypass, when there is one."""
        if not (state.fresh and ctx.cache is not None):
            return
        max_age_s = ctx.settings.cache.max_age_s
        ctx.emit("cache.bypassed", {"reason": "fresh", "max_age_s": max_age_s})
        state.note(
            "gather: cache bypassed for this run (--fresh); every page is fetched "
            f"from the network even if this ledger captured it within {max_age_s:.0f}s"
        )

    @staticmethod
    def _new_urls(state: RunState, urls: list[str]) -> list[str]:
        """The search results this run does not already hold, with a note when any."""
        held = inherited_urls(state)
        candidates = [url for url in urls if _url_key(url) not in held]
        if len(candidates) < len(urls):
            state.note(
                f"gather: {len(urls) - len(candidates)} search result(s) are already a "
                "capture this run holds, so they are not fetched again"
            )
        if not urls:
            state.note("gather: the search returned no usable URLs")
        elif not candidates:
            state.note(
                "gather: every URL the search returned is already held by this run; "
                "nothing new was fetched"
            )
        return candidates

    def _fetch(
        self, state: RunState, ctx: RunContext, candidates: list[str]
    ) -> tuple[int, int, int]:
        """Fetch the candidates until the reservation refuses, and count what happened."""
        fetched = 0
        reused = 0
        refused = 0
        for index, url in enumerate(candidates):
            reservation = analysis_reservation(ctx, state, incoming=1)
            remaining = ctx.budget.remaining_s()
            if not reservation.fits(remaining):
                refused = len(candidates) - index
                state.counters.fetch_refusals += refused
                state.note(
                    f"gather: stopped fetching ({reservation.describe(remaining)}); "
                    f"{refused} page(s) not fetched, so every captured source keeps "
                    "room to be analysed"
                )
                break
            source = self._capture(state, ctx, url)
            if source is not None:
                fetched += 1
                reused += 1 if source.reused else 0
        return fetched, reused, refused

    def _inherit(self, state: RunState, ctx: RunContext) -> FollowUpReport | None:
        """Seed this run with the parent's captures that still answer, or say why not."""
        if state.follow_up_of and ctx.follow_up is None:
            raise FollowUpError(
                f"run {state.run_id} follows up on {state.follow_up_of}, but that run "
                "could not be read; the follow-up cannot stand on evidence it cannot name"
            )
        if ctx.follow_up is None:
            return None
        if state.fresh:
            raise FollowUpError(
                "a follow-up cannot bypass the cache: it reuses its parent's captures "
                "only while the cache policy allows it, and --fresh forbids that"
            )
        report = inherit(state, ctx, ctx.follow_up)
        state.follow_up = report
        return report

    def _report_inheritance(
        self,
        state: RunState,
        ctx: RunContext,
        report: FollowUpReport | None,
        *,
        fetched: int,
    ) -> None:
        """Record what was inherited, once the node's own fetches are known."""
        if report is None:
            return
        report.fetched = fetched
        ctx.emit(
            "follow_up.inherited",
            {
                "parent_run_id": report.parent_run_id,
                "considered": report.considered,
                "matched": report.matched,
                "reused": report.reused,
                "fetched": fetched,
                "overflow": report.overflow,
                "skips": dict(report.skips),
            },
        )
        text = (
            f"follow-up: inherited {report.reused} of {report.considered} captured "
            f"source(s) from {report.parent_run_id} - each one's text contains the "
            "question's terms and its capture is inside the cache policy"
        )
        if report.skips:
            reasons = ", ".join(
                f"{count} {reason}" for reason, count in sorted(report.skips.items())
            )
            text += f"; not reused: {reasons}"
        if report.overflow:
            text += (
                f"; {report.overflow} matching page(s) over the inheritance cap of "
                f"{ctx.max_sources}"
            )
        state.note(text)

    def _search(self, state: RunState, ctx: RunContext, queries: list[str]) -> list[str]:
        per_query: list[list[str]] = []
        seen: set[str] = set()
        attempted = 0
        blocked = 0
        shaped_used = state.search.shaped_retries > 0
        for query in queries:
            hits: list[str] = []
            per_query.append(hits)
            outcome = self._call_search(state, ctx, query)
            if outcome is None:
                continue
            attempted += 1
            record_search(state, ctx, outcome)
            if outcome.state == "search_unavailable":
                outcome, shaped_used = self._retry_blocked(
                    state, ctx, query, outcome, shaped_used=shaped_used
                )
            if outcome.state == "search_unavailable":
                blocked += 1
                tried = "; ".join(
                    f"{attempt.provider}: {attempt.detail or attempt.state}"
                    for attempt in outcome.attempts
                )
                state.note(
                    f"gather: the search was unavailable for {query!r} "
                    f"({tried}); this is not an empty result set"
                )
                continue
            if outcome.state == "no_results":
                state.note(f"gather: no results for {query!r}")
                continue
            for hit in outcome.results:
                if not hit.url.startswith(("http://", "https://")) or hit.url in seen:
                    continue
                seen.add(hit.url)
                hits.append(hit.url)
            # Phase 30: the pages belong to the query that returned them, so the
            # answer can say whether the contrary search was refused or empty.
            state.search.record_urls(outcome.query, hits)
        if attempted and blocked == attempted and not any(per_query):
            raise SearchUnavailableError(
                "every search was unavailable for every query "
                f"({state.search.blocked_line()}); the run did not get to search the "
                "web, which is not the same as finding nothing"
            )
        return _spread(per_query, ctx.max_sources)

    def _retry_blocked(
        self,
        state: RunState,
        ctx: RunContext,
        query: str,
        outcome: SearchOutcome,
        *,
        shaped_used: bool,
    ) -> tuple[SearchOutcome, bool]:
        """One shaped retry for the question, then at most one whole-chain retry.

        The shaped retry goes first because it is a different query: sending the
        same sentence a second time to an address that just challenged it is the
        phase-18 dead end. The chain retry stays for the case where the shaped
        query is the one that was blocked, or its retry already happened.
        """
        if not shaped_used:
            shaped = self._shaped_retry_query(state, query)
            if shaped is not None and ctx.budget.remaining_s() >= SEARCH_RETRY_MIN_REMAINING_S:
                record_search_shaped_retry(
                    ctx, outcome, shaped_query=shaped, backoff_s=SEARCH_RETRY_BACKOFF_S
                )
                time.sleep(SEARCH_RETRY_BACKOFF_S)
                retried = self._call_search(state, ctx, shaped)
                if retried is not None:
                    record_search(state, ctx, retried, shaped_retry=True)
                    if retried.state != "search_unavailable":
                        state.note(
                            f"gather: the shaped retry {shaped!r} served the plan after "
                            f"{query!r} was blocked"
                        )
                    return retried, True
                return outcome, True
        if self._may_retry(state, ctx):
            record_search_retry(ctx, outcome, backoff_s=SEARCH_RETRY_BACKOFF_S)
            time.sleep(SEARCH_RETRY_BACKOFF_S)
            retried = self._call_search(state, ctx, query)
            if retried is not None:
                record_search(state, ctx, retried, retry=True)
                return retried, shaped_used
        return outcome, shaped_used

    @staticmethod
    def _shaped_retry_query(state: RunState, query: str) -> str | None:
        """The shaper's short query for this question, when it is a different one."""
        for candidate in shape_query(state.question):
            if candidate != query and fits_budget(candidate):
                return candidate
        return None

    def _call_search(self, state: RunState, ctx: RunContext, query: str) -> SearchOutcome | None:
        """One chain pass through the registry, or ``None`` when the call failed.

        A tool-level failure (timeout, denial, invalid input) has no provider
        attempts to report, so it is recorded as one synthetic failed attempt:
        the run still knows the search did not happen, even when the tool never
        got as far as naming a provider.
        """
        try:
            outcome = ctx.registry.call(
                "search",
                {"query": query, "max_results": _results_per_query(ctx)},
                trace=ctx.trace,
                run_id=ctx.run_id,
                permissions=ctx.permissions,
            )
        except ToolError as exc:
            state.note(f"gather: search failed for {query!r}: {exc.kind}: {exc}")
            return SearchOutcome(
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
                rotated=False,
            )
        if not isinstance(outcome, SearchOutcome):
            state.note(f"gather: the search tool returned {type(outcome).__name__}")
            return None
        return outcome

    @staticmethod
    def _may_retry(state: RunState, ctx: RunContext) -> bool:
        """One whole-chain retry per run, and only with time to spend on it."""
        return (
            state.search.retries == 0 and ctx.budget.remaining_s() >= SEARCH_RETRY_MIN_REMAINING_S
        )

    def _capture(self, state: RunState, ctx: RunContext, url: str) -> SourceRef | None:
        """The usable source for ``url``, or ``None`` when it could not be used."""
        source, error = capture_page(state, ctx, url, prefix="gather")
        if error is not None or not source.ok:
            return None
        return source


@dataclass(frozen=True)
class _Extraction:
    """One source's extraction attempt: the outcome, or the failure and its word."""

    source: SourceRef
    outcome: ExtractOutcome | None
    seconds: float
    error: BaseException | None
    reason: str


class ExtractNode:
    """Claims per source; a source that fails to extract is noted, not fatal.

    A deep run checkpoints the state after every page it reads, because a
    hundred pages is many minutes of calls: a kill inside this node would
    otherwise leave the state saying every source is pending while the trace
    holds the analyses that finished, and a resumed run would re-read pages it
    already paid for. The checkpoint is the state's own record, not a second one.
    """

    name = "extract"

    def __init__(self, *, deep: bool = False) -> None:
        self.deep = deep

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:  # noqa: C901
        hold_write_reserve(ctx, state)
        sources = [source for source in state.sources if source.ok]
        if not sources:
            state.note("extract: there was no captured source to extract from")
            return NodeResult(state, label="no sources")
        resumed = analysed_in_trace(ctx.trace, ctx.run_id)
        already = 0
        parent_claims = claim_exclusions(ctx)
        follow_up = ctx.follow_up
        for source in sources:
            if source.analysis == "analysed":
                continue
            if source.source_id in resumed:
                # A kill inside an earlier attempt of this node left the state
                # row at gather; the trace is the only record of what it read.
                # The event is already there, so only the state is filled in,
                # and the claim ids come from the ledger that outlived the kill.
                ids = [
                    record.claim.claim_id
                    for record in ctx.ledger.records()
                    if record.claim.source_id == source.source_id
                ]
                source.analysis = "analysed"
                source.analysis_claims = len(ids)
                source.analysis_reason = ""
                source.analysis_error = ""
                state.add_claims(ids, source_id=source.source_id)
                already += 1
        if already:
            state.note(
                f"extract: {already} source(s) were already analysed in an earlier "
                "attempt; read from the record, not fetched or extracted again"
            )
        pending = [source for source in sources if source.analysis != "analysed"]
        attempted = len(pending)
        failed = 0
        for extraction in self._extract_all(
            state, ctx, pending, follow_up=follow_up, parent_claims=parent_claims
        ):
            source = extraction.source
            if extraction.error is not None:
                failed += 1
                source.extract_error = f"{type(extraction.error).__name__}: {extraction.error}"
                state.counters.extract_failures += 1
                mark_unanalysed(
                    state,
                    ctx,
                    source,
                    reason=extraction.reason,
                    detail=str(extraction.error),
                )
                state.note(f"extract: source {source.url} failed: {extraction.error}")
                continue
            outcome = extraction.outcome
            assert outcome is not None
            mark_analysed(
                state,
                ctx,
                source,
                claims=len(outcome.claims),
                seconds=extraction.seconds,
            )
            state.add_claims(
                [claim.claim_id for claim in outcome.claims], source_id=source.source_id
            )
            state.counters.count_extraction(
                requested=outcome.requested,
                kept=outcome.kept,
                rejected=outcome.rejected_count,
                reused=outcome.reused,
                retried=outcome.retried,
            )
            if self.deep:
                checkpoint(ctx, state)
            if outcome.excluded:
                self._note_exclusions(state, ctx, source, outcome.excluded)
        reattached = _reattach_derivative_claims(state, ctx)
        if reattached:
            state.note(
                f"attachment: {reattached} claim(s) were drawn from a document that only "
                "repeats the decision; attached to the captured sentence that states it"
            )
        state.refresh_analysis()
        ctx.sync_counters(state)
        if attempted and failed == attempted:
            raise ModelUnavailable(
                f"every extraction failed ({failed}/{attempted} sources); the model was "
                "unreachable, not the sources empty"
            )
        label = f"{state.counters.claims_extracted} claims"
        if state.counters.claims_reused:
            label = (
                f"{state.counters.claims_extracted} extracted, "
                f"{state.counters.claims_reused} reused"
            )
        return NodeResult(state, label=label)

    def _extract_all(
        self,
        state: RunState,
        ctx: RunContext,
        pending: Sequence[SourceRef],
        *,
        follow_up: FollowUp | None,
        parent_claims: Collection[str],
    ) -> list[_Extraction]:
        """Read every pending source, overlapping the independent calls.

        Each source is its own question-and-document pair: the extractor prompt,
        the quote guard and the claim id all depend on that one capture, so the
        calls share nothing the answer depends on. With several pages to read,
        the phase issues the calls together instead of waiting out each page
        before starting the next; one slow provider call no longer holds the
        other pages' calls behind it. The results are consumed in source order,
        so the state, the trace events and the claim order a reader sees are
        the same shape as the serial loop this replaces.
        """
        if len(pending) <= 1 or ctx.concurrency <= 1:
            return [
                self._extract_one(
                    state, ctx, source, follow_up=follow_up, parent_claims=parent_claims
                )
                for source in pending
            ]
        with ThreadPoolExecutor(max_workers=min(len(pending), ctx.concurrency)) as pool:
            futures = [
                (
                    source,
                    pool.submit(
                        self._extract_one,
                        state,
                        ctx,
                        source,
                        follow_up=follow_up,
                        parent_claims=parent_claims,
                    ),
                )
                for source in pending
            ]
            results: list[_Extraction] = []
            for source, future in futures:
                try:
                    results.append(future.result())
                except Exception as exc:
                    # A sibling that fails after the run clock is spent is a
                    # deadline failure, not a crash: the page never had the
                    # share the reservation promised it, and the serial loop
                    # would have refused it before the call. Any failure with
                    # time still on the clock is a real defect and propagates.
                    if not ctx.budget.expired():
                        raise
                    results.append(
                        _Extraction(
                            source=source,
                            outcome=None,
                            seconds=0.0,
                            error=exc,
                            reason=REASON_DEADLINE,
                        )
                    )
            return results

    @staticmethod
    def _extract_one(
        state: RunState,
        ctx: RunContext,
        source: SourceRef,
        *,
        follow_up: FollowUp | None,
        parent_claims: Collection[str],
    ) -> _Extraction:
        """One source's extraction, as data: the caller records it on the state."""
        started = ctx.clock()
        try:
            text = ctx.snapshots.get(source.sha256)
            outcome = extract_claims(
                ctx.agent(),
                state.question,
                _snapshot(source, text),
                max_claims=ctx.max_claims_per_source,
                reuse=follow_up is None,
                exclude_ids=parent_claims,
            )
        except (SupervisorError, OSError, SnapshotError, LedgerError) as exc:
            return _Extraction(
                source=source,
                outcome=None,
                seconds=ctx.clock() - started,
                error=exc,
                reason=analysis_failure_reason(exc, ctx.budget),
            )
        return _Extraction(
            source=source,
            outcome=outcome,
            seconds=ctx.clock() - started,
            error=None,
            reason="",
        )

    @staticmethod
    def _note_exclusions(state: RunState, ctx: RunContext, source: SourceRef, count: int) -> None:
        """A claim the child extracted but refused because the parent holds it.

        The id is a function of the capture and the sentence, and an inherited
        capture is the parent's, so this is the structural half of "never
        inherit a claim": the refused claim never enters this run's ledger and
        can never be cited.
        """
        if state.follow_up is not None:
            state.follow_up.claims_dropped += count
        ctx.emit(
            "follow_up.claims_dropped",
            {
                "parent_run_id": ctx.follow_up.run_id if ctx.follow_up is not None else "",
                "source_id": source.source_id,
                "count": count,
            },
        )
        state.note(
            f"extract: {count} claim(s) from {source.url} were not taken because the "
            "parent run already holds that exact claim; the child only cites claims "
            "it made itself"
        )


class ValidateNode:
    """Bounded concurrency over the claims; each verdict is persisted by the agent.

    A claim that already has a verdict in this run's ledger is not checked again
    (phase 39). That is what makes a resume cheap: an interrupted validate node
    keeps the verdicts it had written when the process died, and only the claims
    with no verdict are sent to the model. On a fresh run every claim has none,
    so the node does the same work it always did.
    """

    name = "validate"

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        hold_write_reserve(ctx, state)
        claims = _claims_from_state(state, ctx)
        judged = ctx.ledger.summary().by_verdict
        pending = [claim for claim in claims if ctx.ledger.latest(claim.claim_id) is None]
        kept = len(claims) - len(pending)
        if kept:
            state.note(
                f"validate: kept {kept} verdict(s) an earlier attempt had already "
                f"written; {len(pending)} claim(s) still needed checking"
            )
        if not pending:
            if not claims:
                state.counters.verdicts = dict(judged)
                state.note("validate: there was no claim to validate")
                return NodeResult(state, label="no claims")
            state.counters.verdicts = dict(judged)
            ctx.sync_counters(state)
            return NodeResult(state, label=f"{judged.get('supported', 0)} supported")
        failed = 0
        with ThreadPoolExecutor(max_workers=max(1, ctx.concurrency)) as pool:
            futures = [pool.submit(self._validate, ctx, claim) for claim in pending]
            for future in futures:
                if future.result() is None:
                    failed += 1
        state.counters.validations_failed += failed
        summary = ctx.ledger.summary()
        state.counters.verdicts = dict(summary.by_verdict)
        ctx.sync_counters(state)
        if failed == len(pending):
            raise ModelUnavailable(
                f"every validation failed ({failed}/{len(pending)} claims); the model was "
                "unreachable, not the claims unjudgeable"
            )
        return NodeResult(state, label=f"{summary.supported} supported")

    @staticmethod
    def _validate(ctx: RunContext, claim: Claim) -> object | None:
        try:
            text = ctx.snapshots.get(claim.source_sha256)
            return validate_claim(
                ctx.agent(),
                claim,
                SnapshotText(source_id=claim.source_id, sha256=claim.source_sha256, text=text),
            )
        except (SupervisorError, OSError, SnapshotError):
            return None


class ConsistencyNode:
    """Find supported claims that disagree, and never decide which one is right.

    Runs on the supported set only: a contradicted or insufficient claim is
    already excluded, and comparing it with anything would present it as
    evidence. The detector is deterministic except for the one ambiguity label,
    and a failed label degrades to ``same_quantity`` with the reason on the
    record rather than to silence.
    """

    name = "consistency"

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        hold_write_reserve(ctx, state)
        supported = in_run_order(ctx.ledger.supported_claims(), state)
        state.counters.signatures = len(signatures_of(supported))
        state.counters.unsigned_claims = len(supported) - state.counters.signatures
        if len(supported) < MIN_CLAIMS_TO_COMPARE:
            state.counters.conflicts = 0
            ctx.sync_counters(state)
            return NodeResult(state, label="no pair")
        urls = {
            source.source_id: (source.final_url or source.url)
            for source in state.sources
            if source.ok
        }
        records = detect_conflicts(supported, label=make_ambiguity_labeler(ctx.agent(), urls))
        state.counters.ambiguity_failures = sum(
            1
            for record in records
            if record.ambiguity is not None
            and record.ambiguity.method == "fallback"
            and record.ambiguity.reason.startswith("the ambiguity call failed")
        )
        qualitative = detect_qualitative(
            supported,
            judge=make_qualitative_judge(ctx.agent(), urls),
            snapshots=_snapshot_texts(ctx, supported),
            remaining_s=ctx.budget.remaining_s(),
        )
        report = qualitative.report
        state.qualitative = report
        state.counters.qualitative_candidates = report.candidates
        state.counters.qualitative_judged = report.judged
        state.counters.qualitative_leftover = report.leftovers
        state.counters.qualitative_conflicts = report.contradictions
        state.conflicts = [*records, *qualitative.conflicts]
        state.counters.conflicts = len(state.conflicts)
        for record in state.conflicts:
            ctx.emit("claim.conflict", record.event_payload())
        if state.conflicts:
            state.note(
                f"consistency: {len(state.conflicts)} group(s) of supported claims "
                "disagree; the writer must present every side of a group or omit the group"
            )
        if report.status != "judged" and report.candidates:
            state.note(
                f"consistency: the qualitative pass was {report.status} "
                f"({report.reason}); {report.candidates} candidate pair(s) were not judged"
            )
        elif report.status == "judged":
            state.note(
                f"consistency: {report.judged} qualitative pair(s) judged, "
                f"{report.leftovers} left over the cap"
            )
        ctx.sync_counters(state)
        return NodeResult(state, label=f"{len(state.conflicts)} conflicts")


def _sides(state: RunState, claims: Sequence[Claim]) -> Sides:
    """Sort the supported claims by side, and read what the contrary search did.

    The pages of the contrary query are the ones that decide whether the missing
    side was refused or not there: a page the query returned that is not a
    captured, analysed source was not read, and the answer says so.
    """
    report = state.contested
    if report is None:  # pragma: no cover - the caller checked
        return Sides()
    query = report.contrary.query
    record = next((item for item in state.search.queries if item.query == query), None)
    pages = list(record.urls) if record is not None else []
    read = {source.url for source in state.sources if source.ok and source.analysis == "analysed"}
    return assess_sides(
        report.shape,
        claims,
        contrary_state=record.state if record is not None else NOT_SEARCHED,
        contrary_pages=len(pages),
        unreadable=[url for url in pages if url not in read],
    )


class WriteNode:
    """Write from supported claims only, then classify and complete the answer.

    The writer produces prose; code then classifies every sentence, labels each
    figure's corroboration and appends the honest lines (phase 14). None of that
    arms the model: it is the same one write call the run always made, and the
    completeness pass is deterministic post-processing of its output.

    Phase 29: the run holds a slice of its clock for this node, and the node
    releases it before the first model call. A run that reaches the write with
    less than the slice fails here, with a named reason, instead of spending
    2.5 s on an attempt. With no supported claim there is no call to protect, so
    the empty answer stands as it did before.
    """

    name = "write"

    def __init__(self, *, deep: bool = False) -> None:
        self.deep = deep

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        supported = in_run_order(ctx.ledger.supported_claims(), state)
        release_write_reserve(ctx, state, required=bool(supported))
        snapshots = _snapshot_texts(ctx, supported)
        frames = _source_frames(state, supported, snapshots)
        sources = [_writer_source(item, frames) for item in state.sources if item.ok]
        headings = {source_id: frame.periods for source_id, frame in frames.items()}
        empty_reason = state.search.empty_reason() if not sources else ""
        if (
            not supported
            and not state.claims
            and state.follow_up is not None
            and state.follow_up.claims_dropped
        ):
            empty_reason = (
                "the pages yielded only claims the parent run already holds; this "
                "run does not carry a previous answer's claims, so it has no answer "
                "of its own"
            )
        elif not supported and sources and state.counters.claims_extracted == 0:
            empty_reason = (
                f"the extractor produced no claim from the {len(sources)} captured "
                "source(s), so there was no evidence to support an answer; the run did "
                "not guess"
            )
        elif not supported and not sources and self.deep:
            empty_reason = _deep_empty_reason(state)
        draft = write_answer(
            ctx.agent(),
            state.question,
            supported,
            sources,
            conflicts=state.conflicts,
            empty_reason=empty_reason,
        )
        repaired, fidelity = enforce_fidelity(
            draft,
            supported,
            repair=make_fidelity_repairer(ctx.agent(), supported, question=state.question),
        )
        state.fidelity = fidelity
        repaired, period_repairs, period_repair_attempted = repair_periods(
            repaired,
            supported,
            repair=make_period_repairer(
                ctx.agent(), supported, question=state.question, headings=headings
            ),
            headings=headings,
        )
        if state.contested is not None:
            state.contested.sides = _sides(state, supported)
        answer, report = complete_answer(
            repaired,
            supported,
            state.conflicts,
            fidelity=fidelity,
            period_repairs=period_repairs,
            period_repair_attempted=period_repair_attempted,
            headings=headings,
            contested=state.contested,
        )
        if self.deep:
            answer = _deep_answer_line(state, ctx, answer)
        state.answer = answer
        state.completeness = report
        state.conclusion = report.conclusion or ""
        state.counters.conflict_violations = answer.conflict_violations
        if period_repairs:
            state.note(
                f"answer: {len(period_repairs)} sentence(s) stated a period no cited quote "
                "contained; the one period repair rewrote them"
            )
        elif period_repair_attempted:
            state.note(
                "answer: a period flag remained and the one period repair did not settle "
                "it; the disclosure line stays"
            )
        if report.numeric_violations:
            state.note(
                f"answer: {len(report.numeric_violations)} cited figure(s) did not appear "
                f"in the evidence behind their sentences; {len(report.numeric_repairs)} "
                f"sentence(s) were repaired and {len(report.numeric_stripped)} lost their "
                "citations after the repair did not settle the figure"
            )
        if report.relation_violations:
            state.note(
                f"answer: {len(report.relation_violations)} cited time span(s) did not "
                f"appear in the evidence behind their sentences; "
                f"{len(report.relation_repairs)} sentence(s) were repaired and "
                f"{len(report.relation_stripped)} lost their citations after the repair "
                "did not settle the relation"
            )
        cited = set(answer.cited_claim_ids)
        ctx.emit(
            "answer.final",
            {
                "text": answer.text,
                "claims": answer.cited_claim_ids,
                "sources": sorted(
                    {claim.source_id for claim in supported if claim.claim_id in cited}
                ),
            },
        )
        ctx.emit(
            "answer.completeness",
            {
                "conclusion": report.conclusion or "",
                "cited": report.cited,
                "uncited": report.uncited,
                "conflict_sentences": report.conflict_sentences,
                "single_source": report.single_source,
                "unresolved": [group.group_id for group in report.unresolved],
                "appended": report.appended,
                "numeric_checked": report.numeric_checked,
                "numeric_violations": [flag.value for flag in report.numeric_violations],
                "numeric_repairs": len(report.numeric_repairs),
                "numeric_stripped": len(report.numeric_stripped),
                "relation_checked": report.relation_checked,
                "relation_violations": [flag.relation for flag in report.relation_violations],
                "relation_repairs": len(report.relation_repairs),
                "relation_stripped": len(report.relation_stripped),
                "period_repairs": len(report.period_repairs),
                "period_flag_count": len(report.period_flags),
                "period_repair_attempted": report.period_repair_attempted,
            },
        )
        refresh_degraded(state)
        ctx.sync_counters(state)
        label = f"{answer.word_count} words" if answer.text else "no supported claims"
        return NodeResult(state, label=label)


_DEEP_STOP_WORDS: Final[dict[str, str]] = {
    "budget": "its time budget ran out",
    "reservation": "the pages it had captured needed the time that was left",
    "cancelled": "the run was cancelled",
}
"""How a stop reason reads in the answer's own sentence."""


def _deep_stop_phrase(reason: str) -> str:
    return _DEEP_STOP_WORDS.get(reason, reason or "it stopped")


def _deep_empty_reason(state: RunState) -> str:
    """Why a deep run has no answer at all, in the words the reader needs."""
    record = deep_report(state)
    text = (
        f"the deep plan issued {record.queries_issued} of {len(record.queries)} "
        "query(s) and captured no usable page"
    )
    if record.stopped_early:
        text += f" before {_deep_stop_phrase(record.stop_reason)}"
    return f"{text}, so there was no evidence to answer from; the run did not guess"


def _deep_answer_line(state: RunState, ctx: RunContext, answer: Answer) -> Answer:
    """Append the census a deep answer owes its reader: what it read, what it cut.

    A deep run is an hour of calls and a hundred pages; an answer that does not
    say how many of them it used cannot be read as honest. The line is code's,
    not the model's: it goes into ``appended`` and is left out of the word
    count, exactly like every other line code adds after the write.
    """
    record = deep_report(state)
    captured, analysed, _ = state.analysis_counts()
    cited = set(answer.cited_claim_ids)
    used: set[str] = set()
    for claim_id in cited:
        claim = ctx.ledger.record(claim_id)
        if claim is not None:
            used.add(claim.claim.source_id)
    record.captured = captured
    record.analysed = analysed
    record.used = len(used)
    write_deep_report(state, record)
    if not answer.text.strip():
        return answer
    census = (
        f"{captured} source(s) captured, {analysed} analysed, {len(used)} cited, "
        f"of a {record.cap}-source cap; {record.queries_issued} of "
        f"{len(record.queries)} planned queries across {record.sites} site(s)"
    )
    if record.stopped_early:
        line = f"Deep research stopped early - {_deep_stop_phrase(record.stop_reason)}: {census}."
    else:
        line = f"Deep research: {census}."
    if line in answer.appended or answer.text.rstrip().endswith(line):
        return answer
    return answer.model_copy(
        update={
            "text": f"{answer.text.rstrip()}\n\n{line}",
            "appended": [*answer.appended, line],
        }
    )


class FinishNode:
    """Mark the run succeeded. The engine writes the terminal event."""

    name = "finish"

    async def run(self, state: RunState, ctx: RunContext) -> NodeResult:
        if state.answer is None:
            raise RuntimeError("the run reached finish without an answer")
        if not state.answer.text:
            state.note(f"answer: {state.answer.reason or 'empty'}")
        for source in state.sources:
            if source.ok and source.analysis == "pending":
                mark_unanalysed(
                    state,
                    ctx,
                    source,
                    reason="not_attempted",
                    detail="the run finished before this source was read",
                )
        state.refresh_analysis()
        refresh_degraded(state)
        if state.counters.sources_unused:
            count = state.counters.sources_unused
            state.note(
                f"analysis: {count} captured page(s) had no claim and the answer did not "
                f"need them; recorded as unused, not as a failed step - {state.analysis_line()}"
            )
        if state.partial:
            state.note(
                f"analysis: partial - {state.analysis_line()}; a captured page with "
                "no claim in the ledger is said out loud rather than dropped"
            )
        if state.follow_up is not None:
            state.follow_up.claims_validated = sum(state.counters.verdicts.values())
            # What this run captured itself is the final partition: gather's
            # fetches plus the wider search's, every page not inherited.
            state.follow_up.fetched = sum(
                1 for source in state.sources if source.ok and not source.inherited_from
            )
            state.note(f"follow-up: {state.follow_up.line()}")
        state.conflicted = bool(state.conflicts)
        state.outcome = "succeeded (conflicted)" if state.conflicted else ""
        if state.degraded:
            state.note(
                "status: degraded because "
                + "; ".join(cause.label for cause in state.degraded_causes)
            )
        if state.conclusion == "unresolved":
            state.note(
                f"completeness: {len(state.completeness.unresolved) if state.completeness else 0} "
                "disagreement(s) left unresolved in the answer; the claims are named in its "
                "final line, and neither side is picked as correct"
            )
        state.status = "succeeded"
        ctx.sync_counters(state)
        return NodeResult(state, label="finished")


def research_nodes(*, breadth: bool = True, deep: bool = False) -> list[Node]:
    """The research graph's nodes, in order.

    ``breadth`` is the phase-11 switch. With it off the node is not in the
    graph at all, which is what makes a disabled run the pre-phase run: same
    nodes, same trace, same state and same answer.

    ``deep`` is the phase-38 mode. It is not a second graph: the same seven
    nodes run, and the four that plan, gather, read and write are told the run
    is deep. The evidence path - the quote guard, the verdicts, the numeric and
    period checks - is untouched by the flag, which is the promise the mode
    makes.
    """
    nodes: list[Node] = [
        PlanNode(deep=deep),
        GatherNode(deep=deep),
        ExtractNode(deep=deep),
        ValidateNode(),
    ]
    if breadth:
        nodes.append(BreadthNode())
    nodes.extend([ConsistencyNode(), WriteNode(deep=deep), FinishNode()])
    return nodes


def run_is_deep(store: RunStore, run_id: str, *, mode: str | None = None) -> bool:
    """Whether a run is a deep run, from the explicit mode or from its state.

    The state is the record that survives a restart, so a resumed deep run keeps
    its mode with no argument carried across the resume: the row says ``deep``.
    An explicit ``mode`` is for the caller that builds the graph before the row
    exists, which is the CLI's own start.
    """
    if mode is not None:
        return mode == DEEP_MODE
    row = _state_row(store, run_id)
    return row is not None and row.mode == DEEP_MODE


def _state_row(store: RunStore, run_id: str) -> RunState | None:
    """The run's state, or ``None`` before the first row exists."""
    try:
        return store.load_state(run_id)
    except RunStateError:
        return None


def research_context(  # noqa: PLR0913 - the wiring is deliberately explicit
    settings: Settings,
    *,
    trace: TraceStore,
    store: RunStore,
    run_id: str,
    registry: Registry | None = None,
    supervisor: Supervisor | None = None,
    max_sources: int = DEFAULT_MAX_SOURCES,
    max_claims_per_source: int = MAX_CLAIMS_PER_SOURCE,
    concurrency: int = 2,
    breadth: bool | None = None,
    follow_up_of: str | None = None,
    mode: str | None = None,
) -> RunContext:
    """The live context for one research run: real gateway, real tools, real stores.

    ``follow_up_of`` is the parent run a follow-up stands on. When it is not
    passed, the run's own state is read: a resumed follow-up must keep the
    evidence decision it started with, exactly like its ``fresh`` flag.

    ``mode`` is the run's mode when the caller has it, and the state's mode
    otherwise. A deep run reads two claims per source rather than four: breadth
    is what the mode buys, and four hundred validated claims for a paragraph is
    not a stronger answer, it is a longer hour.
    """
    snapshots = SnapshotStore(settings.ledger_dir, trace=trace, run_id=run_id)
    # The store writes the reuse index on every put, so it already holds the one
    # object this run should read and reuse from.
    cache = snapshots.cache if settings.cache.enabled else None
    ledger = LedgerStore(
        settings.ledger_dir,
        run_id,
        trace=trace,
        snapshots=snapshots,
    )
    budget: RunBudget = settings.budgets.to_budget()
    # The attempt ceiling is a backstop against a retry storm, not the run's
    # working plan: one plan call, one extract per source, one validate per
    # claim and one write, with room for a repair on each. A run whose graph is
    # bigger than the default 24 attempts gets a budget that fits its graph.
    breadth_enabled = settings.breadth.enabled if breadth is None else breadth
    row = _state_row(store, run_id)
    deep = (mode if mode is not None else (row.mode if row is not None else "")) == DEEP_MODE
    if deep and max_claims_per_source == MAX_CLAIMS_PER_SOURCE:
        max_claims_per_source = DEEP_CLAIMS_PER_SOURCE
    needed = 4 + 2 * max_sources + max_sources * max_claims_per_source
    if breadth_enabled:
        # Two new pages, one extract call each and at most one validate call per
        # extracted claim: the existing extract/validate path, with no extra
        # call of the pass's own.
        needed += 2 * (1 + max_claims_per_source)
    follow_up = _follow_up_for(store, run_id, follow_up_of, state=row)
    if follow_up is not None:
        # An inherited capture costs an extraction and at least one validation
        # like any other; the cap is what a run may fetch itself, not a ceiling
        # on evidence it already holds.
        needed += max_sources * max_claims_per_source
    budget.max_attempts_per_run = max(budget.max_attempts_per_run, needed)
    budget.stop_check = lambda: store.cancel_requested(run_id)
    if supervisor is None:
        supervisor = Supervisor(settings, trace=trace, run_id=run_id)
    if registry is None:
        if settings.provider == "stub":
            from mas.providers.stub import stub_registry

            registry = stub_registry(permissions=EXTERNAL_PERMISSIONS)
        else:
            registry = default_registry(
                permissions=EXTERNAL_PERMISSIONS, health=_provider_health(settings)
            )
    return RunContext(
        settings=settings,
        trace=trace,
        run_id=run_id,
        store=store,
        ledger=ledger,
        snapshots=snapshots,
        registry=registry,
        permissions=EXTERNAL_PERMISSIONS,
        supervisor=supervisor,
        budget=budget,
        max_sources=max_sources,
        max_claims_per_source=max_claims_per_source,
        concurrency=concurrency,
        breadth_enabled=breadth_enabled,
        breadth_max_seconds=settings.breadth.max_seconds,
        breadth_min_remaining_s=settings.breadth.min_remaining_s,
        cache=cache,
        follow_up=follow_up,
    )


def _follow_up_for(
    store: RunStore,
    run_id: str,
    follow_up_of: str | None,
    *,
    state: RunState | None = None,
) -> FollowUp | None:
    """The parent this run follows up on, from the argument or from its own state."""
    parent_id = (follow_up_of or "").strip()
    if not parent_id:
        # The state row is written before Graph.run; a fresh run has none yet.
        row = state if state is not None else _state_row(store, run_id)
        if row is None:
            return None
        parent_id = row.follow_up_of.strip()
        if not parent_id:
            return None
    return resolve_follow_up(store.load_state, parent_id)


def _provider_health(settings: Settings) -> ProviderHealthStore | None:
    """This machine's provider memory, or ``None`` when the setting is off.

    One file in the state directory, shared by every run on this machine: that
    sharing is the point, because the thing being remembered is which addresses
    refuse this machine, and that is a fact about the machine and not the run.
    """
    if not settings.search.health_enabled:
        return None
    return ProviderHealthStore(
        settings.state_dir / HEALTH_FILE,
        cooldown_s=settings.search.health_cooldown_s,
    )


def research_graph(
    settings: Settings,
    *,
    trace: TraceStore,
    store: RunStore,
    run_id: str,
    **options: Any,
) -> Graph:
    """A ready-to-run research graph for ``run_id``.

    The mode is read once, here, and handed to the nodes: a deep run is the same
    graph with four nodes told to go wider, so the graph and the context can
    never disagree about what the run is.
    """
    ctx = research_context(settings, trace=trace, store=store, run_id=run_id, **options)
    deep = run_is_deep(store, run_id, mode=options.get("mode"))
    return Graph(research_nodes(breadth=ctx.breadth_enabled, deep=deep), ctx)


async def run_research(  # noqa: PLR0913 - two facts beyond question and stores
    question: str,
    *,
    settings: Settings,
    trace: TraceStore,
    store: RunStore,
    fresh: bool = False,
    follow_up_of: str | None = None,
    mode: str = "research",
    **options: Any,
) -> RunState:
    """Start a trace run and execute the research graph to completion.

    ``fresh`` is the run's own cache decision (phase 15). It goes into the state
    rather than the context because a resumed run must keep the decision it was
    started with, and the state is the only record that survives a restart. The
    same is true of ``mode``: a deep run's state is written before the graph is
    built, so the graph reads the mode from the record rather than an argument.
    """
    run_id = trace.start_run(mode, digest(question))
    state = RunState.new(question, mode=mode, run_id=run_id)
    state.follow_up_of = (follow_up_of or "").strip()
    if fresh and state.follow_up_of:
        raise FollowUpError(
            "a follow-up cannot bypass the cache: it reuses its parent's captures "
            "only while the cache policy allows it, and fresh forbids that"
        )
    state.fresh = fresh
    store.create_run(state)
    graph = research_graph(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        follow_up_of=state.follow_up_of or None,
        mode=mode,
        **options,
    )
    return await graph.run(state)


def _snapshot(source: SourceRef, text: str) -> SnapshotText:
    return SnapshotText(source_id=source.source_id, sha256=source.sha256, text=text)


def _reattach_derivative_claims(state: RunState, ctx: RunContext) -> int:
    """Move a claim off a directive that repeats a decision onto the document stating it.

    Round 4's Q1 shape: extract drew the FOMC setting from the Implementation
    Note and nothing cited the minutes page, which states the decision itself.
    The pass reads every captured snapshot the run holds, asks the deterministic
    ranker for a better sentence, and records a new claim against that source.
    The original claim stays in the ledger as history but leaves ``state.claims``
    unvalidated, so it can never be cited: the writer only sees supported claims.
    """
    snapshots: list[SnapshotText] = []
    texts: dict[str, str] = {}
    for source in state.sources:
        if not source.ok:
            continue
        try:
            text = ctx.snapshots.get(source.sha256)
        except (OSError, SnapshotError):
            continue
        texts[source.source_id] = text
        snapshots.append(_snapshot(source, text))
    moved = 0
    for claim_id in list(state.claims):
        record = ctx.ledger.record(claim_id)
        if record is None:
            continue
        claim = record.claim
        others = [item for item in snapshots if item.source_id != claim.source_id]
        better = prefer_attachment(claim.text, claim.quote, others)
        if better is None:
            continue
        new_id = derived_claim_id(better.source_id, claim.text)
        if new_id in claim_exclusions(ctx):
            continue
        if ctx.ledger.record(new_id) is not None:
            continue
        replacement = claim.model_copy(
            update={
                "claim_id": new_id,
                "source_id": better.source_id,
                "source_sha256": better.sha256,
                "quote": better.quote,
                "quote_offset": better.offset,
            }
        )
        ctx.ledger.add_claim(replacement, snapshot_text=texts[better.source_id], reuse=True)
        state.claims.remove(claim_id)
        state.claim_sources.pop(claim_id, None)
        state.add_claims([new_id], source_id=better.source_id)
        ctx.emit(
            "claim.reattached",
            {
                "claim_id": new_id,
                "replaced": claim_id,
                "from_source": claim.source_id,
                "to_source": better.source_id,
                "quote": better.quote,
                "score": better.score,
                "shared_terms": list(better.shared_terms),
            },
        )
        moved += 1
    return moved


def _claims_from_state(state: RunState, ctx: RunContext) -> list[Claim]:
    claims: list[Claim] = []
    for claim_id in state.claims:
        record = ctx.ledger.record(claim_id)
        if record is not None:
            claims.append(record.claim)
    return claims


def _source_frames(
    state: RunState, supported: Sequence[Claim], snapshots: dict[str, str]
) -> dict[str, SourceFraming]:
    """Each captured source's own title or heading, quoted from its snapshot."""
    source_text: dict[str, str] = {}
    for claim in supported:
        source_text.setdefault(claim.source_id, snapshots.get(claim.claim_id, ""))
    frames: dict[str, SourceFraming] = {}
    for item in state.sources:
        text = source_text.get(item.source_id, "") if item.ok else ""
        if not text:
            continue
        url = (item.final_url or item.url).lower()
        frame = source_framing(item.title, text, opening=url.endswith(".pdf"))
        if frame is not None:
            frames[item.source_id] = frame
    return frames


def _writer_source(item: SourceRef, frames: dict[str, SourceFraming]) -> WriterSource:
    frame = frames.get(item.source_id)
    return WriterSource(
        source_id=item.source_id,
        url=item.url,
        final_url=item.final_url,
        title=item.title,
        heading=frame.text if frame is not None else "",
        heading_periods=frame.periods if frame is not None else (),
    )


def _snapshot_texts(ctx: RunContext, claims: Sequence[Claim]) -> dict[str, str]:
    """Each supported claim's own captured text, for the quote guard.

    A snapshot that cannot be read is left out rather than faked: the guard then
    finds nothing, and a ``contradicts`` about that claim is downgraded.
    """
    texts: dict[str, str] = {}
    for claim in claims:
        try:
            texts[claim.claim_id] = ctx.snapshots.get(claim.source_sha256)
        except (OSError, SnapshotError):
            continue
    return texts


__all__ = [
    "DEEP_MODE",
    "DEEP_SOURCE_CEILING",
    "DEFAULT_MAX_SOURCES",
    "EXTERNAL_PERMISSIONS",
    "PLAN_ROLE",
    "DeepReport",
    "ExtractNode",
    "FinishNode",
    "GatherNode",
    "PlanNode",
    "SearchUnavailableError",
    "SourceCapError",
    "ValidateNode",
    "WriteNode",
    "deep_plan_queries",
    "deep_queries",
    "deep_report",
    "normalise_queries",
    "plan_prompt",
    "research_context",
    "research_graph",
    "research_nodes",
    "resolve_source_cap",
    "run_is_deep",
    "run_research",
    "write_deep_report",
]
