"""The run state: JSON round-trip, forward compatibility, derived claim ids."""

from __future__ import annotations

import json

from mas.contracts import derived_claim_id, new_claim_id
from mas.runtime.state import Counters, RunState, SourceRef

CLAIM_ID_PATTERN_CHARS = set("0123456789ABCDEFGHJKMNPQRSTVWXYZ")


def _state(**overrides: object) -> RunState:
    state = RunState.new("How did Acme's revenue change in 2021?", run_id="run_test")
    for key, value in overrides.items():
        setattr(state, key, value)
    return state


def test_a_state_round_trips_through_json() -> None:
    state = _state()
    state.sources.append(
        SourceRef(
            source_id="s_01M90RM4WMNRYCF223PDCRZDKG", url="https://example.test", sha256="a" * 64
        )
    )
    state.add_claims(["c_01M90RM4WMNRYCF223PDCRZDKG"])
    state.counters.model_calls = 3
    state.counters.verdicts["supported"] = 1

    restored = RunState.model_validate_json(state.model_dump_json())

    assert restored == state
    assert restored.sources[0].url == "https://example.test"
    assert restored.counters.verdicts == {"supported": 1}


def test_unknown_fields_are_preserved_and_missing_ones_default() -> None:
    raw = {
        "run_id": "run_forward",
        "future_field": {"nested": [1, 2, 3]},
        "status": "running",
    }
    state = RunState.model_validate(raw)

    assert state.mode == "research"
    assert state.completed_nodes == []
    assert state.counters.model_calls == 0
    assert state.phase == "created"
    dumped = json.loads(state.model_dump_json())
    assert dumped["future_field"] == {"nested": [1, 2, 3]}

    restored = RunState.model_validate_json(state.model_dump_json())
    assert restored.model_dump()["future_field"] == {"nested": [1, 2, 3]}


def test_counters_accept_unknown_fields_too() -> None:
    counters = Counters.model_validate({"model_calls": 2, "future_counter": 9})
    assert counters.model_calls == 2
    assert counters.model_dump()["future_counter"] == 9


def test_a_derived_claim_id_is_stable_and_shaped_like_a_claim_id() -> None:
    first = derived_claim_id("s_01M90RM4WMNRYCF223PDCRZDKG", "Acme grew 12% in 2021.")
    second = derived_claim_id("s_01M90RM4WMNRYCF223PDCRZDKG", "Acme grew 12% in 2021.")
    spaced = derived_claim_id("s_01M90RM4WMNRYCF223PDCRZDKG", "Acme  grew\n12% in 2021.")
    other_source = derived_claim_id("s_01M90RM4WMNRYCF223PDCRZDKI", "Acme grew 12% in 2021.")

    assert first == second == spaced
    assert first != other_source
    assert first.startswith("c_")
    assert len(first) == 28
    assert set(first[2:]) <= CLAIM_ID_PATTERN_CHARS
    # The record's own pattern is what a phase-4 reader will enforce.
    from mas.ledger.models import Claim

    assert Claim.model_fields["claim_id"].metadata


def test_a_random_claim_id_is_still_a_ulid() -> None:
    claim_id = new_claim_id()
    assert claim_id.startswith("c_")
    assert len(claim_id) == 28
    assert claim_id != new_claim_id()


def test_sources_and_counters_track_fetch_failures_honestly() -> None:
    state = _state()
    state.add_source(SourceRef(source_id="s_ok", url="https://ok.test", sha256="b" * 64))
    state.add_source(SourceRef(source_id="s_bad", url="https://bad.test", error="timeout: 20s"))
    assert state.counters.sources_fetched == 1
    assert state.counters.sources_failed == 1
    assert state.sources[1].ok is False
    assert state.sources[0].ok is True


def test_time_stamps_are_utc_with_a_z_suffix() -> None:
    state = _state()
    assert state.started_at.endswith("Z")
    state.touch()
    assert state.updated_at.endswith("Z")
