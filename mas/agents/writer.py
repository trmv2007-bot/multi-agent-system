"""The writer: supported claims in, a cited answer out, checked by code.

The writer is the one place where the system turns evidence into prose, and the
failure it exists to prevent is the fluent paragraph that cites nothing. So the
division of labour is the same as everywhere else in v2: the model writes, code
decides whether the result is allowed to stand.

What code does after the model returns:

* **Every marker must resolve.** A ``[c_...]`` marker is looked up in the
  supported set; a marker naming a claim that is contradicted, ambiguous,
  insufficient, unvalidated or simply unknown is stripped from the text and
  counted in ``stripped_citations``. A marker is never left standing to make an
  answer look sourced when it is not.
* **Every sentence is classified, not just counted (phase 14).** Each sentence
  of the writer's own text is recorded as ``cited`` (it carries at least one
  marker that resolved to a supported claim), ``uncited`` (no marker) or
  ``conflict`` (a marker names a claim from a detected disagreement group). The
  record carries the sentence's position, a hash of its text and the markers it
  carries, so a reader can tell *which* sentence was unsourced instead of
  trusting a total. ``uncited_sentences`` remains as the count of the
  ``uncited`` class. Nothing is deleted: a sentence that connects two cited
  facts is legitimate, and pretending the count is zero would be the dishonest
  version of this check.
* **The word cap trims at a sentence boundary.** Sentences are dropped from the
  end until the answer fits; a sentence is never cut in half, because half a
  sentence with a marker at the wrong end is worse than a shorter answer. The
  first sentence is always kept even if it alone exceeds the cap. The cap
  applies to the model's own text: a line code appends afterwards (see
  :mod:`mas.runtime.completeness`) is not counted and is never trimmed.

The answer text cannot be checked for "contains only supported claims" by
substring matching — a paraphrase is not a substring, and a substring test on a
paraphrase would either reject good answers or accept anything. What this module
can prove is what it does prove: every citation resolves, and the number of
uncited factual sentences is on the record.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.context import AgentContext, typed_payload
from mas.contracts import digest
from mas.ledger.models import Claim, ConflictRecord

WRITE_ROLE: Final = "write"

DEFAULT_MAX_WORDS: Final = 220

MARKER_PATTERN: Final = r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]"
_MARKER_RE: Final = re.compile(MARKER_PATTERN)
_SENTENCE_END_RE: Final = re.compile(r"[.!?]+(?=\s|$)")
_TRAILING_MARKERS_RE: Final = re.compile(rf"(?:\s*{MARKER_PATTERN})*")
_LETTER_RE: Final = re.compile(r"[^\W\d_]", re.UNICODE)
_LAST_WORD_RE: Final = re.compile(r"([A-Za-z][A-Za-z.]*)$")

ABBREVIATIONS: Final[frozenset[str]] = frozenset(
    {
        "u.s",
        "u.k",
        "u.s.a",
        "e.u",
        "u.n",
        "e.g",
        "i.e",
        "vs",
        "etc",
        "inc",
        "ltd",
        "co",
        "corp",
        "dept",
        "est",
        "approx",
        "fig",
        "ref",
        "al",
        "mr",
        "mrs",
        "ms",
        "dr",
        "prof",
        "st",
        "jr",
        "sr",
    }
)
"""Dotted words whose full stop does not end a sentence.

A person reads ``U.S. light-duty`` as one sentence and the counter must too:
splitting there invents an uncited fragment and hides the marker that belongs
to the real sentence. The list is deliberately short and explicit — a word the
parser has never seen is treated as a sentence end, which is the safe default.
"""

SentenceClass = Literal["cited", "uncited", "conflict"]
"""What one sentence of the answer is, decided in code.

``cited`` carries at least one marker that resolved to a supported claim;
``uncited`` carries none; ``conflict`` carries a marker naming a claim from a
detected disagreement group. The three are exhaustive and exclusive, checked in
that order: a sentence about a disagreement is a ``conflict`` sentence even
though it is also cited.
"""

_SYSTEM_PROMPT: Final = """\
You write the answer to a question from a fixed list of claims that have already
been checked against their sources.

Rules, in order of importance:
1. Use only the claims in the list. Do not add facts from the sources, from
   memory or from general knowledge, even ones you are confident about.
