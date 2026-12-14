"""One answer, as one file: what a reader who was not there can check.

The export is a single HTML document built from two records the run already
owns: its state (the question, the answer, the sources it captured, the
disclosures it recorded) and its ledger (every claim, its quote and every
verdict version). Nothing else is read — not a trace, not the capture index, not
the snapshot store, not another run's files — so the file can only contain what
belongs to this answer.

What that buys, and what it does not:

* **It stands alone.** The answer keeps its ``[c_...]`` markers, numbered by
  first appearance; each number opens the claim it rests on, and that card
  carries the claim's text, the exact quote captured from the source, the
  verdict and its reason, and the source's title, URL, capture date and sha256.
  A reader can check each sentence against the words in the file.
* **It is inert.** One inline stylesheet, no script, no font, no image, no
  link: a ``Content-Security-Policy`` meta of ``default-src 'none'`` would
  block any request the file could make, and there is none to make. Every
  dynamic value is escaped in its own HTML context.
* **It is not proof of the capture.** The quoted text is the ledger's record of
  what the run read; the sha256 identifies the captured object, but the object
  itself is not embedded here. The document says so, because a hash in a
  stranger's file is an identifier, not a check.

The fields are an allowlist, not a dump of the run: a title, a question, the
answer, the cited claims, their sources, and the disclosures. There is no path,
no host name, and no credential anywhere in this module's output, and adding a
field is a deliberate edit here rather than a side effect of a serialiser.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

from mas.agents.writer import MARKER_PATTERN
from mas.contracts import utc_now
from mas.ledger.models import Claim, ClaimRecord, VerdictVersion
from mas.ledger.store import LedgerStore
from mas.runtime.contested import disclosure
from mas.runtime.engine import RunStore
from mas.runtime.state import TERMINAL_STATUSES, RunState, SourceRef, status_line

MARKER_RE: Final = re.compile(MARKER_PATTERN)

VERDICT_GLOSSARY: Final[tuple[tuple[str, str], ...]] = (
    ("supported", "the validator found the claim's assertion in the quoted text"),
    ("contradicted", "the validator found text that says the opposite"),
    ("insufficient_evidence", "the quote did not establish the claim, or a guard refused it"),
    ("ambiguous", "the quoted text does not settle the claim either way"),
    ("unvalidated", "no verdict was recorded, so the claim was not judged"),
)

DISCLOSURE_WORDS: Final[dict[str, str]] = {
    "supported": "supported",
    "contradicted": "contradicted",
    "insufficient_evidence": "insufficient evidence",
    "ambiguous": "ambiguous",
}


class ExportError(Exception):
    """An answer that cannot be exported, in the one sentence a person reads."""


@dataclass(frozen=True)
class ExportDocument:
    """One finished file: its bytes, its size and the name it should be saved as."""

    run_id: str
    title: str
    filename: str
    html: str

    @property
    def size_bytes(self) -> int:
        return len(self.html.encode("utf-8"))


@dataclass
class _Citation:
    """One claim as the document shows it: number, record and its source."""

    number: int
    record: ClaimRecord
    source: SourceRef | None
    numbers_of_source: list[int] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Reading one run
# ---------------------------------------------------------------------------


def document_for(
    store: RunStore,
    ledger: LedgerStore,
    run_id: str,
    *,
    title: str = "",
    generated_at: str | None = None,
) -> ExportDocument:
    """Build the export for one run from its own state and ledger.

    The saved title is the default document name; an explicit ``title`` wins.
    A run that is still writing is refused here, in one sentence, because an
    answer exported mid-run is a guess at what the answer will be.
    """
    state = store.load_state(run_id)
    if state.status not in TERMINAL_STATUSES:
        raise ExportError(
            f"run {run_id} is still {state.status}; an answer can be exported once it is finished"
        )
    saved = store.saved_row(run_id)
    named = title.strip() or (saved.title if saved else "")
    body = build_export(state, ledger.records(), title=named, generated_at=generated_at)
    return ExportDocument(
        run_id=run_id,
        title=named,
        filename=f"answer-{run_id}.html",
        html=body,
    )


def write_export(path: str | Path, document: ExportDocument) -> int:
    """Write the file as UTF-8 and return how many bytes it holds."""
    payload = document.html.encode("utf-8")
    Path(path).write_bytes(payload)
    return len(payload)


# ---------------------------------------------------------------------------
# Building the document
# ---------------------------------------------------------------------------


def build_export(
    state: RunState,
    records: Sequence[ClaimRecord],
    *,
    title: str = "",
    generated_at: str | None = None,
) -> str:
    """The whole document for one answer. Pure: a state and a ledger in, HTML out."""
    answer = state.answer
    if answer is None:
        raise ExportError(
            f"run {state.run_id} has no answer to export (status {state.status})"
        )
    text, notes = _answer_parts(answer.text, answer.appended)
    by_id = {record.claim.claim_id: record for record in records}
    numbers = _citation_numbers(text, by_id, run_id=state.run_id)
    cited = [
        _Citation(number=number, record=by_id[claim_id], source=_source_of(state, by_id[claim_id].claim))
        for claim_id, number in sorted(numbers.items(), key=lambda item: item[1])
    ]
    uncited = [record for record in records if record.claim.claim_id not in numbers]
    for citation in cited:
        if citation.source is not None:
            citation.numbers_of_source.append(citation.number)
    title_text = title.strip() or state.question.strip() or f"Answer {state.run_id}"
    generated = _human_ts(generated_at or utc_now().isoformat())

    parts: list[str] = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<meta name="color-scheme" content="light dark">',
        # A file with no reason to reach anything. If a later edit ever added a
        # resource, this would block it as well as the tests would.
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        "style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">",
        f"<title>{_esc(title_text)}</title>",
        f"<style>{_STYLE}</style>",
        "</head>",
        "<body>",
        '<main class="page">',
        _header(state, title_text, generated),
        _answer_section(state, text, notes, numbers),
        _disclosures_section(state),
        _evidence_section(state, cited, uncited),
        _sources_section(cited),
        _reading_notes(state),
        _footer(state, generated),
        "</main>",
        "</body>",
        "</html>",
        "",
    ]
    return "\n".join(parts)


def _header(state: RunState, title: str, generated: str) -> str:
    """The document's name, the question, and the facts a reader needs first."""
    answer = state.answer
    words = answer.word_count if answer is not None else 0
    cited = len(answer.cited_claim_ids) if answer is not None else 0
    captured = sum(1 for source in state.sources if source.ok)
    facts = [
        ("status", status_line(state)),
        ("run", state.run_id),
        ("asked", _human_ts(state.started_at)),
        ("finished", _human_ts(state.updated_at)),
        ("answer", f"{words} words, {cited} cited claims"),
        ("evidence", f"{captured} captured {'source' if captured == 1 else 'sources'}"),
        ("exported", generated),
    ]
    rows = "".join(
        f'<div class="fact"><dt>{_esc(name)}</dt><dd>{_esc(value)}</dd></div>'
        for name, value in facts
        if value
    )
    question = state.question.strip()
    heading = (
        f'<h1 class="title">{_esc(title)}</h1>'
        if title.casefold() == question.casefold() or not question
        else f'<h1 class="title">{_esc(title)}</h1>\n<p class="question">“{_esc(question)}”</p>'
    )
    return (
        '<header class="head">'
        '<p class="kicker">mas · one answer, with its evidence</p>'
        f"{heading}"
        f'<dl class="facts">{rows}</dl>'
        '<p class="lede">Every numbered marker in the answer opens the claim it rests on. '
        "Each claim below carries the exact words captured from its source, the verdict of "
        "the check that compared them, and the source's own address and capture date.</p>"
        "</header>"
    )


