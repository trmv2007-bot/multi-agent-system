"""Which questions have two sides, and which side the captured evidence is on.

Round 4 of the audit (``docs/AUDIT.md`` §13) left one material answer defect
that the retrieval fixes before it could not reach: Q6 asks a genuinely
contested question — does moderate alcohol consumption reduce cardiovascular
risk — and the accepted run answered it from one observational review. The plan
never asked for the contrary evidence, and nothing in the answer noticed that it
was missing. Rounds 2 and 3 measured the same class.

This module closes it in two halves, both deterministic.

**The question's shape.** :func:`read_shape` says whether a question asks
whether something holds, and names the reason in the plan's own vocabulary: a
verdict lead over an effect term ("does X reduce Y"), an evidence ask ("what
does the evidence say about X"), a dispute marker ("is X disputed"), or a
comparison of two answers to a verdict. A factual question — a dated number, a
filing, a document's conclusion, a bare comparison of two figures — is not
contested, because nothing about it is two-sided. A contrary query for it would
be noise, and a bare comparison already searches one query per operand.

**The evidence's side.** :func:`assess_sides` reads every captured claim for the
question's own direction: a claim that asserts it supports, a claim that denies
or questions it opposes, and everything else is unclear. The split is recorded
and the answer states it: "the sources disagree: …" when both sides were
captured, "no source questioning this was captured: …" when they were not.

**Not a topic list.** The vocabulary is the question's *shape*, not its subject:
the same code reads a question about alcohol, statins or a minimum wage. A word
list of subjects would have to grow with every question; a word list of verdicts
is closed. :data:`_EFFECT_TERMS` and :data:`_NULL_FINDING_MARKERS` and :data:`_QUALIFIER_MARKERS` are the two
closed lists, and every entry is a word the contrary query asks the engines for,
so the plan and the detector agree by construction: the plan asks for
no-effect findings and criticisms, and the detector looks for the words those
pages use.

**The contrary query is shaped, not written.** :func:`contrary_query` builds it
through :func:`mas.runtime.queries.shape_pair`, the same budgeted filter the
breadth pass uses, from the plan's own richest query plus one suffix. It is the
plan's own words plus a suffix — a subsequence of what the run already decided
is the question's content — so a bad question can only produce a bad contrary
query, never a new fact. The three-query cap is unchanged: the contrary query
takes the plan's last slot, and what it displaced is recorded rather than
silently dropped.

**A one-sided answer is disclosed, not repaired.** Nothing here re-weights the
writer or asks it to balance. The writer writes what the evidence says; when the
evidence has one side, code appends one sentence saying so, and the run's status
says whether the other side was refused or simply not there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.runtime.queries import MAX_QUERIES, head_words, shape_pair, shape_query

Contested = Literal["verdict", "evidence", "dispute", "comparison"]
"""The four shapes that make a question two-sided; see :func:`read_shape`."""

Pole = Literal["helps", "harms"]
Side = Literal["supports", "questions", "unclear"]

VERDICT: Final = "verdict"
EVIDENCE: Final = "evidence"
DISPUTE: Final = "dispute"
COMPARISON: Final = "comparison"

SUFFIX_VERDICT: Final = "no effect"
SUFFIX_EVIDENCE: Final = "criticism"
SUFFIX_DISPUTE: Final = "criticism"
SUFFIX_COMPARISON: Final = "no effect"
"""The contrary ask per shape, in the engines' vocabulary.

