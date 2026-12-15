"""A scripted provider and a scripted web, so a whole run works with no gateway.

``MAS_PROVIDER=stub`` points every role at :class:`StubProvider` and swaps the
research graph's ``search`` and ``fetch`` tools for the fixture corpus below.
The runtime that executes the run is the real one: the real engine, trace,
ledger, quote guard, citation check and API. Only the two things that would
otherwise reach the network - a model and a web page - are fixed inputs.

The corpus is deliberately a *research result with a catch*: three captures,
four claims, three the sources support, and one that a source appears to state
but corrects in the same page. A run against it produces an answer that cites
three claims, one honest uncited sentence (a finding, not a degradation: every
step ran), and an evidence panel whose contradicted claim is genuinely
contradicted. That is the shape the
dashboard has to render, and no real call is spent producing it.

Two demo hooks, both local to this module:

* a question that starts with ``[fail]`` makes the scripted model refuse the
  *writing* call with an ``auth`` failure, so a *failed run* is produced by the
  real engine and not by a hand-written trace: the sources are captured, the
  claims are extracted and checked, and then the answer cannot be written;
* ``MAS_STUB__DELAY_S`` pauses before every scripted answer, so a live run can
  be watched, cancelled, or driven by a browser test.

Nothing here is imported unless stub mode is selected.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Final

from mas.contracts import utc_now
from mas.providers.types import Completion, Messages, ProviderError, ResponseSchema
from mas.settings import StubSettings
from mas.tools.fetch import FetchInput, FetchResult
from mas.tools.registry import Permissions, Registry, Tool
from mas.tools.search import SearchHit, SearchInput, SearchOutcome

STUB_PROVIDER: Final = "stub"
"""The provider name a stub-mode role chain names."""

STUB_EXTRACTOR: Final = "stub-v1"
FAIL_PREFIX: Final = "[fail]"
"""A question with this prefix makes the scripted model fail, for the failed-run state."""

CONFLICT_PREFIX: Final = "[conflict]"
"""A question with this prefix returns a corpus whose two sources disagree on one share.

The pair is the real defect this corpus exists to make observable end to end:
two sources, each quoted correctly, reporting 7.1% and 7.4% for the same share
in the same quarter.
"""

BREADTH_PREFIX: Final = "[breadth]"
"""A question with this prefix captures only the 7.1% tracker.

