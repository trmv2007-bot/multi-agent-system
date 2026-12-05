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
* **Every sentence is measured.** The sentences without a marker are counted and
  reported as ``uncited_sentences``. They are not deleted: a sentence that
  connects two cited facts is legitimate, and pretending the count is zero
  would be the dishonest version of this check.
* **The word cap trims at a sentence boundary.** Sentences are dropped from the
  end until the answer fits; a sentence is never cut in half, because half a
  sentence with a marker at the wrong end is worse than a shorter answer. The
  first sentence is always kept even if it alone exceeds the cap.

The answer text cannot be checked for "contains only supported claims" by
substring matching — a paraphrase is not a substring, and a substring test on a
paraphrase would either reject good answers or accept anything. What this module
can prove is what it does prove: every citation resolves, and the number of
uncited factual sentences is on the record.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

from mas.agents.context import AgentContext, typed_payload
from mas.ledger.models import Claim

WRITE_ROLE: Final = "write"

DEFAULT_MAX_WORDS: Final = 220

MARKER_PATTERN: Final = r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]"
_MARKER_RE: Final = re.compile(MARKER_PATTERN)
_SENTENCE_END_RE: Final = re.compile(r"[.!?]+(?=\s|$)")
_TRAILING_MARKERS_RE: Final = re.compile(rf"(?:\s*{MARKER_PATTERN})*")
_LETTER_RE: Final = re.compile(r"[^\W\d_]", re.UNICODE)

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

A program checks every marker against the claim list after you answer. A marker
that names a claim outside the list is removed and counted, so a wrong marker
makes the answer weaker, not stronger."""

_USER_TEMPLATE: Final = """\
Question: {question}

Supported claims — the only claims you may use:
{claims}

Write the answer now. It must end with a citation on every factual sentence."""

_CLAIM_LINE: Final = "- [{claim_id}] {text} (source {source_id}: {url})"

_EMPTY_LIST: Final = "- (no claim is supported; say that the evidence did not establish an answer)"


class WriterSource(BaseModel):
    """A source as the writer is allowed to see it: an id and a URL."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    url: str = ""
    final_url: str = ""


class Answer(BaseModel):
    """What the writer produced, with the checks that code applied to it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    cited_claim_ids: list[str] = Field(default_factory=list)
    uncited_sentences: int = Field(default=0, ge=0)
    stripped_citations: int = Field(default=0, ge=0)
    word_count: int = Field(default=0, ge=0)
    reason: str | None = None
    """Why the answer is empty, when it is. Never a stand-in for an answer."""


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
    max_words: int = DEFAULT_MAX_WORDS,
) -> tuple[str, str]:
    """The system and user messages for one write, so a test can assert them."""
    by_id = {source.source_id: source for source in sources}
    lines: list[str] = []
    for claim in claims:
        source = by_id.get(claim.source_id)
        url = (source.final_url or source.url) if source is not None else ""
        lines.append(
            _CLAIM_LINE.format(
                claim_id=claim.claim_id,
                text=claim.text,
                source_id=claim.source_id,
                url=url or "unknown",
            )
        )
    body = "\n".join(lines) if lines else _EMPTY_LIST
    user = _USER_TEMPLATE.format(question=question.strip() or "(no question)", claims=body)
    return _SYSTEM_PROMPT.format(max_words=max_words), user


def write_answer(
    ctx: AgentContext,
    question: str,
    claims: Sequence[Claim],
    sources: Sequence[WriterSource],
    *,
    max_words: int = DEFAULT_MAX_WORDS,
) -> Answer:
    """Ask the writer, then enforce the citation rules in code.

    Raises :class:`mas.supervisor.SupervisorError` when the model cannot be
    reached. An empty ``claims`` sequence is not a model call at all: there is
    nothing to write from, so the honest answer is an empty one with a reason.
    """
    if not claims:
        return Answer(text="", reason=_no_claims_reason(sources))

    system, user = writer_prompt(question, claims, sources, max_words=max_words)
    result = ctx.supervisor.call(
        WRITE_ROLE,
        [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        budget=ctx.budget,
    )
    text = result.text.strip()
    if text.startswith("{"):
        # A model that answered with JSON anyway is not failed for it; the text
        # field is the answer and anything else is not prose.
        text = _unwrap_json_text(result, text)
    return finalise_answer(text, claims, max_words=max_words)


def finalise_answer(
    draft: str,
    claims: Sequence[Claim],
    *,
    max_words: int = DEFAULT_MAX_WORDS,
) -> Answer:
    """Apply the citation rules to a draft answer. Pure, so it is easy to test."""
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
    kept = _trim_to_words(cleaned, max_words)
    cited = list(dict.fromkeys(match.group(1) for match in _MARKER_RE.finditer(kept)))
    uncited = sum(1 for span in _sentence_spans(kept) if not _has_marker(kept, span))
    return Answer(
        text=kept,
        cited_claim_ids=cited,
        uncited_sentences=uncited,
        stripped_citations=stripped,
        word_count=len(kept.split()),
        reason=None if kept else "the writer returned no usable text",
    )


def _no_claims_reason(sources: Sequence[WriterSource]) -> str:
    if not sources:
        return (
            "no source was captured, so there was no evidence to support an answer; "
            "the run did not guess"
        )
    return (
        f"none of the {len(sources)} captured source(s) produced a claim the validator "
        "supported, so there was no evidence to support an answer; the run did not guess"
    )


def _unwrap_json_text(result: object, text: str) -> str:
    from mas.supervisor import SupervisorResult

    if isinstance(result, SupervisorResult):
        try:
            payload = typed_payload(result, _WritePayload)
        except ValueError:
            return text
        return payload.text or text
    return text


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
        end = match.end()
        trailing = _TRAILING_MARKERS_RE.match(text, end)
        if trailing is not None and trailing.end() > end:
            end = trailing.end()
        spans.append((start, end))
        start = end
    if text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _has_marker(text: str, span: tuple[int, int]) -> bool:
    return _MARKER_RE.search(text, span[0], span[1]) is not None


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
    "DEFAULT_MAX_WORDS",
    "MARKER_PATTERN",
    "WRITE_ROLE",
    "Answer",
    "WriterSource",
    "factual_sentence_count",
    "finalise_answer",
    "write_answer",
    "writer_prompt",
]