One suffix, not five: the plan has three query slots and the contrary query gets
one, so it must ask the single most useful question. For a verdict that is a
null finding ("no effect"), which is what a study that failed to reproduce the
finding says; for an evidence or dispute question it is criticism; for a
comparison it is a null difference. Every one of these is also a word
the marker lists look for in the captured claims.
"""

SUFFIX_FALLBACK: Final = "criticism"
"""The one-word ask when the shaped suffix does not fit the budget."""

_CONTESTED_SUFFIX: Final[dict[str, str]] = {
    VERDICT: SUFFIX_VERDICT,
    EVIDENCE: SUFFIX_EVIDENCE,
    DISPUTE: SUFFIX_DISPUTE,
    COMPARISON: SUFFIX_COMPARISON,
}

MAX_EXAMPLE_WORDS: Final = 22
"""How much of a questioning claim the answer quotes as its example."""

MAX_EXAMPLES: Final = 2
"""How many questioning claims the record keeps as quotable examples."""

# ---------------------------------------------------------------------------
# The closed vocabulary
# ---------------------------------------------------------------------------

_EFFECT_TERMS: Final[dict[str, str]] = {
    # "It works": the question asks whether the thing helps.
    "reduce": "helps",
    "reduces": "helps",
    "reduced": "helps",
    "reducing": "helps",
    "reduction": "helps",
    "reductions": "helps",
    "lower": "helps",
    "lowers": "helps",
    "lowered": "helps",
    "lowering": "helps",
    "decrease": "helps",
    "decreases": "helps",
    "decreased": "helps",
    "protect": "helps",
    "protects": "helps",
    "protected": "helps",
    "protective": "helps",
    "protection": "helps",
    "cardioprotective": "helps",
    "benefit": "helps",
    "benefits": "helps",
    "benefited": "helps",
    "beneficial": "helps",
    "advantage": "helps",
    "advantages": "helps",
    "improve": "helps",
    "improves": "helps",
    "improved": "helps",
    "improvement": "helps",
    "improvements": "helps",
    "effective": "helps",
    "effectiveness": "helps",
    "efficacy": "helps",
    "efficacious": "helps",
    "safe": "helps",
    "safety": "helps",
    "help": "helps",
    "helps": "helps",
    "helped": "helps",
    "helpful": "helps",
    "prevent": "helps",
    "prevents": "helps",
    "prevented": "helps",
    "prevention": "helps",
    "inverse": "helps",
    "inversely": "helps",
    "better": "helps",
    "best": "helps",
    "superior": "helps",
    "healthy": "helps",
    "healthier": "helps",
    "harmless": "helps",
    "good": "helps",
    # "It harms": the question asks whether the thing is bad.
    "harm": "harms",
    "harms": "harms",
    "harmed": "harms",
    "harmful": "harms",
    "damage": "harms",
    "damages": "harms",
    "damaging": "harms",
    "dangerous": "harms",
    "unsafe": "harms",
    "detrimental": "harms",
    "adverse": "harms",
    "worse": "harms",
    "worsen": "harms",
    "worsens": "harms",
    "increase": "harms",
    "increases": "harms",
    "increased": "harms",
    "increasing": "harms",
    "raise": "harms",
    "raises": "harms",
    "raised": "harms",
    "elevate": "harms",
    "elevates": "harms",
    "elevated": "harms",
    "cause": "harms",
    "causes": "harms",
    "caused": "harms",
    "causing": "harms",
}
"""The verdict vocabulary: one entry per word, each carrying its pole.

A question that names one of these is asking whether it holds, and the pole says
which way "it holds" points: "reduce" is ``helps``, "harmful" is ``harms``. The
claim side of the same question is read with the same pole, so "increased risk"
opposes a question about reducing risk and supports one about harm.
"""

_WORK_TERMS: Final = frozenset({"work", "works", "worked", "working"})
"""``work`` is an effect term only when it is the verdict's verb.

"Does acupuncture work for back pain?" asks whether it works. "Remote work and
productivity" names a subject. The word alone cannot tell the two apart, so
:func:`_effect_word` accepts it only as the last word of a verdict question or
before ``for``/``on``/``against``.
"""

_WORK_FOLLOWERS: Final = frozenset({"for", "on", "against", "at"})

_EVIDENCE_NOUNS: Final = frozenset(
    {
        "evidence",
        "studies",
        "research",
        "literature",
        "science",
        "scientists",
        "consensus",
        "trials",
        "data",
        "meta-analyses",
        "meta-analysis",
    }
)
"""Generic evidence nouns. A named document ("the IPCC report", "the filing")
is not one of these: a question about a document's conclusion has one answer."""

_EVIDENCE_VERBS: Final = frozenset(
    {
        "say",
        "says",
        "show",
        "shows",
        "shown",
        "find",
        "finds",
        "found",
        "conclude",
        "concludes",
        "concluded",
        "suggest",
        "suggests",
        "indicate",
        "indicates",
        "tell",
    }
)

_EVIDENCE_FOLLOWERS: Final = _EVIDENCE_VERBS | frozenset({"on", "about", "regarding"})
"""What an evidence noun must be followed by for the question to be an ask.

The noun has to be the head of the ask ("the evidence says", "studies show",
"the evidence on X"), not a word inside a name. Without this rule the EU's
General Data *Protection* Regulation read as an evidence question about data,
and a regulation's maximum fine grew a "criticism" query and a balance
sentence it had no business carrying.
"""

