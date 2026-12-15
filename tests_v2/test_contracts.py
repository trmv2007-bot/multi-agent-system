"""The event contract: every kind, the envelope, unknown-kind tolerance, ids."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from mas.contracts import (
    EMPTY_DIGEST,
    EVENT_KINDS,
    SCHEMA_VERSION,
    VERDICTS,
    PayloadContractError,
    UnknownEvent,
    UnknownEventKindError,
    build_event,
    digest,
    new_claim_id,
    new_run_id,
    new_source_id,
    new_ulid,
    parse_event,
    payload_type,
    ulid_time_ms,
)

EXPECTED_KINDS = [
    "run.started",
    "run.finished",
    "run.failed",
    "run.cancelled",
    "run.resumed",
    "phase.started",
    "phase.finished",
    "model.request",
    "model.response",
    "model.retry",
    "model.failure",
    "model.skip",
    "tool.call",
    "tool.result",
    "source.captured",
    "source.analysed",
    "source.unanalysed",
    "source.reused",
    "source.cache_missed",
    "source.fetch_retry",
    "cache.bypassed",
    "claim.extracted",
    "follow_up.inherited",
    "follow_up.claims_dropped",
    "claim.reattached",
    "claims.reused",
    "extraction.retried",
    "claim.verdict",
    "claim.conflict",
    "breadth.query",
    "breadth.result",
    "search.fallback",
    "search.provider",
    "search.unavailable",
    "search.health",
    "search.retry",
    "plan.queries",
    "search.shaped_retry",
    "search.shaped_retry.result",
    "answer.delta",
    "answer.final",
    "answer.completeness",
    "build.file",
    "build.check",
    "build.plan",
    "build.review",
    "build.fix",
    "build.finish",
    "progress",
    "computer.capture",
    "computer.decision",
    "action.requested",
    "action.completed",
    "computer.finish",
    "replay.started",
    "replay.finished",
]

SAMPLE_PAYLOADS = {
    "run.started": {"mode": "pipeline", "input_digest": EMPTY_DIGEST},
    "run.finished": {"status": "ok", "duration_ms": 1200, "cost_usd": 0.0042},
    "run.failed": {"kind": "provider_exhausted", "message": "all attempts failed"},
    "run.cancelled": {"by": "user"},
    "run.resumed": {
        "from_node": "validate",
        "status_before": "failed",
        "attempt": 1,
        "completed": ["plan", "gather", "extract"],
    },
    "phase.started": {"phase": "fetch"},
    "phase.finished": {"phase": "fetch", "ok": True, "duration_ms": 30},
    "model.request": {
        "role": "writer",
        "provider": "gateway",
        "model": "gpt-x",
        "attempt": 1,
        "prompt_tokens_est": 120,
    },
    "model.response": {
        "role": "writer",
        "provider": "gateway",
        "model": "gpt-x",
        "attempt": 1,
        "latency_ms": 850,
        "prompt_tokens": 120,
        "completion_tokens": 40,
        "cost_usd": 0.001,
        "outcome": "ok",
    },
    "model.retry": {
        "role": "writer",
        "provider": "gateway",
        "model": "gpt-x",
        "attempt": 1,
        "kind": "rate_limit",
        "delay_ms": 250,
    },
    "model.failure": {
        "role": "writer",
        "provider": "gateway",
        "model": "gpt-x",
        "kind": "empty",
        "attempts": 2,
        "fell_back_to": "ollama",
    },
    "model.skip": {
        "role": "validate",
        "provider": "gateway",
        "model": "pooled-deepseek",
        "kind": "rate_limit",
        "reason": "circuit open for gateway:pooled-deepseek",
        "fell_back_to": "gateway:pooled-model",
    },
    "tool.call": {"tool": "search", "effect": "read", "args_digest": "abc123"},
    "tool.result": {"tool": "search", "ok": True, "duration_ms": 22, "bytes": 4096},
    "source.analysed": {"source_id": "s_1", "url": "https://x", "claims": 2, "seconds": 3.5},
    "source.unanalysed": {
        "source_id": "s_1",
        "url": "https://x",
        "reason": "deadline",
        "detail": "out of time",
    },
    "source.captured": {
        "source_id": "s_01M90RM4WMNRYCF223PDCRZDKG",
        "url": "https://example.com/a",
        "status": 200,
        "sha256": "deadbeef",
        "bytes": 4096,
    },
    "claim.extracted": {
        "claim_id": "c_01M90RM4WMNRYCF223PDCRZDKG",
        "text": "the sky is blue",
        "source_id": "s_01M90RM4WMNRYCF223PDCRZDKG",
    },
    "follow_up.inherited": {
        "parent_run_id": "run_01M90RM4WMNRYCF223PDCRZDKG",
        "considered": 4,
        "matched": 2,
        "reused": 2,
        "fetched": 3,
        "overflow": 0,
        "skips": {"not_relevant": 1, "stale": 1},
    },
    "follow_up.claims_dropped": {
        "parent_run_id": "run_01M90RM4WMNRYCF223PDCRZDKG",
        "source_id": "s_01M90RM4WMNRYCF223PDCRZDKG",
        "count": 2,
    },
    "claim.verdict": {
        "claim_id": "c_01M90RM4WMNRYCF223PDCRZDKG",
        "verdict": "supported",
        "reason": "the source says so",
        "validator_model": "local-validator",
        "evidence_quote": "the sky is blue",
        "quote_offset": 12,
    },
    "claim.conflict": {
        "group_id": "g_0f1e2d3c4b5a6978",
        "kind": "value_mismatch",
        "claim_ids": ["c_01M90RM4WMNRYCF223PDCRZDKG", "c_01M90RM4WMNRYCF223PDCRZEX"],
        "sources": ["s_01M90RM4WMNRYCF223PDCRZDKG", "s_01M90RM4WMNRYCF223PDCRZEX"],
        "values": [7.1, 7.4],
        "displays": ["7.1%", "7.4%"],
        "subject": "battery electric vehicle of us light duty vehicle",
        "metric": "share",
        "period": "q2:2024",
        "relative_difference": 0.040541,
        "tolerance": 0.01,
    },
    "computer.capture": {
        "name": "capture-0001.png",
        "width": 1280,
        "height": 720,
        "bytes": 6839,
        "sha256": "deadbeef",
        "focused": "Fixture Editor",
        "windows": ["Fixture Editor", "Notes"],
    },
    "computer.decision": {
        "observation": 1,
        "done": False,
        "summary": "click save",
        "actions": 1,
    },
    "action.requested": {
        "index": 1,
        "action": "mouse.click",
        "target": "Save button",
        "x": 0.82,
        "y": 0.12,
        "capture_width": 1280,
        "capture_height": 720,
    },
    "action.completed": {
        "index": 1,
        "action": "mouse.click",
        "target": "Save button",
        "ok": True,
        "outcome": "ok",
        "duration_ms": 7,
    },
    "computer.finish": {
        "reason": "done",
        "actions": 1,
        "budget": 12,
        "done": True,
    },
    "breadth.query": {
        "query": "battery electric vehicle share 2Q24 different figure",
        "claim_id": "c_01M90RM4WMNRYCF223PDCRZDKG",
    },
    "breadth.result": {"found": 2, "fetched": 1, "skipped_reason": ""},
    "search.fallback": {
        "query": "battery electric vehicle share 2Q24",
        "from_provider": "duckduckgo-html",
        "to_provider": "duckduckgo-lite",
        "reason": "challenged",
        "detail": "the page was a challenge page",
    },
    "search.provider": {
        "query": "battery electric vehicle share 2Q24",
        "provider": "mojeek",
        "state": "ok",
        "results": 4,
        "rotated": True,
        "attempts": [
            {
                "provider": "duckduckgo-html",
                "state": "challenged",
                "detail": "the page was a challenge page",
                "status": 202,
                "latency_ms": 120,
            },
            {
                "provider": "mojeek",
                "state": "ok",
                "detail": "4 result(s)",
                "status": 200,
                "latency_ms": 210,
            },
        ],
    },
    "search.unavailable": {
        "query": "battery electric vehicle share 2Q24",
        "providers": ["duckduckgo-html", "duckduckgo-lite", "mojeek"],
        "reasons": [
            "duckduckgo-html: the page was a challenge page",
            "duckduckgo-lite: the page was a challenge page",
            "mojeek: the page was a challenge page",
        ],
    },
    "search.health": {
        "query": "battery electric vehicle share 2Q24",
        "deferred": ["mojeek"],
        "reasons": [
            "challenged 3 minutes ago, 2 in a row; cooling for 10 min, so it was tried last"
        ],
        "tried": ["duckduckgo-html", "duckduckgo-lite", "mojeek"],
    },
    "search.retry": {
        "query": "battery electric vehicle share 2Q24",
        "backoff_s": 1.0,
        "providers": ["duckduckgo-html", "duckduckgo-lite", "mojeek"],
        "reasons": [
            "duckduckgo-html: the page was a challenge page",
            "duckduckgo-lite: the page was a challenge page",
            "mojeek: the page was a challenge page",
        ],
    },
    "plan.queries": {
        "question": "How did US electric vehicle sales change in 2024?",
        "path": "shaped_after_plan_failure",
        "queries": ["US electric vehicle sales change 2024"],
        "planned": [],
        "failure": "auth",
    },
    "search.shaped_retry": {
        "query": "How did US electric vehicle sales change in 2024?",
        "shaped_query": "US electric vehicle sales change 2024",
        "backoff_s": 1.0,
        "providers": ["duckduckgo-html", "duckduckgo-lite", "mojeek"],
        "reasons": [
            "duckduckgo-html: the page was a challenge page",
            "duckduckgo-lite: the page was a challenge page",
            "mojeek: the page was a challenge page",
        ],
    },
    "search.shaped_retry.result": {
        "query": "US electric vehicle sales change 2024",
        "provider": "duckduckgo-html",
        "state": "ok",
        "results": 4,
    },
    "source.reused": {
        "url": "https://example.test/a",
        "sha256": "0" * 64,
        "age_s": 172_800,
        "source_id": "s_01M90RM4WMNRYCF223PDCRZDKG",
        "inherited_from": "run_01M90RM4WMNRYCF223PDCRZDKG",
    },
    "source.cache_missed": {
        "url": "https://example.test/a",
        "reason": "corrupt",
        "age_s": 90,
    },
    "source.fetch_retry": {
        "url": "https://example.test/a",
        "reason": "timeout",
    },
    "cache.bypassed": {"reason": "fresh", "max_age_s": 604_800.0},
    "claim.reattached": {
        "claim_id": "c_01M90RM4WMNRYCF223PDCRZDKG",
        "replaced": "c_01M90RM4WMNRYCF223PDCRZDKH",
        "from_source": "s_01M90RM4WMNRYCF223PDCRZDGA",
        "to_source": "s_01M90RM4WMNRYCF223PDCRZDGB",
        "quote": "The Committee decided to lower the target range to 4-1/4 to 4-1/2 percent.",
        "score": 12,
        "shared_terms": ["funds", "target"],
    },
    "claims.reused": {
        "source_id": "s_01M90RM4WMNRYCF223PDCRZDKG",
        "sha256": "0" * 64,
        "count": 3,
        "extracted_at": "2026-12-05T09:00:00Z",
        "model": "pooled-model",
        "prompt_hash": "1" * 64,
    },
    "extraction.retried": {
        "source_id": "s_01M90RM4WMNRYCF223PDCRZDKG",
        "sha256": "0" * 64,
        "reason": "zero_claims",
        "chars": 1200,
        "requested": 0,
    },
    "answer.delta": {"text": "The sky "},
    "answer.final": {
        "text": "The sky is blue.",
        "claims": ["c_01M90RM4WMNRYCF223PDCRZDKG"],
        "sources": ["s_01M90RM4WMNRYCF223PDCRZDKG"],
    },
    "answer.completeness": {
        "conclusion": "resolved",
        "cited": 2,
        "uncited": 1,
        "conflict_sentences": 1,
        "single_source": ["c_01M90RM4WMNRYCF223PDCRZDKG"],
        "unresolved": [],
        "appended": ["One figure in this answer comes from a single source."],
    },
    "build.file": {"path": "site/index.html", "change": "created", "bytes": 512},
    "build.check": {
        "name": "html-parses",
        "ok": False,
        "excerpt": "line 4: <div> never closed",
        "status": "failed",
        "reason": None,
    },
    "build.plan": {
        "title": "Acme: 2021 in review",
        "sections": [
            {"name": "overview", "heading": "Overview", "brief": "What the page covers."},
            {"name": "details", "heading": "Details", "brief": "The figures."},
        ],
    },
    "build.review": {
        "round": 1,
        "findings": [
            {
                "section": "details",
                "line": 31,
                "severity": "blocking",
                "issue": "the revenue figure has no period",
                "suggested_fix": "name fiscal 2021",
            }
        ],
    },
    "build.fix": {
        "round": 1,
        "section": "details",
        "issue": "the revenue figure has no period",
        "ok": True,
        "detail": None,
    },
    "build.finish": {
        "rounds": 2,
        "remaining": [],
        "checks_ok": True,
    },
    "progress": {"phase": "fetch", "done": 1, "total": 3, "label": "one of three"},
    "replay.started": {
        "original_run_id": "run_01M90RM4WMNRYCF223PDCRZDKG",
        "start_node": "extract",
        "responses": 4,
    },
    "replay.finished": {
        "original_run_id": "run_01M90RM4WMNRYCF223PDCRZDKG",
        "ok": True,
        "status": "matched",
        "claims_total": 3,
        "claims_matched": 3,
        "verdicts_total": 3,
        "verdicts_matched": 3,
        "duration_ms": 900,
        "detail": None,
    },
}


def test_event_kinds_are_exactly_the_contract() -> None:
    assert list(EVENT_KINDS) == EXPECTED_KINDS


def test_every_kind_has_a_sample_and_every_sample_a_kind() -> None:
    assert set(SAMPLE_PAYLOADS) == set(EVENT_KINDS)


@pytest.mark.parametrize("kind", EXPECTED_KINDS)
def test_every_known_kind_builds_and_round_trips(kind: str) -> None:
    event = build_event(run_id="run_test", seq=1, kind=kind, payload=SAMPLE_PAYLOADS[kind])
    assert event.kind == kind
    assert event.schema_version == SCHEMA_VERSION
    line = event.to_json_line()
    assert "\n" not in line
    parsed = parse_event(line)
    assert type(parsed) is type(event)
    assert parsed.model_dump(mode="json") == event.model_dump(mode="json")
    assert json.loads(line)["ts"].endswith("Z")


def test_payload_type_lookup() -> None:
    assert payload_type("model.response") is not None
    assert payload_type("future.thing") is None


def test_unknown_kind_round_trips_losslessly() -> None:
    raw = {
        "run_id": "run_test",
        "seq": 7,
        "ts": "2026-12-04T14:44:24.123456Z",
        "kind": "future.new_thing",
        "payload": {"alpha": 1, "nested": {"beta": [1, 2, 3]}},
        "schema_version": 2,
        "added_by_a_newer_build": "kept",
    }
    event = parse_event(raw)
    assert isinstance(event, UnknownEvent)
    assert event.kind == "future.new_thing"
    assert event.model_dump(mode="json") == raw


def test_unknown_kind_from_a_json_line_does_not_raise() -> None:
    line = (
        '{"run_id": "run_test", "seq": 2, "ts": "2026-12-04T14:44:24.000000Z", '
        '"kind": "future.something", "payload": {}, "schema_version": 1}'
    )
    event = parse_event(line)
    assert isinstance(event, UnknownEvent)


def test_writer_refuses_an_unknown_kind() -> None:
    with pytest.raises(UnknownEventKindError):
        build_event(run_id="run_test", seq=1, kind="future.something", payload={})


def test_writer_refuses_a_missing_field() -> None:
    with pytest.raises(PayloadContractError):
        build_event(
            run_id="run_test",
            seq=1,
            kind="model.response",
            payload={"role": "writer", "attempt": 1},
        )


def test_writer_refuses_an_extra_field() -> None:
    payload = dict(SAMPLE_PAYLOADS["run.started"])
    payload["typod_mode"] = "typo"
    with pytest.raises(PayloadContractError):
        build_event(run_id="run_test", seq=1, kind="run.started", payload=payload)


def test_writer_refuses_seq_zero() -> None:
    with pytest.raises(PayloadContractError):
        build_event(
            run_id="run_test",
            seq=0,
            kind="run.started",
            payload=SAMPLE_PAYLOADS["run.started"],
        )


def test_ts_is_normalised_to_utc_z() -> None:
    raw = {
        "run_id": "run_test",
        "seq": 1,
        "ts": "2026-12-04T20:14:24.500000+05:30",
        "kind": "run.started",
        "payload": SAMPLE_PAYLOADS["run.started"],
        "schema_version": 1,
    }
    event = parse_event(raw)
    assert event.ts_iso() == "2026-12-04T14:44:24.500000Z"


def test_naive_timestamp_is_rejected() -> None:
    with pytest.raises(PayloadContractError):
        parse_event(
            {
                "run_id": "run_test",
                "seq": 1,
                "ts": "2026-12-04T14:44:24",
                "kind": "run.started",
                "payload": SAMPLE_PAYLOADS["run.started"],
            }
        )


def test_verdicts_are_exactly_four_values() -> None:
    assert set(VERDICTS) == {
        "supported",
        "contradicted",
        "insufficient_evidence",
        "ambiguous",
    }
    with pytest.raises(PayloadContractError):
        build_event(
            run_id="run_test",
            seq=1,
            kind="claim.verdict",
            payload={
                "claim_id": "c_1",
                "verdict": "probably_true",
                "reason": "a confidence score in disguise",
                "validator_model": "m",
            },
        )


def test_payload_models_are_frozen() -> None:
    event = build_event(
        run_id="run_test", seq=1, kind="run.started", payload=SAMPLE_PAYLOADS["run.started"]
    )
    payload = event.typed_payload()
    assert payload is not None
    with pytest.raises(ValidationError):
        payload.mode = "changed"


def test_ulids_are_unique_monotonic_and_26_chars() -> None:
    ids = [new_ulid() for _ in range(5000)]
    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)
    assert all(len(value) == 26 for value in ids)
    assert all(char in "0123456789ABCDEFGHJKMNPQRSTVWXYZ" for value in ids for char in value)


def test_ulid_timestamp_is_now() -> None:
    now_ms = int(time.time() * 1000)
    assert abs(ulid_time_ms(new_ulid()) - now_ms) < 5000


def test_id_helpers_have_the_documented_prefixes() -> None:
    assert new_run_id().startswith("run_")
    assert new_source_id().startswith("s_")
    assert new_claim_id().startswith("c_")
    assert len(new_run_id()) == len("run_") + 26


def test_digest_is_sha256_hex() -> None:
    assert digest("") == EMPTY_DIGEST
    assert len(digest("abc")) == 64
    int(digest("abc"), 16)


def test_typed_payload_on_read() -> None:
    event = build_event(
        run_id="run_test", seq=1, kind="model.response", payload=SAMPLE_PAYLOADS["model.response"]
    )
    parsed = parse_event(event.to_json_line())
    typed = parsed.typed_payload()
    assert typed is not None
    assert typed.model_dump()["outcome"] == "ok"


def test_ts_helper_matches_wire_format() -> None:
    event = build_event(
        run_id="run_test", seq=1, kind="run.started", payload=SAMPLE_PAYLOADS["run.started"]
    )
    assert event.ts_iso().endswith("Z")
    parsed = datetime.fromisoformat(event.ts_iso().replace("Z", "+00:00"))
    assert parsed.utcoffset() == timedelta(0)
