"""Collect one live audit run from the trace, ledger and state into one JSON file.

This is audit tooling, not product code: it reads what a run already wrote and
prints the sentence -> claim -> quote chain the audit grades. It never calls a
model and never changes a record.

    PYTHONPATH=. python docs/audit/collect_run.py --run-id run_... \
        --out docs/audit/2026-12-10/q1.json
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from mas.agents.writer import _sentence_spans
from mas.ledger.snapshots import SnapshotError, SnapshotStore
from mas.ledger.store import LedgerStore
from mas.runtime.engine import RunStore
from mas.trace import TraceStore

_MARKER_RE = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")


# Phase 28 (additive): round 4 grades what phases 25-27 added, and reads it from
# the run's own trace instead of inferring it. ``source.cache_missed`` carries
# the reason, so a ``challenge`` miss is a stored interstitial phase 25 refused
# rather than reused; ``source.fetch_retry`` is the one bounded retry for a
# timed-out page; ``source.reused`` is a cache hit. Rounds 1-3 recorded none of
# these in their evidence files, so this only adds fields.
_SOURCE_EVENT_KINDS = frozenset(
    {
        "source.cache_missed",
        "source.fetch_retry",
        "source.reused",
        "cache.bypassed",
    }
)


def _context(text: str, offset: int, radius: int = 700) -> str:
    start = max(0, offset - radius)
    end = min(len(text), offset + radius)
    return text[start:end]


def collect(
    run_id: str,
    *,
    trace_dir: Path,
    ledger_dir: Path,
    state_dir: Path,
) -> dict[str, Any]:
    store = RunStore(state_dir)
    trace = TraceStore(trace_dir)
    ledger = LedgerStore(ledger_dir, run_id)
    snapshots = SnapshotStore(ledger_dir)
    try:
        state = store.load_state(run_id)
        summary = trace.summarize(run_id)
        source_events = [
            event.model_dump(mode="json")
            for event in trace.read(run_id)
            if event.kind in _SOURCE_EVENT_KINDS
        ]
        sources = {
            source.source_id: {
                "url": source.url,
                "final_url": source.final_url,
                "status": source.status,
                "sha256": source.sha256,
                "chars": source.chars,
                "analysis": source.analysis,
                "analysis_claims": source.analysis_claims,
                "analysis_reason": source.analysis_reason,
                "reused": source.reused,
                "age_s": source.age_s,
                "error": source.error,
            }
            for source in state.sources
        }
        claims: list[dict[str, Any]] = []
        for record in ledger.records():
            claim = record.claim
            latest = record.latest()
            source = sources.get(claim.source_id, {})
            item: dict[str, Any] = {
                "claim_id": claim.claim_id,
                "source_id": claim.source_id,
                "source_url": source.get("final_url") or source.get("url") or "",
                "source_sha256": claim.source_sha256,
                "text": claim.text,
                "quote": claim.quote,
                "quote_offset": claim.quote_offset,
                "extracted_by": claim.extracted_by,
                "extracted_at": claim.extracted_at,
                "reused": claim.reused,
            }
            if latest is not None:
                item["verdict"] = {
                    "verdict": latest.verdict,
                    "reason": latest.reason,
                    "method": latest.method,
                    "validator_model": latest.validator_model,
                    "evidence_quote": latest.evidence_quote,
                    "evidence_offset": latest.evidence_offset,
                }
            else:
                item["verdict"] = {"verdict": "unvalidated"}
            try:
                snapshot_text = snapshots.get(claim.source_sha256)
            except SnapshotError as exc:
                item["quote_context"] = f"(snapshot unavailable: {exc})"
            else:
                item["quote_context"] = _context(snapshot_text, claim.quote_offset)
            claims.append(item)

        answer = state.answer
        sentences: list[dict[str, Any]] = []
        if answer is not None and answer.text:
            records = answer.sentences
            spans = _sentence_spans(answer.text)[: len(records)]
            for record, (start, end) in zip(records, spans):
                span = answer.text[start:end]
                markers = list(
                    dict.fromkeys(match.group(1) for match in _MARKER_RE.finditer(span))
                )
                sentences.append(
                    {
                        "index": record.index,
                        "text": span.strip(),
                        "markers": markers,
                        "class": record.sentence_class,
                    }
                )

        return {
            "run_id": run_id,
            "question": state.question,
            "status": state.status,
            "outcome": state.outcome,
            "conclusion": state.conclusion,
            "phase": state.phase,
            "started_at": state.started_at,
            "completed_at": state.updated_at,
            "wall_ms": summary.wall_ms,
            "wall_s": round(summary.wall_ms / 1000, 1),
            "tokens": {
                "prompt": summary.prompt_tokens,
                "completion": summary.completion_tokens,
                "total": summary.total_tokens,
            },
            "counters": state.counters.model_dump(mode="json"),
            # Phase 24: round 3 grades the status word and the role chains, so the
            # evidence file has to carry the same records the CLI prints.
            "degraded_causes": [
                item.model_dump(mode="json") for item in state.degraded_causes
            ],
            "model_calls": [item.model_dump(mode="json") for item in state.model_calls],
            # Phase 21: the round-2 record has to compare the query plan and the
            # search chain with round 1's, so both go in the evidence file.
            "plan_path": state.plan_path,
            "queries": list(state.queries),
            "search": state.search.model_dump(mode="json"),
            "notes": list(state.notes),
            "fresh": state.fresh,
            # Phase 28 (additive): the cache and fetch events phases 25-27 made
            # gradeable; each is a record the run itself wrote.
            "source_events": source_events,
            "sources": sources,
            "claims": claims,
            "answer": {
                "text": answer.text if answer is not None else "",
                "word_count": answer.word_count if answer is not None else 0,
                "cited_claim_ids": answer.cited_claim_ids if answer is not None else [],
                "stripped_citations": (
                    answer.stripped_citations if answer is not None else 0
                ),
                "attachment_stripped": (
                    list(answer.attachment_stripped) if answer is not None else []
                ),
                "sentences": sentences,
                "appended": answer.appended if answer is not None else [],
                "reason": answer.reason if answer is not None else None,
                "conflicts": (
                    [item.model_dump(mode="json") for item in answer.conflicts]
                    if answer is not None
                    else []
                ),
            },
            "conflicts": [item.model_dump(mode="json") for item in state.conflicts],
            "completeness": (
                state.completeness.model_dump(mode="json")
                if state.completeness is not None
                else None
            ),
            "fidelity": (
                state.fidelity.model_dump(mode="json")
                if state.fidelity is not None
                else None
            ),
            "breadth": (
                state.breadth.model_dump(mode="json")
                if state.breadth is not None
                else None
            ),
            "qualitative": (
                state.qualitative.model_dump(mode="json")
                if state.qualitative is not None
                else None
            ),
            # Phase 30: the question's shape, the contrary query, and the split
            # the answer states. ``None`` on a run that never planned.
            "contested": (
                state.contested.model_dump(mode="json")
                if state.contested is not None
                else None
            ),
        }
    finally:
        store.close()
        trace.close()
        ledger.close() if hasattr(ledger, "close") else None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--trace-dir", default=".mas/traces")
    parser.add_argument("--ledger-dir", default=".mas/ledger")
    parser.add_argument("--state-dir", default=".mas/state")
    args = parser.parse_args()
    data = collect(
        args.run_id,
        trace_dir=Path(args.trace_dir),
        ledger_dir=Path(args.ledger_dir),
        state_dir=Path(args.state_dir),
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"wrote {out} ({len(data['claims'])} claims, {len(data['answer']['sentences'])} sentences)")


if __name__ == "__main__":
    main()
