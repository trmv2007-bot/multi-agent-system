"""Cross-claim consistency: find claims that disagree, and never decide who is right.

A verdict says one source supports one claim. It says nothing about whether two
supported claims can both be true, and the failure this module exists for is the
answer that cites ``7.1%`` from one source and ``7.4%`` from another as if they
agreed. Both verdicts were correct; the answer was still incoherent.

The division of labour is the one this codebase uses everywhere: a small,
deterministic parser reads each supported claim into a signature, code decides
whether two signatures describe the same quantity, and a model is asked exactly
one question only when the numbers could legitimately measure different things.
The model labels the pair; it never chooses a value.

**Silence beats a false conflict.** A claim whose signature is incomplete (no
subject, no metric, no period, no unit) never joins a group, and two claims in
different unit classes or different periods are never compared. A missed
conflict is a gap; a fabricated one asks the writer to present a disagreement
that does not exist.

The parser knows a small set of shapes on purpose: percentages, percentage
points, currency with a magnitude word, counts, and years, quarters, months,
dates and the common relative phrases. Industry forms such as ``2Q24`` and
``Q2 2024`` and prose such as ``the second quarter of 2024`` normalise to the
same period. Anything it does not recognise is left unsigned.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.ledger.models import (
    CONFLICT_TOLERANCE,
    AmbiguityLabel,
    AmbiguityVerdict,
    Claim,
    ConflictKind,
    ConflictRecord,
    ConflictValue,
    QualitativeLabel,
    QualitativeVerdict,
)
from mas.ledger.verify import QuoteTooShortError, find_quote

RELATIVE_TOLERANCE: Final = CONFLICT_TOLERANCE

_YEAR_MIN: Final = 1900
_YEAR_MAX: Final = 2099
_TWO_DIGIT_YEAR: Final = 2
_MIN_GROUP: Final = 2
_MIN_STEM_WORD: Final = 3
_MIN_IES_WORD: Final = 4
"""How far two normalised values may differ before they are a disagreement.

One percent relative: enough to absorb rounding (``4.20`` against ``4.2``) and
not enough to hide the difference between ``7.1%`` and ``7.4%`` (about 4.1%
relative when measured against the larger value).
"""

MAX_AMBIGUITY_CALLS: Final = 4
"""How many ``same_quantity``/``different_measure`` calls one run may make.

Unbounded calls would make a pathological run pay for a model round trip per
group. Past the cap the group is treated as the same quantity with the reason
recorded, which is the conservative outcome: the writer has to present it.
"""

Unit = Literal["percent", "ppoint", "currency", "count"]

_CURRENCY_MARKS: Final[dict[str, str]] = {
    "$": "usd",
    "us$": "usd",
    "usd": "usd",
    "dollar": "usd",
    "dollars": "usd",
    "€": "eur",
    "eur": "eur",
    "euro": "eur",
    "euros": "eur",
    "£": "gbp",
    "gbp": "gbp",
    "pound": "gbp",
    "pounds": "gbp",
    "sterling": "gbp",
}

_SCALES: Final[dict[str, int]] = {
    "": 1,
    "hundred": 100,
    "thousand": 1_000,
    "k": 1_000,
    "million": 1_000_000,
    "mn": 1_000_000,
    "m": 1_000_000,
    "billion": 1_000_000_000,
    "bn": 1_000_000_000,
    "b": 1_000_000_000,
    "trillion": 1_000_000_000_000,
    "tn": 1_000_000_000_000,
}

_NUMBER: Final = r"\d[\d,]*(?:\.\d+)?"

_PERCENT_RE: Final = re.compile(
    rf"(?<![\w.])(?P<num>{_NUMBER})\s*(?:%|percent\b|per\s+cent\b)", re.IGNORECASE
)
_PPOINT_RE: Final = re.compile(
    rf"(?<![\w.])(?P<num>{_NUMBER})\s*(?:percentage\s+points?|pp\b)", re.IGNORECASE
)
_CURRENCY_RE: Final = re.compile(
    rf"(?<![\w.])"
    rf"(?:(?P<sym>us\$|\$|€|£)\s*(?P<snum>{_NUMBER})(?:\s*(?P<smag>thousand|million|billion|trillion|bn|mn|tn|k)\b)?"
    rf"|(?P<cnum>{_NUMBER})\s*(?P<cmag>thousand|million|billion|trillion|bn|mn|tn)?\s*"
    rf"(?P<ccode>dollars?|usd|euros?|eur|pounds?|gbp|sterling))",
    re.IGNORECASE,
)
_COUNT_RE: Final = re.compile(
    rf"(?<![\w.])(?P<num>{_NUMBER})"
    rf"(?:\s*(?P<mag>thousand|million|billion|trillion|bn|mn|tn|k)\b)?\s+"
    rf"(?P<noun>[a-z][a-z-]*)(?P<plural>s)?\b",
    re.IGNORECASE,
)

_QUARTER_WORD: Final[dict[str, int]] = {
    "first": 1,
    "1st": 1,
    "second": 2,
    "2nd": 2,
    "third": 3,
    "3rd": 3,
    "fourth": 4,
    "4th": 4,
}
_MONTHS: Final = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_MONTH_ALTERNATION: Final = "|".join(_MONTHS)
_YEAR: Final = r"(?:19|20)\d{2}"

_ISO_DATE_RE: Final = re.compile(rf"\b({_YEAR})-(\d{{2}})-(\d{{2}})\b")
_QUARTER_YEAR_RE: Final = re.compile(
    rf"\bQ([1-4])\s*[,\-]?\s*({_YEAR})\b|\b({_YEAR})\s*Q([1-4])\b", re.IGNORECASE
)
_INDUSTRY_QUARTER_RE: Final = re.compile(rf"(?<![\w.])([1-4])Q({_YEAR}|\d{{2}})\b", re.IGNORECASE)
_SPELLED_QUARTER_RE: Final = re.compile(
    r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter(?:\s+of)?"
    r"(?:\s+(" + _YEAR + r"))?\b",
    re.IGNORECASE,
)
_BARE_QUARTER_RE: Final = re.compile(r"(?<![\w.])([1-4])Q\b|(?<![\w.])Q([1-4])\b")
_MONTH_YEAR_RE: Final = re.compile(
    rf"\b({_MONTH_ALTERNATION})\s+({_YEAR})\b|\b({_YEAR})\s+({_MONTH_ALTERNATION})\b",
    re.IGNORECASE,
)
_YEAR_RE: Final = re.compile(rf"(?<![\d])({_YEAR})(?![\d])")
_RELATIVE_RE: Final = re.compile(
    r"\b(this|last|next)\s+(year|quarter|month)\b|\b(today|yesterday)\b|"
    r"\b(year[- ]to[- ]date|ytd)\b",
    re.IGNORECASE,
)

_METRIC_LEXICON: Final[dict[str, str]] = {
    "revenue": "revenue",
    "turnover": "revenue",
    "sales": "sales",
    "profit": "profit",
    "profits": "profit",
    "earnings": "earnings",
    "income": "income",
    "margin": "margin",
    "price": "price",
    "prices": "price",
    "cost": "cost",
    "costs": "cost",
    "spending": "spending",
    "budget": "budget",
    "share": "share",
    "growth": "growth",
    "jobs": "jobs",
    "employment": "employment",
    "unemployment": "unemployment",
    "production": "production",
    "capacity": "capacity",
    "exports": "exports",
    "imports": "imports",
    "population": "population",
    "users": "users",
    "customers": "customers",
    "employees": "employees",
    "workers": "workers",
    "vehicles": "vehicles",
    "deliveries": "deliveries",
    "registrations": "registrations",
    "units": "units",
    "investment": "investment",
    "funding": "funding",
    "valuation": "valuation",
    "tax": "tax",
    "wages": "wages",
    "inflation": "inflation",
    "rate": "rate",
    "output": "output",
    "consumption": "consumption",
    "demand": "demand",
    "supply": "supply",
    "inventory": "inventory",
    "debt": "debt",
    "assets": "assets",
}

_CHANGE_VERBS: Final = (
    "grew",
    "grow",
    "rose",
    "rise",
    "increased",
    "increase",
    "climbed",
    "climb",
    "gained",
    "gain",
    "fell",
    "fall",
    "dropped",
    "drop",
    "declined",
    "decline",
    "decreased",
    "decrease",
    "slipped",
    "slip",
    "shrank",
    "shrink",
    "doubled",
    "tripled",
)

_DOWN_VERBS: Final = (
    "fell",
    "fall",
    "fell",
    "dropped",
    "drop",
    "declined",
    "decline",
    "decreased",
    "decrease",
    "slipped",
    "slip",
    "shrank",
    "shrink",
    "down",
    "lower",
)

_UP_VERBS: Final = (
    "grew",
    "grow",
    "rose",
    "rise",
    "increased",
    "increase",
    "climbed",
    "climb",
    "gained",
    "gain",
    "up",
    "higher",
    "doubled",
    "tripled",
)

_ATTRIBUTION_VERBS: Final = (
    "accounted for",
    "accounts for",
    "account for",
    "represented",
    "represents",
    "represent",
    "made up",
    "makes up",
    "make up",
    "stood at",
    "stands at",
    "came in at",
    "comes in at",
    "totalled",
    "totaled",
    "reached",
    "reaches",
    "was",
    "were",
    "is",
    "are",
    "of",
    "at",
    "for",
    "with",
    "to",
    "by",
    "from",
    "reported",
    "reports",
    "said",
    "says",
    "had",
    "has",
    "have",
    "posted",
    "generated",
    "recorded",
    "record",
    "sees",
    "saw",
    "expects",
    "expected",
)

_CLAUSE_BOUNDARIES: Final = (";", ":", " \u2014 ", " \u2013 ")

_SENTENCE_END_RE: Final = re.compile(r"\.\s+(?=[A-Z])")
_ABBREVIATIONS: Final = (
    ("U.S.A.", "USA"),
    ("U.S.", "US"),
    ("U.K.", "UK"),
    ("E.U.", "EU"),
)

_SCOPE_WORDS: Final = frozenset(
    {
        "market",
        "markets",
        "sales",
        "revenue",
        "revenues",
        "volume",
        "volumes",
        "units",
        "shipments",
        "registrations",
        "deliveries",
        "total",
        "overall",
    }
)

_MEASURE_WORDS: Final[tuple[str, ...]] = (
    "share",
    "percentage",
    "percent",
    "proportion",
    "portion",
    "fraction",
    "ratio",
    "rate",
    "level",
    "figure",
    "number",
    "count",
    "total",
    "amount",
    "value",
)
"""The words that name a measure instead of naming what is measured.