The wider search then has somewhere to go: its adversarial query returns the
second page, which reports 7.4% for the same quarter, and the run becomes
conflicted through retrieval rather than through a planted pair. The prefix is
local to this module, like ``[conflict]``; a real question never contains it.
"""


@dataclass(frozen=True)
class StubClaim:
    """One claim the scripted extractor proposes, with its scripted verdict."""

    text: str
    quote: str
    verdict: str = "supported"
    reason: str = ""
    evidence_quote: str | None = None


@dataclass(frozen=True)
class StubSource:
    """One captured document: what the fetch returns and what is claimed from it."""

    url: str
    title: str
    text: str
    claims: tuple[StubClaim, ...] = ()
    fingerprint: str = ""
    """A phrase that is always present in ``text``, used to recognise the document."""


_RESULTS_REASON: Final = (
    "Acme Corporation reported revenue of 4.2 billion dollars for the fiscal year "
    "2021, an increase of 12% from 3.75 billion dollars a year earlier. The cloud "
    "business grew 31% over the same period and accounted for 38% of total revenue, "
    "up from 29% in 2020. Hardware sales were flat at 1.6 billion dollars. Chief "
    "executive Mara Ellison said the shift toward subscription revenue was the main "
    "reason margins improved. Acme expects cloud revenue to keep growing through "
    "2022, though more slowly."
)

_ANALYST_NOTE: Final = (
    "Bellwether Research published a note after the results that called Acme's cloud "
    "growth broad-based across regions. The note repeats the 38% cloud share and "
    "describes the 12% revenue increase as in line with peer averages. Bellwether "
    "raised its price target and said hardware remains a drag on the margin."
)

_REVIEW: Final = (
    "Enterprise software spending rose 14% in 2021, according to the annual review. "
    "The review initially reported that Acme's revenue fell 8% in 2021, based on an "
    "early draft of the company's annual report. Correction, 4 February 2022: the "
    "draft was wrong. Acme's audited revenue rose 12% in 2021, to 4.2 billion "
    "dollars, and the review regrets the error."
)

STUB_SOURCES: Final[tuple[StubSource, ...]] = (
    StubSource(
        url="https://fixture.test/acme-2021-results",
        title="Acme Corporation: 2021 annual results",
        text=_RESULTS_REASON,
        fingerprint="Acme Corporation reported revenue",
        claims=(
            StubClaim(
                text=(
                    "Acme reported revenue of 4.2 billion dollars in fiscal 2021, "
                    "12% above the previous year."
                ),
                quote=(
                    "revenue of 4.2 billion dollars for the fiscal year 2021, an increase of 12%"
                ),
                reason="The quantity, the period and the entity all match the annual report.",
            ),
            StubClaim(
                text="Acme's cloud business grew 31% in 2021.",
                quote="The cloud business grew 31% over the same period",
                reason="The growth figure and the fiscal period match the same period.",
            ),
            StubClaim(
                text="Cloud revenue accounted for 38% of Acme's total revenue in 2021.",
                quote="accounted for 38% of total revenue",
                reason="The share, the entity and the period match; the figure is a share of revenue.",
            ),
        ),
    ),
    StubSource(
        url="https://fixture.test/acme-analyst-note",
        title="Bellwether Research: Acme cloud mix note",
        text=_ANALYST_NOTE,
        fingerprint="Bellwether Research published a note",
    ),
    StubSource(
        url="https://fixture.test/enterprise-review-2021",
        title="Enterprise software review: 2021 in numbers",
        text=_REVIEW,
        fingerprint="Enterprise software spending rose 14%",
        claims=(
            StubClaim(
                text="Acme's revenue fell 8% in 2021.",
                quote="Acme's revenue fell 8% in 2021",
                verdict="contradicted",
                reason=(
                    "The same page corrects the draft figure: audited revenue rose 12% "
                    "in 2021, so the claimed fall is contradicted by its own source."
                ),
                evidence_quote="Acme's audited revenue rose 12% in 2021, to 4.2 billion dollars",
            ),
        ),
    ),
)

CLAIM_ID_PREFIX: Final = "c_"
"""What a claim id starts with; the writer prompt lists them as ``- [c_...]``."""

CLAIM_LINE_PREFIX: Final = "- ["
"""The exact prefix of one claim line in the writer's prompt."""

STUB_QUERIES: Final[tuple[str, ...]] = (
    "acme cloud revenue 2021",
    "acme annual results 2021",
)


_BEV_TRACKER: Final = (
    "Battery electric vehicle sales accounted for 7.1% of the U.S. light-duty vehicle "
    "market in 2Q24, according to the quarterly tracker. The figure was unchanged from "
    "a year earlier, the report said."
)

_BEV_AGENCY: Final = (
    "The share of battery electric vehicle sales in the U.S. light-duty vehicle market "
    "was 7.4% in 2Q24 and 8.9% in 3Q24, the agency reported. The agency's series is "
    "quarterly and not seasonally adjusted."
)

CONFLICT_SOURCES: Final[tuple[StubSource, ...]] = (
    StubSource(
        url="https://fixture.test/bev-tracker-2q24",
        title="Quarterly EV tracker: 2Q24",
        text=_BEV_TRACKER,
        fingerprint="Battery electric vehicle sales accounted for 7.1%",
        claims=(
            StubClaim(
                text=(
                    "Battery electric vehicle sales accounted for 7.1% of the U.S. "
                    "light-duty vehicle market in 2Q24."
                ),
                quote=(
                    "Battery electric vehicle sales accounted for 7.1% of the U.S. "
                    "light-duty vehicle market in 2Q24"
                ),
                reason="The share, the denominator, the entity and the quarter all match.",
            ),
        ),
    ),
    StubSource(
        url="https://fixture.test/bev-agency-2q24",
        title="Vehicle share report: 2Q24",
        text=_BEV_AGENCY,
        fingerprint="The share of battery electric vehicle sales",
        claims=(
            StubClaim(
                text=(
                    "The share of battery electric vehicle sales in the U.S. light-duty "
                    "vehicle market was 7.4% in 2Q24."
                ),
                quote=(
                    "The share of battery electric vehicle sales in the U.S. light-duty "
                    "vehicle market was 7.4% in 2Q24"
                ),
                reason="The share, the denominator, the entity and the quarter all match.",
            ),
        ),
    ),
)

