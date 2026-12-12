"""``mas doctor``: what a research run needs, checked before it wastes a run.

A phase-18 run failed every search because the gateway had no key, and the
person only learned that from a failed run's notes. This module is the same
knowledge, available in one command: one real model call, one probe query per
search provider, the three directories the runtime writes to, the cache index,
the role-to-model mapping, and whether the optional voice and desktop extras are
installed. Every check is one line with a verdict and a fix, and the process
exits 0 only when everything a research run needs works.

Two rules it keeps:

* **The key is never printed.** The check reports whether a key is configured,
  the endpoint, and what the one-token call answered. No branch renders the
  secret, and every detail string is scrubbed of it before the report is built,
  so a provider whose error echoes a header cannot leak it either.
* **A skip is not a failure.** The voice and desktop extras are optional, and so
  is the gateway in stub mode; they are reported as ``skip`` with what it costs,
  and they never change the exit code.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from mas.ledger.cache import SourceCache
from mas.providers.openai_compat import build_gateway
from mas.providers.types import ProviderError
from mas.settings import RoleLink, Settings, mask_secret
from mas.tools.search import DEFAULT_PROBE_QUERY, ProviderProbe, probe_chain
from mas.voice import stt_available, tts_available

CheckStatus = Literal["ok", "fail", "skip"]
GatewayCaller = Callable[[Settings, float], "tuple[bool, str]"]
"""``(answered, detail)`` for the gateway check; ``detail`` must be printable."""
LinkProber = Callable[[Settings, "RoleLink", float], "tuple[CheckStatus, str, str]"]
"""``(state, kind, detail)`` for one role link: one tiny call, or a skip."""

REQUIRED_ROLES: Final = ("classify", "extract", "validate", "write")
"""The roles the research graph calls. A typo in ``MAS_ROLES`` must be caught here."""

GATEWAY_CALL_TIMEOUT_S: Final = 30.0
DOCTOR_TIMEOUT_S: Final = 20.0
PROBE_FILE: Final = ".mas-doctor-probe"
DETAIL_LIMIT: Final = 400
DETAIL_WIDTH: Final = 104
FIX_WIDTH: Final = 62
MIN_CHAIN_LINKS: Final = 2
"""Fewer links than this is a role a single capacity fault can silence."""


class DoctorCheck(BaseModel):
    """One check: what it looked at, what it found, and what to do about it."""

    model_config = ConfigDict(extra="forbid")

    name: str
    status: CheckStatus
    detail: str = ""
    fix: str = ""
    required: bool = True


class ChainLinkHealth(BaseModel):
    """One link of one role's chain, and what the doctor just saw it do."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    state: CheckStatus = "skip"
    kind: str = ""
    detail: str = ""

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"

    def word(self) -> str:
        return "ok" if self.state == "ok" else (self.kind or self.state)


class ChainHealth(BaseModel):
    """One role's whole chain: how many links, which model, what each just said."""

    model_config = ConfigDict(extra="forbid")

    role: str
    links: list[ChainLinkHealth] = Field(default_factory=list)

    @property
    def would_empty(self) -> bool:
        """No link answered and none is unknown: a run of this role has no way out."""
        probed = [link for link in self.links if link.state != "skip"]
        return bool(probed) and all(link.state == "fail" for link in probed)

    @property
    def distinct(self) -> int:
        return len({link.label for link in self.links})

    def problem(self) -> str:
        if not self.links:
            return "no link"
        if len(self.links) < MIN_CHAIN_LINKS:
            return f"one link only ({self.links[0].label})"
        if self.distinct < len(self.links):
            return f"links are not distinct ({self.links[0].label})"
        failed = [link for link in self.links if link.state == "fail"]
        if self.would_empty:
            return (
                "every link failed ("
                + ", ".join(f"{link.label} {link.word()}" for link in failed)
                + ")"
            )
        return ""

    def line(self) -> str:
        parts = " -> ".join(f"{link.label} {link.word()}" for link in self.links)
        count = len(self.links)
        return f"{self.role.ljust(9)} {count} link(s)  {parts}"