def _answer_section(
    state: RunState, text: str, notes: Sequence[str], numbers: dict[str, int]
) -> str:
    answer = state.answer
    if text.strip():
        body = "".join(
            f"<p>{_render_paragraph(paragraph, numbers)}</p>"
            for paragraph in _paragraphs(text)
        )
    else:
        reason = (answer.reason if answer is not None else "") or "no reason was recorded"
        body = (
            '<p class="empty">The run recorded no answer text. '
            f"{_esc(reason)}</p>"
        )
    lines = "".join(f'<p class="aside">{_esc(note)}</p>' for note in notes)
    return (
        '<section class="answer" aria-labelledby="answer-h">'
        '<h2 id="answer-h">The answer</h2>'
        f"{body}"
        f"{lines}"
        "</section>"
    )


def _disclosures_section(state: RunState) -> str:
    items = _disclosures(state)
    if not items:
        body = '<p class="none">The run recorded no disclosures.</p>'
    else:
        body = "<ul>" + "".join(
            f'<li><span class="tag">{_esc(label)}</span> {_esc(text)}</li>'
            for label, text in items
        ) + "</ul>"
    return (
        '<section class="disclosures" aria-labelledby="disclosures-h">'
        '<h2 id="disclosures-h">What this answer does not establish</h2>'
        '<p class="lede">Recorded by the run itself, not added afterwards: a failed step it '
        "worked around, a date or figure the quote does not carry, a side of the question "
        "that was not captured.</p>"
        f"{body}"
        "</section>"
    )