_CONFLICT_QUERY: Final = "fixture bev share 2q24"
_BREADTH_QUERY: Final = "fixture bev tracker 2q24"

_ANSWER_SHAPE: Final = (
    "Acme reported revenue of 4.2 billion dollars for fiscal 2021, 12% above the "
    "previous year.{first} Its cloud business grew 31% over the same period and "
    "accounted for 38% of total revenue.{second} The company credits the shift "
    "toward subscription revenue for the improved margins."
)
"""The scripted writer's prose. The markers are filled in from the prompt's claims.

The last sentence carries no marker on purpose: it is the uncited sentence the
dashboard counts and shows. Since phase 22 it no longer makes the run
``degraded`` — every step ran, and an uncited connective sentence is a finding,
not a failed step.
"""


def _claims_of(text: str) -> tuple[StubClaim, ...]:
    for source in (*STUB_SOURCES, *CONFLICT_SOURCES):
        if source.fingerprint and source.fingerprint in text:
            return source.claims
    return ()


def _source_for(url: str) -> StubSource | None:
    target = url.strip().rstrip("/")
    for source in (*STUB_SOURCES, *CONFLICT_SOURCES):
        if source.url.rstrip("/") == target:
            return source
    return None


def _strip_block(text: str, marker: str) -> str:
    """The contents of the last ``<<<MARKER ... MARKER>>>`` block, or ``""``."""
    opening = f"<<<{marker}\n"
    closing = f"\n{marker}>>>"
    start = text.rfind(opening)
    if start < 0:
        return ""
    start += len(opening)
    stop = text.find(closing, start)
    return text[start:stop] if stop >= 0 else text[start:]


def _plain_brief(brief: str) -> str:
    """The brief without the eval's bracket flags, collapsed to one line."""
    cleaned = re.sub(r"\[[a-z0-9-]+\]", " ", brief)
    return " ".join(cleaned.split())


def _build_plan(prompt: str) -> dict[str, Any]:
    """The scripted builder's plan, with one hook per eval case.

    The flags are local to this module, like ``[fail]``: they exist so a build
    can be driven into a defect without a second fake model. A real brief never
    contains them.
    """
    brief = _strip_block(prompt, "BUILD_BRIEF").strip()
    title = _plain_brief(brief)[:70] or "Scripted build"
    if "[empty-plan]" in brief:
        return {"title": "", "sections": []}
    sections: list[tuple[str, str]] = [
        ("Overview", "What the page covers and why a reader should care."),
        ("Details", "The specifics the brief asks for, in order."),
        ("Notes", "Caveats, limits and what the page does not settle."),
    ]
    if "[one-section]" in brief:
        sections = sections[:1]
    if "[many-sections]" in brief:
        sections = [
            (f"Part {index + 1}", "One of more sections than the cap allows.")
            for index in range(10)
        ]
    if "[stubborn]" in brief:
        sections[1] = (sections[1][0], sections[1][1] + " [stubborn]")
    payload: dict[str, Any] = {
        "title": title,
        "sections": [{"heading": heading, "brief": text} for heading, text in sections],
    }
    if "[design]" in brief:
        payload["design"] = {
            "layout": "scrollytelling",
            "theme": "dark",
            "accent": "cyan",
        }
    if "[unmet]" in brief:
        payload["unmet"] = [
            {
                "ask": "interactive 3D controls",
                "reason": "the page is CSS-only and has no JavaScript",
            }
        ]
    return payload