Two claims about one quantity often differ only in whether the sentence spells
the measure out: ``battery electric vehicle of us light duty vehicle`` and
``battery electric vehicle share of us light duty vehicle`` describe the same
share of the same market, and the live 7.1%/7.4% pair failed to group on exactly
that word. The table is the whole vocabulary; :func:`_strip_measure_words` is
the whole rule for where a word may go.
"""

_MEASURE_PHRASE_RE: Final = re.compile(
    r"\b(?:share|percentage|percent|proportion|portion|fraction|ratio)\s+of\b",
    re.IGNORECASE,
)
"""``X share of Y``: the words after ``of`` are the denominator, not the subject."""

_MIN_SUBJECT_WORDS: Final = 2
"""A bare name is not a subject with its measure word removed (``market share``)."""

_PRONOUNS: Final = frozenset({"it", "they", "this", "that", "these", "those"})

_QUANTIFIER_WORDS: Final = (
    "about",
    "approximately",
    "nearly",
    "around",
    "some",
    "over",
    "more than",
    "up to",
    "at least",
    "roughly",
)

_SUBJECT_SYNONYMS: Final[tuple[tuple[str, str], ...]] = (
    ("battery electric vehicle", "battery electric vehicle"),
    ("bev", "battery electric vehicle"),
    ("plug in hybrid electric vehicle", "plug in hybrid electric vehicle"),
    ("phev", "plug in hybrid electric vehicle"),
    ("hybrid electric vehicle", "hybrid electric vehicle"),
    ("hev", "hybrid electric vehicle"),
    ("electric vehicle", "electric vehicle"),
    ("light duty vehicle", "light duty vehicle"),
    ("ldv", "light duty vehicle"),
    ("united states of america", "us"),
    ("united state", "us"),
    ("united states", "us"),
    ("usa", "us"),
    ("u s a", "us"),
    ("u s", "us"),
    ("us", "us"),
)
"""Surface forms that name one subject, matched after singularisation.

``united state`` is the singular form: the words are singularised before this
table is consulted, so a table entry in the plural would never match
``United States``.
"""

_STOP_WORDS: Final = frozenset({"the", "a", "an", "its", "their", "this", "that", "these", "those"})

_REPORTING_WORDS: Final = frozenset(
    {
        "reported",
        "reports",
        "said",
        "says",
        "posted",
        "recorded",
        "generated",
        "announced",
        "announces",
        "expects",
        "expected",
        "had",
        "has",
        "have",
    }
)

_PARENTHETICAL_RE: Final = re.compile(r"\([^)]*\)")
_BRACKETED_RE: Final = re.compile(r"\[[^\]]*\]")
_FOOTNOTE_RE: Final = re.compile(
    r"^\s*(?:\[\d{1,3}\]|\(\d{1,3}\)|[\u00b9\u00b2\u00b3\u2070-\u2079])+"
)
"""A footnote marker a page puts between a number and the words after it."""
_WORD_RE: Final = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def _without_footnote(text: str) -> str:
    return _FOOTNOTE_RE.sub("", text)


class Signature(BaseModel):
    """What one claim says, reduced to what two claims can be compared on.

    ``subject`` is the normalised noun phrase (for a share, ``numerator of
    denominator``); ``subject_label`` keeps the words the writer saw, for a
    reader who needs to know what was actually compared.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_id: str = ""
    subject: str = Field(min_length=1)
    subject_label: str = ""
    metric: str = Field(min_length=1)
    unit: Unit
    currency: str = ""
    value: float
    scale: int = 1
    magnitude: str = ""
    period: str = Field(min_length=1)
    period_label: str = ""
    scope: tuple[str, ...] = ()

    @property
    def normalised_value(self) -> float:
        return self.value * self.scale

    @property
    def unit_key(self) -> str:
        return f"currency:{self.currency}" if self.unit == "currency" else self.unit

    @property
    def group_key(self) -> tuple[str, str, str, str]:
        return (self.subject, self.metric, self.period, self.unit_key)

    @property
    def group_id(self) -> str:
        digest = hashlib.sha256("|".join(self.group_key).encode("utf-8")).hexdigest()
        return f"g_{digest[:16]}"

    def display(self) -> str:
        """The value as a person reads it, not as a float."""
        number = f"{self.value:,.2f}".rstrip("0").rstrip(".")
        if self.unit == "percent":
            return f"{number}%"
        if self.unit == "ppoint":
            return f"{number} percentage points"
        if self.unit == "currency":
            code = {"usd": "$", "eur": "€", "gbp": "£"}.get(self.currency, f"{self.currency} ")
            return f"{code}{number}{(' ' + self.magnitude) if self.magnitude else ''}"
        return f"{number}{(' ' + self.magnitude) if self.magnitude else ''}"


