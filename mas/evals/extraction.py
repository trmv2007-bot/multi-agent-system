"""The ``extraction`` suite: how stable the claim set is, measured not asserted.

Phase 15 ran the same question twice. Three page texts with identical sha256
produced 2-4 claims each in 30-58 s on one run and 1 claim each in 1.8-5.2 s on
the next, on the same pooled route. Claim coverage is the input to every check
that follows — fewer claims means fewer conflicts, fewer corroborations and a
thinner answer — so this suite asks the extraction the question the rest of the
system depends on: *given the same text, prompt and model, does it produce the
same claims?*

One case per fixture, three attempts each; each attempt gets its own ledger so
nothing is reused and every attempt is a real call:

======  =====================================================================
news    a news page with five factual sentences (figures, a period, an entity)
tables  a statistics page whose facts live in table rows
dense   a single dense paragraph with several nested figures
======  =====================================================================

Per fixture the case reports:

* ``counts`` — the claims kept on each attempt;
* ``jaccard`` — the normalised-text overlap between every pair of attempts
  (1.0 = the same claim set), with ``jaccard_min`` and ``jaccard_mean``;
* ``wall_ms`` — the wall clock of each attempt;
* ``models`` and ``temperature`` — what was asked, and how.

**It is a live suite.** Without ``--allow-network`` every case is honestly
unmeasured and ``--expect-unmeasured`` makes that the CI gate. With it, the real
gateway answers: the numbers are recorded and never asserted against a threshold
the provider cannot meet. The stub provider's exact stability (Jaccard 1.0 on
every fixture) is pinned by ``tests_v2/test_extraction_stability.py``, which runs
this same runner with the scripted model — so a change that makes the *pipeline*
nondeterministic fails there, offline, while the model's own variance is
measured here.

Case spec keys: ``fixture`` (``news``, ``tables`` or ``dense``) and ``attempts``
(default 3).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from mas.agents.context import AgentContext
from mas.agents.extractor import EXTRACTION_TEMPERATURE, extract_claims
from mas.contracts import digest, utc_now
from mas.evals.ledger import ScriptedSupervisor
from mas.ledger.models import SnapshotText
from mas.ledger.snapshots import SnapshotStore
from mas.ledger.store import LedgerStore
from mas.settings import Settings, load_settings
from mas.supervisor import Supervisor
from mas.tools.fetch import FetchResult
from mas.trace import TraceStore

DEFAULT_ATTEMPTS: Final = 3
QUESTION: Final = "What does this document state?"


@dataclass(frozen=True)
class _Fixture:
    name: str
    text: str
    claims: tuple[dict[str, str], ...]


NEWS: Final = _Fixture(
    name="news",
    text=(
        "Acme Corporation reported revenue of 4.2 billion dollars for the fiscal "
        "year 2021, up 12% from 3.75 billion dollars a year earlier. The cloud "
        "business grew 31% over the same period and accounted for 38% of total "
        "revenue, up from 29% in 2020. Hardware sales were flat at 1.6 billion "
        "dollars. Chief executive Mara Ellison said the shift toward subscription "
        "revenue was the main reason margins improved. Acme expects cloud revenue "
        "to keep growing through 2022, though more slowly. The company's shares "
        "rose 4% on the day the results were published."
    ),
    claims=(
        {
            "text": "Acme reported revenue of 4.2 billion dollars in fiscal 2021, up 12%.",
            "quote": "revenue of 4.2 billion dollars for the fiscal year 2021",
        },
        {
            "text": "Acme's cloud business grew 31% in the same period.",
            "quote": "The cloud business grew 31% over the same period",
        },
        {
            "text": "Cloud revenue was 38% of Acme's total revenue in 2021.",
            "quote": "accounted for 38% of total revenue",
        },
    ),
)

TABLES: Final = _Fixture(
    name="tables",
    text=(
        "Regional vehicle registrations, 2024\n"
        "Region | Registrations | Share of total\n"
        "North | 1,240,000 | 41.2%\n"
        "South | 985,000 | 32.7%\n"
        "East | 512,000 | 17.0%\n"
        "West | 273,000 | 9.1%\n"
        "Total | 3,010,000 | 100%\n"
        "The total rose 6.4% from 2023. The north region remained the largest "
        "market for the third consecutive year. Registrations in the east fell "
        "2.1% as several dealers closed. The table was compiled by the national "
        "transport office from county records and published in March 2025. The "
        "office said the figures are provisional and may be revised in June."
    ),
    claims=(
        {
            "text": "The north region recorded 1,240,000 registrations, 41.2% of the total.",
            "quote": "North | 1,240,000 | 41.2%",
        },
        {
            "text": "Total vehicle registrations in 2024 were 3,010,000.",
            "quote": "Total | 3,010,000 | 100%",
        },
        {
            "text": "Registrations rose 6.4% from 2023.",
            "quote": "The total rose 6.4% from 2023.",
        },
    ),
)

DENSE: Final = _Fixture(
    name="dense",
    text=(
        "Between 2019 and 2024 the coastal authority spent 812 million dollars on "
        "flood defences, of which 63% went to tidal barriers and 22% to drainage, "
        "while the number of properties at high flood risk fell from 48,000 to "
        "31,500 and the authority's own audit office warned that a further 190 "
        "million dollars would be needed to reach the 2027 target, a figure the "
        "authority disputes, saying that 140 million dollars of the programme was "
        "already committed and that the remaining works would be funded from the "
        "2026 settlement, which the audit office has not yet reviewed."
    ),
    claims=(
        {
            "text": "The coastal authority spent 812 million dollars on flood defences between 2019 and 2024.",
            "quote": "the coastal authority spent 812 million dollars on flood defences",
        },
        {
            "text": "63% of that spending went to tidal barriers and 22% to drainage.",
            "quote": "63% went to tidal barriers and 22% to drainage",
        },
        {
            "text": "The number of properties at high flood risk fell from 48,000 to 31,500.",
            "quote": "the number of properties at high flood risk fell from 48,000 to 31,500",
        },
    ),
)

FIXTURES: Final[dict[str, _Fixture]] = {fixture.name: fixture for fixture in (NEWS, TABLES, DENSE)}


def run_extraction(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one fixture several times and return the measured stability.

    A live suite's contract: without ``allow_network`` the case is honestly
    unmeasured rather than quietly answered by the scripted model.
    """
    fixture = FIXTURES.get(str(spec.get("fixture", "")))
    if fixture is None:
        raise ValueError(f"unknown extraction fixture {spec.get('fixture')!r}")
    if not spec.get("allow_network"):
        return unmeasured(spec, "no network: a live case was not measured here")
    settings = load_settings()
    if settings.provider != "gateway":
        return unmeasured(
            spec,
            f"MAS_PROVIDER={settings.provider!r}: a scripted provider cannot measure "
            "a live case; unset it to run against the gateway",
        )
    return measure(
        fixture.name,
        attempts=max(1, int(spec.get("attempts", DEFAULT_ATTEMPTS))),
        allow_network=True,
        workdir=Path(workdir),
    )