class DoctorReport(BaseModel):
    """Every check's verdict, and the one line a person reads first."""

    model_config = ConfigDict(extra="forbid")

    checks: list[DoctorCheck] = Field(default_factory=list)
    provider: str = ""
    gateway: str = ""
    key_configured: bool = False
    roles: list[str] = Field(default_factory=list)
    chains: list[ChainHealth] = Field(default_factory=list)

    @property
    def failures(self) -> list[DoctorCheck]:
        return [check for check in self.checks if check.required and check.status == "fail"]

    @property
    def ok(self) -> bool:
        """Everything a research run needs works."""
        return not self.failures

    @property
    def exit_code(self) -> int:
        return 0 if self.ok else 1

    def skipped_optional(self) -> int:
        return sum(1 for check in self.checks if not check.required and check.status != "ok")

    def summary(self) -> str:
        if self.failures:
            names = ", ".join(check.name for check in self.failures)
            return f"research runs will fail: {names} — fix the failing check(s) above"
        if self.provider == "stub":
            return "everything a research run needs works in stub mode (no network is used)"
        optional = self.skipped_optional()
        tail = f"; {optional} optional dependency group(s) absent" if optional else ""
        return f"everything a research run needs works{tail}"

    def render(self) -> str:
        """The report as the table a person reads in the terminal."""
        lines = [f"mas doctor  provider={self.provider}"]
        if self.gateway:
            key = "key configured" if self.key_configured else "no key configured"
            lines[0] += f"  gateway={self.gateway} ({key})"
        headers = ("CHECK", "VERDICT", "DETAIL", "FIX")
        rows = [
            (
                check.name,
                check.status,
                _clip(check.detail, DETAIL_WIDTH),
                _clip(check.fix, FIX_WIDTH),
            )
            for check in self.checks
        ]
        widths = [len(header) for header in headers]
        for row in rows:
            widths = [max(width, len(value)) for width, value in zip(widths, row)]
        lines.append("")
        lines.append(_row(headers, widths))
        lines.extend(_row(row, widths) for row in rows)
        if self.roles:
            lines.append("")
            lines.append("ROLES")
            lines.extend(f"  {role}" for role in self.roles)
        if self.chains:
            lines.append("")
            lines.append("CHAINS")
            lines.extend(f"  {chain.line()}" for chain in self.chains)
        lines.append("")
        lines.append(f"SUMMARY  {self.summary()}")
        return "\n".join(lines)


def _row(values: tuple[str, ...], widths: list[int]) -> str:
    return "  ".join(value.ljust(width) for value, width in zip(values, widths)).rstrip()


def run_doctor(  # noqa: PLR0913 - every seam is a keyword the eval cases name
    settings: Settings,
    *,
    gateway_caller: GatewayCaller | None = None,
    link_prober: LinkProber | None = None,
    search_transport: Any = None,
    probe_query: str = DEFAULT_PROBE_QUERY,
    timeout_s: float = DOCTOR_TIMEOUT_S,
    importer: Callable[[str], Any] | None = None,
) -> DoctorReport:
    """Run every check and return the report. Nothing here raises.

    ``gateway_caller``, ``link_prober``, ``search_transport`` and ``importer``
    are the test seams: the eval cases run the real check code against a
    scripted gateway, a scripted search and an optional-dependency importer that
    can be absent on purpose.
    """
    key = settings.gateway.api_key.get_secret_value()
    report = DoctorReport(
        provider=settings.provider,
        gateway=settings.gateway.base_url if settings.provider == "gateway" else "",
        key_configured=bool(key),
    )
    gateway = _gateway_check(
        settings, caller=gateway_caller or _probe_gateway, timeout_s=timeout_s, key=key
    )
    report.checks.append(gateway)
    report.checks.append(
        _search_check(probe_query, timeout_s=timeout_s, transport=search_transport, key=key)
    )
    report.checks.append(_directory_check("trace dir", settings.trace_dir, key=key))
    report.checks.append(_directory_check("ledger dir", settings.ledger_dir, key=key))
    report.checks.append(_directory_check("state dir", settings.state_dir, key=key))
    report.checks.append(_cache_check(settings, key=key))
    roles_check = _roles_check(settings)
    report.checks.append(roles_check)
    if roles_check.status == "ok":
        report.roles = _role_lines(settings)
    prober = link_prober or _gateway_prober(gateway_caller) or _probe_link
    chains_check, chains = _chains_check(
        settings, prober=prober, timeout_s=timeout_s, key=key, gateway=gateway
    )
    report.checks.append(chains_check)
    report.chains = chains
    report.checks.append(_voice_check(importer))
    report.checks.append(_desktop_check())
    return report


