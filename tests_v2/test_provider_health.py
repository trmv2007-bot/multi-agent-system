"""The provider chain's memory across runs: order, cooldown, and a safe file."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from mas.tools.provider_health import (
    HEALTH_FILE,
    ProviderDeferral,
    ProviderHealth,
    ProviderHealthStore,
)
from mas.tools.search import (
    PROVIDER_CHAIN,
    PROVIDER_DUCKDUCKGO_HTML,
    PROVIDER_DUCKDUCKGO_LITE,
    PROVIDER_MOJEEK,
    SearchAttempt,
    run_search_chain,
    search_tool,
)

FIXTURES = Path(__file__).parent.parent / "mas" / "evals" / "fixtures" / "search"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _transport(html: str, lite: str, mojeek: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            name = html
        elif request.url.host == "lite.duckduckgo.com":
            name = lite
        else:
            name = mojeek
        return httpx.Response(200, text=_page(name), headers={"content-type": "text/html"})

    return httpx.MockTransport(handler)


CHALLENGE = _transport(
    "duckduckgo_html_challenge.html",
    "duckduckgo_lite_challenge.html",
    "mojeek_challenge.html",
)
LITE_SERVES = _transport(
    "duckduckgo_html_challenge.html",
    "duckduckgo_lite_results.html",
    "mojeek_results.html",
)
QUERY = "US battery electric vehicle sales 2024"


class _Clock:
    """A clock the test moves: the cooldown is the only thing time is for."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _store(tmp_path: Path, clock: _Clock | None = None, *, cooldown_s: float = 600.0):
    return ProviderHealthStore(
        tmp_path / HEALTH_FILE, cooldown_s=cooldown_s, clock=clock or _Clock()
    )


def _attempt(provider: str, state: str) -> SearchAttempt:
    return SearchAttempt(provider=provider, state=state)  # type: ignore[arg-type]


# -- the file ---------------------------------------------------------------


def test_a_missing_file_is_no_memory(tmp_path: Path) -> None:
    assert _store(tmp_path).load() == {}


def test_a_corrupt_file_is_no_memory_and_never_a_crash(tmp_path: Path) -> None:
    path = tmp_path / HEALTH_FILE
    path.write_text("{not json at all", encoding="utf-8")
    store = _store(tmp_path)
    assert store.load() == {}
    chain, deferred = store.order(PROVIDER_CHAIN)
    assert chain == list(PROVIDER_CHAIN)
    assert deferred == ()


def test_a_file_with_the_wrong_shape_is_no_memory(tmp_path: Path) -> None:
    (tmp_path / HEALTH_FILE).write_text(
        json.dumps({"providers": {"mojeek": {"consecutive_challenges": "many"}}}),
        encoding="utf-8",
    )
    assert _store(tmp_path).load() == {}