LabelFn = Callable[[Sequence[Signature], "ClaimIndex"], AmbiguityVerdict]
"""Label a scope-different group: same quantity, or a different measure.

Receives the signatures in the group and the claims behind them, so a caller
can build the prompt from the claim text and its source. It must not be used to
pick a winner, and the returns are limited to the two labels.
"""

ClaimIndex = dict[str, Claim]


@dataclass(frozen=True)
class _Group:
    key: tuple[str, str, str, str]
    members: tuple[Signature, ...]

    @property
    def group_id(self) -> str:
        digest = hashlib.sha256("|".join(self.key).encode("utf-8")).hexdigest()
        return f"g_{digest[:16]}"

    @property
    def scopes(self) -> set[str]:
        return set().union(*(set(member.scope) for member in self.members))


class _Value:
    """One number found in a claim, before it becomes a signature."""

    def __init__(  # noqa: PLR0913 - one field per property of a number
        self,
        *,
        start: int,
        end: int,
        value: float,
        unit: Unit,
        currency: str = "",
        scale: int = 1,
        magnitude: str = "",
        noun: str = "",
    ) -> None:
        self.start = start
        self.end = end
        self.value = value
        self.unit = unit
        self.currency = currency
        self.scale = scale
        self.magnitude = magnitude
        self.noun = noun


def parse_signature(text: str, *, claim_id: str = "") -> Signature | None:
    """Read one claim into a signature, or return ``None`` when it is incomplete.

    ``None`` is the honest answer for a sentence with no number, no period, no
    subject or no unit. Two ``None`` claims are never compared, which is what
    keeps this module quiet about claims it cannot read.
    """
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    cleaned = _normalise_abbreviations(cleaned)
    value = _first_value(cleaned)
    if value is None:
        return None
    period = _nearest_period(cleaned, value.start, value.end)
    if period is None:
        return None
    metric = _metric_of(cleaned, value)
    if metric == "change" and _direction(cleaned[: value.start]) < 0:
        value.value = -abs(value.value)
    subject = _subject_of(cleaned, value, metric)
    if subject is None:
        return None
    label, canonical, scope = subject
    return Signature(
        claim_id=claim_id,
        subject=canonical,
        subject_label=label,
        metric=metric,
        unit=value.unit,
        currency=value.currency,
        value=value.value,
        scale=value.scale,
        magnitude=value.magnitude,
        period=period[0],
        period_label=period[1],
        scope=tuple(sorted(scope)),
    )


def signatures_of(claims: Iterable[Claim]) -> list[Signature]:
    """Every claim that can be read, in the order it was given."""
    found: list[Signature] = []
    for claim in claims:
        signature = parse_signature(claim.text, claim_id=claim.claim_id)
        if signature is not None:
            found.append(signature)
    return found


def group_signatures(signatures: Sequence[Signature]) -> list[_Group]:
    """Signatures with the same normalised key, in first-seen order."""
    order: list[tuple[str, str, str, str]] = []
    members: dict[tuple[str, str, str, str], list[Signature]] = {}
    for signature in signatures:
        key = signature.group_key
        if key not in members:
            members[key] = []
            order.append(key)
        members[key].append(signature)
    return [_Group(key=key, members=tuple(members[key])) for key in order if len(members[key]) > 1]


def detect_conflicts(
    claims: Sequence[Claim],
    *,
    label: LabelFn | None = None,
    tolerance: float = RELATIVE_TOLERANCE,
    max_calls: int = MAX_AMBIGUITY_CALLS,
) -> list[ConflictRecord]:
    """Every group of supported claims whose values cannot all be true.

    ``label`` is only consulted for a group whose members describe their
    measure with different scope words. A group that agrees on scope and
    disagrees on value is a conflict with no model call at all.
    """
    index = {claim.claim_id: claim for claim in claims}
    records: list[ConflictRecord] = []
    calls = 0
    for group in group_signatures(signatures_of(claims)):
        clusters = _value_clusters(group.members, tolerance)
        if len(clusters) < _MIN_GROUP:
            continue
        scopes = [set(member.scope) for member in group.members]
        cross_measure = len({frozenset(scope) for scope in scopes}) > 1
        verdict: AmbiguityVerdict | None = None
        if cross_measure:
            if label is not None and calls < max_calls:
                calls += 1
                verdict = _call_label(label, group, index)
            else:
                reason = (
                    "the ambiguity budget for this run was spent; treated as the same quantity"
                    if label is not None
                    else "no ambiguity check was configured; treated as the same quantity"
                )
                verdict = AmbiguityVerdict(
                    label="same_quantity", reason=reason, method="fallback"
                )
            if verdict.label == "different_measure":
                continue
        records.append(
            _record(
                group,
                index,
                kind="cross_measure" if cross_measure else "value_mismatch",
                tolerance=tolerance,
                ambiguity=verdict,
            )
        )
    return records


def _call_label(
    label: LabelFn, group: _Group, index: ClaimIndex
) -> AmbiguityVerdict:
    try:
        verdict = label(group.members, index)
    except Exception as exc:  # a failed label is a fallback, not a crash
        return AmbiguityVerdict(
            label="same_quantity",
            reason=f"the ambiguity call failed ({type(exc).__name__}: {exc}); "
            "treated as the same quantity",
            method="fallback",
        )
    return verdict


def _record(
    group: _Group,
    index: ClaimIndex,
    *,
    kind: ConflictKind,
    tolerance: float,
    ambiguity: AmbiguityVerdict | None,
) -> ConflictRecord:
    values: list[ConflictValue] = []
    for member in group.members:
        claim = index.get(member.claim_id)
        values.append(
            ConflictValue(
                claim_id=member.claim_id,
                source_id=claim.source_id if claim is not None else "",
                value=member.normalised_value,
                display=member.display(),
                text=claim.text if claim is not None else "",
                quote=claim.quote if claim is not None else "",
            )
        )
    first = group.members[0]
    return ConflictRecord(
        group_id=group.group_id,
        kind=kind,
        subject=first.subject,
        subject_label=first.subject_label,
        metric=first.metric,
        period=first.period,
        period_label=first.period_label,
        unit=first.unit_key,
        values=values,
        relative_difference=_max_relative_difference([item.value for item in values]),
        tolerance=tolerance,
        ambiguity=ambiguity,
    )


def _value_clusters(
    members: Sequence[Signature], tolerance: float
) -> list[list[Signature]]:
    """Group values that agree within ``tolerance``; two or more clusters disagree."""
    clusters: list[list[Signature]] = []
    for member in members:
        placed = False
        for cluster in clusters:
            if _relative_difference(member.normalised_value, cluster[0].normalised_value) <= tolerance:
                cluster.append(member)
                placed = True
                break
        if not placed:
            clusters.append([member])
    return clusters