def _disclosures(state: RunState) -> list[tuple[str, str]]:
    """Every limitation the run recorded, in the words that recorded it."""
    items: list[tuple[str, str]] = []
    for cause in state.degraded_causes:
        detail = f"{cause.label}" + (f" — {cause.detail}" if cause.detail else "")
        items.append(("degraded step", detail))
    items.extend(_completeness_disclosures(state))
    contested = state.contested
    if contested is not None:
        side_line = disclosure(contested)
        if side_line:
            label = "one side only" if contested.one_sided() else "sources disagree"
            items.append((label, side_line))
    answer = state.answer
    if answer is not None and answer.uncited_sentences > 0:
        counted = len(answer.sentences)
        items.append(
            (
                "uncited sentences",
                f"{answer.uncited_sentences} of {counted} sentence(s) cite no claim; they are "
                "the writer's connecting prose, not evidence.",
            )
        )
    return items


def _completeness_disclosures(state: RunState) -> list[tuple[str, str]]:
    """The flags and strips the completeness check recorded, one item each."""
    items: list[tuple[str, str]] = []
    completeness = state.completeness
    if completeness is not None:
        for period in completeness.period_flags:
            periods = ", ".join(period.periods) or "a period"
            items.append(
                (
                    "period not in its quote",
                    f"Sentence {period.sentence_index + 1} dates the claim to {periods}, and "
                    f'the quoted evidence does not state it: “{period.sentence}”',
                )
            )
        for quantity in completeness.quantity_flags:
            evidence = ", ".join(quantity.evidence_values) or "no comparable figure"
            items.append(
                (
                    "figure not in its quote",
                    f'The sentence states {quantity.value or "a figure"} and the quoted evidence '
                    f"says {evidence}: “{quantity.sentence}”",
                )
            )
        for relation in completeness.relation_flags:
            evidence = ", ".join(relation.evidence) or "no relation"
            items.append(
                (
                    "time span not in its quote",
                    'The sentence puts the claim in a "'
                    f'{relation.relation_label or relation.relation}" relation and the quoted '
                    f'evidence says {evidence}: “{relation.sentence}”',
                )
            )
        for numeric in completeness.numeric_stripped:
            items.append(
                (
                    "figure left uncited",
                    f"Sentence {numeric.sentence_index} states "
                    f"{numeric.value or 'a figure'}, which its evidence did not contain, so it "
                    f"keeps no citation: “{numeric.sentence}”",
                )
            )
        for lost in completeness.relation_stripped:
            items.append(
                (
                    "time span left uncited",
                    f"Sentence {lost.sentence_index} keeps its words and lost its citation "
                    f"after the temporal check: “{lost.sentence}”",
                )
            )
        for group in completeness.unresolved:
            sides = "; ".join(group.sides) or "both sides"
            items.append(
                (
                    "disagreement not presented",
                    f"{group.label} was detected between captured sources ({sides}), and the "
                    f"answer did not present it in full ({group.handling or 'unhandled'}).",
                )
            )
    return items