_DISPUTE_MARKERS: Final = frozenset(
    {
        "disputed",
        "dispute",
        "disputes",
        "controversial",
        "controversy",
        "contested",
        "debate",
        "debated",
        "debates",
        "criticism",
        "criticisms",
        "critics",
        "criticised",
        "criticized",
        "skeptics",
        "sceptics",
        "contradictory",
        "disagreement",
        "disagreements",
        "disagree",
        "unresolved",
        "conflicting",
        "mixed evidence",
        "settled",
    }
)
"""Words that say the question is itself about a disagreement."""

_NULL_FINDING_MARKERS: Final = frozenset(
    {
        # The claim says the effect is not there. These are phrases, not bare
        # negations, because a bare "did not" denies whatever it happens to sit
        # next to, and Q6's review has a sentence that denies a claim about drink
        # types without questioning the finding.
        "no effect",
        "no effects",
        "no association",
        "no associations",
        "no link",
        "no links",
        "no benefit",
        "no benefits",
        "no evidence",
        "no significant",
        "no difference",
        "no causal",
        "no relationship",
        "no correlation",
        "no impact",
        "not significant",
        "not associated",
        "not linked",
        "not related",
        "not supported",
        "not establish",
        "does not establish",
        "cannot establish",
        "ineffective",
        "unlikely",
        "no longer",
        "failed to replicate",
        "fails to replicate",
        "weak evidence",
        "limited evidence",
        "low certainty",
    }
)
"""The phrases that say a finding is not there.

Each one is a whole phrase about a finding, so a claim carrying one is read as
questioning the answer — provided the claim is about the question at all
(:func:`_about`). A null finding is the vocabulary :data:`SUFFIX_VERDICT` asks
the engines for.
"""

_QUALIFIER_MARKERS: Final = frozenset(
    {
        # The claim limits how far the finding goes, or reports a criticism of it.
        "limitation",
        "limitations",
        "criticism",
        "criticisms",
        "criticised",
        "criticized",
        "critique",
        "disputed",
        "dispute",
        "disputes",
        "controversial",
        "controversy",
        "contradict",
        "contradicts",
        "contradicted",
        "conflicting",
        "conflicts",
        "questioned",
        "questions whether",
        "challenges",
        "refute",
        "refuted",
        "rebut",
        "rebuttal",
        "reversal",
        "reversed",
        "overestimate",
        "overestimated",
        "overestimation",
        "underestimate",
        "underestimated",
        "replication",
        "replications",
        "replicate",
        "replicated",
        "reproducibility",
        "retract",
        "retracted",
        "superseded",
        "skeptic",
        "skeptics",
        "sceptic",
        "sceptics",
        "flaw",
        "flawed",
        "misleading",
        "unreliable",
        "publication bias",
        "selection bias",
        "caution",
        "cautioned",
        "cautious",
    }
)
"""The phrases that say a finding is limited, criticised or in dispute.

A qualifier does not need the question's subject words to count: it is a
statement about the study the run is reading, so it is about the question by
construction. That is the difference between this list and
:data:`_NULL_FINDING_MARKERS`, which can appear in any sentence about anything.
"""

_NEGATIONS: Final = frozenset(
    {
        "not",
        "no",
        "never",
        "without",
        "cannot",
        "none",
        "neither",
        "isn't",
        "aren't",
        "wasn't",
        "weren't",
        "doesn't",
        "don't",
        "didn't",
        "hasn't",
        "haven't",
        "hadn't",
        "won't",
        "can't",
    }
)
"""The words that flip the pole of the effect word they precede."""

_NEGATION_WINDOW: Final = 6
"""How far back a negation is read from the effect word it denies.

Six tokens covers "did not lead to a reduction" and "was not significantly
lower", and stops short of Q6's "did not suggest that one type of drink was more
cardioprotective": the negation there denies a claim about drink types, nine
tokens before the effect word, and reading it as a denial of the finding would
make a one-sided answer claim a disagreement it does not have.
"""

_VERDICT_LEADS: Final = frozenset(
    {
        "is",
        "are",
        "was",
        "were",
        "am",
        "does",
        "do",
        "did",
        "can",
        "could",
        "should",
        "would",
        "will",
        "has",
        "have",
        "had",
        "isn't",
        "aren't",
        "doesn't",
        "don't",
        "didn't",
        "won't",
        "can't",
    }
)
"""The yes/no leads: a question that opens with one of these asks whether."""

_COMPARE_MARKERS: Final = frozenset(
    {
        "vs",
        "versus",
        "compare",
        "compares",
        "compared",
        "comparing",
        "comparison",
        "difference",
        "better",
        "best",
        "superior",
        "instead",
        "rather",
    }
)

