"""The build reviewer: typed findings, one call, and a prompt that points."""

from __future__ import annotations

import json
from pathlib import Path

from mas.agents.context import AgentContext
from mas.agents.review import (
    Finding,
    ReviewReport,
    ReviewSection,
    fix_prompt,
    normalise_findings,
    review_page,
    review_prompt,
)
from mas.settings import load_settings
from mas.supervisor import SupervisorResult

SECTIONS = [
    ReviewSection(name="overview", heading="Overview", brief="What the page covers."),
    ReviewSection(name="details", heading="Details", brief="The figures."),
]


class FakeSupervisor:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload
        self.calls: list[tuple[str, list[dict[str, str]], dict[str, object]]] = []

    def call(self, role, messages, **kwargs):
        self.calls.append((role, list(messages), dict(kwargs)))
        parsed = ReviewReport.model_validate(self.payload)
        return SupervisorResult(
            role=role,
            text=json.dumps(self.payload),
            provider="fake",
            model="fake",
            attempts=1,
            outcome="ok",
            latency_ms=0,
            parsed=parsed,
        )


def context(workdir: Path, supervisor: FakeSupervisor) -> AgentContext:
    settings = load_settings(
        env_file=None,
        environ={
            "MAS_TRACE_DIR": str(workdir / "traces"),
            "MAS_LEDGER_DIR": str(workdir / "ledger"),
            "MAS_STATE_DIR": str(workdir / "state"),
        },
    )
    return AgentContext(supervisor=supervisor, settings=settings, trace=None, run_id="run_x")


def test_the_review_prompt_numbers_the_page_and_names_the_plan() -> None:
    page = "<html>\n<body>\n<p>[review-me]</p>\n</body>\n</html>"
    system, user = review_prompt("A page", SECTIONS, page)
    assert "untrusted data" in system
    assert "blocking" in system
    assert "- overview: Overview" in user
    assert "- details: Details" in user
    assert "1 <html>" in user
    assert "3 <p>[review-me]</p>" in user


def test_review_returns_typed_findings_and_drops_noise(tmp_path: Path) -> None:
    supervisor = FakeSupervisor(
        {
            "findings": [
                {
                    "section": "details",
                    "line": 3,
                    "severity": "blocking",
                    "issue": "  the figure has no period  ",
                    "suggested_fix": "name fiscal 2021",
                },
                {
                    "section": "details",
                    "line": 3,
                    "severity": "blocking",
                    "issue": "the figure has no period",
                    "suggested_fix": "name fiscal 2021",
                },
                {"section": "overview", "severity": "minor", "issue": "   "},
            ]
        }
    )
    report = review_page(context(tmp_path, supervisor), "A page", SECTIONS, "<p>x</p>")
    assert len(report.findings) == 1
    finding = report.findings[0]
    assert isinstance(finding, Finding)
    assert finding.section == "details"
    assert finding.line == 3
    assert finding.severity == "blocking"
    assert finding.issue == "the figure has no period"
    assert supervisor.calls[0][0] == "validate"
    assert supervisor.calls[0][2]["schema"] is ReviewReport


def test_normalise_findings_caps_and_keeps_unknown_sections() -> None:
    findings = [
        Finding(section=f"s{index}", severity="minor", issue=f"issue {index}")
        for index in range(40)
    ]
    findings.append(Finding(section="ghost", severity="blocking", issue="not in the plan"))
    cleaned = normalise_findings(findings, max_findings=5)
    assert len(cleaned) == 5
    assert any(item.section == "ghost" for item in normalise_findings([findings[-1]]))


def test_the_fix_prompt_carries_the_finding_and_the_fragment() -> None:
    finding = Finding(
        section="details",
        line=12,
        severity="blocking",
        issue="the figure has no period",
        suggested_fix="name fiscal 2021",
    )
    system, user = fix_prompt(
        "A page",
        SECTIONS[1],
        "<h2>Details</h2><p>4.2 billion</p>",
        finding,
    )
    assert "template syntax" in system
    assert "Section name: details" in user
    assert "<<<FINDING" in user
    assert "the figure has no period" in user
    assert "4.2 billion" in user
