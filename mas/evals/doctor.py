"""The ``doctor`` eval suite: what the pre-flight says before a run spends time.

Three cases, all offline. The gateway is a stub caller, the search providers are
the real chain over the saved phase-18 pages, and the optional-dependency
importer is absent on purpose, so the verdicts do not depend on this machine.

Case spec keys:

* ``scenario`` — ``all_green``, ``blocked_search`` or ``missing_key``.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

import httpx

from mas.runtime.doctor import DoctorReport, run_doctor
from mas.settings import Settings, load_settings

FIXTURES: Final = Path(__file__).parent / "fixtures" / "search"
SECRET: Final = "sk-doctor-eval-secret-do-not-print"
HTTP_BLOCKED: Final = 202


def _settings(workdir: Path, *, key: str = SECRET) -> Settings:
    return load_settings(
        environ={
            "MAS_PROVIDER": "gateway",
            "MAS_GATEWAY__BASE_URL": "http://fixture.test/v1",
            "MAS_GATEWAY__API_KEY": key,
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
        },
        env_file=None,
    )


def _transport(*, blocked: bool) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if blocked:
            name = "duckduckgo_html_challenge.html"
        elif request.method == "POST":
            name = "duckduckgo_html_results.html"
        elif request.url.host == "lite.duckduckgo.com":
            name = "duckduckgo_lite_results.html"
        else:
            name = "mojeek_results.html"
        text = (FIXTURES / name).read_text(encoding="utf-8")
        return httpx.Response(HTTP_BLOCKED if blocked else 200, text=text)

    return httpx.MockTransport(handler)


def _answered(settings: Settings, timeout_s: float) -> tuple[bool, str]:
    del settings, timeout_s
    return True, "answered as pooled-deepseek"


def _absent(name: str) -> Any:
    raise ImportError(f"no module named {name}")


def _document(report: DoctorReport) -> Mapping[str, Any]:
    render = report.render()
    return {
        "exit_code": report.exit_code,
        "failures": [check.name for check in report.failures],
        "statuses": {check.name: check.status for check in report.checks},
        "gateway_detail": next(
            (check.detail for check in report.checks if check.name == "gateway"), ""
        ),
        "search_detail": next(
            (check.detail for check in report.checks if check.name == "search"), ""
        ),
        "render": render,
        "summary": report.summary(),
        "secret_in_render": SECRET in render,
        "roles": len(report.roles),
    }


def run_doctor_case(spec: Mapping[str, Any], workdir: Path) -> Mapping[str, Any]:
    """Run one doctor eval case through the real checks and report the verdict."""
    scenario = str(spec.get("scenario", ""))
    if scenario == "all_green":
        return _document(
            run_doctor(
                _settings(workdir),
                gateway_caller=_answered,
                search_transport=_transport(blocked=False),
                importer=_absent,
            )
        )
    if scenario == "blocked_search":
        return _document(
            run_doctor(
                _settings(workdir),
                gateway_caller=_answered,
                search_transport=_transport(blocked=True),
                importer=_absent,
            )
        )
    if scenario == "missing_key":
        report = run_doctor(
            _settings(workdir, key=""),
            gateway_caller=_answered,
            search_transport=_transport(blocked=False),
            importer=_absent,
        )
        document = dict(_document(report))
        document["key_configured"] = report.key_configured
        return document
    raise ValueError(f"unknown doctor eval scenario {scenario!r}")


__all__ = ["run_doctor_case"]