_POLITE_LEAD: Final = (
    ("could", "you", "please"),
    ("can", "you", "please"),
    ("would", "you", "please"),
    ("could", "you"),
    ("can", "you"),
    ("would", "you"),
    ("please",),
    ("tell", "me"),
    ("i", "would", "like", "to", "know"),
    ("i", "want", "to", "know"),
)
"""The politeness a yes/no question may open with before its lead.

A verdict lead has to be the question's *first* word once this is gone. "What is
the maximum fine" is a wh-question, not a yes/no one, and reading its "is" as a
lead is how a regulation's name became a verdict question in the first draft of
this module.
"""

_WORD: Final = re.compile(r"[a-z0-9][a-z0-9'\u2019-]*")
_TRIM: Final = ".,;:!?()[]{}\"\u201c\u201d'\u2019\u00ab\u00bb\u2026"


def _pattern(words: Iterable[str]) -> re.Pattern[str]:
    """One boundary-aware alternation over whole words and phrases."""
    ordered = sorted({word.casefold() for word in words}, key=len, reverse=True)
    body = "|".join(re.escape(word) for word in ordered)
    return re.compile(rf"(?<![a-z0-9])(?:{body})(?![a-z0-9])")


_NULL_RE: Final = _pattern(_NULL_FINDING_MARKERS)
_QUALIFIER_RE: Final = _pattern(_QUALIFIER_MARKERS)
_EVIDENCE_RE: Final = _pattern(_EVIDENCE_NOUNS)
_DISPUTE_RE: Final = _pattern(_DISPUTE_MARKERS)
_COMPARE_RE: Final = _pattern(_COMPARE_MARKERS)
_HELP_RE: Final = _pattern(word for word, pole in _EFFECT_TERMS.items() if pole == "helps")
_HARM_RE: Final = _pattern(word for word, pole in _EFFECT_TERMS.items() if pole == "harms")


def _words(text: str) -> list[str]:
    """Lowercased words with edge punctuation removed, in order."""
    return [match.group(0).strip(_TRIM) for match in _WORD.finditer(text.casefold())]


def _has(pattern: re.Pattern[str], text: str) -> bool:
    return pattern.search(text.casefold()) is not None


# ---------------------------------------------------------------------------
# The question's shape
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Shape:
    """What a question asks, and what the contrary evidence would be called.

    ``contested`` is the one flag the plan reads. ``kind`` and ``marker`` are the
    plan's own vocabulary for *why* — "verdict" because the question opens with
    a yes/no lead over an effect term, and the term it opened with. ``direction``
    is that term, ``pole`` which way it points, and ``suffix`` the words the
    contrary query adds. ``subject`` is the question's own content words: a
    claim has to share one of them to be read as supporting the finding, so a
    page's off-topic sentence with an effect word in it ("wine production fell
    1%") is not counted as evidence for the answer.
    """

    contested: bool
    kind: str = ""
    marker: str = ""
    direction: str = ""
    pole: str = ""
    suffix: str = ""
    reason: str = ""
    subject: tuple[str, ...] = ()

    def family(self) -> frozenset[str]:
        """The words a claim may use to assert this question's direction."""
        if not self.pole:
            return frozenset()
        return frozenset(word for word, side in _EFFECT_TERMS.items() if side == self.pole)


NOT_CONTESTED: Final = Shape(contested=False)


def read_shape(question: str) -> Shape:
    """Whether ``question`` has two sides, and why, in the plan's own words.

    The four contested shapes are checked in this order, and the first that
    matches names the reason:

    * a **dispute** question says so itself ("is X disputed", "the debate about
      X"), so the contrary evidence is the other side of the named argument;
    * a **verdict** question opens with a yes/no lead over an effect term
      ("does X reduce Y"), which asks whether a finding holds;
    * an **evidence** question asks what the studies say — the answer is the
      state of a literature, which is two-sided by nature;
    * a **comparison** of two answers to a verdict ("is X vs Y better for Z")
      asks which answer holds, not what two figures are.

    A question that matches none of them is not contested: a dated number, a
    filing, a document's own conclusion and a bare comparison of two figures
    each have one answer, and a contrary query for them would spend a search
    slot on noise.
    """
    words = _words(question)
    if not words:
        return NOT_CONTESTED

    dispute = _DISPUTE_RE.search(question.casefold())
    if dispute is not None:
        return _shape(question, DISPUTE, dispute.group(0), words)

    direction, pole = _effect_word(words)
    if direction and _verdict_lead(words):
        return _shape(question, VERDICT, direction, words, direction=direction, pole=pole)

    evidence = _evidence_ask(words, direction)
    if evidence:
        return _shape(question, EVIDENCE, evidence, words, direction=direction, pole=pole)

    if _has(_COMPARE_RE, question) and direction:
        return _shape(question, COMPARISON, direction, words, direction=direction, pole=pole)
    return NOT_CONTESTED


