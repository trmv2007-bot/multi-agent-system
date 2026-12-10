"""``mas doctor``: the checks, their verdicts, and the secret that never prints.

Every case runs offline. The gateway is a stub caller and the search providers
are the real chain over the saved pages from the phase-18 suite, so the checks
under test are the product's own code with the network replaced, not a mock of
the doctor.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from mas.runtime import cli
from mas.runtime.doctor import DoctorReport, run_doctor
from mas.settings import Settings, load_settings

SEARCH_FIXTURES = Path(__file__).parent.parent / "mas" / "evals" / "fixtures" / "search"
SECRET = "sk-doctor-secret-do-not-print"


def _settings(tmp_path: Path, *, key: str = SECRET, provider: str = "gateway") -> Settings:
    return load_settings(
        environ={
            "MAS_PROVIDER": provider,
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": key,
            "MAS_TRACE_DIR": str(tmp_path / "traces"),
            "MAS_LEDGER_DIR": str(tmp_path / "ledger"),
            "MAS_STATE_DIR": str(tmp_path / "state"),
        },
        env_file=None,
    )


def _transport(*, blocked: bool = False, statuses: Mapping[str, int] | None = None) -> httpx.MockTransport:
    statuses = statuses or {}

    def handler(request: httpx.Request) -> httpx.Response:
        if blocked:
            name = "duckduckgo_html_challenge.html"
        elif request.method == "POST":
            name = "duckduckgo_html_results.html"
        elif request.url.host == "lite.duckduckgo.com":
            name = "duckduckgo_lite_results.html"
        else:
            name = "mojeek_results.html"
        text = (SEARCH_FIXTURES / name).read_text(encoding="utf-8")
        return httpx.Response(statuses.get(name, 200), text=text)

    return httpx.MockTransport(handler)


def _answered(settings: Settings, timeout_s: float) -> tuple[bool, str]:
    del settings, timeout_s
    return True, "answered as pooled-deepseek"


def _absent(name: str) -> Any:
    raise ImportError(f"no module named {name}")


def test_everything_green_exits_zero_and_never_prints_the_key(tmp_path: Path) -> None:
    report = run_doctor(
        _settings(tmp_path),
        gateway_caller=_answered,
        search_transport=_transport(),
        importer=_absent,
    )
    assert report.exit_code == 0
    assert report.failures == []
    rendered = report.render()
    assert SECRET not in rendered
    assert "key configured" in rendered
    assert "everything a research run needs works" in rendered
    statuses = {check.name: check.status for check in report.checks}
    assert statuses["gateway"] == "ok"
    assert statuses["search"] == "ok"
    assert statuses["trace dir"] == statuses["ledger dir"] == statuses["state dir"] == "ok"
    assert statuses["cache"] == "ok"
    assert statuses["roles"] == "ok"
    assert statuses["voice"] == "skip"
    assert report.roles and any(role.startswith("extract") for role in report.roles)


def test_a_missing_key_exits_one_and_names_the_gateway(tmp_path: Path) -> None:
    report = run_doctor(
        _settings(tmp_path, key=""),
        gateway_caller=_answered,
        search_transport=_transport(),
        importer=_absent,
    )
    assert report.exit_code == 1
    gateway = next(check for check in report.checks if check.name == "gateway")
    assert gateway.status == "fail"
    assert "no API key" in gateway.detail
    assert gateway.fix
    assert "research runs will fail: gateway" in report.render()
    assert "no key configured" in report.render()


def test_a_blocked_search_exits_one_and_names_every_provider(tmp_path: Path) -> None:
    report = run_doctor(
        _settings(tmp_path),
        gateway_caller=_answered,
        search_transport=_transport(blocked=True),
        importer=_absent,
    )
    assert report.exit_code == 1
    search = next(check for check in report.checks if check.name == "search")
    assert search.status == "fail"
    for provider in ("duckduckgo-html", "duckduckgo-lite", "mojeek"):
        assert provider in search.detail
    assert "challenged" in search.detail
    assert "research runs will fail: search" in report.render()


def test_one_blocked_provider_and_one_serving_stays_green_and_names_the_block(tmp_path: Path) -> None:
    report = run_doctor(
        _settings(tmp_path),
        gateway_caller=_answered,
        search_transport=_transport(statuses={"mojeek_results.html": 403}),
        importer=_absent,
    )
    assert report.exit_code == 0
    search = next(check for check in report.checks if check.name == "search")
    assert search.status == "ok"
    assert "mojeek http_error (HTTP 403)" in search.detail


def test_a_gateway_that_raises_is_a_failed_check_not_a_crash(tmp_path: Path) -> None:
    def broken(settings: Settings, timeout_s: float) -> tuple[bool, str]:
        del settings, timeout_s
        raise RuntimeError("no route to host")

    report = run_doctor(
        _settings(tmp_path),
        gateway_caller=broken,
        search_transport=_transport(),
        importer=_absent,
    )
    assert report.exit_code == 1
    gateway = next(check for check in report.checks if check.name == "gateway")
    assert gateway.status == "fail"
    assert "no route to host" in gateway.detail


def test_a_provider_error_echoing_the_key_is_scrubbed(tmp_path: Path) -> None:
    def leaks(settings: Settings, timeout_s: float) -> tuple[bool, str]:
        del timeout_s
        return False, f"auth: rejected key {settings.gateway.api_key.get_secret_value()}"

    report = run_doctor(
        _settings(tmp_path),
        gateway_caller=leaks,
        search_transport=_transport(),
        importer=_absent,
    )
    assert report.exit_code == 1
    assert SECRET not in report.render()


def test_a_stub_provider_skips_the_gateway_and_stays_green(tmp_path: Path) -> None:
    report = run_doctor(
        _settings(tmp_path, provider="stub"),
        gateway_caller=_answered,
        search_transport=_transport(),
        importer=_absent,
    )
    assert report.exit_code == 0
    gateway = next(check for check in report.checks if check.name == "gateway")
    assert gateway.status == "skip"
    assert "stub provider" in gateway.detail


def test_an_unwritable_directory_exits_one(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    blocker = tmp_path / "traces"
    blocker.write_text("not a directory", encoding="utf-8")
    report = run_doctor(
        settings,
        gateway_caller=_answered,
        search_transport=_transport(),
        importer=_absent,
    )
    assert report.exit_code == 1
    trace = next(check for check in report.checks if check.name == "trace dir")
    assert trace.status == "fail"
    assert trace.fix


def test_a_damaged_cache_index_exits_one(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    ledger = tmp_path / "ledger"
    ledger.mkdir(parents=True)
    (ledger / "cache.jsonl").write_text('{"url": "https://example.test/a"}\nnot json\n', encoding="utf-8")
    report = run_doctor(
        settings,
        gateway_caller=_answered,
        search_transport=_transport(),
        importer=_absent,
    )
    assert report.exit_code == 1
    cache = next(check for check in report.checks if check.name == "cache")
    assert cache.status == "fail"
    assert "unreadable line" in cache.detail


def test_the_optional_blocks_never_change_the_exit_code(tmp_path: Path) -> None:
    report = run_doctor(
        _settings(tmp_path),
        gateway_caller=_answered,
        search_transport=_transport(),
        importer=_absent,
    )
    voice = next(check for check in report.checks if check.name == "voice")
    assert voice.status == "skip" and not voice.required
    assert 'pip install -e ".[voice]"' == voice.fix


def test_the_render_fits_a_terminal(tmp_path: Path) -> None:
    report = run_doctor(
        _settings(tmp_path),
        gateway_caller=_answered,
        search_transport=_transport(),
        importer=_absent,
    )
    for line in report.render().splitlines():
        assert len(line) <= 200, line


def test_the_cli_returns_the_reports_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MAS_PROVIDER", "stub")
    monkeypatch.setenv("MAS_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setenv("MAS_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("MAS_STATE_DIR", str(tmp_path / "state"))

    def report(settings: Settings, **kwargs: Any) -> DoctorReport:
        del settings, kwargs
        return DoctorReport(
            provider="stub",
            checks=[
                {
                    "name": "gateway",
                    "status": "skip",
                    "detail": "the stub provider is scripted",
                }
            ],
        )

    monkeypatch.setattr(cli, "run_doctor", report)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "mas doctor" in out
    assert "everything a research run needs works" in out