def _evidence_section(
    state: RunState, cited: Sequence[_Citation], uncited: Sequence[ClaimRecord]
) -> str:
    total = len(cited) + len(uncited)
    if not total:
        intro = "The run recorded no claims."
    else:
        claims_word = "claim" if total == 1 else "claims"
        intro = (
            f"{len(cited)} of {total} recorded {claims_word} "
            f"{'is' if len(cited) == 1 else 'are'} cited in the answer above."
        )
    if uncited:
        supported = sum(1 for record in uncited if record.is_supported())
        rest = len(uncited) - supported
        intro += (
            f" Of the {len(uncited)} not cited, {supported} passed validation and {rest} "
            "did not pass validation or were not checked."
        )
    cards = "".join(_claim_card(state, citation) for citation in cited)
    list_html = f'<ol class="claims">{cards}</ol>' if cards else ""
    return (
        '<section class="evidence" aria-labelledby="evidence-h">'
        '<h2 id="evidence-h">The claims, with the words they rest on</h2>'
        f'<p class="lede">{_esc(intro)}</p>'
        f"{list_html}"
        "</section>"
    )


def _claim_card(state: RunState, citation: _Citation) -> str:
    claim = citation.record.claim
    latest = citation.record.latest()
    verdict = citation.record.state
    label = DISCLOSURE_WORDS.get(verdict, verdict)
    if latest is None:
        check = "No verdict was recorded: this claim was not judged."
    else:
        check = (
            f"Version {latest.version} · {latest.validator_model} · method "
            f"{latest.method} · {_human_ts(latest.created_at)}"
        )
    validator_quote = ""
    if latest is not None and latest.evidence_quote and latest.evidence_quote != claim.quote:
        validator_quote = (
            '<p class="label">The validator&#8217;s quote</p>'
            f'<blockquote class="quote quote--validator">{_esc(latest.evidence_quote)}'
            "</blockquote>"
        )
    offset_end = claim.quote_offset + len(claim.quote)
    source = citation.source
    source_rows = []
    if source is not None:
        if source.title:
            source_rows.append(("title", source.title))
        url = source.final_url or source.url
        if url:
            source_rows.append(("url", url))
        if source.fetched_at:
            captured = _human_ts(source.fetched_at)
            if source.reused:
                captured += " (captured by an earlier run and reused)"
            if source.inherited_from:
                captured += " (captured by an earlier answer this one follows up on)"
            source_rows.append(("captured", captured))
        if source.chars:
            source_rows.append(("text", f"{source.chars:,} characters captured"))
    else:
        source_rows.append(("source", "the run's state has no metadata for this capture"))
    source_rows.append(("sha256", claim.source_sha256))
    rows = "".join(
        f"<dt>{_esc(name)}</dt><dd>{_esc(value)}</dd>" for name, value in source_rows
    )
    return (
        f'<li class="claim" id="c{citation.number}">'
        '<div class="claim__head">'
        f'<span class="claim__n">{citation.number}</span>'
        f'<p class="claim__text">{_esc(claim.text)}</p>'
        "</div>"
        f'<p class="verdict" data-verdict="{_esc(verdict)}">{_esc(label)}'
        f'<span class="verdict__reason"> — {_esc(_reason(latest))}</span></p>'
        f'<p class="claim__check">{_esc(check)}</p>'
        '<p class="label">The captured quote, at the mark</p>'
        f'<blockquote class="quote">{_esc(claim.quote)}</blockquote>'
        f'<p class="claim__offset">characters {claim.quote_offset}&ndash;{offset_end} of the capture</p>'
        f"{validator_quote}"
        f'<dl class="source">{rows}</dl>'
        "</li>"
    )


def _reason(latest: VerdictVersion | None) -> str:
    if latest is None:
        return "not judged"
    return latest.reason or "no reason recorded"