def _line_value(prompt: str, name: str) -> str:
    pattern = re.compile(rf"^{re.escape(name)}\s*(.*)$", re.IGNORECASE | re.MULTILINE)
    match = pattern.search(prompt)
    return match.group(1).strip() if match is not None else ""


def _build_section(prompt: str) -> str:
    """A deterministic fragment for one section, defect flags included."""
    flags = _strip_block(prompt, "BUILD_BRIEF")
    name = _line_value(prompt, "name:")
    heading = _line_value(prompt, "heading:") or name.title()
    section_brief = _line_value(prompt, "section brief:")
    body = (
        f"<p>{section_brief or 'This section states what the page can stand behind.'} "
        "It is written from the plan, in order, and checked before delivery.</p>"
    )
    extra = ""
    if name == "details":
        if "[review]" in flags or "[stubborn]" in flags:
            extra += "\n<p>[review-me] This section is a placeholder.</p>"
        if "[risk36]" in flags:
            extra += "\n<p>The template left {{ a heading }} in the page.</p>"
        if "[dup-id]" in flags:
            extra += '\n<h2 id="section-overview">Details again</h2>'
        if "[missing-anchor]" in flags:
            extra += '\n<p><a href="#nowhere">See the missing part</a></p>'
    return f"<h2>{heading}</h2>\n{body}{extra}"


def _line_of(text: str, needle: str) -> int | None:
    for index, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return index
    return None


def _enclosing_section(page: str, needle: str) -> str:
    position = page.find(needle)
    if position < 0:
        return ""
    section = ""
    for match in re.finditer(r'data-section="([^"]+)"', page):
        if match.start() > position:
            break
        section = match.group(1)
    return section


def _build_review(prompt: str) -> dict[str, Any]:
    """The scripted reviewer: a placeholder is blocking, a ghost section is not fixable."""
    page = _strip_block(prompt, "BUILD_PAGE")
    findings: list[dict[str, Any]] = []
    if "[stubborn]" in prompt:
        findings = [
            {
                "section": "details",
                "line": _line_of(page, "[review-me]"),
                "severity": "blocking",
                "issue": "The Details section is still a placeholder.",
                "suggested_fix": "Replace the placeholder with a paragraph grounded in the brief.",
            },
            {
                "section": "ghost",
                "line": None,
                "severity": "blocking",
                "issue": "The page has no closing note.",
                "suggested_fix": "Add the closing note to the Notes section.",
            },
        ]
    elif "[review-me]" in page:
        section = _enclosing_section(page, "[review-me]") or "details"
        findings = [
            {
                "section": section,
                "line": _line_of(page, "[review-me]"),
                "severity": "blocking",
                "issue": "The section is a placeholder.",
                "suggested_fix": "Replace the placeholder with a paragraph grounded in the brief.",
            }
        ]
    return {"findings": findings}


def _build_fix(prompt: str) -> str:
    """The scripted rewrite: clean for ``[review]``, still broken for ``[stubborn]``."""
    flags = _strip_block(prompt, "BUILD_BRIEF")
    name = _line_value(prompt, "Section name:") or "details"
    heading = _line_value(prompt, "Section heading:") or name.title()
    if "[stubborn]" in flags:
        return f"<h2>{heading}</h2>\n<p>[review-me] This is still a placeholder.</p>"
    return (
        f"<h2>{heading}</h2>\n<p>The section is rewritten from the reviewer's finding: "
        "the facts stay, the placeholder is gone, and the page can be checked again.</p>"
    )


def _build_replacement(prompt: str) -> str:
    """The scripted post-run rewrite of one section.

    ``[break-page]`` is the defect that proves a rebuild is checked before it
    replaces a page: the fragment is not valid HTML.
    """
    flags = _strip_block(prompt, "BUILD_BRIEF")
    heading = _line_value(prompt, "Section heading:") or "Details"
    if "[break-page]" in flags:
        return f"<h2>{heading}</h2>\n<p>An unclosed <em>tag never ends."
    return f"<h2>{heading}</h2>\n<p>This section was rewritten for the test.</p>"