def _relative_difference(left: float, right: float) -> float:
    scale = max(abs(left), abs(right))
    if scale == 0:
        return 0.0
    return abs(left - right) / scale


def _max_relative_difference(values: Sequence[float]) -> float:
    return max(
        (_relative_difference(left, right) for i, left in enumerate(values) for right in values[i + 1 :]),
        default=0.0,
    )


def _first_value(text: str) -> _Value | None:
    candidates: list[_Value] = []
    for match in _PPOINT_RE.finditer(text):
        candidates.append(
            _Value(
                start=match.start(),
                end=match.end(),
                value=_to_float(match.group("num")),
                unit="ppoint",
            )
        )
    for match in _PERCENT_RE.finditer(text):
        candidates.append(
            _Value(
                start=match.start(),
                end=match.end(),
                value=_to_float(match.group("num")),
                unit="percent",
            )
        )
    for match in _CURRENCY_RE.finditer(text):
        number = match.group("snum") or match.group("cnum") or ""
        if not number:
            continue
        symbol = (match.group("sym") or match.group("ccode") or "").strip().lower()
        code = _CURRENCY_MARKS.get(symbol, "usd")
        magnitude = (match.group("smag") or match.group("cmag") or "").strip().lower()
        candidates.append(
            _Value(
                start=match.start(),
                end=match.end(),
                value=_to_float(number),
                unit="currency",
                currency=code,
                scale=_SCALES.get(magnitude, 1),
                magnitude=magnitude,
            )
        )
    for match in _COUNT_RE.finditer(text):
        noun = (match.group("noun") or "").lower()
        if noun in _MONTHS or noun in {"q", "quarter", "year", "percent", "percentage"}:
            continue
        if not match.group("plural") and noun not in {"people", "data", "staff"}:
            continue
        magnitude = (match.group("mag") or "").lower()
        number = _to_float(match.group("num"))
        if not magnitude and _YEAR_MIN <= number <= _YEAR_MAX and "." not in match.group("num"):
            continue
        candidates.append(
            _Value(
                start=match.start(),
                end=match.end(),
                value=number,
                unit="count",
                scale=_SCALES.get(magnitude, 1),
                magnitude=magnitude,
                noun=noun,
            )
        )
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item.start, -item.end))
    return _drop_overlaps(candidates)[0]


def _drop_overlaps(candidates: Sequence[_Value]) -> list[_Value]:
    kept: list[_Value] = []
    for candidate in candidates:
        if any(
            candidate.start < other.end and other.start < candidate.end
            and not (candidate.start == other.start and candidate.end == other.end)
            for other in kept
        ):
            continue
        kept.append(candidate)
    return kept


def _to_float(raw: str) -> float:
    try:
        return float(raw.replace(",", ""))
    except ValueError:  # pragma: no cover - the regex only admits numbers
        return 0.0


def _nearest_period(text: str, start: int, end: int) -> tuple[str, str] | None:
    found = _period_candidates(text)
    if not found:
        return None
    anchor = (start + end) / 2

    def distance(span: tuple[int, int, str, str]) -> float:
        period_start, period_end, _key, _label = span
        if period_end <= start:
            return start - period_end
        if period_start >= end:
            return period_start - end
        return 0.0

    del anchor
    return min(found, key=lambda span: (distance(span), span[0]))[2:]


def _period_candidates(  # noqa: C901, PLR0912 - one branch per period form
    text: str,
) -> list[tuple[int, int, str, str]]:
    spans: list[tuple[int, int, str, str]] = []

    def add(start: int, end: int, key: str, label: str) -> None:
        if any(start < other_end and other_start < end for other_start, other_end, _k, _l in spans):
            return
        spans.append((start, end, key, label))

    for match in _ISO_DATE_RE.finditer(text):
        year, month, day = match.group(1), match.group(2), match.group(3)
        add(match.start(), match.end(), f"d:{year}-{month}-{day}", match.group(0))
    for match in _INDUSTRY_QUARTER_RE.finditer(text):
        quarter = int(match.group(1))
        year = match.group(2)
        year = f"20{year}" if len(year) == _TWO_DIGIT_YEAR else year
        add(match.start(), match.end(), f"q{quarter}:{year}", match.group(0))
    for match in _QUARTER_YEAR_RE.finditer(text):
        if match.group(1) and match.group(2):
            add(match.start(), match.end(), f"q{int(match.group(1))}:{match.group(2)}", match.group(0))
        elif match.group(3) and match.group(4):
            add(match.start(), match.end(), f"q{int(match.group(4))}:{match.group(3)}", match.group(0))
    for match in _SPELLED_QUARTER_RE.finditer(text):
        quarter = _QUARTER_WORD[match.group(1).lower()]
        year = match.group(2) or ""
        key = f"q{quarter}:{year}" if year else f"q{quarter}:?"
        add(match.start(), match.end(), key, match.group(0))
    for match in _BARE_QUARTER_RE.finditer(text):
        number = match.group(1) or match.group(2)
        add(match.start(), match.end(), f"q{int(number)}:?", match.group(0))
    for match in _MONTH_YEAR_RE.finditer(text):
        if match.group(1) and match.group(2):
            month = _MONTHS.index(match.group(1).lower()) + 1
            add(match.start(), match.end(), f"m:{match.group(2)}-{month:02d}", match.group(0))
        elif match.group(3) and match.group(4):
            month = _MONTHS.index(match.group(4).lower()) + 1
            add(match.start(), match.end(), f"m:{match.group(3)}-{month:02d}", match.group(0))
    for match in _RELATIVE_RE.finditer(text):
        raw = match.group(0).lower()
        if raw in {"today", "yesterday"}:
            key = f"rel:{raw}"
        elif raw in {"ytd"} or raw.startswith("year"):
            key = "rel:ytd"
        else:
            key = f"rel:{match.group(1).lower()}_{match.group(2).lower()}"
        add(match.start(), match.end(), key, match.group(0))
    for match in _YEAR_RE.finditer(text):
        add(match.start(), match.end(), match.group(1), match.group(1))
    return spans


def _metric_of(text: str, value: _Value) -> str:  # noqa: C901, PLR0911
    before = text[: value.start].lower()
    after = _without_footnote(text[value.end :].lower())
    attribution = _ends_with_any(before.strip(), _ATTRIBUTION_VERBS)
    clause = _clause_head(text[: value.start]).lower()
    share_prefix = re.search(r"\b(?:share|proportion|percentage)\s+of\b", clause) is not None
    if value.unit == "percent":
        if attribution in {
            "accounted for",
            "accounts for",
            "account for",
            "represented",
            "represents",
            "represent",
            "made up",
            "makes up",
            "make up",
        }:
            return "share"
        if after.lstrip().startswith("of ") or after.lstrip() == "of":
            return "share"
        if share_prefix and (attribution == "from" or attribution in {"was", "were", "is", "are"}):
            return "share"
        if attribution == "from" and _has_range(after):
            return "share"
        if _ends_with_any(before.strip(), _CHANGE_VERBS):
            return "change"
    if value.unit == "count" and value.noun:
        return f"count:{value.noun[:-1] if value.noun.endswith('s') else value.noun}"
    metric = _lexicon_metric(before, after)
    if metric:
        return metric
    if value.unit == "currency":
        return "amount"
    if value.unit == "percent":
        return "percent"
    if value.unit == "ppoint":
        return "change"
    return "count"


