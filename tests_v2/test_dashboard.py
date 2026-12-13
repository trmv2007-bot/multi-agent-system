"""The phase-5 dashboard, served by the real app and proven offline.

Three things are checked here, and each is something that would otherwise only
be discovered in a browser:

* the page and every asset it needs are served, and the module graph is closed
  (no import points at a file that is not there, and no file sits unreferenced);
* ``/health`` carries exactly the fields the page reads, and no response - page,
  script, stylesheet, JSON - ever contains the gateway key;
* the stub provider produces the research result the page is built against,
  through the real engine, trace, ledger and quote guard: three captures, four
  claims, three supported, one contradicted, an answer with three citations and
  one uncited sentence.

No network, no gateway, no key needed for the second point: a key is *set* so
that its absence from every response is a real assertion rather than an
accident of an empty environment.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from mas.api.app import DASHBOARD_DIR, create_app
from mas.api.config import ApiConfig
from mas.runtime.state import TERMINAL_STATUSES
from mas.settings import Settings, load_settings

GATEWAY_KEY = "sk-live-DASHBOARD-NEVER-PUBLISH-91ab"
QUESTION = "How did Acme's cloud business perform in 2021?"
FAIL_QUESTION = "[fail] Did Acme's revenue fall in 2021?"
WAIT_S = 20.0
TERMINAL_KINDS = {"run.finished", "run.failed", "run.cancelled"}
IMPORT_RE = re.compile(r'from\s+"(\./[^"]+\.js)"')
STATIC_REF_RE = re.compile(r'(?:href|src)="(/static/[^"]+)"')


def stub_settings(workdir: Path, **extra: str) -> Settings:
    """Settings in stub mode, every directory under ``workdir``."""
    environ = {
        "MAS_PROVIDER": "stub",
        "MAS_TRACE_DIR": str(workdir / "traces"),
        "MAS_LEDGER_DIR": str(workdir / "ledger"),
        "MAS_STATE_DIR": str(workdir / "state"),
        "MAS_BUDGETS__RUN_DEADLINE_S": "60",
        "MAS_GATEWAY__API_KEY": GATEWAY_KEY,
        **extra,
    }
    return load_settings(env_file=None, environ=environ)


@contextmanager
def stub_client(workdir: Path, **extra: str) -> Iterator[TestClient]:
    settings = stub_settings(workdir, **extra)
    app = create_app(settings=settings, config=ApiConfig(host="127.0.0.1"))
    with TestClient(app) as client:
        yield client


def wait_terminal(client: TestClient, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + WAIT_S
    while time.monotonic() < deadline:
        body = client.get(f"/runs/{run_id}").json()
        if body["summary"]["status"] in TERMINAL_STATUSES:
            return body
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} never reached a terminal state")


def start_run(client: TestClient, question: str = QUESTION) -> str:
    response = client.post("/runs", json={"question": question, "max_sources": 3})
    assert response.status_code == 202, response.text
    return str(response.json()["run_id"])


def assets_referenced_by_the_page() -> set[str]:
    """Every static file the page can load, following the ES module imports."""
    referenced: set[str] = {"/static/index.html"}
    pending = ["app.js", "styles.css", "markdown.js"]
    index = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    for match in STATIC_REF_RE.finditer(index):
        referenced.add(match.group(1))
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        path = DASHBOARD_DIR / name
        assert path.is_file(), f"{name} is referenced but does not exist"
        if name.endswith(".js"):
            for target in IMPORT_RE.findall(path.read_text(encoding="utf-8")):
                relative = target.removeprefix("./")
                referenced.add(f"/static/{relative}")
                pending.append(relative)
    return referenced


# ---------------------------------------------------------------------------
# The page and its assets
# ---------------------------------------------------------------------------


def test_the_dashboard_is_served_at_the_root(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == "no-store"
        body = response.text
        assert body.lstrip().startswith("<!doctype html>")
        assert "<title>mas research</title>" in body
        # The three entry points, each an asset that must also answer 200.
        assert "/static/styles.css" in body
        assert "/static/markdown.js" in body
        assert "/static/app.js" in body
        # Phase 6: one composer mode control, one tab strip, one Builds list.
        assert 'id="mode"' in body
        assert 'value="build"' in body
        assert 'id="build-tabs"' in body
        assert 'id="builds-list"' in body
        # Phase 7: the computer mode, its permission switch and its panel.
        assert 'value="computer"' in body
        assert 'id="allow-computer"' in body
        assert 'id="computer-view"' in body


def test_every_referenced_asset_is_served_and_is_the_file_on_disk(tmp_path: Path) -> None:
    referenced = assets_referenced_by_the_page()
    assert "/static/app.js" in referenced
    assert "/static/evidence.js" in referenced
    assert "/static/answer.js" in referenced
    assert "/static/runs.js" in referenced
    assert "/static/stream.js" in referenced
    assert "/static/state.js" in referenced
    assert "/static/format.js" in referenced
    assert "/static/builds.js" in referenced
    assert "/static/computers.js" in referenced
    with stub_client(tmp_path) as client:
        for url in sorted(referenced):
            response = client.get(url)
            assert response.status_code == 200, url
            if url.endswith(".js"):
                assert "javascript" in response.headers["content-type"], url
            if url.endswith(".css"):
                assert "css" in response.headers["content-type"], url
            assert response.content == (DASHBOARD_DIR / url.removeprefix("/static/")).read_bytes()


def test_no_static_file_is_orphaned() -> None:
    referenced = assets_referenced_by_the_page()
    on_disk = {f"/static/{path.name}" for path in DASHBOARD_DIR.iterdir() if path.is_file()}
    assert on_disk == referenced, f"unreferenced assets: {sorted(on_disk - referenced)}"


def test_every_event_a_view_handles_is_subscribed_to() -> None:
    """A handler for a kind the stream never subscribes to is dead code.

    EventSource dispatches named events; a frame whose ``event:`` is not one of
    ``KINDS`` is dropped by the browser before ``onFrame`` can advance the seq.
    """
    stream = (DASHBOARD_DIR / "stream.js").read_text(encoding="utf-8")
    block = re.search(r"const KINDS = \[(.*?)\];", stream, re.S)
    assert block is not None, "stream.js has no KINDS list"
    subscribed = set(re.findall(r'"([a-z_.]+)"', block.group(1)))
    handled: set[str] = set()
    for name in ("app.js", "computers.js", "builds.js"):
        text = (DASHBOARD_DIR / name).read_text(encoding="utf-8")
        handled |= set(re.findall(r'case "([a-z_.]+)"', text))
    assert handled, "the scan found no event handlers"
    assert handled <= subscribed, f"handled but never subscribed: {sorted(handled - subscribed)}"


def test_the_stream_subscribes_to_every_contract_kind() -> None:
    """The full list, not only the kinds with a view: gaps are counted by seq.

    A dropped frame does not advance ``lastSeq``, so the next subscribed frame
    looks like a gap and the dashboard refetches the whole run. The computer run
    did that on every action before its kinds were subscribed.
    """
    from mas.contracts import EVENT_KINDS

    stream = (DASHBOARD_DIR / "stream.js").read_text(encoding="utf-8")
    block = re.search(r"const KINDS = \[(.*?)\];", stream, re.S)
    assert block is not None, "stream.js has no KINDS list"
    subscribed = re.findall(r'"([a-z_.]+)"', block.group(1))
    assert subscribed == list(EVENT_KINDS), (
        f"stream.js and mas.contracts.EVENT_KINDS disagree: "
        f"missing {sorted(set(EVENT_KINDS) - set(subscribed))}, "
        f"extra {sorted(set(subscribed) - set(EVENT_KINDS))}"
    )


def test_the_page_needs_no_network_of_its_own() -> None:
    """No CDN, no remote font, no absolute URL as a script or stylesheet source."""
    for name in (
        "index.html",
        "app.js",
        "answer.js",
        "evidence.js",
        "format.js",
        "runs.js",
        "state.js",
        "stream.js",
        "builds.js",
        "computers.js",
    ):
        text = (DASHBOARD_DIR / name).read_text(encoding="utf-8")
        assert 'src="http' not in text, name
        assert 'href="http' not in text, name
        assert 'from "http' not in text, name
        assert "cdn." not in text.lower(), name


def test_the_vendored_renderer_is_unchanged() -> None:
    """The dashboard ships one vendored renderer, pinned by its digest.

    v1's copy is gone in 2.0.0, so the digest is the record: an edit to the
    renderer has to be a deliberate edit here, not a silent replacement.
    """
    import hashlib

    copied = (DASHBOARD_DIR / "markdown.js").read_bytes()
    # Git checks the file out with CRLF on Windows and LF in CI; the digest is
    # of the canonical LF content so both platforms pin the same bytes.
    canonical = copied.replace(b"\r\n", b"\n")
    assert hashlib.sha256(canonical).hexdigest() == (
        "a59bc9dd4897edd915aee0606c5b24bfe25deaf0522472371aa86d7d2117f946"
    )


# ---------------------------------------------------------------------------
# /health: the only configuration the page ever sees
# ---------------------------------------------------------------------------


def test_health_carries_exactly_the_fields_the_page_reads(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        health = client.get("/health").json()
        for field in ("status", "version", "provider", "provider_configured"):
            assert field in health, field
        assert health["status"] == "ok"
        assert health["provider"] == "stub"
        assert health["provider_configured"] is True, (
            "stub mode can serve a run, so it is configured"
        )
        assert set(health["queue"]) >= {"depth", "max_queued", "active_run_id"}
        assert isinstance(health["breakers"], list)
        assert set(health["supervisor"]) >= {
            "calls",
            "attempts",
            "responses",
            "failures",
            "cost_usd",
        }


def test_no_response_contains_the_gateway_key(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        responses = [client.get("/"), client.get("/api"), client.get("/health")]
        responses += [client.get(url) for url in sorted(assets_referenced_by_the_page())]
        for response in responses:
            assert GATEWAY_KEY not in response.text
            assert "DASHBOARD-NEVER-PUBLISH" not in response.text
        # The masked form is equally forbidden: it is still key material.
        assert "sk-live" not in client.get("/health").text


def test_the_json_index_moved_to_api(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        body = client.get("/api").json()
        assert body["name"] == "mas-api"
        paths = {endpoint["path"] for endpoint in body["endpoints"]}
        assert {"/", "/api", "/health", "/runs"} <= paths
        assert body["dashboard"] == "/"


# ---------------------------------------------------------------------------
# The stub result the page is built against
# ---------------------------------------------------------------------------


def test_a_stub_run_produces_the_shape_the_page_renders(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        run_id = start_run(client)
        detail = wait_terminal(client, run_id)
        summary = detail["summary"]
        assert summary["status"] == "succeeded"
        assert summary["sources_total"] == 3
        assert summary["claims_total"] == 4
        assert summary["verdicts"] == {
            "supported": 3,
            "contradicted": 1,
            "insufficient_evidence": 0,
            "ambiguous": 0,
            "unvalidated": 0,
        }
        state = detail["state"]
        assert state["degraded"] is False
        assert state["degraded_causes"] == []
        answer = state["answer"]
        assert answer["uncited_sentences"] == 1
        assert len(answer["cited_claim_ids"]) == 3
        markers = re.findall(r"\[(c_[0-9A-HJKMNP-TV-Z]{26})\]", answer["text"])
        assert len(markers) == 3
        assert set(markers) == set(answer["cited_claim_ids"])


def test_the_evidence_a_person_clicks_is_locatable_in_the_capture(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        run_id = start_run(client)
        wait_terminal(client, run_id)
        claims = client.get(f"/runs/{run_id}/claims").json()["claims"]
        cited = [claim for claim in claims if claim["cited_in_answer"]]
        assert len(cited) == 3
        for item in cited:
            detail = client.get(f"/runs/{run_id}/claims/{item['claim_id']}").json()
            assert detail["claim"]["state"] == "supported"
            assert detail["latest_verdict"]["verdict"] == "supported"
            assert detail["latest_verdict"]["validator_model"] == "stub-scripted"
            source = client.get(f"/runs/{run_id}/sources/{item['source_id']}").json()
            quote = detail["evidence"]["quote"]
            offset = detail["evidence"]["offset"]
            assert quote
            assert source["text"][offset : offset + len(quote)] == quote
            assert source["source"]["title"], "a capture carries the title it declared"
            assert source["source"]["fetched_at"]
            assert detail["evidence"]["href"].startswith("https://")

        contradicted = [claim for claim in claims if claim["state"] == "contradicted"]
        assert len(contradicted) == 1
        assert contradicted[0]["cited_in_answer"] is False
        assert contradicted[0]["answer_span"] is None


def test_a_challenge_appends_a_version_and_keeps_the_first(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        run_id = start_run(client)
        wait_terminal(client, run_id)
        claim = client.get(f"/runs/{run_id}/claims").json()["claims"][0]
        first = client.get(f"/runs/{run_id}/claims/{claim['claim_id']}").json()
        assert [version["version"] for version in first["verdicts"]] == [1]

        appended = client.post(f"/runs/{run_id}/claims/{claim['claim_id']}/challenge")
        assert appended.status_code == 200, appended.text
        assert appended.json()["versions"] == 2

        after = client.get(f"/runs/{run_id}/claims/{claim['claim_id']}").json()
        assert [version["version"] for version in after["verdicts"]] == [1, 2]
        assert after["verdicts"][0]["verdict"] == first["verdicts"][0]["verdict"]
        assert after["verdicts"][0]["created_at"] == first["verdicts"][0]["created_at"]
        assert after["latest_verdict"]["version"] == 2


def test_a_failed_stub_run_is_structured_not_a_bare_error(tmp_path: Path) -> None:
    with stub_client(tmp_path) as client:
        run_id = start_run(client, FAIL_QUESTION)
        detail = wait_terminal(client, run_id)
        assert detail["summary"]["status"] == "failed"
        events = client.get(f"/runs/{run_id}/trace?since_seq=0").json()["events"]
        last = events[-1]
        assert last["kind"] == "run.failed"
        assert last["payload"]["kind"] == "auth"
        assert "write" in last["payload"]["message"]
        # The evidence a run gathered before it failed is still readable.
        claims = client.get(f"/runs/{run_id}/claims").json()["claims"]
        assert len(claims) == 4


def test_the_health_queue_reports_a_live_run(tmp_path: Path) -> None:
    with stub_client(tmp_path, MAS_STUB__DELAY_S="0.05") as client:
        run_id = start_run(client)
        seen_active = False
        deadline = time.monotonic() + WAIT_S
        while time.monotonic() < deadline:
            queue = client.get("/health").json()["queue"]
            if queue["active_run_id"] == run_id:
                seen_active = True
                break
            if client.get(f"/runs/{run_id}").json()["summary"]["status"] in TERMINAL_STATUSES:
                break
            time.sleep(0.02)
        assert seen_active, "the page's health line could never show the active run"