2. Every sentence that states a fact must end with one or more citation markers
   naming the claims it uses, in the exact form [c_...] copied from the list. A
   sentence may combine claims: [c_A][c_B]. The marker goes after the sentence's
   final punctuation.
3. A sentence that only connects or summarises cited sentences needs no marker.
4. Plain text only: no JSON, no headings, no bullet list, no preamble, no
   "Sources:" footer. At most {max_words} words.
5. If the claims do not answer the question, say plainly what they do establish
   and what they do not. Never invent the missing part.
6. Each claim line ends with the periods its quote contains and, when the
   document's own title or heading states one, the heading period. State a
   period only when the quote or the recorded heading of a claim the sentence
   cites contains it. A line marked "text adds" names a period the claim's own
   words carry and the quote and heading do not: use the claim for its content,
   but never present that period as the evidence's. Leave it out, or cite a
   claim whose quote or heading states it. If the question asks for a period
   and a claim's evidence contains it, state it and cite that claim, at the
   grain the question used.
7. When a sentence states a decision, setting or change — set, cut, raise,
   lower, hold, announce — cite the claim whose quote carries that act, not a
   claim whose quote only implements or repeats it (a Desk directive, an
   implementation note, a summary). The source title says what a document is;
   prefer the statement, filing or table that carries the measure over a
   derivative that repeats it. A document's release date is not the date of
   the event it reports: date a meeting from the claim that says the meeting
   was held, not from the claim that says a statement was released.

A program checks every marker against the claim list after you answer. A marker
that names a claim outside the list is removed and counted, so a wrong marker
makes the answer weaker, not stronger."""

_USER_TEMPLATE: Final = """\
Question: {question}

Supported claims — the only claims you may use:
{claims}

Write the answer now. It must end with a citation on every factual sentence."""

_CLAIM_LINE: Final = "- [{claim_id}] {text} (source {source_id}: {url}{title}) [{facts}]"
_HEADING_PREVIEW_CHARS: Final = 240

_EMPTY_LIST: Final = "- (no claim is supported; say that the evidence did not establish an answer)"

Act = Literal["decision", "implementation", ""]
"""What a quote carries: the decision itself, an instruction that implements it,
or neither."""

_DECISION_RE: Final = re.compile(
    r"\b(?:decided|decides|decision|set|sets|cut|cuts|raised|raises|lowered|lowers|"
    r"held|holds|kept|announced|announces|voted|votes|approved|approves|agreed|"
    r"agrees|chose|chooses)\b",
    re.IGNORECASE,
)
_IMPLEMENTATION_RE: Final = re.compile(
    r"\b(?:directs|directed|instructs|instructed|undertake|undertakes|maintain|"
    r"maintains|maintained|implement|implements|implemented|authorize|authorizes|"
    r"authorized|effective|desk)\b",
    re.IGNORECASE,
)
_IMPLEMENTATION_CONTEXT_RE: Final = re.compile(
    r"\b(?:effective|directs|directed|instructs|instructed|desk)\b"
    r"|open market operations",
    re.IGNORECASE,
)


def quote_act(quote: str) -> Act:
    """What the verbatim quote does: decide, implement, or neither.

    The distinction is lexical and deliberately small, because it exists to make
    one choice checkable: a sentence that states a decision should cite the
    quote that carries the decision over a directive that only repeats the
    number. A quote with a decision verb is a decision; a quote with only an
    implementation verb is an implementation; anything else is neither and is
    never stripped. A wrong classification can only leave a redundant citation
    standing, never invent or delete evidence.
    """
    if _DECISION_RE.search(quote):
        return "decision"
    if _IMPLEMENTATION_RE.search(quote):
        return "implementation"
    return ""


def claim_act(claim: Claim) -> Act:
    return quote_act(claim.quote)


def implementation_context(text: str) -> bool:
    """True when the words describe implementing a decision, not making it.

    The implementation note is written in this vocabulary — the Desk, an
    effective date, open market operations — so a decision sentence that also
    talks about implementation is not the document that made the decision.
    """
    return bool(_IMPLEMENTATION_CONTEXT_RE.search(text))


def _claim_line(claim: Claim, source: WriterSource | None) -> str:
    from mas.runtime.periods import claim_periods

    url = (source.final_url or source.url) if source is not None else ""
    title = ""
    if source is not None and source.title:
        title = f" — {source.title}"
    heading = ""
    if source is not None and source.heading_periods and source.heading:
        snippet = (
            source.heading
            if len(source.heading) <= _HEADING_PREVIEW_CHARS
            else f"{source.heading[:_HEADING_PREVIEW_CHARS]}…"
        )
        heading = f' — heading: "{snippet}"'
    facts = claim_periods(
        claim.text,
        claim.quote,
        heading=source.heading_periods if source is not None else (),
    ).note
    act = claim_act(claim)
    if act:
        facts = f"{facts}; quote: {act}"
    return _CLAIM_LINE.format(
        claim_id=claim.claim_id,
        text=claim.text,
        source_id=claim.source_id,
        url=url or "unknown",
        title=title + heading,
        facts=facts,
    )


_CONFLICT_SYSTEM_RULES: Final = """