def _gateway_prober(gateway_caller: GatewayCaller | None) -> LinkProber | None:
    """A scripted gateway caller stands in for every link probe, as it did before.

    The doctor's test and eval seams script one gateway call; that script says
    "the gateway answers", so every link is reported as answering. A real run
    uses :func:`_probe_link`, which knows which model each link resolves to and
    keeps that model's error class.
    """
    if gateway_caller is None:
        return None

    def probe(settings: Settings, link: RoleLink, timeout_s: float) -> tuple[CheckStatus, str, str]:
        del link
        answered, detail = gateway_caller(settings, timeout_s)
        return ("ok" if answered else "fail"), ("" if answered else "gateway"), detail

    return probe


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def _gateway_check(
    settings: Settings, *, caller: GatewayCaller, timeout_s: float, key: str
) -> DoctorCheck:
    if settings.provider != "gateway":
        return DoctorCheck(
            name="gateway",
            status="skip",
            detail="the stub provider is scripted; no gateway is used",
        )
    if not settings.gateway.base_url:
        return DoctorCheck(
            name="gateway",
            status="fail",
            detail="no gateway base URL is configured",
            fix="set MAS_GATEWAY__BASE_URL (or KEYPOOL_BASE_URL) in .env",
        )
    if not key:
        return DoctorCheck(
            name="gateway",
            status="fail",
            detail=(
                "no API key is configured; every model call will fail on auth, "
                "and the planner is the first call a run makes"
            ),
            fix="set MAS_GATEWAY__API_KEY (or KEYPOOL_API_KEY) in .env",
        )
    started = time.perf_counter()
    try:
        answered, detail = caller(settings, timeout_s)
    except Exception as exc:  # a check that crashes is a failed check, never a crash
        answered, detail = False, f"{type(exc).__name__}: {exc}"
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    if not answered:
        return DoctorCheck(
            name="gateway",
            status="fail",
            detail=_trim(_scrub(detail, key)),
            fix="check the key, the base URL and the model name; the run will fail here",
        )
    return DoctorCheck(
        name="gateway",
        status="ok",
        detail=_trim(_scrub(f"{detail} in {elapsed_ms} ms", key)),
    )


def _probe_gateway(settings: Settings, timeout_s: float) -> tuple[bool, str]:
    """One real completion of at most one token, from the plan node's own model."""
    link = _first_link(settings, "classify")
    model = settings.model_for(link) if link is not None else settings.gateway.model
    timeout = min(settings.gateway.timeout_s, max(1.0, timeout_s), GATEWAY_CALL_TIMEOUT_S)
    provider = build_gateway(
        settings.gateway.base_url,
        settings.gateway.api_key,
        model=model,
        timeout_s=timeout,
    )
    try:
        completion = provider.complete(
            [{"role": "user", "content": "Reply with the single word ok."}],
            model=model,
            max_tokens=1,
            temperature=0.0,
        )
    except ProviderError as exc:
        return False, f"{exc.kind}: {exc}"
    finally:
        provider.close()
    return True, f"answered as {completion.model}"


def _first_link(settings: Settings, role: str) -> Any:
    try:
        chain = settings.role_chain(role)
    except ValueError:
        return None
    return chain[0] if chain else None


def _chains_check(
    settings: Settings,
    *,
    prober: LinkProber,
    timeout_s: float,
    key: str,
    gateway: DoctorCheck,
) -> tuple[DoctorCheck, list[ChainHealth]]:
    """Would a run come back empty right now? Per role, link by link.

    The one question the Q4 failure needed answered: a role had two configured
    links, but the first was skipped by its breaker and the second was
    throttled, so the run ended with nothing. Two probe calls (one per distinct
    model) tell the person what the chain would do before a run spends ten
    minutes discovering it.
    """
    if settings.provider != "gateway":
        return (
            DoctorCheck(
                name="chains",
                status="skip",
                detail="the stub provider is scripted; each role has one scripted link",
            ),
            [],
        )
    if gateway.status != "ok":
        return (
            DoctorCheck(
                name="chains",
                status="skip",
                detail=f"not probed while the gateway check is {gateway.status}",
                fix="fix the gateway check first; a chain cannot outrun a missing key",
            ),
            [],
        )
    probes: dict[str, tuple[CheckStatus, str, str]] = {}
    chains = [
        _chain_health(settings, role, prober=prober, timeout_s=timeout_s, key=key, probes=probes)
        for role in sorted(settings.roles)
    ]
    problems = [f"{chain.role}: {chain.problem()}" for chain in chains if chain.problem()]
    failed = [
        f"{chain.role} {link.label} {link.word()}"
        for chain in chains
        for link in chain.links
        if link.state == "fail"
    ]
    skipped = [link.label for chain in chains for link in chain.links if link.state == "skip"]
    detail = (
        f"{len(chains)} role(s), {sum(len(chain.links) for chain in chains)} link(s), "
        f"{len(probes)} distinct link(s)"
    )
    if problems:
        detail += "; would come back empty: " + "; ".join(problems)
    elif failed:
        detail += "; a link failed but a later one answered: " + ", ".join(failed)
    elif skipped:
        detail += "; not probed: " + ", ".join(sorted(set(skipped)))
    else:
        detail += "; every role has a second distinct link and every link answered"
    if problems:
        return (
            DoctorCheck(
                name="chains",
                status="fail",
                detail=_trim(detail),
                fix="keep two distinct links per role; check the failing model on the gateway",
            ),
            chains,
        )
    return DoctorCheck(name="chains", status="ok", detail=_trim(detail)), chains