class StubProvider:
    """The scripted model. Same protocol as the gateway adapters."""

    name: str = STUB_PROVIDER

    def __init__(self, model: str = "stub-scripted", *, delay_s: float = 0.0) -> None:
        self.model = model
        self.delay_s = delay_s
        self.calls = 0

    def complete(  # noqa: PLR0913 - mirrors the Provider protocol exactly
        self,
        messages: Messages,
        *,
        model: str | None = None,
        response_schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        timeout_s: float | None = None,
        role: str | None = None,
        attempt: int | None = None,
    ) -> Completion:
        del response_schema, max_tokens, temperature, timeout_s, attempt
        prompt = _prompt_text(messages)
        if role == "write" and FAIL_PREFIX in prompt:
            raise ProviderError(
                "auth",
                "the scripted provider was asked to fail (the question starts with [fail])",
            )
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        if "[slow]" in prompt:
            # One build can be made slow enough for a live-progress check
            # without slowing every other scripted test.
            time.sleep(1.2)
        self.calls += 1
        text = self._answer(role or "", prompt)
        return Completion(
            text=text,
            model=model or self.model,
            prompt_tokens=max(1, len(prompt) // 4),
            completion_tokens=max(1, len(text) // 4),
            finish_reason="stop",
        )

    def close(self) -> None:
        """Nothing to close; a scripted provider holds no socket."""

    def _answer(self, role: str, prompt: str) -> str:  # noqa: C901, PLR0911, PLR0912 - one branch per role
        if role == "classify":
            if "<<<BUILD_BRIEF" in prompt:
                if "[bad-plan]" in prompt:
                    # An answer that ignores the JSON instruction. A build must
                    # fail saying its planner's answer was not the agreed JSON,
                    # not blame an empty plan it never received.
                    return "Sure! Here is the page you asked for."
                return json.dumps(_build_plan(prompt))
            if BREADTH_PREFIX in prompt:
                return json.dumps({"queries": [_BREADTH_QUERY]})
            if CONFLICT_PREFIX in prompt:
                return json.dumps({"queries": [_CONFLICT_QUERY]})
            return json.dumps({"queries": list(STUB_QUERIES)})
        if role == "extract":
            claims = _claims_of(prompt)
            return json.dumps(
                {"claims": [{"text": claim.text, "quote": claim.quote} for claim in claims]}
            )
        if role == "validate":
            if "<<<BUILD_PAGE" in prompt:
                return json.dumps(_build_review(prompt))
            return json.dumps(self._verdict(prompt))
        if role == "computer":
            return json.dumps(_computer_decision(prompt))
        if role == "write":
            if "<<<FINDING" in prompt:
                return _build_fix(prompt)
            if "Write this section now:" in prompt:
                return _build_section(prompt)
            if "<<<SECTION_HTML" in prompt:
                return _build_replacement(prompt)
            return self._write(prompt)
        if role == "repair":
            # A repair is only requested after a quality fault, which this
            # provider never produces. Answer with the plan shape so the call
            # still returns something valid rather than looping.
            return json.dumps({"queries": list(STUB_QUERIES)})
        return json.dumps({"text": ""})

    @staticmethod
    def _verdict(prompt: str) -> dict[str, Any]:
        claim = _strip_block(prompt, "CLAIM").strip()
        quote = _strip_block(prompt, "QUOTE").strip()
        for source in (*STUB_SOURCES, *CONFLICT_SOURCES):
            for scripted in source.claims:
                if _same_text(scripted.text, claim):
                    return {
                        "verdict": scripted.verdict,
                        "reason": scripted.reason,
                        "evidence_quote": scripted.evidence_quote or quote or scripted.quote,
                    }
        return {
            "verdict": "insufficient_evidence",
            "reason": "The scripted validator has no reading for a claim outside its corpus.",
            "evidence_quote": None,
        }

    @staticmethod
    def _write(prompt: str) -> str:
        if CONFLICT_PREFIX in prompt:
            return _write_conflict(prompt)
        if BREADTH_PREFIX in prompt:
            # A widened run usually finds the second side; when it does not, the
            # ordinary writer is still the honest fallback.
            presented = _write_conflict(prompt)
            if presented:
                return presented
        claims: list[tuple[str, str]] = []
        for line in prompt.splitlines():
            if not line.startswith("- ["):
                continue
            closing = line.find("]")
            if closing <= len(CLAIM_LINE_PREFIX):
                continue
            claim_id = line[len(CLAIM_LINE_PREFIX) : closing].strip()
            text = line[closing + 1 :].strip()
            if claim_id.startswith("c_"):
                claims.append((claim_id, text))
        by_phrase = {
            "revenue": _pick(claims, "revenue of 4.2"),
            "cloud": _pick(claims, "cloud business grew 31"),
            "share": _pick(claims, "38% of"),
        }
        if not (by_phrase["revenue"] and by_phrase["cloud"] and by_phrase["share"]):
            usable = [claim_id for claim_id, _ in claims[:3]]
            if not usable:
                return ""
            markers = "".join(f" [{claim_id}]" for claim_id in usable)
            return f"The captured sources support these claims.{markers}"
        return _ANSWER_SHAPE.format(
            first=f" [{by_phrase['revenue']}]",
            second=f" [{by_phrase['cloud']}][{by_phrase['share']}]",
        )


def _write_conflict(prompt: str) -> str:
    """The scripted writer presents both sides of the planted disagreement."""
    claims: list[tuple[str, str]] = []
    for line in prompt.splitlines():
        if not line.startswith("- ["):
            continue
        closing = line.find("]")
        if closing <= len(CLAIM_LINE_PREFIX):
            continue
        claim_id = line[len(CLAIM_LINE_PREFIX) : closing].strip()
        if claim_id.startswith("c_"):
            claims.append((claim_id, line[closing + 1 :].strip()))
    low = _pick(claims, "7.1%")
    high = _pick(claims, "7.4%")
    if not (low and high):
        return ""
    return (
        "Battery electric vehicle sales accounted for 7.1% of the U.S. light-duty "
        f"vehicle market in 2Q24 in one source [{low}], while a second source put the "
        f"same share at 7.4% for the same quarter [{high}]. The two figures disagree "
        "and neither is presented as the correct one."
    )


def _pick(claims: list[tuple[str, str]], needle: str) -> str:
    for claim_id, text in claims:
        if needle in text:
            return claim_id
    return ""


def _same_text(left: str, right: str) -> bool:
    return " ".join(left.split()).casefold() == " ".join(right.split()).casefold()


SECOND_OBSERVATION: Final = 2
_CONTROL_LINE: Final = re.compile(
    r"^- (?P<name>.+?)(?: \([^()]*\))? at \((?P<x>[0-9.]+), (?P<y>[0-9.]+)\)$"
)


def _computer_decision(prompt: str) -> dict[str, Any]:
    """A three-observation scripted desktop task, for the demo and the dashboard.

    It names controls that the fake backend reports, so the decision passes the
    same target/element validation a real model's answer does. Observation 1
    clicks Save; observation 2 clicks, types and presses Enter; observation 3
    says done.
    """
    match = re.search(r"observation (?P<number>[0-9]+)", prompt)
    number = int(match.group("number")) if match is not None else 1
    controls = {
        found.group("name").strip(): (float(found.group("x")), float(found.group("y")))
        for found in _CONTROL_LINE.finditer(prompt)
    }
    save = controls.get("Save button", (0.82, 0.12))
    search = controls.get("Search field", (0.35, 0.08))
    if number == 1:
        return {
            "done": False,
            "summary": "Click Save to store the draft",
            "elements": [{"name": "Save button", "x": save[0], "y": save[1]}],
            "actions": [{"action": "click", "target": "Save button"}],
        }
    if number == SECOND_OBSERVATION:
        return {
            "done": False,
            "summary": "Find the report and open it",
            "elements": [{"name": "Search field", "x": search[0], "y": search[1]}],
            "actions": [
                {"action": "click", "target": "Search field"},
                {"action": "type", "target": "Search field", "text": "quarterly report"},
                {"action": "key", "key": "enter"},
            ],
        }
    return {
        "done": True,
        "summary": "The draft is saved and the report is open",
        "elements": [],
        "actions": [],
    }


def _prompt_text(messages: Messages) -> str:
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# The scripted web
# ---------------------------------------------------------------------------


def stub_search(
    query: str,
    *,
    max_results: int = 6,
    timeout_s: float = 10.0,
) -> SearchOutcome:
    """Answer a search with the fixture sources, whatever was asked."""
    del timeout_s
    started = time.perf_counter()
    corpus = _corpus_for(query)
    hits = tuple(
        SearchHit(
            title=source.title,
            url=source.url,
            snippet=source.text[:180],
        )
        for source in corpus[:max_results]
    )
    return SearchOutcome(
        query=query,
        provider=STUB_PROVIDER,
        results=hits,
        latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
    )


def _corpus_for(query: str) -> tuple[StubSource, ...]:
    """The scripted web's routing: the planted pair, the tracker, or the default.

    A breadth run must be able to reach a page the initial gather did not: the
    adversarial query returns the second side of the share, while the base query
    keeps returning the page already captured (which is deduplicated, not
    fetched twice). The default corpus has no BEV page, so an ordinary Acme run
    never sees one.
    """
    low = query.casefold()
    if "different figure" in low and (
        "battery" in low or "electric vehicle" in low or "bev" in low
    ):
        return CONFLICT_SOURCES[1:]
    if _CONFLICT_QUERY in low:
        return CONFLICT_SOURCES
    if "battery" in low or "electric vehicle" in low or "bev" in low:
        return CONFLICT_SOURCES[:1]
    return STUB_SOURCES


def stub_fetch(
    url: str,
    *,
    max_bytes: int = 5_000_000,
    timeout_s: float = 20.0,
    allow_private: bool = False,
) -> FetchResult:
    """Return the fixture document for a known URL, or an honest 404."""
    del max_bytes, timeout_s, allow_private
    source = _source_for(url)
    text = source.text if source is not None else ""
    body = text.encode("utf-8")
    return FetchResult(
        url=url,
        final_url=url,
        status=200 if source is not None else 404,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=hashlib.sha256(body).hexdigest(),
        text=text,
        text_chars=len(text),
        extractor_version=STUB_EXTRACTOR,
        extractor_ok=source is not None,
        warnings=() if source is not None else ("the scripted web does not know this url",),
        title=source.title if source is not None else "",
    )


def stub_registry(*, permissions: Permissions | None = None) -> Registry:
    """The offline ``search`` and ``fetch`` tools, with the real input models."""
    registry = Registry(permissions=permissions)
    registry.register(
        Tool(
            name="search",
            fn=stub_search,
            description="Search the scripted web (stub mode).",
            input_model=SearchInput,
            effect="external",
            timeout_s=10.0,
        )
    )
    registry.register(
        Tool(
            name="fetch",
            fn=stub_fetch,
            description="Fetch a page from the scripted web (stub mode).",
            input_model=FetchInput,
            effect="external",
            timeout_s=10.0,
        )
    )
    return registry


def stub_provider(settings: StubSettings) -> StubProvider:
    """The provider a stub-mode role chain resolves to."""
    return StubProvider(settings.model, delay_s=settings.delay_s)


__all__ = [
    "BREADTH_PREFIX",
    "FAIL_PREFIX",
    "STUB_EXTRACTOR",
    "STUB_PROVIDER",
    "STUB_QUERIES",
    "STUB_SOURCES",
    "StubClaim",
    "StubProvider",
    "StubSource",
    "stub_fetch",
    "stub_provider",
    "stub_registry",
    "stub_search",
]