8. Cross-source disagreements are listed after the claims. For each group you
   must either present it explicitly — one sentence naming both values (or both
   statements, for a qualitative group) and both sources, with a citation marker
   for every claim in the group — or leave the group out entirely. Never cite
   one claim of a group without the others.
9. Never average the values in a group, never choose one as correct, and never
   call one more recent, more authoritative or more reliable than another. The
   disagreement is the fact to report."""


class WriterSource(BaseModel):
    """A source as the writer is allowed to see it: an id, a URL and a title.

    The title is additive and defaults to empty: it lets the writer prefer the
    statement or filing that carries a measure over a derivative that repeats
    it, which is something the evidence says, not something the URL order says.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    url: str = ""
    final_url: str = ""
    title: str = ""
    heading: str = ""
    """The document's own title or opening heading, quoted from the snapshot."""
    heading_periods: tuple[str, ...] = ()
    """The periods that heading states, filtered to the claim's own year."""


class ConflictOutcome(BaseModel):
    """How the final answer handled one detected disagreement."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    group_id: str
    kind: str
    claim_ids: list[str]
    values: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list)
    handling: Literal["presented", "omitted", "violated"]
    violations: int = Field(default=0, ge=0)
    rewritten: bool = False
    reason: str | None = None


class SentenceRecord(BaseModel):
    """One sentence of the writer's text, classified by what it cites.

    ``index`` counts from 1 in reading order, so a person can be pointed at "the
    third sentence carries no citation". ``text_sha256`` is the hash of the
    sentence with its markers removed and its whitespace collapsed, so the same
    words keep the same identity when a citation changes, and the record can be
    matched across a retry without storing a second copy of the answer.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    index: int = Field(ge=1)
    text_sha256: str
    sentence_class: SentenceClass
    markers: list[str] = Field(default_factory=list)
    """The claim ids this sentence cites, in the order they appear, deduplicated."""
    reason: str | None = None
    """Why code changed the sentence's citation status, when it did.

    Phase 22 sets ``uncited_numeric_violation`` on a sentence whose figure could
    not be matched to its quoted evidence even after the one repair attempt: the
    sentence keeps its words and loses its citations, and the reason travels
    with it so a reader can tell that from a sentence the model never cited.
    """

    @property
    def sourced(self) -> bool:
        """True when the sentence keeps at least one citation."""
        return bool(self.markers)