def _sources_section(cited: Sequence[_Citation]) -> str:
    seen: dict[str, _Citation] = {}
    for citation in cited:
        claim = citation.record.claim
        seen.setdefault(claim.source_sha256, citation)
    if not seen:
        return ""
    rows: list[str] = []
    for sha256, citation in seen.items():
        source = citation.source
        title = (source.title if source is not None else "") or "(untitled capture)"
        url = (source.final_url or source.url) if source is not None else ""
        captured = _human_ts(source.fetched_at) if source is not None else ""
        numbers = sorted(citation.numbers_of_source)
        claims = ", ".join(str(number) for number in numbers)
        rows.append(
            "<li>"
            f'<p class="source__title">{_esc(title)}</p>'
            + (f'<p class="url">{_esc(url)}</p>' if url else "")
            + f'<p class="source__meta">captured {_esc(captured) or "at an unrecorded time"} · '
            f"cited by claim{'s' if len(numbers) != 1 else ''} {_esc(claims)} · "
            f"<code>{_esc(sha256)}</code></p>"
            "</li>"
        )
    return (
        '<section class="sources" aria-labelledby="sources-h">'
        '<h2 id="sources-h">The captures these claims came from</h2>'
        '<p class="lede">One entry per captured page. The sha256 is the address of the '
        "captured text in the run's ledger; the page itself is not embedded in this file.</p>"
        f'<ul class="source-list">{"".join(rows)}</ul>'
        "</section>"
    )


def _reading_notes(state: RunState) -> str:
    glossary = "".join(
        f"<dt>{_esc(name)}</dt><dd>{_esc(text)}</dd>" for name, text in VERDICT_GLOSSARY
    )
    return (
        '<section class="notes" aria-labelledby="notes-h">'
        '<h2 id="notes-h">What the verdicts mean</h2>'
        f'<dl class="glossary">{glossary}</dl>'
        '<p class="lede">A verdict is one model&#8217;s assessment of a quote, checked by code that '
        "the quote exists in the captured text and at the recorded offset. It is a check, not "
        "independent proof; two runs or two models may judge the same sentence differently. "
        "The captured pages themselves are not part of this file, so a sha256 here identifies "
        "the evidence rather than reproducing it.</p>"
        "</section>"
    )


def _footer(state: RunState, generated: str) -> str:
    return (
        '<footer class="foot">'
        f"<p>Generated by <code>mas export</code> from run {_esc(state.run_id)} on "
        f"{_esc(generated)}. Built from that run&#8217;s own state and ledger: no other run, no "
        "trace, and no file outside this answer.</p>"
        "</footer>"
    )


# ---------------------------------------------------------------------------
# Text and citation handling
# ---------------------------------------------------------------------------


def _answer_parts(text: str, appended: Sequence[str]) -> tuple[str, list[str]]:
    """Split the written answer from the lines code appended after it.

    A marker in an appended line is not a citation the writer made, so the lines
    are taken out before markers are numbered and shown as notes instead. The
    match is from the end in reverse append order, which is how they were added.
    """
    body = text or ""
    notes: list[str] = []
    for line in reversed(list(appended)):
        trimmed = line.strip()
        if not trimmed:
            continue
        if body.rstrip().endswith(trimmed):
            body = body.rstrip()[: -len(trimmed)].rstrip()
            notes.insert(0, trimmed)
    return body, notes


def _paragraphs(text: str) -> list[str]:
    return [part for part in re.split(r"\n\s*\n", text.strip()) if part.strip()]


def _render_paragraph(paragraph: str, numbers: dict[str, int]) -> str:
    out: list[str] = []
    position = 0
    for match in MARKER_RE.finditer(paragraph):
        out.append(_esc(paragraph[position : match.start()]))
        number = numbers.get(match.group(1))
        if number is None:  # pragma: no cover - _citation_numbers refuses this first
            out.append(_esc(match.group(0)))
        else:
            out.append(
                f'<a class="cite" href="#c{number}" aria-label="claim {number}">{number}</a>'
            )
        position = match.end()
    out.append(_esc(paragraph[position:]))
    return "".join(out).replace("\n", "<br>")