def _shape(  # noqa: PLR0913 - one argument per part of the reason
    question: str,
    kind: str,
    marker: str,
    words: Sequence[str],
    *,
    direction: str = "",
    pole: str = "",
) -> Shape:
    return Shape(
        contested=True,
        kind=kind,
        marker=marker,
        direction=direction,
        pole=pole,
        suffix=_CONTESTED_SUFFIX[kind],
        reason=_reason(kind, marker),
        subject=_subject(question),
    )


SUBJECT_MIN_CHARS: Final = 4
"""The shortest word that can carry a question's subject.

Four letters keeps "risk" and drops "use", "way" and "new": a subject word is
what a claim about the same finding would have to mention.
"""


def _subject(question: str) -> tuple[str, ...]:
    """The question's own content words, read by the shaper's tokenizer.

    The shaper already knows which words a question is about — it drops the lead,
    the politeness and the stopwords to build a query — so the subject is its own
    reading rather than a second list of words to keep in step. Effect terms are
    removed: the pole is the direction, not the subject.
    """
    words = head_words(question, count=16)
    return tuple(
        word
        for word in words
        if len(word) >= SUBJECT_MIN_CHARS and word.casefold() not in _EFFECT_TERMS
    )


def _reason(kind: str, marker: str) -> str:
    """The plan's sentence for why a question counts as contested."""
    if kind == DISPUTE:
        return f"asks about a dispute ({marker})"
    if kind == EVIDENCE:
        return f"asks what the evidence says ({marker})"
    if kind == VERDICT:
        return f"asks whether the finding holds ({marker})"
    return f"asks which of two answers holds ({marker})"


def _verdict_lead(words: Sequence[str]) -> bool:
    """True when the question opens with a yes/no lead after any politeness."""
    remaining = list(words)
    changed = True
    while changed and remaining:
        changed = False
        for phrase in _POLITE_LEAD:
            if tuple(remaining[: len(phrase)]) == phrase:
                del remaining[: len(phrase)]
                changed = True
                break
    return bool(remaining) and remaining[0] in _VERDICT_LEADS


def _effect_word(words: Sequence[str]) -> tuple[str, str]:
    """The question's own effect term and its pole, or ``("", "")``.

    ``work`` needs its verb position (see :data:`_WORK_TERMS`); every other term
    is unambiguous enough to be read anywhere in the question.
    """
    for index, word in enumerate(words):
        if word in _WORK_TERMS:
            following = words[index + 1] if index + 1 < len(words) else ""
            last = index == len(words) - 1
            if last or following in _WORK_FOLLOWERS:
                return word, "helps"
            continue
        pole = _EFFECT_TERMS.get(word)
        if pole is not None:
            return word, pole
    return "", ""


def _evidence_ask(words: Sequence[str], direction: str) -> str:
    """The evidence noun that makes this a literature question, or ``""``.

    The noun has to head the ask — "the evidence says", "studies show", "the
    evidence on X" — or the question has to carry a verdict over an effect term
    ("do the studies show X reduces Y"). A noun inside a name is not an ask.
    """
    for index, word in enumerate(words):
        if word not in _EVIDENCE_NOUNS:
            continue
        following = words[index + 1] if index + 1 < len(words) else ""
        if following in _EVIDENCE_FOLLOWERS:
            return word
        if direction and _verdict_lead(words):
            return word
    return ""


# ---------------------------------------------------------------------------
# The contrary query
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContraryPlan:
    """The query that asks for the other side, and what it cost the plan.

    ``query`` is empty when the shaper could not keep the suffix inside the
    budget: the run then has no contrary search, and the answer says that rather
    than claiming there was nothing to find. ``displaced`` is the planned query
    the contrary query replaced in the three-query plan; ``planned`` is true when
    the planner had already asked for the other side itself, so nothing was
    added or displaced.
    """

    query: str = ""
    suffix: str = ""
    dropped: bool = False
    fallback: bool = False
    displaced: str = ""
    planned: bool = False

    @property
    def added(self) -> bool:
        return bool(self.query) and not self.planned

    def apply(self, queries: Sequence[str]) -> list[str]:
        """The plan with the contrary query in it, inside the three-query cap."""
        if not self.added:
            return list(queries)
        kept = [query for query in queries if query != self.query]
        if self.displaced and kept and kept[-1] == self.displaced:
            kept = kept[:-1]
        return [*kept, self.query][:MAX_QUERIES]