def measure(
    fixture_name: str,
    *,
    attempts: int,
    allow_network: bool,
    workdir: Path,
) -> dict[str, Any]:
    """Run one fixture ``attempts`` times and return the measured stability."""
    fixture = FIXTURES[fixture_name]
    root = Path(workdir)
    runs = [_attempt(root, fixture, index, allow_network) for index in range(attempts)]
    sets = [set(run["claims"]) for run in runs]
    pairs = [
        {"a": first, "b": second, "jaccard": _jaccard(sets[first], sets[second])}
        for first in range(attempts)
        for second in range(first + 1, attempts)
    ]
    values = [pair["jaccard"] for pair in pairs]
    return {
        "fixture": fixture.name,
        "allow_network": allow_network,
        "attempts": attempts,
        "temperature": EXTRACTION_TEMPERATURE,
        "chars": len(fixture.text),
        "counts": [run["kept"] for run in runs],
        "wall_ms": [run["wall_ms"] for run in runs],
        "models": [run["model"] for run in runs],
        "claims": [run["claims"] for run in runs],
        "jaccard": [round(value, 6) for value in values],
        "jaccard_min": round(min(values), 6) if values else 1.0,
        "jaccard_mean": round(sum(values) / len(values), 6) if values else 1.0,
        "stable_counts": len(set(run["kept"] for run in runs)) == 1,
    }