def _citation_numbers(
    text: str, by_id: dict[str, ClaimRecord], *, run_id: str
) -> dict[str, int]:
    """First appearance wins: the same claim keeps one number everywhere.

    A marker that names no claim in the ledger is a broken record, not something
    to drop quietly: the document would show a citation a reader cannot open, so
    the export refuses and says which id is missing.
    """
    numbers: dict[str, int] = {}
    for match in MARKER_RE.finditer(text):
        claim_id = match.group(1)
        if claim_id in numbers:
            continue
        if claim_id not in by_id:
            raise ExportError(
                f"the answer in run {run_id} cites {claim_id}, which its ledger does not hold; "
                "the export refuses rather than leave a citation that opens nothing"
            )
        numbers[claim_id] = len(numbers) + 1
    return numbers


def _source_of(state: RunState, claim: Claim) -> SourceRef | None:
    """The capture a claim came from: by source id, falling back to its hash."""
    source = state.source(claim.source_id)
    if source is not None:
        return source
    return next((item for item in state.sources if item.sha256 == claim.source_sha256), None)


# ---------------------------------------------------------------------------
# Small renderers
# ---------------------------------------------------------------------------


def _esc(value: str) -> str:
    """Escape one dynamic value for text and attribute contexts alike."""
    return html.escape(str(value), quote=True)


def _human_ts(value: str) -> str:
    """A stored UTC stamp as a person reads it, or the stamp as stored."""
    text = (value or "").strip()
    if not text:
        return ""
    normalised = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        stamp = datetime.fromisoformat(normalised)
    except ValueError:
        return text
    if stamp.tzinfo is None:
        return text
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