def _chain_health(  # noqa: PLR0913 - every argument is one wiring seam
    settings: Settings,
    role: str,
    *,
    prober: LinkProber,
    timeout_s: float,
    key: str,
    probes: dict[str, tuple[CheckStatus, str, str]],
) -> ChainHealth:
    """One role's chain, probing each distinct link at most once."""
    try:
        links = settings.role_chain(role)
    except ValueError as exc:
        return ChainHealth(
            role=role,
            links=[
                ChainLinkHealth(
                    provider="?", model="", state="fail", kind="unknown_role", detail=str(exc)
                )
            ],
        )
    return ChainHealth(
        role=role,
        links=[
            _link_health(settings, link, prober=prober, timeout_s=timeout_s, key=key, probes=probes)
            for link in links
        ],
    )


def _link_health(  # noqa: PLR0913 - every argument is one wiring seam
    settings: Settings,
    link: RoleLink,
    *,
    prober: LinkProber,
    timeout_s: float,
    key: str,
    probes: dict[str, tuple[CheckStatus, str, str]],
) -> ChainLinkHealth:
    try:
        model = settings.model_for(link)
    except ValueError as exc:
        return ChainLinkHealth(
            provider=link.provider, model="", state="fail", kind="no_model", detail=str(exc)
        )
    label = f"{link.provider}:{model}"
    if label not in probes:
        try:
            state, kind, detail = prober(settings, link, timeout_s)
        except Exception as exc:  # a probe that crashes is a failed link
            state, kind, detail = "fail", type(exc).__name__, str(exc)
        probes[label] = (state, kind, _trim(_scrub(detail, key)))
    state, kind, detail = probes[label]
    return ChainLinkHealth(
        provider=link.provider, model=model, state=state, kind=kind, detail=detail
    )


def _probe_link(
    settings: Settings, link: RoleLink, timeout_s: float
) -> tuple[CheckStatus, str, str]:
    """One real completion of at most one token, on the model this link names."""
    if link.provider != "gateway":
        return "skip", link.provider, f"{link.provider} is not probed by the doctor"
    try:
        model = settings.model_for(link)
    except ValueError as exc:
        return "fail", "no_model", str(exc)
    timeout = min(settings.gateway.timeout_s, max(1.0, timeout_s), GATEWAY_CALL_TIMEOUT_S)
    provider = build_gateway(
        settings.gateway.base_url,
        settings.gateway.api_key,
        model=model,
        timeout_s=timeout,
    )
    try:
        completion = provider.complete(
            [{"role": "user", "content": "Reply with the single word ok."}],
            model=model,
            max_tokens=1,
            temperature=0.0,
        )
    except ProviderError as exc:
        return "fail", exc.kind, f"{exc.kind}: {exc}"
    except Exception as exc:
        return "fail", type(exc).__name__, f"{type(exc).__name__}: {exc}"
    finally:
        provider.close()
    return "ok", "", f"answered as {completion.model}"


def _search_check(query: str, *, timeout_s: float, transport: Any, key: str) -> DoctorCheck:
    try:
        probes = probe_chain(query, timeout_s=max(1.0, timeout_s), transport=transport)
    except Exception as exc:
        return DoctorCheck(
            name="search",
            status="fail",
            detail=_trim(_scrub(f"the probe could not run: {type(exc).__name__}: {exc}", key)),
            fix="check the network and the search endpoints",
        )
    answered = [probe for probe in probes if probe.state in {"ok", "no_results"}]
    detail = "; ".join(_probe_text(probe) for probe in probes)
    if not answered:
        return DoctorCheck(
            name="search",
            status="fail",
            detail=_trim(_scrub(f"no provider answered: {detail}", key)),
            fix=(
                "a challenge is sticky by address: retry in a minute, and keep more "
                "than one provider in the chain"
            ),
        )
    return DoctorCheck(name="search", status="ok", detail=_trim(detail))


def _probe_text(probe: ProviderProbe) -> str:
    """One provider in a few words; the challenge sentence is the state itself."""
    if probe.state == "challenged":
        return f"{probe.provider} challenged"
    return probe.line()