def test_the_memory_is_written_atomically_and_reads_back(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.record([_attempt(PROVIDER_MOJEEK, "challenged")])
    payload = json.loads((tmp_path / HEALTH_FILE).read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert payload["providers"]["mojeek"]["consecutive_challenges"] == 1
    assert payload["providers"]["mojeek"]["last_challenge_at"] > 0
    assert not list(tmp_path.glob("*.tmp"))
    reread = _store(tmp_path).load()
    assert reread[PROVIDER_MOJEEK].consecutive_challenges == 1


def test_a_write_that_cannot_land_is_dropped_not_raised(tmp_path: Path) -> None:
    blocked = tmp_path / "health" / HEALTH_FILE
    blocked.parent.mkdir()
    blocked.write_text("", encoding="utf-8")
    store = ProviderHealthStore(blocked.parent, clock=_Clock())
    store.path = blocked.parent  # a directory is not a file: the write must fail quietly
    store.record([_attempt(PROVIDER_MOJEEK, "challenged")])


# -- ordering ---------------------------------------------------------------


def test_a_challenged_provider_is_tried_last_on_the_next_pass(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)
    first, _ = store.order(PROVIDER_CHAIN)
    assert first == list(PROVIDER_CHAIN)

    store.record([_attempt(PROVIDER_DUCKDUCKGO_HTML, "challenged")])
    second, deferred = store.order(PROVIDER_CHAIN)
    assert [provider.name for provider in second] == [
        PROVIDER_DUCKDUCKGO_LITE,
        PROVIDER_MOJEEK,
        PROVIDER_DUCKDUCKGO_HTML,
    ]
    assert [item.provider for item in deferred] == [PROVIDER_DUCKDUCKGO_HTML]
    assert "cooling for 10 min" in deferred[0].reason
    assert deferred[0].consecutive_challenges == 1


def test_the_cooldown_expiry_restores_the_providers_position(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock, cooldown_s=600.0)
    store.record([_attempt(PROVIDER_MOJEEK, "challenged")])
    assert [p.name for p in store.order(PROVIDER_CHAIN)[0]][-1] == PROVIDER_MOJEEK
    clock.now += 601
    chain, deferred = store.order(PROVIDER_CHAIN)
    assert chain == list(PROVIDER_CHAIN)
    assert deferred == ()


def test_a_success_after_a_challenge_clears_the_cooldown_immediately(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)
    store.record([_attempt(PROVIDER_MOJEEK, "challenged")])
    clock.now += 30
    store.record([_attempt(PROVIDER_MOJEEK, "ok")])
    chain, deferred = store.order(PROVIDER_CHAIN)
    assert chain == list(PROVIDER_CHAIN)
    assert deferred == ()
    assert store.load()[PROVIDER_MOJEEK].consecutive_challenges == 0


def test_a_challenge_streak_is_counted_and_named(tmp_path: Path) -> None:
    clock = _Clock()
    store = _store(tmp_path, clock)
    for _ in range(3):
        store.record([_attempt(PROVIDER_MOJEEK, "challenged")])
        clock.now += 60
    deferred = store.order(PROVIDER_CHAIN)[1]
    assert deferred[0].consecutive_challenges == 3
    assert "3 in a row" in deferred[0].reason


@pytest.mark.parametrize("state", ["http_error", "error", "empty"])
def test_a_transport_failure_does_not_demote_a_provider(tmp_path: Path, state: str) -> None:
    store = _store(tmp_path)
    store.record([_attempt(PROVIDER_MOJEEK, state)])
    assert store.load() == {}
    chain, deferred = store.order(PROVIDER_CHAIN)
    assert chain == list(PROVIDER_CHAIN)
    assert deferred == ()


# -- the chain --------------------------------------------------------------


def test_the_chain_records_the_challenge_and_moves_the_provider_next_time(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    first = run_search_chain(QUERY, transport=LITE_SERVES, health=store)
    assert first.state == "ok"
    assert first.provider == PROVIDER_DUCKDUCKGO_LITE
    assert first.deferred == ()
    assert [attempt.state for attempt in first.attempts] == ["challenged", "ok"]

    second = run_search_chain(QUERY, transport=LITE_SERVES, health=store)
    assert [attempt.provider for attempt in second.attempts] == [PROVIDER_DUCKDUCKGO_LITE]
    assert [attempt.state for attempt in second.attempts] == ["ok"]
    assert [item.provider for item in second.deferred] == [PROVIDER_DUCKDUCKGO_HTML]


def test_a_single_healthy_provider_still_serves_when_the_others_cool(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.record(
        [
            _attempt(PROVIDER_DUCKDUCKGO_HTML, "challenged"),
            _attempt(PROVIDER_DUCKDUCKGO_LITE, "challenged"),
        ]
    )
    outcome = run_search_chain(
        QUERY,
        transport=_transport(
            "duckduckgo_html_results.html",
            "duckduckgo_lite_results.html",
            "mojeek_results.html",
        ),
        health=store,
    )
    assert outcome.state == "ok"
    assert outcome.provider == PROVIDER_MOJEEK
    assert [attempt.provider for attempt in outcome.attempts] == [PROVIDER_MOJEEK]
    assert {item.provider for item in outcome.deferred} == {
        PROVIDER_DUCKDUCKGO_HTML,
        PROVIDER_DUCKDUCKGO_LITE,
    }


def test_every_provider_cooling_is_still_every_provider_tried(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.record([_attempt(name, "challenged") for name in (p.name for p in PROVIDER_CHAIN)])
    outcome = run_search_chain(QUERY, transport=CHALLENGE, health=store)
    assert outcome.state == "search_unavailable"
    assert [attempt.provider for attempt in outcome.attempts] == list(
        provider.name for provider in PROVIDER_CHAIN
    )
    assert len(outcome.deferred) == len(PROVIDER_CHAIN)


def test_the_tool_without_a_store_is_the_phase_18_chain() -> None:
    from mas.tools.search import SEARCH_TOOL

    assert search_tool() is SEARCH_TOOL


def test_the_tool_with_a_store_carries_the_memory(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.record([_attempt(PROVIDER_DUCKDUCKGO_HTML, "challenged")])
    tool = search_tool(store)
    outcome = tool.fn(QUERY, max_results=6, timeout_s=5.0)
    assert outcome.state in {"ok", "search_unavailable"}


def test_the_run_state_records_the_deferral(tmp_path: Path) -> None:
    from mas.runtime.searching import record_search
    from mas.runtime.state import RunState

    store = _store(tmp_path)
    store.record([_attempt(PROVIDER_MOJEEK, "challenged")])
    outcome = run_search_chain(QUERY, transport=LITE_SERVES, health=store)
    state = RunState.new(QUERY, run_id=outcome.query)
    emitted: list[tuple[str, dict[str, object]]] = []

    class _Ctx:
        def emit(self, kind: str, payload: dict[str, object]) -> None:
            emitted.append((kind, payload))

    record_search(state, _Ctx(), outcome)  # type: ignore[arg-type]
    assert [item.provider for item in state.search.deferred] == [PROVIDER_MOJEEK]
    assert state.search.deferred[0].passes == 1
    assert "deprioritised mojeek" in state.search.line()
    kinds = [kind for kind, _ in emitted]
    assert "search.health" in kinds
    payload = next(payload for kind, payload in emitted if kind == "search.health")
    assert payload["deferred"] == [PROVIDER_MOJEEK]
    assert payload["tried"][0] == PROVIDER_DUCKDUCKGO_HTML


def test_the_health_file_is_shared_by_every_run_on_the_machine(tmp_path: Path) -> None:
    clock = _Clock()
    first = _store(tmp_path, clock)
    first.record([_attempt(PROVIDER_MOJEEK, "challenged")])
    second = _store(tmp_path, clock)
    assert second.load()[PROVIDER_MOJEEK].last_challenge_at == clock.now
    hook = ProviderDeferral(provider=PROVIDER_MOJEEK, reason="cooling")
    assert hook.provider == PROVIDER_MOJEEK
    assert ProviderHealth(provider=PROVIDER_MOJEEK).consecutive_challenges == 0
