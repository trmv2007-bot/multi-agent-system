"""Phase 30: a contested question is searched from both sides, or says it could not be.

These cases run the real research graph offline, with the model scripted. They
assert on the answer a reader sees and on the run's status, never on the new
module's internals: the defect they close is an answer that presented one side of
a contested question as if it were the answer, so the check is the answer.

Every case here fails on 4b2cfa38, the commit before this phase: the plan has no
contrary query, the answer carries no sentence about the side it has, and no
cause on the run says the other side was refused.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from mas.evals.runtime import (
    ScriptedProvider,
    ScriptedStep,
    fixture_settings,
    open_stores,
    research_context,
    run_graph,
    scripted_registry,
)
from mas.runtime.research import PlanNode, research_nodes
from mas.runtime.state import RunState
from mas.supervisor import Supervisor

CONTESTED = "Does moderate alcohol consumption reduce the risk of cardiovascular disease?"
FACTUAL = "What was the federal funds target range set by the Federal Open Market Committee at its December 2024 meeting?"

SUPPORT_URL = "https://fixture.test/alcohol-review"
CONTRA_URL = "https://fixture.test/reanalysis"
REFUSED_URL = "https://fixture.test/reanalysis-refused"
QUIET_URL = "https://fixture.test/production"

SUPPORT_PAGE = (
    "Moderate alcohol consumption was associated with a lower risk of coronary heart "
    "disease in this cohort of adults."
)
CONTRA_PAGE = (
    "A reanalysis of the same cohort found no significant association between moderate "
    "alcohol consumption and cardiovascular risk."
)
QUIET_PAGE = (
    "Global wine production fell by three percent in 2022, according to the industry "
    "body that collects the figures."
)
CLAIM_SUPPORT = (
    "Moderate alcohol consumption was associated with a lower risk of coronary heart disease."
)
CLAIM_CONTRA = (
    "A reanalysis found no significant association between moderate alcohol consumption "
    "and cardiovascular risk."
)
CLAIM_QUIET = "Global wine production fell by three percent in 2022."
QUOTE_SUPPORT = "associated with a lower risk of coronary heart disease"
QUOTE_CONTRA = "no significant association between moderate alcohol consumption and cardiovascular risk"
QUOTE_QUIET = "Global wine production fell by three percent in 2022"

SUPPORT_QUERY = "moderate alcohol consumption cardiovascular disease risk"
CONTRA_QUERY = "moderate alcohol consumption cardiovascular disease no effect"

_CLAIM_ID = re.compile(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]")


def _writer_text(prompt: str) -> str:
    """An answer that cites the first supported claim, in its own words."""
    ids = _CLAIM_ID.findall(prompt)
    first = f"[{ids[0]}]" if ids else ""
    return (
        "Moderate alcohol consumption was associated with a lower risk of heart disease "
        f"{first}."
    )


def _supported(claim_text: str, quote: str) -> ScriptedStep:
    """A validator answer for one claim: the claim's text matched, its quote cited."""
    return ScriptedStep(
        match=claim_text,
        payload={
            "verdict": "supported",
            "reason": "The quote states the claim.",
            "evidence_quote": quote,
        },
    )


def _steps(*, contra: bool, quiet: bool = False) -> list[ScriptedStep]:
    """The scripted model: one plan, one extraction per page, one verdict each."""
    steps = [
        ScriptedStep(match="Return the JSON object", payload={"queries": [SUPPORT_QUERY]}),
        # The writer is matched first so a verdict step that never ran cannot
        # answer the write: its match text appears in the writer's own prompt.
        ScriptedStep(match="Write the answer now", text_for=_writer_text),
        ScriptedStep(
            match=SUPPORT_PAGE,
            text=json.dumps({"claims": [{"text": CLAIM_SUPPORT, "quote": QUOTE_SUPPORT}]}),
        ),
        _supported(CLAIM_SUPPORT, QUOTE_SUPPORT),
    ]
    if contra:
        steps.append(
            ScriptedStep(
                match=CONTRA_PAGE,
                text=json.dumps({"claims": [{"text": CLAIM_CONTRA, "quote": QUOTE_CONTRA}]}),
            )
        )
        steps.append(_supported(CLAIM_CONTRA, QUOTE_CONTRA))
    if quiet:
        steps.append(
            ScriptedStep(
                match=QUIET_PAGE,
                text=json.dumps({"claims": [{"text": CLAIM_QUIET, "quote": QUOTE_QUIET}]}),
            )
        )
        steps.append(_supported(CLAIM_QUIET, QUOTE_QUIET))
    return steps


def _run(tmp_path, *, contra: bool, quiet: bool = False, results: dict | None = None):
    """One full research run over a scripted web, and its final state."""
    settings = fixture_settings(tmp_path, deadline_s=600.0)
    registry = scripted_registry(
        pages={SUPPORT_URL: SUPPORT_PAGE, CONTRA_URL: CONTRA_PAGE, QUIET_URL: QUIET_PAGE},
        results=results
        if results is not None
        else {
            SUPPORT_QUERY: [SUPPORT_URL],
            CONTRA_QUERY: [CONTRA_URL if contra else QUIET_URL],
        },
        fail_urls=[REFUSED_URL],
    )
    return run_graph(
        settings,
        nodes=research_nodes(),
        provider=ScriptedProvider(_steps(contra=contra, quiet=quiet)),
        registry=registry,
        question=CONTESTED,
    )