def _direction(before: str) -> int:
    """The sign a change verb gives the number: ``fell 8%`` is ``-8``."""
    lowered = before.lower().rstrip()
    negative = _ends_with_any(lowered, _DOWN_VERBS)
    positive = _ends_with_any(lowered, _UP_VERBS)
    if negative and not positive:
        return -1
    return 1


def _has_range(after: str) -> bool:
    """``grew from 7.4% ... to 8.9%`` is a range of levels, not a rate."""
    window = after[:120]
    return re.search(r"\bto\s+(?:about\s+)?[$\u20ac\u00a3]?\d", window, re.IGNORECASE) is not None


def _lexicon_metric(before: str, after: str) -> str:
    tail = before[-80:]
    head = after[:60]
    for word in reversed(_WORD_RE.findall(tail)):
        if word in _METRIC_LEXICON:
            return _METRIC_LEXICON[word]
    for word in _WORD_RE.findall(head):
        if word in _METRIC_LEXICON:
            return _METRIC_LEXICON[word]
    return ""


def _subject_of(
    text: str, value: _Value, metric: str
) -> tuple[str, str, set[str]] | None:
    before = text[: value.start]
    after = text[value.end :]
    if metric == "share":
        denominator = _denominator(after)
        numerator = _numerator(before, denominator)
        if not denominator:
            prefix_numerator, prefix_denominator = _share_prefix(before)
            if prefix_denominator:
                numerator, denominator = prefix_numerator, prefix_denominator
        if numerator and denominator:
            label = f"{numerator} of {denominator}"
        else:
            label = numerator or denominator
        if not label:
            return None
        canonical = _canonical_pair(numerator, denominator)
        if not canonical:
            return None
        return label, canonical, _scope_of(label)
    label = _attribution_subject(before)
    if not label:
        return None
    canonical = _canonical_subject(label)
    if not canonical or all(word in _PRONOUNS for word in canonical.split()):
        return None
    return label, canonical, _scope_of(label)


def _share_prefix(before: str) -> tuple[str, str]:
    """``the share of <numerator> in <denominator> grew from`` -> the two phrases.

    A clause that names the numerator before the measure word
    (``battery electric vehicle share of the U.S. LDV market``) keeps it; only
    an article before the word leaves the numerator empty, because the words
    after ``share of`` are then the whole subject.
    """
    clause = _strip_trailing_verbs(_clause_head(before))
    match = re.search(
        r"\b(?:share|proportion|percentage)\s+of\s+(.+)", clause, re.IGNORECASE
    )
    if match is None:
        return "", ""
    head = clause[: match.start()].strip(" ,.;:()\"")
    if not _has_content(head):
        head = ""
    tail = match.group(1).strip(" ,.;:()\"")
    split = re.search(r"\s+in\s+the\s+", tail, re.IGNORECASE) or re.search(
        r"\s+in\s+", tail, re.IGNORECASE
    )
    if split is None:
        return head, tail
    numerator = tail[: split.start()].strip(" ,.;:()\"")
    denominator = tail[split.end() :].strip(" ,.;:()\"")
    if not numerator or not denominator:
        return head, tail
    if head:
        return f"{head} {numerator}", denominator
    return numerator, denominator


def _denominator(after: str) -> str:
    stripped = _without_footnote(after).lstrip()
    of_match = re.match(r"of\s+(.+)", stripped, re.IGNORECASE)
    if of_match is None:
        return ""
    phrase = _trim_at_boundary(of_match.group(1))
    return phrase.strip(" ,.;:()\"")


def _trim_at_boundary(text: str) -> str:
    lowered = text.lower()
    cut = len(text)
    sentence = _SENTENCE_END_RE.search(lowered)
    if sentence is not None and sentence.start() > 0:
        cut = min(cut, sentence.start())
    for boundary in (
        ", ",
        ";",
        " in ",
        " during ",
        " for ",
        " from ",
        " to ",
        " by ",
        " after ",
        " before ",
        " and ",
    ):
        position = lowered.find(boundary)
        if 0 < position < cut:
            cut = position
    return text[:cut].strip()


def _numerator(before: str, denominator: str) -> str:
    clause = _strip_trailing_verbs(_clause_head(before))
    lowered = clause.lower().strip()
    for prefix in (
        "the share of ",
        "share of ",
        "the proportion of ",
        "proportion of ",
        "the percentage of ",
        "percentage of ",
    ):
        if lowered.startswith(prefix):
            clause = clause[len(prefix) :]
            lowered = clause.lower().strip()
            break
    if denominator:
        clause = _cut_measure_phrase(clause)
        lowered = clause.lower().strip()
        marker = f" in {denominator}".lower()
        position = lowered.find(marker)
        if position > 0:
            clause = clause[:position]
    return clause.strip(" ,.;:()\"")


def _cut_measure_phrase(clause: str) -> str:
    """``battery electric vehicle share of the U.S. LDV market`` -> the vehicle.

    Only reached when the denominator was already read from the words after the
    number. The words after ``share of`` are then the denominator a second time,
    and the numerator is what sits before the measure word. A clause whose only
    words before it are articles keeps the phrase: there is nothing to name.
    """
    match = _MEASURE_PHRASE_RE.search(clause)
    if match is None:
        return clause
    head = clause[: match.start()].strip(" ,.;:()\"")
    if not _has_content(head):
        return clause
    return head


def _has_content(phrase: str) -> bool:
    """Whether a phrase names anything, or is only articles and reporting verbs."""
    return any(
        word not in _STOP_WORDS and word not in _REPORTING_WORDS
        for word in _WORD_RE.findall(phrase.lower())
    )


def _attribution_subject(before: str) -> str:
    clause = _strip_trailing_verbs(_clause_head(before))
    return clause.strip(" ,.;:()\"")


def _clause_head(text: str) -> str:
    """The clause the value sits in, without cutting a list at its commas.

    ``Combined sales of hybrid vehicles, plug-in hybrids and BEVs increased
    from`` is one noun phrase; splitting at the last comma would leave
    ``and BEVs`` and silently turn a combined figure into a BEV-only one.
    """
    lowered = text.lower()
    cut = 0
    for boundary in _CLAUSE_BOUNDARIES:
        position = lowered.rfind(boundary)
        if position >= 0:
            cut = max(cut, position + len(boundary))
    sentence = _SENTENCE_END_RE.search(lowered)
    if sentence is not None:
        cut = max(cut, sentence.end())
    head = text[cut:]
    period_prefix = re.match(
        r"\s*(?:in|during|for|by|through|over|across)\s+[^,]{1,60},\s*", head, re.IGNORECASE
    )
    if period_prefix is not None:
        head = head[period_prefix.end() :]
    return head.strip()


def _strip_trailing_verbs(text: str) -> str:
    result = text.strip().rstrip(" ,.;:")
    changed = True
    while changed:
        changed = False
        lowered = result.lower()
        for phrase in sorted(
            _QUANTIFIER_WORDS + _ATTRIBUTION_VERBS + _CHANGE_VERBS, key=len, reverse=True
        ):
            if lowered.endswith(" " + phrase):
                result = result[: -(len(phrase) + 1)].strip().rstrip(" ,.;:")
                changed = True
                break
            if lowered == phrase:
                return ""
    for lead in ("and ", "while ", "but ", "that ", "which ", "with "):
        if result.lower().startswith(lead):
            result = result[len(lead) :]
    return result.strip()