class Answer(BaseModel):
    """What the writer produced, with the checks that code applied to it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    cited_claim_ids: list[str] = Field(default_factory=list)
    uncited_sentences: int = Field(default=0, ge=0)
    stripped_citations: int = Field(default=0, ge=0)
    attachment_stripped: list[str] = Field(default_factory=list)
    """Claim ids whose marker code removed as a redundant attachment.

    A sentence that states a decision may cite the claim whose quote carries
    the decision and, alongside it, a directive that only implements it. When
    the remaining citations still support every figure the sentence states, the
    directive's marker is removed here: the number is the same, but the
    citation now names the document that made the decision. Unlike
    ``stripped_citations`` (a marker that names no supported claim at all),
    this is a marker that resolved and was redundant for the assertion.
    """
    word_count: int = Field(default=0, ge=0)
    """Words in the model's own text: the count the ``max_words`` cap applies to.

    A line code appends afterwards is listed in ``appended`` and is deliberately
    left out of this number, because it is not the model's answer and it must
    never push the draft over the cap.
    """
    reason: str | None = None
    """Why the answer is empty, when it is. Never a stand-in for an answer."""
    conflicts: list[ConflictOutcome] = Field(default_factory=list)
    """One outcome per detected disagreement group, in detection order."""
    conflict_violations: int = Field(default=0, ge=0)
    """Groups whose first draft cited exactly one side; fixed by strip and retry."""
    sentences: list[SentenceRecord] = Field(default_factory=list)
    """Every sentence of the model's own text, classified, in reading order.

    Phase 14 replaces the bare count with this record. It describes ``text`` as
    the writer left it: a line appended by code afterwards is not a sentence the
    model wrote, so it is never in this list and never counted as uncited.
    """
    appended: list[str] = Field(default_factory=list)
    """Lines code added at the end of ``text``, in the order they were added."""

    @property
    def sentence_counts(self) -> dict[str, int]:
        """How many sentences fell in each class."""
        counts = {"cited": 0, "uncited": 0, "conflict": 0}
        for sentence in self.sentences:
            counts[sentence.sentence_class] += 1
        return counts


class _WritePayload(BaseModel):
    """The JSON shape the writer is asked for.

    The writer is called without a schema so the model returns prose, and the
    payload model exists only for the stub supervisors and evals that answer
    with a JSON object instead. Text is what matters.
    """

    model_config = ConfigDict(extra="ignore")

    text: str = ""


def writer_prompt(
    question: str,
    claims: Sequence[Claim],
    sources: Sequence[WriterSource],
    *,
    conflicts: Sequence[ConflictRecord] = (),
    max_words: int = DEFAULT_MAX_WORDS,
) -> tuple[str, str]:
    """The system and user messages for one write, so a test can assert them.

    With no conflicts the two messages are byte-identical to the phase-3
    writer: the disagreement rules exist only when there is a disagreement.
    """
    by_id = {source.source_id: source for source in sources}
    lines: list[str] = []
    for claim in claims:
        lines.append(_claim_line(claim, by_id.get(claim.source_id)))
    body = "\n".join(lines) if lines else _EMPTY_LIST
    user = _USER_TEMPLATE.format(question=question.strip() or "(no question)", claims=body)
    if not conflicts:
        return _SYSTEM_PROMPT.format(max_words=max_words), user
    user = user + "\n\n" + conflict_section(conflicts, sources)
    return _SYSTEM_PROMPT.format(max_words=max_words) + _CONFLICT_SYSTEM_RULES, user


def write_answer(  # noqa: PLR0913 - the writer's inputs are deliberately explicit
    ctx: AgentContext,
    question: str,
    claims: Sequence[Claim],
    sources: Sequence[WriterSource],
    *,
    conflicts: Sequence[ConflictRecord] = (),
    max_words: int = DEFAULT_MAX_WORDS,
    empty_reason: str = "",
) -> Answer:
    """Ask the writer, then enforce the citation rules in code.

    Raises :class:`mas.supervisor.SupervisorError` when the model cannot be
    reached. An empty ``claims`` sequence is not a model call at all: there is
    nothing to write from, so the honest answer is an empty one with a reason.
    ``empty_reason`` lets the run supply the reason when it knows something the
    source list cannot say — "the search was blocked" is not "no source was
    captured".

    When ``conflicts`` is not empty, each group must be presented with every
    claim cited or left out entirely. A draft that cites exactly one side is
    stripped and rewritten once with an explicit instruction; a rewrite that
    does it again has both citations removed and the group recorded as
    ``violated``.
    """
    if not claims:
        return Answer(text="", reason=_no_claims_reason(sources, empty_reason=empty_reason))

    system, user = writer_prompt(
        question, claims, sources, conflicts=conflicts, max_words=max_words
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    result = ctx.supervisor.call(WRITE_ROLE, messages, budget=ctx.budget)  # type: ignore[arg-type]
    text = result.text.strip()
    if text.startswith("{"):
        # A model that answered with JSON anyway is not failed for it; the text
        # field is the answer and anything else is not prose.
        text = _unwrap_json_text(result, text)
    group_ids = conflict_claim_ids(conflicts)
    first = finalise_answer(text, claims, max_words=max_words, conflict_claims=group_ids)
    answer, outcomes, partial = settle_conflicts(first, claims, conflicts)
    if not partial:
        return answer.model_copy(update={"conflicts": outcomes})

    message = conflict_retry_message(partial)
    retry = ctx.supervisor.call(
        WRITE_ROLE,
        [*messages, {"role": "user", "content": message}],  # type: ignore[list-item]
        budget=ctx.budget,
    )
    retry_text = retry.text.strip()
    if retry_text.startswith("{"):
        retry_text = _unwrap_json_text(retry, retry_text)
    if not retry_text:
        return _finish_after_failed_retry(answer, outcomes, partial)
    second, second_outcomes, second_partial = settle_conflicts(
        finalise_answer(retry_text, claims, max_words=max_words, conflict_claims=group_ids),
        claims,
        conflicts,
    )
    if not second.text.strip():
        return _finish_after_failed_retry(answer, outcomes, partial)
    return second.model_copy(
        update={
            "conflicts": merge_retry_outcomes(
                second_outcomes, partial, still_partial=second_partial
            ),
            "conflict_violations": len(partial),
        }
    )


def settle_conflicts(
    answer: Answer,
    claims: Sequence[Claim],
    conflicts: Sequence[ConflictRecord],
) -> tuple[Answer, list[ConflictOutcome], list[ConflictRecord]]:
    """Measure each group, strip partial citations, and say what is left to retry.

    A group is ``presented`` when every claim in it is cited, ``omitted`` when
    none is, and a violation when only some are. A violation's markers are
    removed from the text here — the answer never ships citing one side of a
    disagreement — and the group is returned in the third slot so the caller can
    rewrite once.
    """
    if not conflicts:
        return answer, [], []
    cited = set(answer.cited_claim_ids)
    outcomes: list[ConflictOutcome] = []
    partial: list[ConflictRecord] = []
    removable: set[str] = set()
    for conflict in conflicts:
        group_ids = conflict.claim_ids
        present = [claim_id for claim_id in group_ids if claim_id in cited]
        if not present:
            outcomes.append(_outcome(conflict, "omitted"))
        elif len(present) == len(group_ids):
            outcomes.append(_outcome(conflict, "presented"))
        else:
            removable.update(present)
            partial.append(conflict)
            outcomes.append(
                _outcome(
                    conflict,
                    "violated",
                    reason="the draft cited one side of the group; the citation was removed",
                )
            )
    if not partial:
        return answer, outcomes, []
    cleaned = _remove_markers(answer.text, removable)
    stripped = finalise_answer(
        cleaned,
        claims,
        max_words=max(1, len(cleaned.split())),
        conflict_claims=conflict_claim_ids(conflicts),
    )
    return stripped, outcomes, partial


def _remove_markers(text: str, claim_ids: set[str]) -> str:
    def keep(match: re.Match[str]) -> str:
        return "" if match.group(1) in claim_ids else match.group(0)

    cleaned = _MARKER_RE.sub(keep, text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def conflict_section(conflicts: Sequence[ConflictRecord], sources: Sequence[WriterSource]) -> str:
    """The disagreement block the writer sees, with both sides and both sources."""
    urls = {source.source_id: (source.final_url or source.url) for source in sources}
    qualitative = any(conflict.kind == "qualitative_contradiction" for conflict in conflicts)
    if qualitative:
        lines = [
            "Sources disagree about these claims. Every claim below was checked and is",
            "supported by its own source; the sides cannot all be true as written:",
            "",
        ]
    else:
        lines = [
            "Sources disagree about these quantities. Every claim below was checked and is",
            "supported by its own source; the values cannot all be true as written:",
            "",
        ]
    for conflict in conflicts:
        if conflict.kind == "qualitative_contradiction":
            lines.append(
                f"- group {conflict.group_id} — two supported statements about "
                f"{conflict.subject_label or conflict.subject} cannot both be true:"
            )
            for item in conflict.values:
                url = urls.get(item.source_id, "")
                lines.append(
                    f'    [{item.claim_id}] "{item.display}" '
                    f"(source {item.source_id}: {url or 'unknown'})"
                )
            continue
        lines.append(
            f"- group {conflict.group_id} — {conflict.metric} of {conflict.subject_label} "
            f"in {conflict.period_label or conflict.period}:"
        )
        for item in conflict.values:
            url = urls.get(item.source_id, "")
            lines.append(
                f"    [{item.claim_id}] {item.display} (source {item.source_id}: {url or 'unknown'})"
            )
    lines.extend(
        [
            "",
            "For every group: either present the disagreement in one sentence naming both",
            "sides (both values, or both statements) and both sources and citing every claim",
            "in the group, or leave the group out entirely. Citing exactly one claim from a",
            "group is not allowed.",
        ]
    )
    return "\n".join(lines)


def conflict_retry_message(partial: Sequence[ConflictRecord]) -> str:
    """The one explicit instruction the rewrite gets."""
    groups = ", ".join(conflict.group_id for conflict in partial)
    return (
        f"Your draft cited only one claim from disagreement group(s) {groups}. That is not "
        "allowed. Rewrite the whole answer now. For each disagreement group, either name "
        "both sides (both values, or both statements) and both sources in one sentence and "
        "cite every claim in the group, or omit the group completely. Do not average the "
        "values, do not pick one side as correct, and do not leave a single citation from "
        "a group standing."
    )


def merge_retry_outcomes(
    outcomes: Sequence[ConflictOutcome],
    retried: Sequence[ConflictRecord],
    *,
    still_partial: Sequence[ConflictRecord],
) -> list[ConflictOutcome]:
    """Carry the first draft's violation into the retried answer's outcome."""
    retried_ids = {conflict.group_id for conflict in retried}
    still_ids = {conflict.group_id for conflict in still_partial}
    merged: list[ConflictOutcome] = []
    for outcome in outcomes:
        if outcome.group_id not in retried_ids:
            merged.append(outcome)
            continue
        if outcome.group_id in still_ids:
            merged.append(
                outcome.model_copy(
                    update={
                        "handling": "violated",
                        "violations": 1,
                        "rewritten": True,
                        "reason": (
                            "the rewrite still cited one side of the group; both citations "
                            "were removed"
                        ),
                    }
                )
            )
        else:
            merged.append(
                outcome.model_copy(
                    update={
                        "violations": 1,
                        "rewritten": True,
                        "reason": "the first draft cited one side; the rewrite fixed it",
                    }
                )
            )
    return merged


def _finish_after_failed_retry(
    answer: Answer, outcomes: Sequence[ConflictOutcome], partial: Sequence[ConflictRecord]
) -> Answer:
    still = {conflict.group_id for conflict in partial}
    finished = [
        outcome.model_copy(
            update={
                "handling": "violated",
                "violations": 1,
                "rewritten": True,
                "reason": "the rewrite returned no usable text; the citation was removed",
            }
        )
        if outcome.group_id in still
        else outcome
        for outcome in outcomes
    ]
    return answer.model_copy(update={"conflicts": finished, "conflict_violations": len(partial)})


def _outcome(
    conflict: ConflictRecord,
    handling: Literal["presented", "omitted", "violated"],
    *,
    reason: str | None = None,
) -> ConflictOutcome:
    return ConflictOutcome(
        group_id=conflict.group_id,
        kind=conflict.kind,
        claim_ids=conflict.claim_ids,
        values=[item.display for item in conflict.values],
        source_ids=conflict.sources,
        handling=handling,
        reason=reason,
    )


def _no_claims_reason(sources: Sequence[WriterSource], *, empty_reason: str = "") -> str:
    if empty_reason:
        return empty_reason
    if not sources:
        return (
            "no source was captured, so there was no evidence to support an answer; "
            "the run did not guess"
        )
    return (
        f"none of the {len(sources)} captured source(s) produced a claim the validator "
        "supported, so there was no evidence to support an answer; the run did not guess"
    )


def finalise_answer(
    draft: str,
    claims: Sequence[Claim],
    *,
    max_words: int = DEFAULT_MAX_WORDS,
    conflict_claims: Collection[str] = (),
) -> Answer:
    """Apply the citation rules to a draft answer. Pure, so it is easy to test.

    ``conflict_claims`` is the set of claim ids that belong to a detected
    disagreement group, so a sentence that presents (or cites one side of) the
    group is classified ``conflict`` rather than merely ``cited``. With no
    conflicts it is empty and the classification is the phase-3 one.

    A resolved marker is removed in one more case: it cites an implementation
    directive for a sentence that states a decision, another cited claim's
    quote carries the decision, and the remaining citations still support every
    figure in the sentence. The removal is recorded in
    ``Answer.attachment_stripped``; it is the writer's own choice of attachment,
    enforced in code, not a change to the claim or its quote.
    """
    supported = {claim.claim_id: claim for claim in claims}
    stripped = 0

    def keep(match: re.Match[str]) -> str:
        nonlocal stripped
        if match.group(1) in supported:
            return match.group(0)
        stripped += 1
        return ""

    cleaned = _MARKER_RE.sub(keep, draft)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    cleaned, attachment_stripped = _strip_redundant_attachments(cleaned, supported)
    kept = _trim_to_words(cleaned, max_words)
    cited = list(dict.fromkeys(match.group(1) for match in _MARKER_RE.finditer(kept)))
    sentences = classify_sentences(kept, conflict_claims=conflict_claims)
    uncited = sum(1 for sentence in sentences if sentence.sentence_class == "uncited")
    return Answer(
        text=kept,
        cited_claim_ids=cited,
        uncited_sentences=uncited,
        stripped_citations=stripped,
        attachment_stripped=attachment_stripped,
        word_count=len(kept.split()),
        reason=None if kept else "the writer returned no usable text",
        sentences=sentences,
    )


def _strip_redundant_attachments(text: str, supported: dict[str, Claim]) -> tuple[str, list[str]]:
    """Remove an implementation citation a decision sentence does not need.

    The rule is one sentence at a time, and it only removes a marker when all of
    these hold:

    * the sentence states a decision and says nothing about implementation;
    * some cited claim's quote carries a decision and some other cited claim's
      quote only implements or maintains it;
    * the remaining citations still state every figure the sentence uses.

    If any check fails the citation stays: a missed removal is cosmetic, while a
    wrong removal would take support away from a sentence. The removed ids are
    returned so the run can record the choice.
    """
    spans = _sentence_spans(text)
    removed: list[str] = []
    removable: set[str] = set()
    from mas.runtime.quantities import missing_numerals, quantity_tokens

    for start, end in spans:
        sentence = text[start:end]
        body = _MARKER_RE.sub("", sentence)
        if not _DECISION_RE.search(body) or _IMPLEMENTATION_CONTEXT_RE.search(body):
            continue
        markers = list(
            dict.fromkeys(
                match.group(1)
                for match in _MARKER_RE.finditer(sentence)
                if match.group(1) in supported
            )
        )
        acts = {marker: claim_act(supported[marker]) for marker in markers}
        if "decision" not in acts.values() or "implementation" not in acts.values():
            continue
        candidates = {marker for marker, act in acts.items() if act == "implementation"}
        remaining = [supported[marker] for marker in markers if marker not in candidates]
        stated = set(
            quantity_tokens("\n".join(f"{claim.text}\n{claim.quote}" for claim in remaining))
        )
        if missing_numerals(sentence, stated):
            continue
        removable.update(candidates)
    if not removable:
        return text, []
    cleaned = _remove_markers(text, removable)
    removed.extend(sorted(removable))
    return cleaned, removed


def conflict_claim_ids(conflicts: Sequence[ConflictRecord]) -> set[str]:
    """Every claim id that belongs to any detected disagreement group."""
    return {item.claim_id for conflict in conflicts for item in conflict.values}


def classify_sentences(text: str, *, conflict_claims: Collection[str] = ()) -> list[SentenceRecord]:
    """Classify every sentence of ``text`` deterministically.

    A sentence is a ``conflict`` sentence when at least one of its markers names
    a claim in a disagreement group, ``cited`` when it carries a marker at all,
    and ``uncited`` when it carries none. The order matters: a sentence that
    presents both sides of a disagreement is a conflict sentence, not a plain
    citation.
    """
    groups = set(conflict_claims)
    records: list[SentenceRecord] = []
    for index, (start, end) in enumerate(_sentence_spans(text), start=1):
        span = text[start:end]
        markers = list(dict.fromkeys(match.group(1) for match in _MARKER_RE.finditer(span)))
        if any(marker in groups for marker in markers):
            sentence_class: SentenceClass = "conflict"
        elif markers:
            sentence_class = "cited"
        else:
            sentence_class = "uncited"
        body = re.sub(r"\s+", " ", _MARKER_RE.sub("", span)).strip()
        records.append(
            SentenceRecord(
                index=index,
                text_sha256=digest(body),
                sentence_class=sentence_class,
                markers=markers,
            )
        )
    return records


def _unwrap_json_text(result: object, text: str) -> str:
    from mas.supervisor import SupervisorResult

    if isinstance(result, SupervisorResult):
        try:
            payload = typed_payload(result, _WritePayload)
        except ValueError:
            return text
        return payload.text or text
    return text


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """Public view of the writer's sentence splitter for downstream checks.

    Phase 17's period check needs the text of each sentence the writer already
    classified. Reusing the same splitter keeps the index the record carries and
    the text the checker reads from drifting apart.
    """
    return _sentence_spans(text)


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """Spans of sentences in ``text``, ending at punctuation or the end.

    A sentence's span includes the citation markers that follow its final
    punctuation, because a marker belongs to the sentence it cites. Without that
    step ``Text one. [c_x] Text two.`` would count every cited sentence as
    uncited, which is exactly the number this module reports.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _SENTENCE_END_RE.finditer(text):
        if not _ends_a_sentence(text, match):
            continue
        end = match.end()
        trailing = _TRAILING_MARKERS_RE.match(text, end)
        if trailing is not None and trailing.end() > end:
            end = trailing.end()
        spans.append((start, end))
        start = end
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _ends_a_sentence(text: str, match: re.Match[str]) -> bool:
    """False when the punctuation at ``match`` belongs to an abbreviation.

    ``U.S.``, ``e.g.`` and an initial such as ``J.`` are followed by a space
    like any sentence end, so the punctuation alone cannot decide. A trailing
    word with no letters (a year, a number, ``4.2``) is never an abbreviation.
    A single letter is an initial only when it is upper case and stands on its
    own: ``2°C.`` ends a sentence, because the ``C`` belongs to the unit, while
    ``J. Smith`` does not.
    """
    preceding = _LAST_WORD_RE.search(text[: match.start()])
    if preceding is None:
        return True
    raw = preceding.group(1).rstrip(".")
    word = raw.lower()
    if word in ABBREVIATIONS:
        return False
    if len(word) == 1:
        before = text[preceding.start() - 1] if preceding.start() else ""
        return not (raw.isupper() and (before == "" or before.isspace()))
    return True