def test_the_plan_searches_for_the_other_side_of_a_contested_question() -> None:
    """A verdict question's plan gains a query that asks for the null finding."""
    state = _plan(CONTESTED, [SUPPORT_QUERY])
    assert state.queries == [SUPPORT_QUERY, CONTRA_QUERY]


def test_the_plan_of_a_factual_question_is_untouched() -> None:
    """A dated number has one answer, so the plan is exactly the planner's."""
    planned = [
        "federal funds Open Market Committee December 2024",
        "FOMC December 2024 decision statement",
    ]
    state = _plan(FACTUAL, planned)
    assert state.queries == planned
    assert state.contested is not None
    assert state.contested.contested is False


def test_one_sided_capture_makes_the_answer_say_so(tmp_path) -> None:
    """The other side was asked for and the page had nothing: the answer says it."""
    final, _ = _run(tmp_path, contra=False, quiet=True)
    text = final.answer.text if final.answer is not None else ""
    assert "No source questioning this was captured" in text
    assert CONTRA_QUERY in text
    assert "returned 1 page and none produced a claim against it" in text
    assert final.contested is not None
    assert final.contested.one_sided() is True


def test_two_sided_capture_makes_the_answer_state_the_split(tmp_path) -> None:
    """A captured counter-claim is reported as a disagreement, with its count."""
    final, _ = _run(tmp_path, contra=True)
    text = final.answer.text if final.answer is not None else ""
    assert "The sources disagree: 1 of 2 captured claims question it" in text
    assert "no significant association" in text
    assert "No source questioning this was captured" not in text


def test_a_refused_contrary_page_makes_the_run_degraded(tmp_path) -> None:
    """The search offered a page the run could not read, so the status says so."""
    final, _ = _run(
        tmp_path,
        contra=False,
        results={SUPPORT_QUERY: [SUPPORT_URL], CONTRA_QUERY: [REFUSED_URL]},
    )
    assert final.degraded is True
    codes = [cause.code for cause in final.degraded_causes]
    assert "evidence_one_sided" in codes
    detail = next(cause for cause in final.degraded_causes if cause.code == "evidence_one_sided")
    assert REFUSED_URL in detail.detail
    text = final.answer.text if final.answer is not None else ""
    assert "one of them could not be read" in text


def test_a_contrary_search_that_finds_nothing_is_not_degraded(tmp_path) -> None:
    """No page to read is an answer, not a failed step: the run stays clean."""
    final, _ = _run(
        tmp_path,
        contra=False,
        results={SUPPORT_QUERY: [SUPPORT_URL], CONTRA_QUERY: []},
    )
    codes = [cause.code for cause in final.degraded_causes]
    assert "evidence_one_sided" not in codes
    text = final.answer.text if final.answer is not None else ""
    assert "returned no pages" in text


def test_a_factual_answer_grows_no_balance_sentence(tmp_path) -> None:
    """A question with one answer must not be softened into a two-sided one."""
    settings = fixture_settings(tmp_path, deadline_s=600.0)
    registry = scripted_registry(
        pages={SUPPORT_URL: SUPPORT_PAGE},
        results={"federal funds rate December 2024": [SUPPORT_URL]},
    )
    provider = ScriptedProvider(
        [
            ScriptedStep(
                match="Return the JSON object",
                payload={"queries": ["federal funds rate December 2024"]},
            ),
            ScriptedStep(match="Write the answer now", text_for=_writer_text),
            ScriptedStep(
                match=SUPPORT_PAGE,
                text=json.dumps({"claims": [{"text": CLAIM_SUPPORT, "quote": QUOTE_SUPPORT}]}),
            ),
            _supported(CLAIM_SUPPORT, QUOTE_SUPPORT),
        ]
    )
    final, _ = run_graph(
        settings,
        nodes=research_nodes(),
        provider=provider,
        registry=registry,
        question=FACTUAL,
    )
    text = final.answer.text if final.answer is not None else ""
    assert "No source questioning this was captured" not in text
    assert "The sources disagree" not in text
    assert final.contested is not None
    assert final.contested.contested is False


def _plan(question: str, planned: list[str]) -> RunState:
    """Run the plan node over a scripted planner and return the final state."""
    settings = fixture_settings(Path(_scratch()))
    provider = ScriptedProvider(
        [ScriptedStep(match="Return the JSON object", payload={"queries": planned})]
    )
    with open_stores(settings) as (trace, store):
        run_id = trace.start_run("research", "d" * 64)
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=trace, run_id=run_id
        )
        ctx = research_context(
            settings,
            trace=trace,
            store=store,
            run_id=run_id,
            registry=scripted_registry(pages={}, results={}),
            supervisor=supervisor,
        )
        state = RunState.new(question, run_id=run_id)
        return asyncio.run(PlanNode().run(state, ctx)).state


def _scratch() -> str:
    """A fresh directory for one plan case's stores."""
    import tempfile

    return tempfile.mkdtemp(prefix="mas-contested-")
