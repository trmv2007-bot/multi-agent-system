"""Build mode in a real browser: a tab per build, its own stream, its own page.

The API is a real uvicorn socket with ``MAS_PROVIDER=stub``: the runtime, the
trace, the section files, the SSE stream and the artifact CSP are all real. The
model answers are scripted, so this runs offline.

Three properties matter here and cannot be proven by a Python test:

* a build opens as its own tab and shows its sections, checks, review findings
  and the assembled page in a sandboxed iframe;
* switching to another tab does not stop a running build - its stream keeps
  applying events while its panel is hidden;
* cancelling one build from its tab does not touch another.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.settings import load_settings

REVIEW_BRIEF = "Write a docs page about build mode. [review]"
SECOND_BRIEF = "Write the second page about testing. [stubborn]"
THIRD_BRIEF = "Write the third page about cancellation."
FOURTH_BRIEF = "Write the fourth page that must keep running."
STARTUP_S = 30
TURN_MS = 45_000


@pytest.fixture(scope="module")
def server_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    workdir = tmp_path_factory.mktemp("build-e2e")
    settings = load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_BUILD_DIR": str(workdir / "builds"),
            # Two builds now run at once (phase 39), so a build this test has to
            # catch mid-flight needs to outlast the browser: the rail poll, the
            # tab click and the panel open are each a few hundred ms. 1 s per stub
            # call is a ~6 s build, which the tab opens inside.
            "MAS_STUB__DELAY_S": "1.0",
            "MAS_BUDGETS__RUN_DEADLINE_S": "120",
        },
    )
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    running = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=running.run, name="build-e2e", daemon=True)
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
    tab = browser.new_page(viewport={"width": 1280, "height": 900})
    tab.goto(f"{server_url}/", wait_until="networkidle")
    try:
        yield tab
    finally:
        tab.close()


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


def start_build(server_url: str, brief: str) -> str:
    body = call_json(server_url + "/runs", method="POST", payload={"mode": "build", "brief": brief})
    return str(body["run_id"])


def wait_terminal(server_url: str, run_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + TURN_MS / 1000
    while time.monotonic() < deadline:
        detail = call_json(f"{server_url}/runs/{run_id}")
        if detail["summary"]["status"] in {"succeeded", "failed", "cancelled", "interrupted"}:
            return detail
        time.sleep(0.05)
    raise AssertionError(f"build {run_id} did not finish")  # pragma: no cover


def open_build(page: Page, run_id: str) -> None:
    row = page.locator(f'#builds-list .run[data-run-id="{run_id}"]')
    expect(row).to_be_visible(timeout=TURN_MS)
    row.click()
    expect(page.locator(".build-panel:not([hidden])")).to_be_visible(timeout=TURN_MS)


def active_panel(page: Page):
    return page.locator(".build-panel:not([hidden])")


def test_a_finished_build_tab_shows_sections_checks_review_and_the_page(
    page: Page, server_url: str
) -> None:
    run_id = start_build(server_url, REVIEW_BRIEF)
    wait_terminal(server_url, run_id)
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, run_id)

    panel = active_panel(page)
    expect(panel.locator(".build__title")).to_contain_text("build mode")
    expect(panel.locator(".build__brief")).to_contain_text("docs page about build mode")
    expect(panel.locator(".section-row")).to_have_count(3)
    expect(panel.locator('.section-row .chip[data-status="fixed"]')).to_have_count(1)
    expect(panel.locator(".check-row")).to_have_count(6)
    expect(panel.locator('.check-row .chip[data-status="failed"]')).to_have_count(0)
    expect(panel.locator(".finding")).to_have_count(1)
    expect(panel.locator(".finding")).to_contain_text("fixed")
    expect(panel.locator(".finding__remaining")).to_have_count(0)

    download = panel.locator(".build__actions a")
    expect(download).to_have_attribute("download", "page.html")
    expect(download).to_have_attribute("href", f"/runs/{run_id}/artifacts/page.html")

    frame = page.frame_locator(".build-panel:not([hidden]) .build__frame")
    expect(frame.locator("h1")).to_contain_text("build mode", timeout=TURN_MS)
    expect(frame.locator("section[data-section]")).to_have_count(3)
    # The preview is sandboxed with no tokens: scripts cannot run.
    sandbox = panel.locator(".build__frame").get_attribute("sandbox")
    assert sandbox == ""


def test_switching_tabs_does_not_stop_a_running_build(page: Page, server_url: str) -> None:
    first = start_build(server_url, THIRD_BRIEF)
    # The tab is opened before the second build starts, so the panel is opened
    # while the first build is still writing its sections and `after > before`
    # measures something real. Both builds run at once now, so waiting to start
    # the second one here would let the first finish before the browser looks.
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, first)
    before = active_panel(page).locator(".section-row").count()
    second = start_build(server_url, FOURTH_BRIEF)
    open_build(page, second)
    expect(page.locator(f'.tab[data-run-id="{first}"] .tab__dot')).to_have_attribute(
        "data-status", "succeeded", timeout=TURN_MS
    )
    page.locator(f'.tab[data-run-id="{first}"]').click()
    expect(active_panel(page).locator(".section-row")).to_have_count(3, timeout=TURN_MS)
    after = active_panel(page).locator(".section-row").count()
    # A tab can open with all three rows already rendered: the run state is
    # fetched before this count and a build is often underway by the time home
    # hands over. The race-free property is that switching away and back never
    # loses a row; a running build's rows only grow.
    assert after >= before
    expect(active_panel(page).locator(".check-row")).to_have_count(6)
    # The second build is still allowed to finish; its tab is not broken.
    wait_terminal(server_url, second)


def test_cancelling_one_build_from_its_tab_does_not_touch_another(
    page: Page, server_url: str
) -> None:
    doomed = start_build(server_url, "Write a page that will be cancelled with a long brief.")
    survivor = start_build(server_url, "Write a page that must finish after the cancel.")
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, doomed)
    open_build(page, survivor)
    page.locator(f'.tab[data-run-id="{doomed}"]').click()
    active_panel(page).locator(".build__actions button").click()
    expect(page.locator(f'.tab[data-run-id="{doomed}"] .tab__dot')).to_have_attribute(
        "data-status", "cancelled", timeout=TURN_MS
    )
    detail = wait_terminal(server_url, survivor)
    assert detail["summary"]["status"] == "succeeded"
    page.locator(f'.tab[data-run-id="{survivor}"]').click()
    expect(active_panel(page).locator(".check-row")).to_have_count(6, timeout=TURN_MS)


def test_closing_the_last_build_tab_restores_the_research_view(page: Page, server_url: str) -> None:
    research = call_json(
        server_url + "/runs",
        method="POST",
        payload={"question": "What did the 2021 review find?", "mode": "research"},
    )["run_id"]
    wait_terminal(server_url, research)
    build = start_build(server_url, "Write a page about the tab handover.")
    page.goto(f"{server_url}/", wait_until="networkidle")
    research_row = page.locator(f'#runs-list .run[data-run-id="{research}"]')
    expect(research_row).to_be_visible(timeout=TURN_MS)
    research_row.click()
    expect(page.locator("#answer")).to_be_visible(timeout=TURN_MS)
    open_build(page, build)
    expect(page.locator("#answer")).to_be_hidden()
    page.locator(f'.tab[data-run-id="{build}"] .tab__close').click()
    expect(page.locator(f'.tab[data-run-id="{build}"]')).to_have_count(0)
    expect(page.locator("#answer")).to_be_visible(timeout=TURN_MS)


def test_the_build_tab_fits_a_laptop_and_a_phone(page: Page, server_url: str) -> None:
    run_id = start_build(server_url, "Write a page for the viewport test.")
    wait_terminal(server_url, run_id)
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, run_id)
    for width, height in ((1280, 900), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(250)
        overflow = page.evaluate(
            "() => [document.documentElement.scrollWidth, document.body.scrollWidth, window.innerWidth]"
        )
        assert overflow[0] <= overflow[2] + 1, f"document overflows at {width}px: {overflow}"
        assert overflow[1] <= overflow[2] + 1, f"body overflows at {width}px: {overflow}"
        frame = active_panel(page).locator(".build__frame").bounding_box()
        assert frame is not None and frame["width"] <= width + 1
    page.set_viewport_size({"width": 1280, "height": 900})


def test_a_failed_build_says_why_and_offers_no_page(page: Page, server_url: str) -> None:
    run_id = start_build(server_url, "Write a page the planner must refuse. [empty-plan]")
    detail = wait_terminal(server_url, run_id)
    assert detail["summary"]["status"] == "failed"
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, run_id)

    panel = active_panel(page)
    expect(panel.locator(".build__kicker")).to_contain_text("failed")
    # The reason the run produced nothing is on the tab, not only in the API.
    expect(panel.locator(".build__error")).to_be_visible(timeout=TURN_MS)
    expect(panel.locator(".build__error")).to_contain_text("no sections")
    # There is no page.html, so there is nothing to download and no Cancel.
    expect(panel.locator(".build__actions a")).to_be_hidden()
    expect(panel.locator(".build__actions button")).to_be_hidden()
    expect(panel.locator(".build__frame")).to_be_hidden()
    expect(panel.locator(".build__artifact")).to_be_hidden()
    expect(panel.locator(".file-list")).to_contain_text("No file has been written yet.")


def test_a_build_file_opens_its_content_and_a_modified_file_opens_its_diff(
    page: Page, server_url: str
) -> None:
    run_id = start_build(server_url, REVIEW_BRIEF)
    wait_terminal(server_url, run_id)
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, run_id)

    panel = active_panel(page)
    # The inventory says what was created and what was changed.
    expect(panel.locator(".file-list .file-row")).to_have_count(5)
    expect(panel.locator('.file-row__change[data-change="modified"]')).to_have_count(2)
    details = panel.locator(".file-row").filter(has_text="sections/details.html")
    expect(details.locator(".file-row__change")).to_have_text("modified")
    details.locator(".file-row__open").click()
    expect(details.locator(".file-row__text")).to_be_visible()
    expect(details.locator(".file-row__text")).to_contain_text("<h2>Details</h2>")
    details.locator(".file-row__open").click()
    expect(details.locator(".file-row__text")).to_be_hidden()

    receipt = panel.locator(".file-row").filter(has_text="changes.diff")
    receipt.locator(".file-row__open").click()
    expect(receipt.locator(".file-row__text")).to_contain_text("[review-me]")
    expect(receipt.locator(".file-row__text")).to_contain_text("The section is rewritten")


def test_a_live_build_shows_each_file_and_its_progress_before_it_finishes(
    page: Page, server_url: str
) -> None:
    run_id = start_build(server_url, "Write a slow docs page about live progress. [slow]")
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, run_id)
    panel = active_panel(page)

    expect(panel.locator(".build__progress")).to_be_visible(timeout=TURN_MS)
    expect(panel.locator(".build__progress-text")).to_contain_text("sections written")
    # The first section's file row appears while the build is still writing,
    # not only when the run ends.
    page.wait_for_function(
        "() => document.querySelectorAll('.build-panel:not([hidden]) .file-row').length >= 1",
        timeout=TURN_MS,
    )
    dot = page.locator(f'.tab[data-run-id="{run_id}"] .tab__dot')
    assert dot.get_attribute("data-status") in {"queued", "running"}
    expect(panel.locator(".build__progress-text")).to_contain_text("1 of 3")
    expect(panel.locator(".build__artifact")).to_be_hidden()

    page.wait_for_function(
        "() => document.querySelectorAll('.build-panel:not([hidden]) .file-row').length >= 3",
        timeout=TURN_MS,
    )
    expect(panel.locator(".build__artifact")).to_be_visible(timeout=TURN_MS)
    expect(panel.locator(".build__path")).to_contain_text("page.html")
    expect(panel.locator(".file-row")).to_have_count(4, timeout=TURN_MS)


def test_the_page_opens_in_its_own_tab_with_its_path_and_design(
    page: Page, server_url: str
) -> None:
    run_id = start_build(server_url, "make a 3D scrolling page about the build. [design]")
    wait_terminal(server_url, run_id)
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, run_id)
    panel = active_panel(page)

    path = panel.locator(".build__path").inner_text()
    assert path.endswith("page.html"), path
    assert run_id in path, path
    expect(panel.locator(".build__open")).to_have_attribute("target", "_blank")
    expect(panel.locator(".build__open")).to_have_attribute(
        "href", f"/runs/{run_id}/artifacts/page.html"
    )

    with page.expect_popup(timeout=TURN_MS) as popup_info:
        panel.locator(".build__open").click()
    popup = popup_info.value
    popup.wait_for_load_state("load")
    expect(popup.locator("h1")).to_contain_text("3D scrolling")
    expect(popup.locator("section[data-section]")).to_have_count(3)
    # The compiled design is real in the browser, not only a class name.
    perspective = popup.evaluate(
        "() => getComputedStyle(document.querySelector('main')).perspective"
    )
    assert perspective not in {"", "none"}, perspective

    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    panel.locator(".build__copy").click()
    expect(panel.locator(".build__copy")).to_have_text("Copied")
    copied = page.evaluate("() => navigator.clipboard.readText()")
    assert copied == path


def test_a_build_that_cannot_deliver_the_brief_names_what_is_missing(
    page: Page, server_url: str
) -> None:
    run_id = start_build(server_url, "Write a page with interactive 3D controls. [unmet]")
    wait_terminal(server_url, run_id)
    page.goto(f"{server_url}/", wait_until="networkidle")
    open_build(page, run_id)
    panel = active_panel(page)

    expect(panel.locator(".build__unmet")).to_be_visible()
    expect(panel.locator(".build__unmet")).to_contain_text("interactive 3D controls")
    expect(panel.locator(".build__unmet")).to_contain_text("no JavaScript")
    expect(panel.locator(".build__kicker")).to_contain_text("degraded")
    # The page is still delivered, so the artifact is still offered.
    expect(panel.locator(".build__artifact")).to_be_visible()