def contrary_query(question: str, queries: Sequence[str], shape: Shape) -> ContraryPlan:
    """The plan's contrary query, built from the plan's own richest query.

    The text the suffix is added to is the plan's longest query (the first on a
    tie), because that is the one carrying the exposure and the outcome: for Q6
    it is "moderate alcohol consumption cardiovascular disease risk", and the
    ask becomes "moderate alcohol consumption cardiovascular disease no effect".
    A bare operand of a comparison is never chosen, since it names only one side
    of the comparison and not the thing the question asks about.

    A plan that already asks for the other side — a planned query carrying a
    question marker — is left alone: the model did the job and the record says
    so. Otherwise the contrary query takes the last slot, and the query it
    displaces is recorded.
    """
    if not shape.contested:
        return ContraryPlan()
    planned = _planned_contrary(queries)
    if planned:
        return ContraryPlan(query=planned, planned=True)
    text = _richest(queries) or _richest(shape_query(question))
    if not text:
        return ContraryPlan(dropped=True)
    pair = shape_pair(text, shape.suffix)
    if pair.adversarial:
        return _place(queries, pair.adversarial, shape.suffix)
    if shape.suffix != SUFFIX_FALLBACK:
        fallback = shape_pair(text, SUFFIX_FALLBACK)
        if fallback.adversarial:
            return _place(queries, fallback.adversarial, SUFFIX_FALLBACK, fallback=True)
    return ContraryPlan(dropped=True, suffix=shape.suffix)


def _place(
    queries: Sequence[str], query: str, suffix: str, *, fallback: bool = False
) -> ContraryPlan:
    """Put the contrary query in the plan, recording the query it displaced.

    A plan with room keeps everything and the contrary query joins it. A full
    plan gives up its last query, which is the one the planner listed last and
    the least costly to lose: the three-query cap is the measured budget of the
    search chain, and this phase does not raise it.
    """
    kept = [item for item in queries if item != query]
    displaced = ""
    if len(kept) >= MAX_QUERIES:
        displaced = kept[-1]
        kept = kept[:-1]
    return ContraryPlan(query=query, suffix=suffix, fallback=fallback, displaced=displaced)


def _planned_contrary(queries: Sequence[str]) -> str:
    """The planned query that already asks for the other side, or ``""``."""
    for query in queries:
        if _has(_NULL_RE, query) or _has(_QUALIFIER_RE, query):
            return query
    return ""


def _richest(queries: Sequence[str]) -> str:
    """The query with the most words, the first on a tie."""
    best = ""
    for query in queries:
        text = " ".join(query.split())
        if len(text.split()) > len(best.split()):
            best = text
    return best


# ---------------------------------------------------------------------------
# The evidence's side
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sides:
    """Every captured claim's side of the question, and what the search did.

    ``supports`` asserts the question's direction, ``questions`` denies or
    qualifies it, and ``unclear`` does neither (a page's trivia, a methods note).
    ``one_sided`` is the case the answer must disclose: claims on the supporting
    side and nothing that questions the finding.

    ``contrary_state`` is what the contrary search did — ``ok``, ``no_results``,
    ``search_unavailable`` or ``not_searched`` — and ``unreadable`` names the
    pages it returned that the run could not read, which is the difference
    between "the other side is not there" and "the other side would not load".
    """

    supports: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    unclear: list[str] = field(default_factory=list)
    contrary_state: str = "not_searched"
    contrary_pages: int = 0
    unreadable: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)

    @property
    def one_sided(self) -> bool:
        return not self.questions and bool(self.supports or self.unclear)

    @property
    def both_sides(self) -> bool:
        return bool(self.questions) and bool(self.supports)

    @property
    def all_question(self) -> bool:
        return bool(self.questions) and not self.supports

    @property
    def total(self) -> int:
        return len(self.supports) + len(self.questions) + len(self.unclear)

    def split(self) -> str:
        """``2 support, 0 question, 3 unclear`` — the record's one line."""
        return (
            f"{len(self.supports)} support, {len(self.questions)} question, "
            f"{len(self.unclear)} unclear"
        )


