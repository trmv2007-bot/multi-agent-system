"""The ``ledger`` eval suite: the quote guard, the versions and an honest summary.

Every case runs offline. A scripted supervisor stands in for the model: the case
says exactly what the extractor and the validator "reply", and the code under
test is the real code — the real :func:`~mas.agents.extractor.extract_claims`,
the real :func:`~mas.agents.validator.validate_claim`, a real
:class:`~mas.trace.TraceStore`, a real :class:`~mas.ledger.snapshots.SnapshotStore`
and a real :class:`~mas.ledger.store.LedgerStore` on a temporary directory.

That is the point of the suite: a model that invents a quote can be simulated
exactly, so the guard that is supposed to catch it is tested against the failure
it exists for, deterministically and with no network.

Case spec keys:

* ``scenario`` — which of the scenarios below to run
* ``snapshot`` — the captured text; ``long_snapshot: true`` builds the 13k-char
  window fixture instead
* ``question`` — what the extraction was for
* ``scripts`` — ``{"extract": [{"payload": {...}}], "validate": [...]}``
* ``markers`` — strings whose presence in the validator prompt is reported
* ``damage`` — ``missing`` or ``corrupt`` for the challenge-snapshot scenario
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel

from mas.agents.context import AgentContext
from mas.agents.extractor import ExtractOutcome, extract_claims
from mas.agents.validator import HEAD_CHARS, make_validator, validate_claim
from mas.contracts import digest, utc_now
from mas.json_mode import compile_schema
from mas.ledger.models import Claim, SnapshotText, VerdictVersion
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerSnapshotError, LedgerStore
from mas.providers.types import Messages, ResponseSchema
from mas.settings import Settings, load_settings
from mas.supervisor import RunBudget, SupervisorResult
from mas.tools.fetch import FetchResult
from mas.trace import TraceStore

FIXTURE_URL: Final = "https://fixture.test/ledger"
WINDOW_MIN_CHARS: Final = 13_000
WINDOW_CLAIM_AT: Final = 8_900
WINDOW_TAIL_AT: Final = 11_200


class ScriptExhausted(RuntimeError):
    """The case did not script enough replies for the calls it made."""


@dataclass(frozen=True)
class RecordedRequest:
    """One scripted model call, with the exact prompt, for assertions."""

    role: str
    model: str
    prompt: str
    temperature: float | None = None

    @property
    def prompt_chars(self) -> int:
        return len(self.prompt)


class ScriptedSupervisor:
    """A supervisor whose answers are a queue per role.

    Deliberately dumb: it makes no decisions, so every decision a case observes
    was made by the code under test. It does resolve the model id through the
    real settings, so the records carry the model a real run would have used.
    """

    def __init__(
        self,
        scripts: Mapping[str, Sequence[Mapping[str, Any]]],
        settings: Settings,
    ) -> None:
        self._scripts: dict[str, list[dict[str, Any]]] = {
            role: [dict(step) for step in steps] for role, steps in scripts.items()
        }
        self._settings = settings
        self.requests: list[RecordedRequest] = []

    def call(  # noqa: PLR0913 - mirrors the supervisor's call surface
        self,
        role: str,
        messages: Messages,
        *,
        schema: ResponseSchema | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        budget: RunBudget | None = None,
    ) -> SupervisorResult:
        prompt = "\n\n".join(str(message.get("content", "")) for message in messages)
        model = self._settings.model_for(self._settings.role_chain(role)[0])
        self.requests.append(
            RecordedRequest(role=role, model=model, prompt=prompt, temperature=temperature)
        )
        queue = self._scripts.get(role)
        if not queue:
            raise ScriptExhausted(f"no scripted reply for role {role!r}")
        step = queue.pop(0)
        payload = step.get("payload", {})
        parsed: BaseModel | None = None
        data: Any = None
        if schema is not None:
            model_cls = compile_schema(schema)
            parsed = model_cls.model_validate(payload)
            data = parsed.model_dump(mode="json")
        text = json.dumps(payload)
        return SupervisorResult(
            role=role,
            text=text,
            provider="scripted",
            model=model,
            attempts=1,
            outcome="ok",
            latency_ms=0,
            prompt_tokens=max(1, len(prompt) // 4),
            completion_tokens=max(1, len(text) // 4),
            data=data,
            parsed=parsed,
        )

    def prompts_for(self, role: str) -> list[str]:
        return [request.prompt for request in self.requests if request.role == role]


@dataclass
class _Fixture:
    spec: Mapping[str, Any]
    workdir: Path
    settings: Settings
    trace: TraceStore
    run_id: str
    source: SnapshotText
    snapshots: SnapshotStore
    ledger: LedgerStore
    supervisor: ScriptedSupervisor
    ctx: AgentContext
    extras: dict[str, Any] = field(default_factory=dict)

    def claims(self) -> list[Claim]:
        return self.ledger.claims()

    def raw_lines(self) -> list[str]:
        if not self.ledger.path.is_file():
            return []
        return [line for line in self.ledger.path.read_text(encoding="utf-8").splitlines() if line]

    def file_state(self) -> dict[str, Any]:
        raw = "\n".join(self.raw_lines())
        verdict_lines = [
            json.loads(line)["verdict"]
            for line in self.raw_lines()
            if json.loads(line).get("record") == "verdict"
        ]
        return {
            "lines": len(self.raw_lines()),
            "verdict_lines": len(verdict_lines),
            "contains": {
                "guard_quote_not_found": "guard:quote_not_found" in raw,
                "guard_invalid_output": "guard:invalid_output" in raw,
                "guard_window": "guard:window" in raw,
                "method_model": '"method":"model"' in raw or '"method": "model"' in raw,
            },
            "versions": [entry["version"] for entry in verdict_lines],
            "verdicts": [entry["verdict"] for entry in verdict_lines],
            "methods": [entry["method"] for entry in verdict_lines],
        }

    def document(
        self,
        *,
        outcome: ExtractOutcome | None = None,
        verdict: VerdictVersion | None = None,
        error: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        claims = self.ledger.claims()
        version_map: dict[str, list[dict[str, Any]]] = {}
        for claim in claims:
            version_map[claim.claim_id] = [
                version.model_dump(mode="json") for version in self.ledger.verdicts(claim.claim_id)
            ]
        markers = {
            marker: any(marker in prompt for prompt in self.supervisor.prompts_for("validate"))
            for marker in self.spec.get("markers", ())
        }
        document: dict[str, Any] = {
            "scenario": self.spec.get("scenario"),
            "run_id": self.run_id,
            "source": {
                "source_id": self.source.source_id,
                "sha256": self.source.sha256,
                "chars": len(self.source.text),
            },
            "outcome": outcome.model_dump(mode="json") if outcome is not None else None,
            "verdict": verdict.model_dump(mode="json") if verdict is not None else None,
            "claims": [claim.model_dump(mode="json") for claim in claims],
            "verdicts": version_map,
            "ledger": self.ledger.summary().model_dump(mode="json"),
            "supported_texts": [claim.text for claim in self.ledger.supported_claims()],
            "events": [event.kind for event in self.trace.read(self.run_id)],
            "file": self.file_state(),
            "models": {
                "extract": [request.model for request in self.supervisor.requests if request.role == "extract"],
                "validate": [
                    request.model for request in self.supervisor.requests if request.role == "validate"
                ],
            },
            "requests": [
                {
                    "role": request.role,
                    "model": request.model,
                    "prompt_chars": request.prompt_chars,
                }
                for request in self.supervisor.requests
            ],
            "markers": markers,
            "checks": {
                "checked_against_source": (
                    verdict is None or verdict.checked_against_sha256 == self.source.sha256
                ),
                "evidence_offset_agrees": (
                    verdict is None
                    or verdict.evidence_offset is None
                    or self.source.text[
                        verdict.evidence_offset : verdict.evidence_offset
                        + len(verdict.evidence_quote or "")
                    ]
                    == verdict.evidence_quote
                ),
            },
            "error": dict(error) if error is not None else None,
        }
        if extra:
            document.update(dict(extra))
        return document


def window_snapshot() -> str:
    """A 13k-character document with three markers at three different ranges.

    ``HEAD-MARKER`` is inside the first 1200 characters, ``MIDDLE-MARKER`` is
    outside both the head and the window, ``TAIL-MARKER`` sits past the window's
    end. A case can therefore prove what the validator was and was not shown,
    rather than assuming it.
    """
    head = "HEAD-MARKER Acme is a European industrial group. "
    while len(head) < HEAD_CHARS + 400:
        head += "Acme operates in several markets. "
    middle = "MIDDLE-MARKER "
    while len(head) + len(middle) < WINDOW_CLAIM_AT:
        middle += "Background notes on the market. "
    claim = "Acme reported revenue of $4.2 billion for the fiscal year 2021. "
    tail = ""
    while len(head) + len(middle) + len(claim) + len(tail) < WINDOW_TAIL_AT:
        tail += "Closing notes for the reader. "
    tail += "TAIL-MARKER "
    while len(head) + len(middle) + len(claim) + len(tail) < WINDOW_MIN_CHARS:
        tail += "End notes. "
    return head + middle + claim + tail


def _fixture(spec: Mapping[str, Any], workdir: Path) -> _Fixture:
    settings = load_settings(environ={}, env_file=None)
    text = window_snapshot() if spec.get("long_snapshot") else str(spec["snapshot"])
    trace = TraceStore(workdir / "traces")
    run_id = trace.start_run("ledger")
    snapshots = SnapshotStore(workdir / "ledger")
    fetch_result = FetchResult(
        url=FIXTURE_URL,
        final_url=FIXTURE_URL,
        status=200,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=digest(text),
        text=text,
        text_chars=len(text),
        extractor_version="text-v1",
        extractor_ok=True,
    )
    captured = snapshots.put(fetch_result, trace=trace, run_id=run_id)
    source = SnapshotText(
        source_id=captured.source_id,
        sha256=captured.sha256,
        text=text,
    )
    ledger = LedgerStore(workdir / "ledger", run_id, trace=trace, snapshots=snapshots)
    supervisor = ScriptedSupervisor(spec.get("scripts", {}), settings)
    ctx = AgentContext(
        supervisor=supervisor,
        settings=settings,
        trace=trace,
        run_id=run_id,
        ledger=ledger,
    )
    ledger = ledger.with_validator(make_validator(ctx))
    ctx = replace(ctx, ledger=ledger)
    return _Fixture(
        spec=spec,
        workdir=workdir,
        settings=settings,
        trace=trace,
        run_id=run_id,
        source=source,
        snapshots=snapshots,
        ledger=ledger,
        supervisor=supervisor,
        ctx=ctx,
    )


def _extract(fixture: _Fixture) -> ExtractOutcome:
    return extract_claims(fixture.ctx, str(fixture.spec.get("question", "")), fixture.source)


def _validate(fixture: _Fixture, claim: Claim) -> VerdictVersion:
    return validate_claim(fixture.ctx, claim, fixture.source)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def _scene_extract_fabricated(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    return fixture.document(outcome=outcome)


def _scene_validate_fabricated(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    verdict = _validate(fixture, outcome.claims[0])
    return fixture.document(outcome=outcome, verdict=verdict)


def _scene_supported(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    verdict = _validate(fixture, outcome.claims[0])
    return fixture.document(outcome=outcome, verdict=verdict)


def _scene_challenge(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    claim = outcome.claims[0]
    first = _validate(fixture, claim)
    before = fixture.raw_lines()
    first_line = next(
        line
        for line in before
        if json.loads(line).get("record") == "verdict" and json.loads(line)["verdict"]["version"] == 1
    )
    second = fixture.ledger.challenge(claim)
    after = fixture.raw_lines()
    preserved = [
        line
        for line in after
        if json.loads(line).get("record") == "verdict" and json.loads(line)["verdict"]["version"] == 1
    ]
    extra = {
        "challenge": {
            "v1_verdict": first.verdict,
            "v2_verdict": second.verdict,
            "v1_line_preserved": preserved == [first_line],
            "lines_before": len(before),
            "lines_after": len(after),
            "versions": [version.version for version in fixture.ledger.verdicts(claim.claim_id)],
            "reasons": [version.reason for version in fixture.ledger.verdicts(claim.claim_id)],
        }
    }
    return fixture.document(outcome=outcome, verdict=second, extra=extra)


def _scene_offsets(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    claim = outcome.claims[0]
    verdict = _validate(fixture, claim)
    offset = claim.quote_offset
    extra = {
        "offsets": {
            "claim_slice_matches": fixture.source.text[offset : offset + len(claim.quote)] == claim.quote,
            "claim_quote": claim.quote,
            "claim_offset": offset,
            "verdict_slice_matches": verdict.evidence_offset is not None
            and fixture.source.text[
                verdict.evidence_offset : verdict.evidence_offset + len(verdict.evidence_quote or "")
            ]
            == verdict.evidence_quote,
            "verdict_offset": verdict.evidence_offset,
        }
    }
    return fixture.document(outcome=outcome, verdict=verdict, extra=extra)


def _scene_short_quote(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    verdict = _validate(fixture, outcome.claims[0]) if outcome.claims else None
    return fixture.document(outcome=outcome, verdict=verdict)


def _scene_challenge_snapshot(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    claim = outcome.claims[0]
    _validate(fixture, claim)
    lines_before = len(fixture.raw_lines())
    path = fixture.snapshots.text_path(fixture.source.sha256)
    if str(fixture.spec.get("damage", "missing")) == "missing":
        path.unlink()
    else:
        path.write_bytes(b"these are not the bytes the address names")
    error: Mapping[str, Any] | None = None
    try:
        fixture.ledger.challenge(claim)
    except LedgerSnapshotError as exc:
        error = {
            "kind": type(exc).__name__,
            "cause": exc.cause_kind,
            "message": str(exc),
        }
    extra = {"challenge_blocked": len(fixture.raw_lines()) == lines_before}
    return fixture.document(outcome=outcome, error=error, extra=extra)


def _scene_all_rejected(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    return fixture.document(outcome=outcome)


def _scene_window(fixture: _Fixture) -> dict[str, Any]:
    outcome = _extract(fixture)
    verdict = _validate(fixture, outcome.claims[0])
    return fixture.document(outcome=outcome, verdict=verdict)


_SCENARIOS: Final[dict[str, Callable[[_Fixture], dict[str, Any]]]] = {
    "extract_fabricated": _scene_extract_fabricated,
    "validate_fabricated": _scene_validate_fabricated,
    "supported": _scene_supported,
    "challenge": _scene_challenge,
    "offsets": _scene_offsets,
    "short_quote": _scene_short_quote,
    "challenge_snapshot": _scene_challenge_snapshot,
    "all_rejected": _scene_all_rejected,
    "window": _scene_window,
}


def run_ledger(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one ledger case and return a JSON document of what was observed."""
    scenario = str(spec.get("scenario", ""))
    handler = _SCENARIOS.get(scenario)
    if handler is None:
        raise ValueError(f"unknown ledger scenario {scenario!r}")
    fixture = _fixture(spec, Path(workdir))
    try:
        return handler(fixture)
    finally:
        fixture.trace.close()
