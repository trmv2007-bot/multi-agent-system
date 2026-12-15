"""Which eval suites exist, which are live, and what each one measures.

Every suite is offline unless it is named here as live. That default is
deliberate: adding a suite must never make CI reach the network by accident,
and a live suite that someone forgets to register is discovered unmeasured
(exit 3) rather than silently passed.
"""

from __future__ import annotations

from typing import Final

LIVE_SUITES: Final[frozenset[str]] = frozenset({"research", "verify-live", "extraction"})

DESCRIPTIONS: Final[dict[str, str]] = {
    "smoke": "the harness, trace store and fault injector agree",
    "providers": "scripted provider faults in, honest outcomes out",
    "tools": "fetch, text extraction, snapshots and the registry gate",
    "ledger": "the quote guard, verdict versions and an honest summary",
    "consistency": "cross-claim signatures, conflicts and how the writer handled them",
    "search": "the provider chain, rotation, and blocked-versus-empty on saved pages",
    "queries": "the deterministic query shaper: real questions, the budget and the cap",
    "contested": "which questions have two sides, and which side the evidence is on",
    "doctor": "the pre-flight report: all green, a blocked search, a missing key",
    "breadth": "the bounded wider search, its caps, its honest non-outcomes",
    "deep": "a deep run's breadth, its site spread, its budget stop and its census",
    "cache": "a second run over the same page costs no request, and knows its age",
    "follow_up": "a follow-up reuses captures, fetches what is new, and inherits no claims",
    "export": "one answer as one file: every cited quote, source and disclosure inside it",
    "reuse": "an extraction is paid for once, reused with provenance, and retried once",
    "runtime": "persistence, resume, cancel, failure and replay",
    "build": "build mode end to end, offline with the scripted model",
    "computer": "the computer-use permission gate, offline on a fake desktop",
    "verify-live": "adversarial claims judged by a real model, live",
    "extraction": "the same text extracted repeatedly, live, with its variance measured",
    "research": "six live questions, graded on their own evidence trail",
}


def mode_of(suite: str) -> str:
    """``live`` when the suite needs the network, ``offline`` otherwise."""
    return "live" if suite in LIVE_SUITES else "offline"


def description_of(suite: str) -> str:
    return DESCRIPTIONS.get(suite, "")