def assess_sides(
    shape: Shape,
    claims: Sequence[object],
    *,
    contrary_state: str = "not_searched",
    contrary_pages: int = 0,
    unreadable: Sequence[str] = (),
) -> Sides:
    """Sort the captured claims by side, and carry what the contrary search did.

    ``claims`` is any sequence of objects with ``claim_id``, ``text`` and
    ``quote`` — the ledger's :class:`~mas.ledger.models.Claim` in a run, a small
    stand-in in a test. The claim's text and its quote are read together: the
    text is the extractor's paraphrase and the quote is the source's own words,
    and either may carry the word that decides the side.

    A claim that questions the finding is never also counted as supporting it:
    the conservative reading is the one that keeps the answer honest, because a
    missed counter-claim would make the disclosure false and a claimed
    counter-claim that is not one would make the answer a fence-sitter.
    """
    sides = Sides(
        contrary_state=contrary_state,
        contrary_pages=contrary_pages,
        unreadable=list(unreadable),
    )
    for claim in claims:
        claim_id = str(getattr(claim, "claim_id", ""))
        text = str(getattr(claim, "text", ""))
        quote = str(getattr(claim, "quote", ""))
        stance = _stance(text, quote, shape.pole, shape.subject)
        if stance == "questions":
            sides.questions.append(claim_id)
            if len(sides.examples) < MAX_EXAMPLES:
                sides.examples.append(_example(text or quote))
        elif stance == "supports":
            sides.supports.append(claim_id)
        else:
            sides.unclear.append(claim_id)
    return sides


_FINDING_WORDS: Final = frozenset(
    {
        "effect",
        "effects",
        "association",
        "associations",
        "relationship",
        "relationships",
        "risk",
        "risks",
        "outcome",
        "outcomes",
        "mortality",
        "incidence",
        "evidence",
        "finding",
        "findings",
        "result",
        "results",
        "benefit",
        "benefits",
        "harm",
        "harms",
        "link",
        "links",
        "correlation",
    }
)
"""Words that say a claim is about a finding at all.

A claim that shares neither the question's subject nor one of these is not about
the question, whatever effect word it happens to carry: "wine production fell
1%" has an effect word and no side. This is what keeps a page's off-topic
sentences out of the split.
"""


def _about(evidence: str, subject: Sequence[str]) -> bool:
    """True when the claim mentions something the question is about."""
    words = set(_words(evidence))
    return any(word.casefold() in words for word in subject) or bool(words & _FINDING_WORDS)


def _stance(text: str, quote: str, pole: str, subject: Sequence[str]) -> Side:
    """One claim's side: is it about the question, does it counter it, what does it assert.

    A claim that is not about the question has no side. A counter phrase settles
    it: "no significant association", "a limitation of this review", "the effect
    was disputed". With no such phrase, the claim's effect words are read one
    sentence at a time, each with the pole it asserts and whether a negation
    within :data:`_NEGATION_WINDOW` tokens flips it. A question with no direction
    (:attr:`Shape.pole` empty) can only be questioned, never supported, because
    there is no pole to assert.
    """
    evidence = f"{text}\n{quote}"
    if _has(_QUALIFIER_RE, evidence):
        return "questions"
    if not _about(evidence, subject):
        return "unclear"
    if _has(_NULL_RE, evidence):
        return "questions"
    if not pole:
        return "unclear"
    return _polarity(evidence, pole)


_SENTENCE: Final = re.compile(r"[.!?;]+")


def _polarity(text: str, pole: str) -> Side:
    """What the claim's effect words assert about the question's direction.

    One sentence at a time, because "the cohort found lower risk, and the trial
    found no effect" is two claims in one string. A word of the question's own
    pole asserts the finding; a word of the other pole denies it; a negation in
    front of either flips it. Denial anywhere in the claim wins, which is the
    conservative reading: a mixed claim is not evidence for the finding alone.
    """
    opposite = "harms" if pole == "helps" else "helps"
    supports = False
    for sentence in _SENTENCE.split(text):
        tokens = _words(sentence)
        for index, word in enumerate(tokens):
            asserted = _EFFECT_TERMS.get(word)
            if asserted is None:
                continue
            if _negated(tokens, index):
                asserted = opposite if asserted == pole else pole
            if asserted == opposite:
                return "questions"
            supports = True
    return "supports" if supports else "unclear"


def _negated(tokens: Sequence[str], index: int) -> bool:
    """True when a negation stands within the window before this word."""
    start = max(0, index - _NEGATION_WINDOW)
    return any(token in _NEGATIONS for token in tokens[start:index])


def _example(text: str) -> str:
    """A claim's own words, short enough to quote inside one sentence."""
    words = " ".join(text.split()).split()
    if len(words) <= MAX_EXAMPLE_WORDS:
        return " ".join(words).rstrip(_TRIM)
    return " ".join(words[:MAX_EXAMPLE_WORDS]).rstrip(_TRIM) + " …"


