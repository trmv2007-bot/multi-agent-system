"""Follow-ups: a new question standing on an earlier run's captured evidence.

These cases run the real graph twice - a parent, then a child - over a scripted
web that logs every fetch. The model is a script, so the assertions are about
the runtime's decisions, never about a model's mood: which captures were
inherited, which pages were fetched, and which claims the child was allowed to
keep.

The hazard these cases exist for is v1's: a follow-up answer that carried the
previous turn's claims. The last case puts a parent's true claim in front of a
child question it does not answer and asserts, over both the answer text and
the claim ids, that none of it crossed.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest

from mas.api.errors import ApiError
from mas.api.manager import RunManager
from mas.contracts import digest
from mas.evals.runtime import (
    SECOND_PAGE,
    SNAPSHOT_TEXT,
    URL_A,
    URL_B,
    ScriptedProvider,
    ScriptedStep,
    fixture_settings,
    open_stores,
    scripted_registry,
)
from mas.runtime.engine import Graph, RunStore
from mas.runtime.research import research_context, research_nodes
from mas.runtime.state import RunState
from mas.settings import Settings
from mas.supervisor import Supervisor
from mas.trace import TraceStore

QUESTION = "How did Acme's revenue change in 2021?"
CHILD_PEOPLE = "How many people does Acme employ across Europe?"
CHILD_NEW = "What was Acme's revenue in 2022?"
CHILD_CLOUD = "What did Acme say about cloud services in 2021?"

CLAIM_A = "Acme reported revenue of 4.2 billion dollars in fiscal 2021."
QUOTE_A = "revenue of 4.2 billion dollars for the fiscal year 2021"
CLAIM_B = "Acme's cloud business grew faster than hardware in 2021."
QUOTE_B = "cloud services grew faster than the hardware business"

PEOPLE_URL = "https://fixture.test/acme-people"
"""A page the child may need: not captured by the parent."""
PEOPLE_TEXT = "Acme employs about 18,000 people across Europe, the company said."
PEOPLE_CLAIM = "Acme employs about 18,000 people across Europe."
PEOPLE_QUOTE = "Acme employs about 18,000 people across Europe"

NEW_URL = "https://fixture.test/acme-2022"
NEW_TEXT = "Acme reported revenue of 5.1 billion dollars for the fiscal year 2022."
NEW_CLAIM = "Acme reported revenue of 5.1 billion dollars for the fiscal year 2022."
NEW_QUOTE = "revenue of 5.1 billion dollars for the fiscal year 2022"

CLOUD_CLAIM = "Acme said its cloud services business grew faster than hardware in 2021."
CLOUD_QUOTE = "cloud services business grew faster than hardware"

MARKER = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")


def markers(text: str) -> list[str]:
    return MARKER.findall(text)


def _claim_payload(*pairs: tuple[str, str]) -> str:
    return json.dumps({"claims": [{"text": text, "quote": quote} for text, quote in pairs]})


def _verdict(quote: str, verdict: str = "supported") -> dict[str, str]:
    return {
        "verdict": verdict,
        "reason": "The quote states what the claim says.",
        "evidence_quote": quote,
    }


def _answer_from(*lines: tuple[str, str]) -> Any:
    """A writer that composes the answer from fixed sentences and cited ids.

    The first id the prompt offers goes to the first sentence, and so on; the
    ids come from the claims the writer was handed, so a sentence can only cite
    a claim this run supported.
    """

    def compose(prompt: str) -> str:
        ids = markers(prompt)
        sentences = []
        for index, (sentence, _) in enumerate(lines):
            marker = f" [{ids[index]}]" if index < len(ids) else ""
            sentences.append(f"{sentence}{marker}")
        return " ".join(sentences)

    return compose


def _parent_answer(prompt: str) -> str:
    ids = markers(prompt)
    first = ids[0] if ids else ""
    second = ids[1] if len(ids) > 1 else first
    return (
        f"Acme reported revenue of 4.2 billion dollars in fiscal 2021 [{first}] "
        f"Its cloud business grew faster than hardware that year [{second}]. "
        "Both findings come from the captured pages."
    )


def _parent_steps() -> list[ScriptedStep]:
    return [
        ScriptedStep(match="Return the JSON object", payload={"queries": ["acme revenue 2021"]}),
        ScriptedStep(
            match="Acme Corporation reported revenue",
            text=_claim_payload((CLAIM_A, QUOTE_A)),
        ),
        ScriptedStep(
            match="Acme published its annual review",
            text=_claim_payload((CLAIM_B, QUOTE_B)),
        ),
        ScriptedStep(match=CLAIM_A, payload=_verdict(QUOTE_A)),
        ScriptedStep(match=CLAIM_B, payload=_verdict(QUOTE_B)),
        ScriptedStep(match="Write the answer now", text_for=_parent_answer),
    ]


def run_research(
    settings: Settings,
    *,
    question: str,
    steps: list[ScriptedStep],
    registry: Any,
    follow_up_of: str = "",
) -> tuple[RunState, str]:
    """One real research graph over the scripted model and web."""
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", digest(question))
        state = RunState.new(question, mode="research", run_id=run_id)
        state.follow_up_of = follow_up_of
        store.create_run(state)
        supervisor = Supervisor(
            settings, providers={"gateway": ScriptedProvider(steps)}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=registry,
            supervisor=supervisor,
            breadth=False,
            follow_up_of=follow_up_of or None,
        )
        final = asyncio.run(Graph(research_nodes(breadth=False), ctx).run(state))
    return final, run_id


def test_the_parent_leaves_a_ledger_a_child_can_stand_on(tmp_path: Path) -> None:
    from mas.runtime.inheritance import resolve_follow_up

    settings = fixture_settings(tmp_path)
    parent, parent_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )
    assert parent.status == "succeeded"
    assert [source.source_id for source in parent.sources if source.ok] and len(parent.claims) == 2
    # The parent is finished, so a follow-up may resolve it.
    resolved = resolve_follow_up(RunStore(settings.state_dir).load_state, parent_id)
    assert resolved.run_id == parent_id
    assert resolved.claim_ids == frozenset(parent.claims)
    assert len(resolved.captures) == 2


def test_a_follow_up_reuses_a_parent_capture_instead_of_fetching_it(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    parent, parent_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )
    fetch_log: list[str] = []
    child, child_id = run_research(
        settings,
        question=CHILD_PEOPLE,
        steps=[
            ScriptedStep(match="Follow-up question", payload={"queries": ["acme people europe"]}),
            ScriptedStep(
                match="Acme Corporation reported revenue",
                text=_claim_payload((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
            ScriptedStep(match=PEOPLE_CLAIM, payload=_verdict(PEOPLE_QUOTE)),
            ScriptedStep(
                match="Write the answer now",
                text_for=_answer_from((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
        ],
        registry=scripted_registry(
            pages={},
            # The one page it might fetch is already the parent's capture, so
            # the search result must not become a second capture or a request.
            results={"acme people europe": [URL_A]},
            fetch_log=fetch_log,
        ),
        follow_up_of=parent_id,
    )
    assert child.status == "succeeded", child.error
    assert fetch_log == []
    assert child.follow_up is not None
    assert child.follow_up.reused == 1
    assert child.follow_up.fetched == 0
    assert child.follow_up.parent_run_id == parent_id
    inherited = [source for source in child.sources if source.inherited_from]
    assert len(inherited) == 1
    parent_url_a = next(source for source in parent.sources if source.url == URL_A)
    assert inherited[0].source_id == parent_url_a.source_id
    assert inherited[0].sha256 == parent_url_a.sha256
    assert inherited[0].inherited_from == parent_id
    kinds = [event.kind for event in TraceStore(settings.trace_dir).read(child_id)]
    assert "follow_up.inherited" in kinds
    reused = [
        event.payload
        for event in TraceStore(settings.trace_dir).read(child_id)
        if event.kind == "source.reused"
    ]
    assert any(getattr(payload, "inherited_from", "") == parent_id for payload in reused)
    # The child's answer cites the claim it made from the inherited page.
    assert markers(child.answer.text if child.answer else "")
    assert "employ" in (child.answer.text if child.answer else "")


def test_a_follow_up_that_needs_new_evidence_fetches_it(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    _, parent_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )
    fetch_log: list[str] = []
    child, _ = run_research(
        settings,
        question=CHILD_NEW,
        steps=[
            ScriptedStep(match="Follow-up question", payload={"queries": ["acme revenue 2022"]}),
            ScriptedStep(
                match="Acme reported revenue of 5.1 billion dollars",
                text=_claim_payload((NEW_CLAIM, NEW_QUOTE)),
            ),
            ScriptedStep(match=NEW_CLAIM, payload=_verdict(NEW_QUOTE)),
            ScriptedStep(
                match="Write the answer now",
                text_for=_answer_from((NEW_CLAIM, NEW_QUOTE)),
            ),
        ],
        registry=scripted_registry(
            pages={NEW_URL: NEW_TEXT},
            results={"acme revenue 2022": [NEW_URL]},
            fetch_log=fetch_log,
        ),
        follow_up_of=parent_id,
    )
    assert child.status == "succeeded", child.error
    assert fetch_log == [NEW_URL]
    assert child.follow_up is not None
    assert child.follow_up.reused == 0
    assert child.follow_up.fetched == 1
    assert child.follow_up.skips.get("not_relevant")
    assert all(not source.inherited_from for source in child.sources)
    assert child.answer is not None and "5.1" in child.answer.text


def test_a_child_never_inherits_a_parent_claim(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    parent, parent_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )
    parent_answer = parent.answer.text if parent.answer else ""
    assert "4.2 billion" in parent_answer
    fetch_log: list[str] = []
    child, child_id = run_research(
        settings,
        question=CHILD_PEOPLE,
        steps=[
            ScriptedStep(match="Follow-up question", payload={"queries": ["acme people europe"]}),
            # The child re-extracts the parent's page and produces BOTH the
            # parent's true revenue claim and its own people claim. The revenue
            # claim answers a question the child did not ask, and the parent
            # already holds it: it must not cross.
            ScriptedStep(
                match="Acme Corporation reported revenue",
                text=_claim_payload((CLAIM_A, QUOTE_A), (PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
            ScriptedStep(match=PEOPLE_CLAIM, payload=_verdict(PEOPLE_QUOTE)),
            ScriptedStep(
                match="Write the answer now",
                text_for=_answer_from((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
        ],
        registry=scripted_registry(
            pages={},
            results={"acme people europe": [URL_A]},
            fetch_log=fetch_log,
        ),
        follow_up_of=parent_id,
    )
    assert child.status == "succeeded", child.error
    answer = child.answer.text if child.answer else ""
    assert child.follow_up is not None
    assert child.follow_up.claims_dropped == 1
    assert child.follow_up.claims_validated == 1
    # None of the parent's claims crossed, by id or by text.
    assert set(child.claims).isdisjoint(parent.claims)
    answered = set(markers(answer))
    assert answered
    assert answered.isdisjoint(parent.claims)
    assert answered <= set(child.claims)
    for text in (CLAIM_A, CLAIM_B):
        assert text not in answer
    assert "4.2 billion" not in answer
    # The claim the child made itself is the one it answered with.
    assert "18,000 people" in answer
    dropped = [
        event.payload
        for event in TraceStore(settings.trace_dir).read(child_id)
        if event.kind == "follow_up.claims_dropped"
    ]
    assert sum(int(getattr(payload, "count", 0)) for payload in dropped) == 1
    notes = "\n".join(child.notes)
    assert "not carried over" in notes


def test_two_follow_ups_of_the_same_parent_do_not_interfere(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    parent, parent_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )
    people, people_id = run_research(
        settings,
        question=CHILD_PEOPLE,
        steps=[
            ScriptedStep(match="Follow-up question", payload={"queries": ["acme people europe"]}),
            ScriptedStep(
                match="Acme Corporation reported revenue",
                text=_claim_payload((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
            ScriptedStep(match=PEOPLE_CLAIM, payload=_verdict(PEOPLE_QUOTE)),
            ScriptedStep(
                match="Write the answer now",
                text_for=_answer_from((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
        ],
        registry=scripted_registry(
            pages={},
            results={"acme people europe": [URL_A]},
        ),
        follow_up_of=parent_id,
    )
    cloud, cloud_id = run_research(
        settings,
        question=CHILD_CLOUD,
        steps=[
            ScriptedStep(match="Follow-up question", payload={"queries": ["acme cloud services"]}),
            ScriptedStep(
                match="Acme Corporation reported revenue",
                text=_claim_payload((CLOUD_CLAIM, CLOUD_QUOTE)),
            ),
            ScriptedStep(match="Acme published its annual review", text=_claim_payload()),
            ScriptedStep(match=CLOUD_CLAIM, payload=_verdict(CLOUD_QUOTE)),
            ScriptedStep(
                match="Write the answer now",
                text_for=_answer_from((CLOUD_CLAIM, CLOUD_QUOTE)),
            ),
        ],
        registry=scripted_registry(
            pages={},
            results={"acme cloud services": []},
        ),
        follow_up_of=parent_id,
    )
    assert people.status == "succeeded", people.error
    assert cloud.status == "succeeded", cloud.error
    assert people.follow_up is not None and people.follow_up.reused == 1
    assert cloud.follow_up is not None and cloud.follow_up.reused == 2
    assert set(people.claims).isdisjoint(cloud.claims)
    assert people_id != cloud_id
    with RunStore(settings.state_dir) as store:
        parent_after = store.load_state(parent_id)
        assert parent_after.claims == parent.claims
        assert len(parent_after.sources) == len(parent.sources)
        assert store.load_state(people_id).claims == people.claims
        assert store.load_state(cloud_id).claims == cloud.claims


def test_a_follow_up_of_an_unknown_run_is_refused(tmp_path: Path) -> None:
    from mas.runtime.inheritance import FollowUpError, resolve_follow_up

    settings = fixture_settings(tmp_path)
    with RunStore(settings.state_dir) as store:
        with pytest.raises(FollowUpError) as caught:
            resolve_follow_up(store.load_state, "run_missing")
    assert "no run" in str(caught.value)


def test_a_follow_up_of_another_mode_is_refused(tmp_path: Path) -> None:
    from mas.runtime.inheritance import FollowUpError, resolve_follow_up

    settings = fixture_settings(tmp_path)
    with RunStore(settings.state_dir) as store:
        build = RunState.new("a page", mode="build", run_id="run_build")
        build.status = "succeeded"
        store.create_run(build)
        with pytest.raises(FollowUpError) as caught:
            resolve_follow_up(store.load_state, "run_build")
    assert "build" in str(caught.value)


def test_a_follow_up_of_a_running_run_is_refused(tmp_path: Path) -> None:
    from mas.runtime.inheritance import FollowUpError, resolve_follow_up

    settings = fixture_settings(tmp_path)
    with RunStore(settings.state_dir) as store:
        running = RunState.new("q", mode="research", run_id="run_running")
        running.status = "running"
        store.create_run(running)
        with pytest.raises(FollowUpError) as caught:
            resolve_follow_up(store.load_state, "run_running")
    assert "still running" in str(caught.value)


def test_a_follow_up_cannot_bypass_the_cache(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    with RunStore(settings.state_dir) as store:
        parent = RunState.new("q", mode="research", run_id="run_parent")
        parent.status = "succeeded"
        store.create_run(parent)
    manager = RunManager(settings)
    manager.start()
    try:
        with pytest.raises(ApiError) as caught:
            manager.submit("child", follow_up_of="run_parent", fresh=True)
    finally:
        manager.close()
    assert caught.value.kind == "invalid_request"
    assert "cache" in caught.value.message


def test_the_api_refuses_an_unknown_parent(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    manager = RunManager(settings)
    manager.start()
    try:
        with pytest.raises(ApiError) as caught:
            manager.submit("child", follow_up_of="run_missing")
    finally:
        manager.close()
    assert caught.value.status_code == 422
    assert "no run" in caught.value.message


def _scripted_child_graph(
    settings: Settings, *, trace: TraceStore, store: RunStore, run_id: str, max_sources: int
) -> Graph:
    """The real research graph with a scripted model and web, for the API worker."""
    supervisor = Supervisor(
        settings,
        providers={
            "gateway": ScriptedProvider(
                [
                    ScriptedStep(
                        match="Follow-up question",
                        payload={"queries": ["acme people europe"]},
                    ),
                    ScriptedStep(
                        match="Acme Corporation reported revenue",
                        text=_claim_payload((PEOPLE_CLAIM, PEOPLE_QUOTE)),
                    ),
                    ScriptedStep(match=PEOPLE_CLAIM, payload=_verdict(PEOPLE_QUOTE)),
                    ScriptedStep(
                        match="Write the answer now",
                        text_for=_answer_from((PEOPLE_CLAIM, PEOPLE_QUOTE)),
                    ),
                ]
            )
        },
        trace=trace,
        run_id=run_id,
    )
    ctx = research_context(
        settings,
        trace=trace,
        store=store,
        run_id=run_id,
        registry=scripted_registry(pages={}, results={"acme people europe": [URL_A]}),
        supervisor=supervisor,
        max_sources=max_sources,
        breadth=False,
    )
    return Graph(research_nodes(breadth=False), ctx)


def _wait_for(manager: RunManager, run_id: str, *, timeout_s: float = 20.0) -> RunState:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        state = manager.state(run_id)
        if state.status in {"succeeded", "failed", "cancelled", "interrupted"}:
            return state
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish within {timeout_s}s")


def test_the_api_records_the_parent_and_the_child_stands_alone(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    _, parent_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )
    manager = RunManager(settings, graph_factory=_scripted_child_graph)
    manager.start()
    try:
        submission = manager.submit(CHILD_PEOPLE, follow_up_of=parent_id)
        queued = manager.state(submission.run_id)
        assert queued.follow_up_of == parent_id
        child = _wait_for(manager, submission.run_id)
        assert child.status == "succeeded", child.error
        assert child.follow_up is not None
        assert child.follow_up.reused == 1
        summary = manager.summary(child)
        assert summary.follow_up_of == parent_id
        assert summary.follow_up["reused"] == 1
        assert summary.question == CHILD_PEOPLE
        runs = {row.run_id: row for row in manager.list_runs()}
        assert runs[submission.run_id].follow_up_of == parent_id
        # The child's answer cites a claim of its own, not one of the parent's.
        with RunStore(settings.state_dir) as store:
            parent = store.load_state(parent_id)
        answered = set(markers(child.answer.text if child.answer else ""))
        assert answered
        assert answered.isdisjoint(parent.claims)
    finally:
        manager.close()


def test_question_terms_keep_a_year_and_drop_question_words() -> None:
    from mas.runtime.inheritance import question_terms

    assert question_terms("What about 2025?") == ("2025",)
    terms = question_terms(CHILD_PEOPLE)
    assert "people" in terms
    assert "employ" in terms
    assert "what" not in terms
    assert "does" not in terms


def test_a_term_matches_its_inflection_but_not_a_different_year() -> None:
    from mas.runtime.inheritance import contains_terms, question_terms

    text = SNAPSHOT_TEXT
    assert contains_terms(text, question_terms(CHILD_PEOPLE))
    assert not contains_terms(text, question_terms(CHILD_NEW))


def test_a_follow_up_inherits_nothing_when_the_cache_is_off(tmp_path: Path) -> None:
    """The cache's switch off means no capture is reused, a parent's included."""
    settings = fixture_settings(tmp_path)
    _, parent_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT, URL_B: SECOND_PAGE},
            results={"acme revenue 2021": [URL_A, URL_B]},
        ),
    )
    off = settings.model_copy(
        update={"cache": settings.cache.model_copy(update={"enabled": False})}
    )
    fetch_log: list[str] = []
    child, _ = run_research(
        off,
        question=CHILD_PEOPLE,
        steps=[
            ScriptedStep(match="Follow-up question", payload={"queries": ["acme people europe"]}),
            ScriptedStep(
                match="Acme Corporation reported revenue",
                text=_claim_payload((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
            ScriptedStep(match=PEOPLE_CLAIM, payload=_verdict(PEOPLE_QUOTE)),
            ScriptedStep(
                match="Write the answer now",
                text_for=_answer_from((PEOPLE_CLAIM, PEOPLE_QUOTE)),
            ),
        ],
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT},
            results={"acme people europe": [URL_A]},
            fetch_log=fetch_log,
        ),
        follow_up_of=parent_id,
    )
    assert child.status == "succeeded", child.error
    assert child.follow_up is not None
    assert child.follow_up.reused == 0
    assert child.follow_up.skips == {"cache_off": 2}
    assert fetch_log == [URL_A]
    assert all(not source.inherited_from for source in child.sources)
    assert any("cache is off" in note for note in child.notes)


def test_a_normal_run_reads_no_parent(tmp_path: Path) -> None:
    settings = fixture_settings(tmp_path)
    state, run_id = run_research(
        settings,
        question=QUESTION,
        steps=_parent_steps(),
        registry=scripted_registry(
            pages={URL_A: SNAPSHOT_TEXT},
            results={"acme revenue 2021": [URL_A]},
        ),
    )
    assert state.follow_up is None
    assert state.follow_up_of == ""
    assert all(not source.inherited_from for source in state.sources)
    kinds = [event.kind for event in TraceStore(settings.trace_dir).read(run_id)]
    assert "follow_up.inherited" not in kinds