def _is_factual(text: str, span: tuple[int, int]) -> bool:
    body = _MARKER_RE.sub("", text[span[0] : span[1]])
    return _LETTER_RE.search(body) is not None


def _trim_to_words(text: str, max_words: int) -> str:
    """Drop whole sentences from the end until the word cap fits."""
    if max_words < 1 or len(text.split()) <= max_words:
        return text
    spans = _sentence_spans(text)
    if not spans:
        return text
    kept_end = spans[0][1]
    for span in spans[1:]:
        candidate = text[: span[1]]
        if len(candidate.split()) > max_words:
            break
        kept_end = span[1]
    return text[:kept_end].strip()


def factual_sentence_count(text: str) -> int:
    """How many sentences carry letters (markers alone do not make one)."""
    return sum(1 for span in _sentence_spans(text) if _is_factual(text, span))


__all__ = [
    "ABBREVIATIONS",
    "DEFAULT_MAX_WORDS",
    "MARKER_PATTERN",
    "WRITE_ROLE",
    "Answer",
    "SentenceClass",
    "SentenceRecord",
    "WriterSource",
    "claim_act",
    "classify_sentences",
    "conflict_claim_ids",
    "factual_sentence_count",
    "finalise_answer",
    "implementation_context",
    "quote_act",
    "sentence_spans",
    "write_answer",
    "writer_prompt",
]