_STYLE = """
:root{color-scheme:light dark;--ink:#1c1b19;--faint:#6a655e;--rule:#ded7cc;--paper:#faf8f3;--card:#fff;--mark:#8a4b12;--mark-bg:#f6e7d2;--quote:#f2efe8;}
@media (prefers-color-scheme:dark){:root{--ink:#e9e4da;--faint:#a49d92;--rule:#3a362f;--paper:#151412;--card:#1d1b18;--mark:#e0a464;--mark-bg:#2c2419;--quote:#211f1b;}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font:16px/1.6 ui-serif,Georgia,"Iowan Old Style","Times New Roman",serif}
.page{max-width:47rem;margin:0 auto;padding:3rem 1.25rem 4rem}
h1,h2{font-family:ui-sans-serif,system-ui,"Segoe UI",Helvetica,Arial,sans-serif;line-height:1.25;letter-spacing:-.01em}
h1.title{font-size:2rem;margin:.35rem 0 .5rem}
h2{font-size:1.05rem;margin:0 0 .5rem;text-transform:uppercase;letter-spacing:.08em;color:var(--faint)}
p{margin:.6rem 0}
.kicker{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:.75rem;letter-spacing:.12em;text-transform:uppercase;color:var(--mark);margin:0}
.question{font-size:1.15rem;font-style:italic;color:var(--faint);margin:.2rem 0 1.2rem}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr));gap:.5rem .9rem;margin:1.2rem 0;padding:1rem 0;border-top:1px solid var(--rule);border-bottom:1px solid var(--rule);font-family:ui-sans-serif,system-ui,"Segoe UI",Helvetica,Arial,sans-serif;font-size:.8rem}
.fact{margin:0}
.fact dt{color:var(--faint);letter-spacing:.06em;text-transform:uppercase;font-size:.65rem}
.fact dd{margin:.1rem 0 0;overflow-wrap:anywhere}
.lede{color:var(--faint);font-size:.9rem;line-height:1.55}
.answer{margin:2.4rem 0}
.answer p{font-size:1.06rem}
.answer .aside{font-size:.9rem;color:var(--faint);border-left:2px solid var(--rule);padding-left:.8rem}
.answer .empty{font-style:italic;color:var(--faint)}
.cite{display:inline-block;min-width:1.15rem;padding:0 .22rem;margin:0 .1rem;border-radius:.3rem;background:var(--mark-bg);color:var(--mark);font:600 .72rem/1.35 ui-monospace,SFMono-Regular,Consolas,monospace;text-align:center;text-decoration:none;vertical-align:.18em}
.disclosures ul{margin:0;padding-left:1.1rem}
.disclosures li{margin:.5rem 0;font-size:.92rem}
.tag{display:inline-block;margin-right:.4rem;padding:.06rem .4rem;border:1px solid var(--rule);border-radius:.25rem;font:600 .65rem/1.5 ui-sans-serif,system-ui,sans-serif;letter-spacing:.04em;text-transform:uppercase;color:var(--faint);vertical-align:.08em}
.disclosures .none{color:var(--faint);font-style:italic}
.evidence{margin:2.6rem 0}
.claims{list-style:none;margin:0;padding:0;counter-reset:claim}
.claim{background:var(--card);border:1px solid var(--rule);border-radius:.55rem;padding:1.1rem 1.15rem;margin:1rem 0}
.claim__head{display:flex;gap:.7rem;align-items:flex-start}
.claim__n{flex:0 0 auto;min-width:1.5rem;height:1.5rem;border-radius:.3rem;background:var(--mark-bg);color:var(--mark);font:700 .85rem/1.5 ui-monospace,SFMono-Regular,Consolas,monospace;text-align:center}
.claim__text{margin:0;font-weight:600}
.verdict{font-family:ui-sans-serif,system-ui,"Segoe UI",Helvetica,Arial,sans-serif;font-size:.82rem;margin:.6rem 0 .2rem}
.verdict[data-verdict=supported]{color:#2f6b3a}
.verdict[data-verdict=contradicted]{color:#a33a2c}
.verdict[data-verdict=insufficient_evidence],.verdict[data-verdict=ambiguous],.verdict[data-verdict=unvalidated]{color:var(--faint)}
@media (prefers-color-scheme:dark){.verdict[data-verdict=supported]{color:#86c492}.verdict[data-verdict=contradicted]{color:#e08a7c}}
.verdict__reason{font-weight:400}
.claim__check,.claim__offset{font:400 .75rem/1.5 ui-sans-serif,system-ui,sans-serif;color:var(--faint);margin:.15rem 0}
.label{font:600 .65rem/1.5 ui-sans-serif,system-ui,sans-serif;letter-spacing:.08em;text-transform:uppercase;color:var(--faint);margin:.9rem 0 .3rem}
blockquote.quote{margin:0;padding:.7rem .9rem;background:var(--quote);border-left:3px solid var(--mark);border-radius:0 .3rem .3rem 0;font-size:.95rem}
blockquote.quote--validator{border-left-color:var(--faint)}
.source{display:grid;grid-template-columns:auto 1fr;gap:.15rem .8rem;margin:.9rem 0 0;font:400 .78rem/1.5 ui-sans-serif,system-ui,sans-serif}
.source dt{color:var(--faint);text-transform:uppercase;font-size:.65rem;letter-spacing:.06em;padding-top:.12rem}
.source dd{margin:0;overflow-wrap:anywhere}
.source dd:last-child,.url,code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace}
code{font-size:.85em;overflow-wrap:anywhere}
.sources{margin:2.6rem 0}
.source-list{list-style:none;margin:0;padding:0}
.source-list li{border-top:1px solid var(--rule);padding:.8rem 0}
.source__title{margin:0;font-weight:600}
.url{font-size:.8rem;color:var(--faint);overflow-wrap:anywhere}
.source__meta{font-size:.78rem;color:var(--faint);margin:.2rem 0 0}
.notes{margin:2.6rem 0;padding-top:1.4rem;border-top:1px solid var(--rule)}
.glossary{display:grid;grid-template-columns:auto 1fr;gap:.25rem .9rem;font-size:.85rem;margin:.4rem 0 1rem}
.glossary dt{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;color:var(--mark)}
.glossary dd{margin:0;color:var(--faint)}
.foot{margin-top:2.6rem;padding-top:1rem;border-top:1px solid var(--rule);font-size:.78rem;color:var(--faint)}
@media print{body{background:#fff;color:#000}.page{max-width:none;padding:0}.claim{break-inside:avoid;border-color:#ccc}.cite{background:none;border:1px solid #999}}
""".strip()


__all__ = [
    "VERDICT_GLOSSARY",
    "ExportDocument",
    "ExportError",
    "build_export",
    "document_for",
    "write_export",
]