def _attempt(root: Path, fixture: _Fixture, index: int, allow_network: bool) -> dict[str, Any]:
    """One extraction, in its own ledger so no attempt can reuse another's work."""
    workdir = root / f"{fixture.name}-{index}"
    settings = _live_settings(workdir) if allow_network else _stub_settings(workdir)
    trace = TraceStore(settings.trace_dir)
    run_id = trace.start_run("extraction")
    snapshots = SnapshotStore(settings.ledger_dir, trace=trace, run_id=run_id)
    fetch = FetchResult(
        url=f"https://fixture.test/extraction/{fixture.name}",
        final_url=f"https://fixture.test/extraction/{fixture.name}",
        status=200,
        content_type="text/plain",
        fetched_at=utc_now(),
        body_sha256=digest(fixture.text),
        text=fixture.text,
        text_chars=len(fixture.text),
        extractor_version="text-v1",
        extractor_ok=True,
    )
    captured = snapshots.put(fetch, trace=trace, run_id=run_id)
    snapshot = SnapshotText(
        source_id=captured.source_id, sha256=captured.sha256, text=fixture.text
    )
    ledger = LedgerStore(settings.ledger_dir, run_id, trace=trace, snapshots=snapshots)
    supervisor = (
        Supervisor(settings, trace=trace, run_id=run_id)
        if allow_network
        else ScriptedSupervisor({"extract": [{"payload": {"claims": list(fixture.claims)}}]}, settings)
    )
    ctx = AgentContext(
        supervisor=supervisor,
        settings=settings,
        trace=trace,
        run_id=run_id,
        ledger=ledger,
    )
    try:
        outcome = extract_claims(ctx, QUESTION, snapshot, max_claims=8)
    finally:
        trace.close()
    return {
        "kept": outcome.kept,
        "wall_ms": outcome.latency_ms,
        "model": outcome.extracted_by,
        "claims": sorted({_normalise(claim.text) for claim in outcome.claims}),
        "retried": outcome.retried,
    }


def _stub_settings(workdir: Path) -> Settings:
    base = load_settings(environ={"MAS_PROVIDER": "stub"}, env_file=None)
    return _scoped(base, workdir)


def _live_settings(workdir: Path) -> Settings:
    return _scoped(load_settings(), workdir)


def _scoped(base: Settings, workdir: Path) -> Settings:
    return base.model_copy(
        update={
            "trace_dir": workdir / "traces",
            "ledger_dir": workdir / "ledger",
            "state_dir": workdir / "state",
        }
    )


def _normalise(text: str) -> str:
    return " ".join(text.split()).casefold()


def _jaccard(first: set[str], second: set[str]) -> float:
    union = first | second
    if not union:
        return 1.0
    return len(first & second) / len(union)


def unmeasured(spec: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """A document whose measured fields are absent, so every check is unmeasured.

    Returned by callers that cannot measure here (no gateway configured); the
    suite's cases are live, so CI runs them with ``--expect-unmeasured``.
    """
    return {"fixture": spec.get("fixture"), "allow_network": False, "unmeasured": reason}


__all__: Sequence[str] = ("DEFAULT_ATTEMPTS", "FIXTURES", "run_extraction", "unmeasured")