def _directory_check(name: str, directory: Path, *, key: str) -> DoctorCheck:
    probe = Path(directory) / PROBE_FILE
    try:
        Path(directory).mkdir(parents=True, exist_ok=True)
        probe.write_text("ok\n", encoding="utf-8")
        written = probe.read_text(encoding="utf-8").strip() == "ok"
        probe.unlink()
    except OSError as exc:
        return DoctorCheck(
            name=name,
            status="fail",
            detail=_trim(_scrub(f"{directory} is not writable: {exc}", key)),
            fix="create the directory and give this user write access, or point the setting elsewhere",
        )
    del written
    return DoctorCheck(name=name, status="ok", detail=_trim(f"writable: {directory}"))


def _cache_check(settings: Settings, *, key: str) -> DoctorCheck:
    cache = SourceCache(settings.ledger_dir)
    index = cache.index_path
    if not index.is_file():
        return DoctorCheck(
            name="cache",
            status="ok",
            detail=f"empty: {index.name} does not exist yet, which is what a first run sees",
        )
    try:
        lines = [line for line in index.read_text(encoding="utf-8").splitlines() if line.strip()]
        entries = cache.entries()
    except OSError as exc:
        return DoctorCheck(
            name="cache",
            status="fail",
            detail=_trim(_scrub(f"{index} is not readable: {exc}", key)),
            fix="fix the file's permissions, or move the ledger aside and let a run rebuild it",
        )
    if len(entries) != len(lines):
        return DoctorCheck(
            name="cache",
            status="fail",
            detail=f"{len(lines) - len(entries)} unreadable line(s) in {index.name}",
            fix="a damaged index line stops every later entry being read; remove the bad line",
        )
    return DoctorCheck(name="cache", status="ok", detail=f"{len(entries)} capture(s) indexed")


def _roles_check(settings: Settings) -> DoctorCheck:
    missing = [role for role in REQUIRED_ROLES if role not in settings.roles]
    if missing:
        return DoctorCheck(
            name="roles",
            status="fail",
            detail=f"required role(s) missing: {', '.join(missing)}",
            fix="add them to MAS_ROLES, or remove the override and use the defaults",
        )
    mapping = _role_lines(settings)
    if not mapping:
        return DoctorCheck(
            name="roles",
            status="fail",
            detail="a role does not resolve to a model",
            fix="name a model for every link, or a provider with a default model",
        )
    return DoctorCheck(
        name="roles",
        status="ok",
        detail=f"{len(mapping)} role(s) resolved, required ones present",
    )


def _role_lines(settings: Settings) -> list[str]:
    lines: list[str] = []
    for role in sorted(settings.roles):
        try:
            links = settings.role_chain(role)
            models = ", ".join(f"{link.provider}:{settings.model_for(link)}" for link in links)
        except ValueError:
            return []
        lines.append(f"{role.ljust(9)} {models}")
    return lines


def _voice_check(importer: Callable[[str], Any] | None) -> DoctorCheck:
    stt = stt_available(importer=importer)
    tts = tts_available(importer=importer)
    if stt and tts:
        return DoctorCheck(
            name="voice", status="ok", detail="speech-to-text and speech are installed"
        )
    absent = [name for name, present in (("speech-to-text", stt), ("speech", tts)) if not present]
    return DoctorCheck(
        name="voice",
        status="skip",
        detail=f"{' and '.join(absent)} absent; the voice endpoints answer 501",
        fix='pip install -e ".[voice]"',
        required=False,
    )


def _desktop_check() -> DoctorCheck:
    present = False
    try:
        from mas.tools.computer import PyAutoGuiBackend

        present = PyAutoGuiBackend().available()
    except Exception:  # an import that fails is an absent dependency
        present = False
    if present:
        return DoctorCheck(name="desktop", status="ok", detail="the desktop backends are installed")
    return DoctorCheck(
        name="desktop",
        status="skip",
        detail="the desktop backends (pyautogui, pywinauto, pillow) are absent; computer runs need them",
        fix='pip install -e ".[computer]"',
        required=False,
    )


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _scrub(text: str, key: str) -> str:
    """Never let a secret reach the report, whatever a provider echoed."""
    if key and key in text:
        return text.replace(key, mask_secret(key))
    return text


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 3] + "..."


def _trim(text: str) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= DETAIL_LIMIT else collapsed[: DETAIL_LIMIT - 3] + "..."


__all__ = [
    "DOCTOR_TIMEOUT_S",
    "REQUIRED_ROLES",
    "DoctorCheck",
    "DoctorReport",
    "run_doctor",
]