def _ends_with_any(text: str, phrases: Sequence[str]) -> str:
    lowered = text.lower().rstrip()
    for phrase in sorted(phrases, key=len, reverse=True):
        if lowered.endswith(" " + phrase) or lowered == phrase:
            return phrase
    return ""


def _canonical_pair(numerator: str, denominator: str) -> str:
    left = _canonical_subject(numerator, drop_scope=True)
    right = _canonical_subject(denominator, drop_scope=True)
    if left and right:
        return f"{left} of {right}"
    return left or right


def _normalise_abbreviations(text: str) -> str:
    for surface, replacement in _ABBREVIATIONS:
        text = text.replace(surface, replacement)
    return text


def _canonical_subject(label: str, *, drop_scope: bool = False) -> str:
    text = _PARENTHETICAL_RE.sub(" ", label.lower())
    text = _BRACKETED_RE.sub(" ", text)
    text = re.sub(r"['\u2019]s\b", "", text)
    text = text.replace("u.s.a.", " us ").replace("u.s.", " us ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    words = [
        word
        for word in text.split()
        if word and word not in _STOP_WORDS and word not in _REPORTING_WORDS
    ]
    singular = [_singular(word) for word in words]
    joined = " ".join(singular)
    for surface, canonical in _SUBJECT_SYNONYMS:
        joined = re.sub(rf"\b{re.escape(surface)}s?\b", canonical, joined)
    tokens = _strip_measure_words(joined.split())
    if drop_scope:
        tokens = [word for word in tokens if word not in _SCOPE_SINGULAR]
    return " ".join(tokens)


def _strip_measure_words(tokens: Sequence[str]) -> list[str]:
    """Drop a measure word that names the measure rather than the subject.

    ``battery electric vehicle share of us light duty vehicle`` becomes
    ``battery electric vehicle of us light duty vehicle``: the phrase already
    names the numerator and the denominator, so the word between them is noise.
    ``share of revenue from cloud`` loses its leading ``of`` with the word.

    A word that is the whole subject stays: dropping it from ``market share``
    or ``Cloudflare share`` would leave a bare noun, and a company's stock is
    not the company. The floor is two words, and a ``<measure> of <complement>``
    phrase is exempt because its complement is the subject.
    """
    kept = [word for word in tokens if word not in _MEASURE_WORDS]
    if len(kept) == len(tokens):
        return list(tokens)
    phrase = any(
        tokens[index] in _MEASURE_WORDS and tokens[index + 1] == "of"
        for index in range(len(tokens) - 1)
    )
    while kept and kept[0] == "of":
        kept.pop(0)
    if not kept or (len(kept) < _MIN_SUBJECT_WORDS and not phrase):
        return list(tokens)
    return kept


def _singular(word: str) -> str:
    if len(word) <= _MIN_STEM_WORD or not word.endswith("s") or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies") and len(word) > _MIN_IES_WORD:
        return word[:-3] + "y"
    if word.endswith(("ches", "shes", "xes", "zes", "ses")):
        return word[:-2]
    return word[:-1]


_SCOPE_SINGULAR: Final = frozenset(_singular(word) for word in _SCOPE_WORDS)


def _scope_of(label: str) -> set[str]:
    words = [word for word in _WORD_RE.findall(label.lower())]
    return {_singular(word) for word in words if _singular(word) in _SCOPE_SINGULAR}


# ---------------------------------------------------------------------------
# Qualitative contradictions: pairs with no comparable number
# ---------------------------------------------------------------------------

MIN_PAIR_OVERLAP: Final = 0.6
"""Overlap coefficient a pair needs when the claims share no signature subject.

Three of the smaller claim's five content words, or two of three, must be
shared. The floor is tested from both sides: ``Acme hired 400 engineers in
Berlin`` against ``Acme opened an office in Berlin`` shares two of four words,
scores 0.5, and is not paired — the same entity in the same city is not the same
subject. ``Nvidia chief executive Jensen Huang has resigned`` against ``Jensen
Huang remains Nvidia's chief executive`` shares six of seven and is.
"""

MIN_SHARED_WORDS: Final = 2
"""One shared word is a topic, not a subject; two is the tested floor."""

_MIN_TOKEN_LEN: Final = 2
_PLURAL_MIN_LEN: Final = 4
_ING_MIN_LEN: Final = 5
_MONTHS_PER_YEAR: Final = 12
_QUARTERS_PER_YEAR: Final = 4
_MONTHS_PER_QUARTER: Final = 3
_YEAR_KEY_LEN: Final = 4

MAX_PAIRS: Final = 24
"""Candidate pairs one run may send to the judgment call.

A cap is the honest way to keep one call bounded: past it the pairs are counted
and reported as leftovers, never silently dropped.
"""

MIN_JUDGEMENT_BUDGET_S: Final = 30.0
"""Remaining run budget below which the pair judgment is skipped.

A call that would race the run deadline is not a check; it is a coin flip on
whether the run fails at the finish line. The skip is recorded with its reason.
"""

_CONTENT_STOP_WORDS: Final = _STOP_WORDS | _REPORTING_WORDS | frozenset(
    {
        "about",
        "after",
        "against",
        "all",
        "also",
        "among",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "because",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "done",
        "during",
        "each",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "he",
        "her",
        "here",
        "him",
        "his",
        "how",
        "however",
        "in",
        "into",
        "is",
        "it",
        "its",
        "may",
        "might",
        "more",
        "most",
        "must",
        "no",
        "not",
        "now",
        "of",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "own",
        "same",
        "she",
        "should",
        "since",
        "so",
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
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
    }
)


@dataclass(frozen=True)
class Pair:
    """Two supported claims from different sources that might contradict.

    A pair is a *candidate*, not a finding: it says the two claims are about
    the same thing, and that only a judgment can say whether they can both be
    true. ``score`` is 1.0 when both claims carry the same parsed subject, and
    the content-word overlap coefficient when they do not.
    """

    claim_a: Claim
    claim_b: Claim
    score: float
    shared: tuple[str, ...]
    subject: str
    subject_label: str
    period: str = ""
    period_label: str = ""

    @property
    def claim_ids(self) -> tuple[str, str]:
        return (self.claim_a.claim_id, self.claim_b.claim_id)

    @property
    def _digest(self) -> str:
        joined = "|".join(sorted(self.claim_ids))
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]

    @property
    def pair_id(self) -> str:
        return f"p_{self._digest}"

    @property
    def group_id(self) -> str:
        return f"q_{self._digest}"


class PairList(list[Pair]):
    """The capped pairs, in judgment order, plus how many qualified past the cap."""

    def __init__(self, pairs: Iterable[Pair], *, leftover: int = 0) -> None:
        super().__init__(pairs)
        self.leftover = leftover


class PairJudgement(BaseModel):
    """One model answer about one pair, before code checks its quotes.

    Lenient on purpose: an extra field in a model's JSON should not throw away
    every verdict in the call. The stored record is
    :class:`~mas.ledger.models.QualitativeVerdict`, which is strict.
    """

    model_config = ConfigDict(extra="ignore")

    pair_id: str = ""
    verdict: QualitativeLabel = "unrelated"
    reason: str = ""
    quote_a: str = ""
    quote_b: str = ""
    model: str = ""


class JudgementPayload(BaseModel):
    """The JSON the pair judgment returns."""

    model_config = ConfigDict(extra="ignore")

    verdicts: list[PairJudgement] = Field(default_factory=list)