class ContestedReport(BaseModel):
    """The question's shape, the contrary search, and the side split (phase 30).

    Written in two halves, because the run learns the two halves at different
    moments: the plan node fills the shape and the contrary query, and the write
    node fills the split once the claims are supported. A run that never planned
    (a build, a replay) leaves it ``None``, and a state written before this phase
    reads it as ``None`` too.
    """

    model_config = ConfigDict(extra="allow")

    shape: Shape
    contrary: ContraryPlan = Field(default_factory=ContraryPlan)
    sides: Sides | None = None

    @property
    def contested(self) -> bool:
        return self.shape.contested

    def one_sided(self) -> bool:
        """True when the answer has a supporting side and nothing against it."""
        return self.sides is not None and self.sides.one_sided

    def refused(self) -> bool:
        """True when the contrary search ran and its pages could not be read.

        This is the one case the run's status records: a step the answer needed
        (reading the other side) failed, the answer was produced anyway, and it
        says so. A question whose contrary search found nothing to read is not
        this case — the literature simply has nothing there.
        """
        sides = self.sides
        return (
            self.shape.contested
            and sides is not None
            and sides.one_sided
            and sides.contrary_pages > 0
            and bool(sides.unreadable)
        )

    def line(self) -> str:
        """The CLI's one row: the split, and whether the answer is one-sided."""
        if not self.shape.contested:
            return ""
        if self.sides is None:
            return f"contrary query: {self.contrary.query}" if self.contrary.query else ""
        text = self.sides.split()
        if self.sides.one_sided:
            text += " (one-sided)"
        return text


def disclosure(report: ContestedReport | None) -> str:
    """The one sentence an answer carries about the other side of its question.

    Empty for a question that is not contested, for one whose split is not
    known, and for a run with no claims: the sentence is a statement about the
    evidence, and with no evidence there is nothing to say. That is what keeps a
    factual answer from growing a balance line it has no use for.
    """
    if report is None or not report.shape.contested:
        return ""
    sides = report.sides
    if sides is None or not sides.total:
        return ""
    example = f'"{sides.examples[0]}"' if sides.examples else ""
    if sides.both_sides:
        sentence = (
            f"The sources disagree: {len(sides.questions)} of {sides.total} captured "
            "claims question it"
        )
        return f"{sentence}, for example {example}." if example else f"{sentence}."
    if sides.all_question:
        sentence = f"Every captured claim questions it ({len(sides.questions)} of {sides.total})"
        return f"{sentence}, for example {example}." if example else f"{sentence}."
    if sides.one_sided:
        return _one_sided(report, sides)
    return ""


def _one_sided(report: ContestedReport, sides: Sides) -> str:
    """The disclosure for an answer with one side, saying what the search did."""
    query = report.contrary.query
    asked = f' ("{query}")' if query else ""
    if not query or sides.contrary_state == NOT_SEARCHED:
        return (
            "No source questioning this was captured: the search for the contrary "
            "evidence could not be built inside the query budget."
        )
    if sides.contrary_state == "search_unavailable":
        return (
            "No source questioning this was captured: the search for the contrary "
            f"evidence{asked} was not served."
        )
    pages = sides.contrary_pages
    if pages == 0:
        return (
            "No source questioning this was captured: the search for the contrary "
            f"evidence{asked} returned no pages."
        )
    noun = "page" if pages == 1 else "pages"
    unreadable = len(sides.unreadable)
    if unreadable:
        missed = "one of them" if unreadable == 1 else f"{unreadable} of them"
        return (
            "No source questioning this was captured: the search for the contrary "
            f"evidence{asked} returned {pages} {noun}, {missed} could not be read, "
            "and none produced a claim against it."
        )
    return (
        "No source questioning this was captured: the search for the contrary "
        f"evidence{asked} returned {pages} {noun} and none produced a claim against it."
    )


NOT_SEARCHED: Final = "not_searched"
"""The contrary search never ran: no query, or a plan with no contrary slot."""


__all__ = [
    "COMPARISON",
    "DISPUTE",
    "EVIDENCE",
    "MAX_EXAMPLES",
    "MAX_EXAMPLE_WORDS",
    "NOT_SEARCHED",
    "SUFFIX_COMPARISON",
    "SUFFIX_DISPUTE",
    "SUFFIX_EVIDENCE",
    "SUFFIX_FALLBACK",
    "SUFFIX_VERDICT",
    "VERDICT",
    "Contested",
    "ContestedReport",
    "ContraryPlan",
    "Shape",
    "Side",
    "Sides",
    "assess_sides",
    "contrary_query",
    "disclosure",
    "read_shape",
]
