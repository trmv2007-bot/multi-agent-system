"""The phase-5 dashboard in a real browser, against a real server, offline.

The API is started as a socket on an ephemeral port with ``MAS_PROVIDER=stub``:
the whole runtime - engine, trace, ledger, quote guard, SSE - runs for real, and
the only scripted parts are the model's answers and the pages it fetches. No
gateway, no key, no network.

The five cases are the phase-5 acceptance list: ask and watch the answer with
its citation chips; open a chip and see the quote, the verdict and the source;
challenge and see version 2 join version 1; load a finished run from the list
and prove nothing re-ran; and 1280x800 / 390x844 without horizontal overflow.

Run it after ``python -m playwright install chromium``:
``python -m pytest e2e_v2 -q``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.settings import load_settings

QUESTION = "How did Acme's cloud business perform in 2021?"
SECOND_QUESTION = "What did Acme's 2021 annual results say about revenue?"
ANSWER_SENTENCE = (
    "Acme reported revenue of 4.2 billion dollars for fiscal 2021, 12% above the previous year"
)
CLAIM_TEXT = (
    "Acme reported revenue of 4.2 billion dollars in fiscal 2021, 12% above the previous year."
)
QUOTE_TEXT = "revenue of 4.2 billion dollars for the fiscal year 2021"
CITATION_CHIPS = 3
CLAIMS = 4
STARTUP_S = 30
TURN_MS = 30_000
SERVER: dict[str, Path | None] = {"workdir": None}


# ---------------------------------------------------------------------------
# Fixtures: one server, one browser, one page, for the whole module.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def server_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    workdir = tmp_path_factory.mktemp("dashboard")
    SERVER["workdir"] = workdir
    env_file = workdir / ".env"
    os.environ["MAS_ENV_FILE"] = str(env_file)
    settings = load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_BUDGETS__RUN_DEADLINE_S": "60",
            # A live run long enough to watch the home view's own progress.
            "MAS_STUB__DELAY_S": "0.25",
        },
    )
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    running = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=running.run, name="dashboard-e2e", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + STARTUP_S
        while not running.started:
            if time.monotonic() > deadline:  # pragma: no cover - a stuck server
                raise RuntimeError("the API did not start")
            time.sleep(0.05)
        port = running.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        running.should_exit = True
        thread.join(timeout=STARTUP_S)
        os.environ.pop("MAS_ENV_FILE", None)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        running = playwright.chromium.launch()
        try:
            yield running
        finally:
            running.close()


@pytest.fixture(scope="module")
def page(browser: Browser, server_url: str) -> Iterator[Page]:
    tab = browser.new_page(viewport={"width": 1280, "height": 800})
    tab.goto(f"{server_url}/", wait_until="networkidle")
    try:
        yield tab
    finally:
        tab.close()


# ---------------------------------------------------------------------------
# Helpers: talk to the API directly, and drive the page the way a person does.
# ---------------------------------------------------------------------------


def call_json(url: str, *, method: str = "GET", payload: Any = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data else {},
    )
    with urllib.request.urlopen(request, timeout=STARTUP_S) as response:
        return json.load(response)


def start_run_via_api(server_url: str, question: str) -> str:
    body = call_json(f"{server_url}/runs", method="POST", payload={"question": question})
    run_id = str(body["run_id"])
    deadline = time.monotonic() + STARTUP_S
    while time.monotonic() < deadline:
        detail = call_json(f"{server_url}/runs/{run_id}")
        if detail["summary"]["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
            # The state row is saved before the terminal event is appended, so
            # wait for the trace's own last word: the replay below must not race
            # an event that is still being written.
            events = call_json(f"{server_url}/runs/{run_id}/trace?since_seq=0")["events"]
            if events and events[-1]["kind"] in {"run.finished", "run.failed", "run.cancelled"}:
                return run_id
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish")  # pragma: no cover


def ask(page: Page, server_url: str, question: str) -> None:
    page.goto(f"{server_url}/", wait_until="networkidle")
    page.fill("#question", question)
    page.click("#ask")
    page.wait_for_selector(".cite", timeout=TURN_MS)
    page.wait_for_function("document.getElementById('hud').hidden === true", timeout=TURN_MS)
    expect(page.locator("#answer-body")).to_contain_text(ANSWER_SENTENCE)


def open_first_claim(page: Page) -> None:
    page.locator(".cite").first.click()
    page.wait_for_selector(".panel__claim", timeout=TURN_MS)
    expect(page.locator("#panel")).to_be_visible()


# ---------------------------------------------------------------------------
# 1. Ask a question, watch the answer and its chips.
# ---------------------------------------------------------------------------


def test_a_question_comes_back_as_an_answer_with_citation_chips(
    page: Page, server_url: str
) -> None:
    ask(page, server_url, QUESTION)

    expect(page.locator("#answer")).to_be_visible()
    expect(page.locator(".cite")).to_have_count(CITATION_CHIPS)
    expect(page.locator(".claim")).to_have_count(CLAIMS)
    expect(page.locator("#answer-meta")).to_contain_text("no citation")
    expect(page.locator("#answer-meta")).to_contain_text("widened the search: nothing new")
    # The contradicted claim is listed, and it is not one of the answer's chips.
    expect(page.locator('.claim[data-state="contradicted"]')).to_have_count(1)
    expect(page.locator('.claim[data-state="contradicted"]')).to_contain_text(
        "not used in the answer"
    )
    expect(page.locator("#sources .source")).to_have_count(3)
    expect(page.locator("#hud")).to_be_hidden()


def mark_one_source_unanalysed(workdir: Path, run_id: str, reason: str = "deadline") -> None:
    """Rewrite one captured source's analysis in the stored state.

    The API and the dashboard read the stored state, so a run the stub model
    would never fail can still be shown in its degraded shape: one captured
    page the run did not read, with the reason the node would have recorded.
    """
    database = sqlite3.connect(workdir / "state" / "runs.db")
    try:
        row = database.execute("SELECT state_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        assert row is not None, f"no state row for {run_id}"
        state = json.loads(row[0])
        for source in state["sources"]:
            if source.get("error") is None and source.get("sha256"):
                source["analysis"] = "unanalysed"
                source["analysis_reason"] = reason
                source["analysis_claims"] = 0
                break
        state["partial"] = True
        database.execute(
            "UPDATE runs SET state_json = ? WHERE run_id = ?",
            (json.dumps(state), run_id),
        )
        database.commit()
    finally:
        database.close()


def test_an_unanalysed_source_is_marked_neutral_with_its_reason(
    page: Page, server_url: str
) -> None:
    run_id = start_run_via_api(server_url, SECOND_QUESTION)
    workdir = SERVER["workdir"]
    assert workdir is not None
    mark_one_source_unanalysed(workdir, run_id)
    page.goto(f"{server_url}/", wait_until="networkidle")
    page.locator(f'.run[data-run-id="{run_id}"]').click()
    page.wait_for_selector("#sources .source", timeout=TURN_MS)
    marker = page.locator('.source[data-analysis="unanalysed"] .source__analysis')
    expect(marker).to_have_count(1)
    expect(marker).to_contain_text("unanalysed")
    expect(marker).to_have_attribute("title", "analysis did not finish (deadline)")
    page.wait_for_timeout(200)  # the stylesheet has settled with the DOM
    colour = marker.evaluate("(node) => getComputedStyle(node).color")
    neutral = page.locator("#sources .source__meta").first.evaluate(
        "(node) => getComputedStyle(node).color"
    )
    assert colour == neutral, "an unanalysed source uses neutral ink, not the error colour"


# ---------------------------------------------------------------------------
# 2. A chip opens the quote, the verdict and the source.
# ---------------------------------------------------------------------------


def test_a_chip_opens_the_quote_the_verdict_and_the_source(page: Page, server_url: str) -> None:
    if not page.locator(".cite").count():
        ask(page, server_url, QUESTION)
    open_first_claim(page)

    panel = page.locator("#panel")
    expect(panel).to_contain_text(CLAIM_TEXT)
    expect(panel.locator(".verdict").first).to_contain_text("supported")
    expect(panel.locator(".panel__reason")).to_be_visible()
    expect(panel).to_contain_text("stub-scripted")
    expect(panel).to_contain_text("Acme Corporation: 2021 annual results")
    expect(panel.locator(".capture mark")).to_have_count(1)
    expect(panel.locator(".capture mark")).to_contain_text(QUOTE_TEXT)
    expect(panel.locator(".version")).to_have_count(1)
    expect(panel.locator(".panel__source-url")).to_be_visible()
    expect(panel.locator("#challenge")).to_be_enabled()


# ---------------------------------------------------------------------------
# 3. Challenge appends version 2; version 1 stays.
# ---------------------------------------------------------------------------


def test_a_challenge_appends_a_version_and_keeps_the_old_one(page: Page, server_url: str) -> None:
    if not page.locator("#panel").is_visible():
        if not page.locator(".cite").count():
            ask(page, server_url, QUESTION)
        open_first_claim(page)

    panel = page.locator("#panel")
    before = panel.locator(".version").count()
    assert before >= 1
    panel.locator("#challenge").click()
    expect(panel.locator(".version")).to_have_count(before + 1, timeout=TURN_MS)
    expect(panel.locator(".panel__history")).to_contain_text("v2")
    expect(panel.locator(".panel__history")).to_contain_text("v1")
    expect(panel.locator(".panel__note")).to_contain_text("Version 2 added")


# ---------------------------------------------------------------------------
# 4. A finished run loads from the list without running anything.
# ---------------------------------------------------------------------------


def test_a_finished_run_loads_from_the_list_without_new_model_calls(
    page: Page, server_url: str
) -> None:
    run_id = start_run_via_api(server_url, SECOND_QUESTION)
    before_trace = call_json(f"{server_url}/runs/{run_id}/trace?since_seq=0")
    before_health = call_json(f"{server_url}/health")
    before_claims = call_json(f"{server_url}/runs/{run_id}/claims")

    page.goto(f"{server_url}/", wait_until="networkidle")
    row = page.locator(f'.run[data-run-id="{run_id}"]')
    expect(row).to_be_visible()
    expect(row).to_contain_text("finished")
    row.click()

    expect(page.locator("#answer-body")).to_contain_text(ANSWER_SENTENCE)
    expect(page.locator(".cite")).to_have_count(CITATION_CHIPS)
    expect(page.locator("#panel")).to_be_hidden()

    after_trace = call_json(f"{server_url}/runs/{run_id}/trace?since_seq=0")
    after_health = call_json(f"{server_url}/health")
    after_claims = call_json(f"{server_url}/runs/{run_id}/claims")
    assert after_trace["last_seq"] == before_trace["last_seq"], "the replay wrote trace events"
    assert after_trace["count"] == before_trace["count"]
    assert after_health["supervisor"] == before_health["supervisor"], "a model call was made"
    assert after_claims["verdicts"] == before_claims["verdicts"]


# ---------------------------------------------------------------------------
# 5. Two viewports, no horizontal overflow.
# ---------------------------------------------------------------------------


def test_the_page_fits_a_laptop_and_a_phone(page: Page, server_url: str) -> None:
    if not page.locator(".cite").count():
        ask(page, server_url, QUESTION)

    for width, height in ((1280, 800), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(200)
        overflow = page.evaluate(
            "() => [document.documentElement.scrollWidth, document.body.scrollWidth, window.innerWidth]"
        )
        assert overflow[0] <= overflow[2] + 1, f"document overflows at {width}px: {overflow}"
        assert overflow[1] <= overflow[2] + 1, f"body overflows at {width}px: {overflow}"
        assert page.locator("#question").is_visible()
        assert page.locator("#ask").is_visible()
        box = page.locator("#ask").bounding_box()
        assert box is not None and box["x"] + box["width"] <= width + 1
        # Nothing outside the run rail (which scrolls sideways on purpose) may
        # cross either edge of the viewport.
        escapes = page.evaluate(
            """() => Array.from(document.querySelectorAll('body *'))
                .filter((el) => !el.closest('.runs') && el.getClientRects().length)
                .filter((el) => { const r = el.getBoundingClientRect();
                                  return r.right > innerWidth + 1 || r.left < -1; })
                .map((el) => el.id || el.className || el.tagName)
                .slice(0, 5)"""
        )
        assert escapes == [], f"elements cross the viewport edge at {width}px: {escapes}"

    # The evidence sheet is the widest thing on a phone; it must fit too.
    page.locator(".cite").first.click()
    page.wait_for_selector(".panel__claim", timeout=TURN_MS)
    sheet = page.locator("#panel").bounding_box()
    assert sheet is not None
    assert sheet["x"] >= -1 and sheet["width"] <= 390 + 1
    page.keyboard.press("Escape")
    page.set_viewport_size({"width": 1280, "height": 800})


# ---------------------------------------------------------------------------
# 6. A conflicted run is marked, badges the disagreeing sentence, and shows
#    both sides in the evidence panel.
# ---------------------------------------------------------------------------

CONFLICT_QUESTION = "[conflict] How did US battery electric vehicle sales change in 2024?"


def test_a_conflicted_run_shows_both_sides(page: Page, server_url: str) -> None:
    run_id = start_run_via_api(server_url, CONFLICT_QUESTION)
    detail = call_json(f"{server_url}/runs/{run_id}")
    assert detail["summary"]["conflicts"] == 1, detail["summary"]
    assert detail["summary"]["outcome"] == "succeeded (conflicted)"
    payload = call_json(f"{server_url}/runs/{run_id}/conflicts")
    assert payload["count"] == 1
    assert {value["display"] for value in payload["conflicts"][0]["values"]} == {
        "7.1%",
        "7.4%",
    }

    page.goto(f"{server_url}/", wait_until="networkidle")
    row = page.locator(f'.run[data-run-id="{run_id}"]')
    expect(row).to_be_visible()
    expect(row).to_contain_text("sources disagree")
    row.click()

    expect(page.locator("#answer-body")).to_contain_text("7.4%")
    expect(page.locator(".conflict-badge")).to_have_count(1)
    expect(page.locator("#answer-meta")).to_contain_text("disagreement")

    page.locator(".cite").first.click()
    page.wait_for_selector(".panel__claim", timeout=TURN_MS)
    panel = page.locator("#panel")
    expect(panel).to_contain_text("Sources disagree")
    expect(panel.locator(".conflict-side")).to_have_count(2)
    expect(panel).to_contain_text("7.1%")
    expect(panel).to_contain_text("7.4%")
    expect(panel.locator(".conflict-side__value")).to_have_count(2)
    page.keyboard.press("Escape")


# ---------------------------------------------------------------------------
# 7. A widened run says so, and the figure it found makes the conflict real.
# ---------------------------------------------------------------------------

BREADTH_QUESTION = "[breadth] How did US battery electric vehicle sales change in 2024?"


def test_a_widened_run_shows_the_line_it_widened(page: Page, server_url: str) -> None:
    run_id = start_run_via_api(server_url, BREADTH_QUESTION)
    detail = call_json(f"{server_url}/runs/{run_id}")
    line = detail["summary"]["breadth"]["line"]
    assert line == "widened the search: 1 page, 1 new claim", detail["summary"]
    assert detail["state"]["breadth"]["status"] == "widened"
    assert detail["summary"]["conflicts"] == 1

    page.goto(f"{server_url}/", wait_until="networkidle")
    row = page.locator(f'.run[data-run-id="{run_id}"]')
    expect(row).to_be_visible()
    row.click()

    expect(page.locator("#answer-meta")).to_contain_text(line)
    expect(page.locator("#answer-body")).to_contain_text("7.4%")
    expect(page.locator(".conflict-badge")).to_have_count(1)


# ---------------------------------------------------------------------------
# 8. A reused source says when it was captured (phase 15).
# ---------------------------------------------------------------------------

REUSE_QUESTION = "What did Acme's 2021 results say about cloud growth?"
CAPTURE_AGE_DAYS = 3


def _age_the_capture_index(workdir: Path, days: int) -> int:
    """Move every cache entry and its metadata back, as an older run would be."""
    ledger = workdir / "ledger"
    index = ledger / "cache.jsonl"
    if not index.is_file():
        return 0
    shift = timedelta(days=days)
    moved: list[str] = []
    count = 0
    for line in index.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        captured = datetime.fromisoformat(str(entry["fetched_at"]).replace("Z", "+00:00"))
        entry["fetched_at"] = (captured - shift).isoformat().replace("+00:00", "Z")
        moved.append(json.dumps(entry))
        meta = ledger / "objects" / f"{entry['sha256']}.meta.json"
        if meta.is_file():
            payload = json.loads(meta.read_text(encoding="utf-8"))
            payload["fetched_at"] = entry["fetched_at"]
            meta.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        count += 1
    index.write_text("\n".join(moved) + "\n", encoding="utf-8")
    return count


def test_a_reused_source_says_when_it_was_captured(page: Page, server_url: str) -> None:
    workdir = SERVER["workdir"]
    assert isinstance(workdir, Path)
    start_run_via_api(server_url, QUESTION)
    assert _age_the_capture_index(workdir, CAPTURE_AGE_DAYS) >= 1

    run_id = start_run_via_api(server_url, REUSE_QUESTION)
    detail = call_json(f"{server_url}/runs/{run_id}")
    assert detail["summary"]["sources_reused"] >= 1, detail["summary"]
    assert detail["state"]["sources"][0]["reused"] is True

    page.goto(f"{server_url}/", wait_until="networkidle")
    row = page.locator(f'.run[data-run-id="{run_id}"]')
    expect(row).to_be_visible()
    row.click()
    page.locator(".cite").first.click()
    page.wait_for_selector(".panel__claim", timeout=TURN_MS)
    panel = page.locator("#panel")
    expect(panel).to_contain_text(f"reused, captured {CAPTURE_AGE_DAYS} days ago")
    expect(panel).to_contain_text(f"rests on a capture from {CAPTURE_AGE_DAYS} days ago")


# ---------------------------------------------------------------------------
# 9. A reused claim says when and by what it was extracted (phase 16).
# ---------------------------------------------------------------------------

EXTRACTION_QUESTION = "What did Acme's 2021 results say about hardware sales?"
EXTRACTION_AGE_DAYS = 3


def _age_the_extractions(workdir: Path, days: int) -> int:
    """Move every extraction record back, as an older run would have written it."""
    folder = workdir / "ledger" / "extractions"
    if not folder.is_dir():
        return 0
    shift = timedelta(days=days)
    count = 0
    for path in sorted(folder.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        extracted = datetime.fromisoformat(str(record["extracted_at"]).replace("Z", "+00:00"))
        record["extracted_at"] = (extracted - shift).isoformat().replace("+00:00", "Z")
        path.write_text(json.dumps(record, indent=2), encoding="utf-8")
        count += 1
    return count


def test_a_reused_claim_says_when_and_by_what_it_was_extracted(page: Page, server_url: str) -> None:
    workdir = SERVER["workdir"]
    assert isinstance(workdir, Path)
    start_run_via_api(server_url, EXTRACTION_QUESTION)
    assert _age_the_extractions(workdir, EXTRACTION_AGE_DAYS) >= 1

    run_id = start_run_via_api(server_url, EXTRACTION_QUESTION)
    detail = call_json(f"{server_url}/runs/{run_id}")
    assert detail["summary"]["claims_reused"] >= 1, detail["summary"]

    listing = call_json(f"{server_url}/runs/{run_id}/claims")["claims"]
    reused = [
        call_json(f"{server_url}/runs/{run_id}/claims/{item['claim_id']}") for item in listing
    ]
    chosen = next(item for item in reused if item["claim"]["reused"])
    model = chosen["claim"]["extracted_by"]
    assert model
    assert chosen["evidence"]["claim_reused"] is True
    assert chosen["evidence"]["extracted_ago"] == f"{EXTRACTION_AGE_DAYS} days ago"

    page.goto(f"{server_url}/", wait_until="networkidle")
    row = page.locator(f'.run[data-run-id="{run_id}"]')
    expect(row).to_be_visible()
    row.click()
    page.locator(f'button.claim[data-claim-id="{chosen["claim"]["claim_id"]}"]').click()
    page.wait_for_selector(".panel__claim", timeout=TURN_MS)
    panel = page.locator("#panel")
    expect(panel).to_contain_text(f"Extracted {EXTRACTION_AGE_DAYS} days ago by {model}")
    expect(panel).to_contain_text("reused, captured")


# ---------------------------------------------------------------------------
# 10. A saved answer: a star names it, the rail keeps it, the link hands it on
#     (phase 33).
# ---------------------------------------------------------------------------

SAVED_TITLE = "Handed to Sam"
HTTP_OK = 200
HTTP_NOT_FOUND = 404


def test_a_saved_answer_is_named_in_the_rail_and_exports_a_file(
    page: Page, server_url: str
) -> None:
    run_id = start_run_via_api(server_url, QUESTION)

    # The URL opens the run, and the answer is the one the stub wrote.
    page.goto(f"{server_url}/#{run_id}", wait_until="networkidle")
    expect(page.locator("#answer")).to_be_visible()
    expect(page.locator("#answer-actions")).to_be_visible()
    expect(page.locator(".star")).to_contain_text("Save this answer")

    # The star asks for a name, then saves. Playwright answers the prompt the
    # way a person would type it.
    page.once("dialog", lambda dialog: dialog.accept(SAVED_TITLE))
    page.locator(".star").click()

    expect(page.locator("#notice")).to_contain_text(f"Saved as “{SAVED_TITLE}”")
    expect(page.locator(".star")).to_contain_text("Saved")
    expect(page.locator("#saved-group")).to_be_visible()
    saved_row = page.locator('#saved-list .run[data-run-id="' + run_id + '"]')
    expect(saved_row).to_be_visible()
    expect(saved_row.locator(".run__saved-name")).to_contain_text(SAVED_TITLE)
    # The rail separates it: the ordinary Research list no longer holds it.
    expect(page.locator('#runs-list .run[data-run-id="' + run_id + '"]')).to_have_count(0)

    # The export is one file, and it carries the quote a reader checks.
    href = page.locator(".export").get_attribute("href")
    assert href == f"/runs/{run_id}/export.html", href
    exported = page.request.get(f"{server_url}{href}")
    assert exported.status == HTTP_OK
    assert exported.headers["content-type"].startswith("text/html")
    body = exported.text()
    assert QUOTE_TEXT in body
    # Each claim card carries its source block, hash and the exact quote.
    assert 'class="source"' in body
    assert "sha256" in body
    assert 'class="quote"' in body
    assert "<script" not in body.lower()
    assert "<link" not in body.lower()

    # A reload from the URL is the same answer, still saved: a saved answer is
    # a link, not a session.
    page.goto(f"{server_url}/#{run_id}", wait_until="networkidle")
    expect(page.locator("#answer-body")).to_contain_text(ANSWER_SENTENCE)
    expect(page.locator(".star")).to_contain_text("Saved")
    expect(page.locator(".export")).to_have_attribute("href", f"/runs/{run_id}/export.html")

    # Un-starring forgets the name and nothing else.
    page.locator(".star").click()
    expect(page.locator("#notice")).to_contain_text("The name was removed")
    expect(page.locator(".star")).to_contain_text("Save this answer")
    expect(page.locator("#answer-body")).to_contain_text(ANSWER_SENTENCE)


# ---------------------------------------------------------------------------
# 11. Home is the landing view (phase 37): health, the run in flight with its
#     own progress, the last runs, saved answers and the ask box above.
# ---------------------------------------------------------------------------


def test_home_is_the_landing_view_with_the_live_run(page: Page, server_url: str) -> None:
    page.goto(f"{server_url}/", wait_until="networkidle")
    expect(page.locator("#home")).to_be_visible()
    expect(page.locator("#home .home__card--health")).to_contain_text("queue")
    expect(page.locator("#composer")).to_be_visible()

    start_run_via_api(server_url, QUESTION)
    live_id = str(
        call_json(
            f"{server_url}/runs",
            method="POST",
            payload={"question": SECOND_QUESTION},
        )["run_id"]
    )
    page.goto(f"{server_url}/", wait_until="networkidle")
    live_row = page.locator(f'#home button.home__run[data-run-id="{live_id}"]')
    expect(live_row).to_be_visible(timeout=TURN_MS)
    expect(live_row).to_contain_text(SECOND_QUESTION)
    expect(page.locator("#home .home__progress")).to_be_visible(timeout=TURN_MS)
    expect(page.locator("#home .home__card--recent")).to_contain_text(QUESTION)

    live_row.click()
    expect(page.locator("#home")).to_be_hidden()
    expect(page.locator("#hud")).to_be_visible()
    expect(page.locator("#answer")).to_be_visible(timeout=TURN_MS)

    # The logo and Home go back from an open run without a reload.
    page.locator("#home-open").click()
    expect(page.locator("#home")).to_be_visible()
    expect(page.locator("#hud")).to_be_hidden()


# ---------------------------------------------------------------------------
# 12. Settings (phase 37): the panel names the file, and a save persists where
#     the CLI reads it.
# ---------------------------------------------------------------------------


def test_settings_panel_names_the_file_and_saves_a_safe_value(
    page: Page, server_url: str
) -> None:
    page.goto(f"{server_url}/", wait_until="networkidle")
    page.click("#settings-open")
    expect(page.locator("#settings")).to_be_visible()
    expect(page.locator("#settings .settings__path code")).to_contain_text(".env")
    expect(page.locator("#defaults-mode")).to_have_value("research")
    expect(page.locator("#defaults-sources")).to_have_value("4")

    cache = page.locator("#cache-enabled")
    expect(cache).to_be_checked()
    cache.uncheck()
    page.click(".settings__save")
    expect(page.locator("#settings-done")).to_contain_text("Saved")

    effective = call_json(f"{server_url}/settings")
    assert effective["cache"]["enabled"] is False
    env_file = SERVER["workdir"] / ".env"
    assert env_file.is_file()
    assert "MAS_CACHE__ENABLED" in env_file.read_text(encoding="utf-8")

    # Put the file back so the rest of the walk runs with the cache on.
    call_json(
        f"{server_url}/settings",
        method="POST",
        payload={"cache": {"enabled": True}},
    )


# ---------------------------------------------------------------------------
# 13. Delete (phase 37): from the open run and from the rail, with a
#     confirmation that names what goes.
# ---------------------------------------------------------------------------


def test_a_run_is_deleted_from_the_open_view_and_from_the_rail(
    page: Page, server_url: str
) -> None:
    open_id = start_run_via_api(server_url, SECOND_QUESTION)
    page.goto(f"{server_url}/#{open_id}", wait_until="networkidle")
    expect(page.locator("#answer")).to_be_visible()
    expect(page.locator("#run-tools")).to_be_visible()
    page.click("#delete-run")
    expect(page.locator("#confirm")).to_be_visible()
    expect(page.locator("#confirm-text")).to_contain_text(SECOND_QUESTION)
    expect(page.locator("#confirm-text")).to_contain_text("state row, trace and ledger")
    page.click("#confirm-delete")
    expect(page.locator("#home")).to_be_visible()
    expect(page.locator(f'#home button.home__run[data-run-id="{open_id}"]')).to_have_count(0)
    gone = page.request.get(f"{server_url}/runs/{open_id}")
    assert gone.status == HTTP_NOT_FOUND

    # Opening the deleted run by its URL says it is gone, and lands on home.
    page.goto(f"{server_url}/#{open_id}", wait_until="networkidle")
    expect(page.locator("#home")).to_be_visible()
    expect(page.locator("#notice")).to_contain_text("is gone")
    expect(page.locator("#notice")).to_contain_text("home view")

    rail_id = start_run_via_api(server_url, QUESTION)
    page.goto(f"{server_url}/", wait_until="networkidle")
    row = page.locator(f'#runs-list button.run[data-run-id="{rail_id}"]')
    expect(row).to_be_visible()
    page.locator(f'button.run__delete[data-run-id="{rail_id}"]').click()
    expect(page.locator("#confirm")).to_be_visible()
    expect(page.locator("#confirm-text")).to_contain_text(QUESTION)
    page.click("#confirm-delete")
    expect(page.locator("#confirm")).to_be_hidden()
    expect(page.locator(f'#runs-list button.run[data-run-id="{rail_id}"]')).to_have_count(0)
    assert page.request.get(f"{server_url}/runs/{rail_id}").status == HTTP_NOT_FOUND