JudgeFn = Callable[[Sequence[Pair], ClaimIndex], Sequence[PairJudgement]]
"""Answer every candidate pair. Raises when the call or its JSON failed."""


class QualitativeReport(BaseModel):
    """What the qualitative pass did, kept whether or not it found anything.

    ``status`` is the honest word for the pass: ``judged`` means the one call
    answered; ``judgement_failed`` and ``skipped: budget`` mean it did not, and
    the run is exactly as it was before the pass. ``leftovers`` counts the
    pairs that qualified past the cap, so a run never hides what it did not ask.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["judged", "judgement_failed", "skipped: budget", "no candidates"]
    reason: str = ""
    candidates: int = Field(default=0, ge=0)
    judged: int = Field(default=0, ge=0)
    leftovers: int = Field(default=0, ge=0)
    contradictions: int = Field(default=0, ge=0)
    judgements: list[QualitativeVerdict] = Field(default_factory=list)


@dataclass(frozen=True)
class QualitativeResult:
    """The pass's report and the conflicts it justified, in pair order."""

    report: QualitativeReport
    conflicts: tuple[ConflictRecord, ...] = ()


@dataclass(frozen=True)
class _Prepared:
    claim: Claim
    signature: Signature | None
    tokens: tuple[str, ...]
    periods: tuple[str, ...]


def candidate_pairs(claims: Sequence[Claim], *, max_pairs: int = MAX_PAIRS) -> PairList:
    """Pairs of supported claims from different sources that might contradict.

    Two claims are paired when they share a normalised subject and a compatible
    period. When both carry a phase-9 signature the subject is that signature's
    noun phrase, which is exact; otherwise the pair needs a content-word overlap
    of at least :data:`MIN_PAIR_OVERLAP` and :data:`MIN_SHARED_WORDS` words.

    Three exclusions keep the one judgment call honest:

    * the same source on both sides (a source contradicting itself is a
      different problem, and this module does not claim to catch it);
    * two signatures the numeric detector already groups (``same group_id``);
    * a pair whose words are identical once numbers are removed — that
      difference is a number, and phase 9 owns numbers.

    Order is by score, descending, with a stable tie-break on the claim ids, so
    the same input yields the same order twice. The list is capped at
    ``max_pairs``; ``leftover`` says how many qualified past the cap.
    """
    prepared = [_prepare(claim) for claim in claims]
    found: list[Pair] = []
    for index, left in enumerate(prepared):
        for right in prepared[index + 1 :]:
            pair = _candidate(left, right)
            if pair is not None:
                found.append(pair)
    found.sort(key=lambda pair: (-pair.score, *sorted(pair.claim_ids)))
    cap = max(0, max_pairs)
    return PairList(found[:cap], leftover=max(0, len(found) - cap))


def detect_qualitative(  # noqa: PLR0913 - the pass's inputs are deliberately explicit
    claims: Sequence[Claim],
    *,
    judge: JudgeFn | None,
    snapshots: Mapping[str, str],
    max_pairs: int = MAX_PAIRS,
    remaining_s: float | None = None,
    min_budget_s: float = MIN_JUDGEMENT_BUDGET_S,
) -> QualitativeResult:
    """Ask one judgment about the candidate pairs, and keep only quotable finds.

    ``snapshots`` maps claim id to the captured text that claim came from. Every
    ``contradicts`` verdict is re-checked in code: each quote must be found by
    :func:`~mas.ledger.verify.find_quote` in its own claim's snapshot at a real
    offset. One unlocatable quote downgrades the verdict to ``unrelated`` with
    ``method="guard:quote_not_found"`` — the same rule that stops a validator
    from asserting support it cannot point at.

    A failed call, bad JSON or a missing judge records ``judgement_failed`` and
    returns no conflicts: the pass never invents a contradiction. A remaining
    budget below ``min_budget_s`` skips the call, and says so.
    """
    pairs = candidate_pairs(claims, max_pairs=max_pairs)
    if not pairs:
        return QualitativeResult(report=QualitativeReport(status="no candidates"))
    if remaining_s is not None and remaining_s < min_budget_s:
        return QualitativeResult(
            report=QualitativeReport(
                status="skipped: budget",
                reason=(
                    f"the run had {remaining_s:.0f}s left, below the {min_budget_s:.0f}s "
                    "floor for one pair judgment; no call was made"
                ),
                candidates=len(pairs),
                leftovers=pairs.leftover,
            )
        )
    if judge is None:
        return QualitativeResult(
            report=QualitativeReport(
                status="judgement_failed",
                reason="no pair judgment was configured; the pairs were not judged",
                candidates=len(pairs),
                leftovers=pairs.leftover,
            )
        )
    index = {claim.claim_id: claim for claim in claims}
    try:
        raw = list(judge(pairs, index))
    except Exception as exc:  # a failed call is a recorded miss, not a crash
        return QualitativeResult(
            report=QualitativeReport(
                status="judgement_failed",
                reason=f"the pair judgment failed ({type(exc).__name__}: {exc})",
                candidates=len(pairs),
                leftovers=pairs.leftover,
            )
        )
    answered = _match_verdicts(pairs, raw)
    verdicts: list[QualitativeVerdict] = []
    conflicts: list[ConflictRecord] = []
    for pair in pairs:
        verdict = _settle_verdict(pair, answered.get(pair.pair_id), snapshots)
        verdicts.append(verdict)
        if verdict.label == "contradicts":
            conflicts.append(_qualitative_record(pair, verdict))
    return QualitativeResult(
        report=QualitativeReport(
            status="judged",
            judged=len(answered),
            contradictions=len(conflicts),
            judgements=verdicts,
            candidates=len(pairs),
            leftovers=pairs.leftover,
        ),
        conflicts=tuple(conflicts),
    )


def _prepare(claim: Claim) -> _Prepared:
    signature = parse_signature(claim.text, claim_id=claim.claim_id)
    periods: tuple[str, ...]
    if signature is not None:
        periods = (signature.period,)
    else:
        periods = tuple(dict.fromkeys(key for _s, _e, key, _l in _period_candidates(claim.text)))
    return _Prepared(
        claim=claim,
        signature=signature,
        tokens=tuple(_content_tokens(claim.text)),
        periods=periods,
    )


def _candidate(  # noqa: PLR0911 - one early exit per exclusion
    left: _Prepared, right: _Prepared
) -> Pair | None:
    if left.claim.source_id == right.claim.source_id:
        return None
    if left.signature is not None and right.signature is not None:
        if left.signature.group_id == right.signature.group_id:
            return None
        if left.signature.subject != right.signature.subject:
            return None
        if not _periods_compatible(left.periods, right.periods):
            return None
        return Pair(
            claim_a=left.claim,
            claim_b=right.claim,
            score=1.0,
            shared=(left.signature.subject,),
            subject=left.signature.subject,
            subject_label=left.signature.subject_label or left.signature.subject,
            period=left.signature.period,
            period_label=left.signature.period_label,
        )
    a_tokens = set(left.tokens)
    b_tokens = set(right.tokens)
    shared = a_tokens & b_tokens
    if len(shared) < MIN_SHARED_WORDS:
        return None
    score = len(shared) / min(len(a_tokens), len(b_tokens))
    if score < MIN_PAIR_OVERLAP:
        return None
    if sorted(left.tokens) == sorted(right.tokens):
        return None
    if not _periods_compatible(left.periods, right.periods):
        return None
    ordered = tuple(dict.fromkeys(word for word in left.tokens if word in shared))
    subject = " ".join(ordered)
    period = left.periods[0] if left.periods else (right.periods[0] if right.periods else "")
    return Pair(
        claim_a=left.claim,
        claim_b=right.claim,
        score=score,
        shared=ordered,
        subject=subject,
        subject_label=subject,
        period=period,
    )


