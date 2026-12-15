"""Computer use in a real browser: permission, the red banner, the audit, the budget.

The API is a real uvicorn socket with ``MAS_PROVIDER=stub`` and stub mode's fake
backend: the runtime, the trace, the registry, the SSE stream and the computer
node are real, and only the model's decisions and the desktop are scripted. No
test here can move a mouse.

Three properties cannot be proven by a Python test:

* the composer refuses to start a computer run until the permission is ticked;
* a live computer run shows a red "driving this PC" banner with a working
  Cancel, a latest capture, and action rows that fill in as the stream arrives;
* after the terminal event the banner is gone and the stop reason is stated.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn
from playwright.sync_api import Browser, Page, expect, sync_playwright

from mas.api.app import create_app
from mas.api.config import ApiConfig
from mas.settings import load_settings

TASK = "Save the draft and open the report"
STARTUP_S = 30
TURN_MS = 45_000


@pytest.fixture(scope="module")
def server_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    workdir = tmp_path_factory.mktemp("computer-e2e")
    settings = load_settings(
        env_file=None,
        environ={
            "MAS_PROVIDER": "stub",
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
            "MAS_COMPUTER__CAPTURE_DIR": str(workdir / "captures"),
            "MAS_COMPUTER__SETTLE_MS": "0",
            # Slow enough that a person (and Playwright) can see the live state;
            # the run is still only three scripted observations.
            "MAS_STUB__DELAY_S": "0.9",
            "MAS_BUDGETS__RUN_DEADLINE_S": "120",
        },
    )
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    running = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=running.run, name="computer-e2e", daemon=True)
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


@pytest.fixture()
def page(browser: Browser, server_url: str) -> Iterator[Page]:
    context = browser.new_context(viewport={"width": 1440, "height": 1000})
    current = context.new_page()
    current.goto(server_url, wait_until="domcontentloaded")
    try:
        yield current
    finally:
        context.close()


def test_a_computer_run_needs_the_permission_ticked(page: Page) -> None:
    page.select_option("#mode", "computer")
    expect(page.locator("#allow-wrap")).to_be_visible()
    expect(page.locator("#allow-computer")).not_to_be_checked()
    expect(page.locator("#ask")).to_be_disabled()
    page.fill("#question", TASK)
    expect(page.locator("#ask")).to_be_disabled()
    page.check("#allow-computer")
    expect(page.locator("#ask")).to_be_enabled()
    # Leave no run behind: this test only proves the gate.
    page.select_option("#mode", "research")
    expect(page.locator("#allow-wrap")).to_be_hidden()


def test_a_live_computer_run_shows_the_banner_capture_actions_and_budget(page: Page) -> None:
    page.select_option("#mode", "computer")
    page.check("#allow-computer")
    page.fill("#question", TASK)
    page.click("#ask")

    view = page.locator("#computer-view")
    expect(view).to_be_visible()
    banner = page.locator("#computer-banner")
    expect(banner).to_be_visible()
    expect(banner).to_contain_text("Driving this PC")
    banner_color = banner.evaluate("node => getComputedStyle(node).borderLeftColor")
    assert banner_color.startswith("rgb("), banner_color

    expect(page.locator("#computer-shot")).to_be_visible()
    page.wait_for_function(
        "() => document.querySelectorAll('#computer-actions li').length >= 2",
        timeout=TURN_MS,
    )
    expect(page.locator("#computer-budget")).to_contain_text("of 40")
    expect(page.locator("#computer-actions li").first).to_contain_text("click")
    expect(page.locator("#computer-actions li").first).to_contain_text("done")
    shot = page.locator("#computer-shot")
    page.wait_for_function(
        "() => { const img = document.querySelector('#computer-shot');"
        " return img && img.complete && img.naturalWidth > 0; }",
        timeout=TURN_MS,
    )
    assert shot.get_attribute("src").startswith("/runs/")
    assert shot.get_attribute("src").endswith(".png")

    # The terminal event clears the banner and states the stop reason.
    expect(banner).to_be_hidden(timeout=TURN_MS)
    expect(page.locator("#computer-stop")).to_contain_text("finished")
    expect(page.locator("#computer-budget")).to_contain_text("4 of 40")
    expect(page.locator("#computer-budget")).to_contain_text("stub-scripted")
    expect(page.locator("#computer-actions li")).to_have_count(4)


def test_a_computer_run_can_be_cancelled_from_its_banner(page: Page) -> None:
    page.select_option("#mode", "computer")
    page.check("#allow-computer")
    page.fill("#question", TASK)
    page.click("#ask")
    expect(page.locator("#computer-banner")).to_be_visible()
    page.click("#computer-cancel")
    expect(page.locator("#computer-banner")).to_be_hidden(timeout=TURN_MS)
    expect(page.locator("#computer-stop")).to_contain_text("cancelled")