def _content_tokens(text: str) -> list[str]:
    tokens: list[str] = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if word.isdigit() or word in _CONTENT_STOP_WORDS:
            continue
        stem = _simple_stem(word)
        if len(stem) >= _MIN_TOKEN_LEN:
            tokens.append(stem)
    return tokens


def _simple_stem(word: str) -> str:
    if len(word) >= _PLURAL_MIN_LEN and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) >= _PLURAL_MIN_LEN and word.endswith(("ches", "shes", "xes", "zes", "ses")):
        return word[:-2]
    if len(word) >= _MIN_STEM_WORD and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    if len(word) >= _ING_MIN_LEN and word.endswith("ing"):
        return word[:-3]
    if len(word) >= _PLURAL_MIN_LEN and word.endswith("ed"):
        return word[:-2]
    return word


def _periods_compatible(left: Sequence[str], right: Sequence[str]) -> bool:
    if not left and not right:
        return True
    if not left or not right:
        return False
    return any(_period_overlaps(a, b) for a in left for b in right)


def _period_overlaps(left: str, right: str) -> bool:
    if left == right:
        return True
    left_window = _period_window(left)
    right_window = _period_window(right)
    if left_window is not None and right_window is not None:
        return left_window[0] <= right_window[1] and right_window[0] <= left_window[1]
    if left.startswith("q") and right.startswith("q"):
        return left[1:].split(":", maxsplit=1)[0] == right[1:].split(":", maxsplit=1)[0]
    return False


def _period_window(key: str) -> tuple[int, int] | None:  # noqa: PLR0911 - period shapes
    if len(key) == _YEAR_KEY_LEN and key.isdigit():
        return (date(int(key), 1, 1).toordinal(), date(int(key), 12, 31).toordinal())
    if key.startswith("q"):
        quarter, _sep, year = key[1:].partition(":")
        if not (quarter.isdigit() and year.isdigit() and 1 <= int(quarter) <= _QUARTERS_PER_YEAR):
            return None
        month_number = (int(quarter) - 1) * _MONTHS_PER_QUARTER + 1
        start = date(int(year), month_number, 1)
        return (start.toordinal(), _month_end(int(year), month_number).toordinal())
    if key.startswith("m:"):
        year_text, _sep, month_text = key[2:].partition("-")
        if not (
            year_text.isdigit()
            and month_text.isdigit()
            and 1 <= int(month_text) <= _MONTHS_PER_YEAR
        ):
            return None
        start = date(int(year_text), int(month_text), 1)
        return (start.toordinal(), _month_end(int(year_text), int(month_text)).toordinal())
    if key.startswith("d:"):
        try:
            day = date.fromisoformat(key[2:])
        except ValueError:
            return None
        return (day.toordinal(), day.toordinal())
    return None


def _month_end(year: int, month: int) -> date:
    if month == _MONTHS_PER_YEAR:
        return date(year, _MONTHS_PER_YEAR, 31)
    return date(year, month + 1, 1) - timedelta(days=1)


def _match_verdicts(
    pairs: Sequence[Pair], raw: Sequence[PairJudgement]
) -> dict[str, PairJudgement]:
    """Bind verdicts to pairs by id, falling back to position for an empty id."""
    by_id = {pair.pair_id: pair for pair in pairs}
    remaining = list(pairs)
    answered: dict[str, PairJudgement] = {}
    for item in raw:
        if not isinstance(item, PairJudgement):
            continue
        pair = by_id.get(item.pair_id) if item.pair_id else None
        if pair is None:
            if item.pair_id or not remaining:
                continue
            pair = remaining[0]
        if pair.pair_id in answered or pair not in remaining:
            continue
        answered[pair.pair_id] = item
        remaining.remove(pair)
    return answered


def _settle_verdict(
    pair: Pair, item: PairJudgement | None, snapshots: Mapping[str, str]
) -> QualitativeVerdict:
    if item is None:
        return QualitativeVerdict(
            pair_id=pair.pair_id,
            label="unrelated",
            reason="the pair judgment returned no verdict for this pair",
            method="guard:invalid_output",
        )
    reason = item.reason.strip() or "the pair judgment gave no reason"
    if item.verdict != "contradicts":
        return QualitativeVerdict(
            pair_id=pair.pair_id,
            label=item.verdict,
            reason=reason,
            method="model",
            model=item.model,
        )
    first = _locate(snapshots.get(pair.claim_a.claim_id, ""), item.quote_a)
    second = _locate(snapshots.get(pair.claim_b.claim_id, ""), item.quote_b)
    if first is None or second is None:
        return QualitativeVerdict(
            pair_id=pair.pair_id,
            label="unrelated",
            reason=f"{reason} (guard: both quotes were not found in their own snapshots)",
            quote_a=item.quote_a,
            quote_b=item.quote_b,
            method="guard:quote_not_found",
            model=item.model,
        )
    return QualitativeVerdict(
        pair_id=pair.pair_id,
        label="contradicts",
        reason=reason,
        quote_a=first[0],
        quote_b=second[0],
        offset_a=first[1],
        offset_b=second[1],
        method="model",
        model=item.model,
    )


def _locate(snapshot_text: str, quote: str) -> tuple[str, int] | None:
    if not snapshot_text or not quote.strip():
        return None
    try:
        match = find_quote(snapshot_text, quote)
    except QuoteTooShortError:
        return None
    if match is None:
        return None
    return match.text, match.offset


def _qualitative_record(pair: Pair, verdict: QualitativeVerdict) -> ConflictRecord:
    values = [
        ConflictValue(
            claim_id=claim.claim_id,
            source_id=claim.source_id,
            value=0.0,
            display=quote,
            text=claim.text,
            quote=claim.quote,
        )
        for claim, quote in (
            (pair.claim_a, verdict.quote_a),
            (pair.claim_b, verdict.quote_b),
        )
    ]
    return ConflictRecord(
        group_id=pair.group_id,
        kind="qualitative_contradiction",
        subject=pair.subject,
        subject_label=pair.subject_label,
        metric="",
        period=pair.period,
        period_label=pair.period_label,
        unit="",
        values=values,
        judgement=verdict,
    )

__all__ = [
    "MAX_AMBIGUITY_CALLS",
    "MAX_PAIRS",
    "MIN_JUDGEMENT_BUDGET_S",
    "MIN_PAIR_OVERLAP",
    "MIN_SHARED_WORDS",
    "RELATIVE_TOLERANCE",
    "AmbiguityLabel",
    "AmbiguityVerdict",
    "ConflictKind",
    "ConflictRecord",
    "ConflictValue",
    "JudgeFn",
    "JudgementPayload",
    "LabelFn",
    "Pair",
    "PairJudgement",
    "PairList",
    "QualitativeReport",
    "QualitativeResult",
    "Signature",
    "candidate_pairs",
    "detect_conflicts",
    "detect_qualitative",
    "group_signatures",
    "parse_signature",
    "signatures_of",
]
