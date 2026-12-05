"""The v2 eval harness: cases in, declared checks out, an honest exit code.

A case is a JSON document naming a runner, a premise and deterministic checks.
The harness executes the runner with a timeout, evaluates every check against
the result document and records pass / fail / unmeasured per check. It never
turns "we could not measure this" into a pass.

A runner is named ``<module>:<function>`` and receives the case's ``input``
object plus a fresh temporary working directory. Phase 1 adds provider-reliability
runners as new modules; this file does not change to accommodate them.

A timed-out runner's thread is abandoned rather than killed. Each case has its
own directory and the harness never joins that thread again, so the next case
cannot observe it.

Exit codes: 0 every case passed, 2 a check failed or a baseline regressed,
3 something could not be measured.
"""

from __future__ import annotations

import importlib
import json
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

EVALS_DIR: Final = Path(__file__).resolve().parent
DEFAULT_CASES_DIR: Final = EVALS_DIR / "cases"
DEFAULT_RESULTS_DIR: Final = EVALS_DIR / "results"
DEFAULT_BASELINES_DIR: Final = EVALS_DIR / "baselines"

EXIT_PASS: Final = 0
EXIT_REGRESSION: Final = 2
EXIT_UNMEASURED: Final = 3

CaseStatus = Literal["pass", "fail", "unmeasured"]
CheckStatus = Literal["pass", "fail", "unmeasured"]
Runner = Callable[[Mapping[str, Any], Path], Mapping[str, Any]]

_MISSING: Final = object()


class HarnessError(Exception):
    """The suite itself is malformed or missing; nothing was measured."""


class CheckSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    predicate: str
    path: str
    expected: Any = None


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    suite: str
    premise: str
    input: dict[str, Any]
    checks: list[CheckSpec]
    timeout_s: float = Field(default=60.0, gt=0)


class CheckResult(BaseModel):
    id: str
    status: CheckStatus
    detail: str = ""
    expected: Any = None
    actual: Any = None


class CaseResult(BaseModel):
    id: str
    suite: str
    premise: str
    status: CaseStatus
    duration_ms: int = 0
    reason: str | None = None
    checks: list[CheckResult] = Field(default_factory=list)
    result: dict[str, Any] | None = None

    @property
    def passed_checks(self) -> int:
        return sum(1 for check in self.checks if check.status == "pass")


class SuiteResult(BaseModel):
    schema_version: int = 1
    suite: str
    generated_at: str
    duration_ms: int = 0
    status: CaseStatus
    cases: list[CaseResult] = Field(default_factory=list)

    def count(self, status: CheckStatus | CaseStatus) -> int:
        return sum(1 for case in self.cases if case.status == status)


class Regression(BaseModel):
    case_id: str
    check_id: str | None = None
    reason: str


class BaselineCase(BaseModel):
    status: CaseStatus
    checks: dict[str, CheckStatus]


class Baseline(BaseModel):
    schema_version: int = 1
    suite: str
    generated_at: str
    cases: dict[str, BaselineCase]


# ---------------------------------------------------------------------------
# Predicates
# ---------------------------------------------------------------------------


def _equals(actual: Any, expected: Any) -> bool:
    return bool(actual == expected)


def _contains(actual: Any, expected: Any) -> bool:
    return bool(expected in actual)


def _not_contains(actual: Any, expected: Any) -> bool:
    """The extraction cases assert on absence: a dropped tag's text must be gone."""
    return bool(expected not in actual)


def _gte(actual: Any, expected: Any) -> bool:
    return bool(actual >= expected)


def _lte(actual: Any, expected: Any) -> bool:
    return bool(actual <= expected)


def _length(actual: Any, expected: Any) -> bool:
    return bool(len(actual) == expected)


def _exists(actual: Any, expected: Any) -> bool:
    return actual is not _MISSING


def _absent(actual: Any, expected: Any) -> bool:
    return actual is _MISSING


def _seq_equals(actual: Any, expected: Any) -> bool:
    return bool(list(actual) == list(expected))


def _one_of(actual: Any, expected: Any) -> bool:
    """Membership: an adversarial case allows a set of honest outcomes.

    ``expected`` is the allowed list. A case that must never be ``supported``
    simply omits it, so the expectation is the check rather than a comment.
    """
    return bool(actual in expected)


PREDICATES: Final[dict[str, Callable[[Any, Any], bool]]] = {
    "equals": _equals,
    "contains": _contains,
    "not_contains": _not_contains,
    "gte": _gte,
    "lte": _lte,
    "length": _length,
    "exists": _exists,
    "absent": _absent,
    "sequence_equals": _seq_equals,
    "one_of": _one_of,
}

_PREDICATES_WITHOUT_PATH: Final[frozenset[str]] = frozenset({"exists", "absent"})


def resolve_path(document: Any, path: str) -> Any:
    """Walk a dotted path, returning ``_MISSING`` instead of raising."""
    current = document
    for part in path.split("."):
        if isinstance(current, Mapping):
            if part not in current:
                return _MISSING
            current = current[part]
        elif isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
            if not part.isdigit():
                return _MISSING
            index = int(part)
            if index >= len(current):
                return _MISSING
            current = current[index]
        else:
            return _MISSING
    return current


def _short(value: Any, limit: int = 240) -> Any:
    if value is _MISSING:
        return "<missing>"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value if not isinstance(value, str) or len(value) <= limit else value[:limit] + "..."
    try:
        rendered = json.dumps(value, default=str)
    except (TypeError, ValueError):
        rendered = repr(value)
    return rendered if len(rendered) <= limit else rendered[:limit] + "..."


# ---------------------------------------------------------------------------
# Runner loading and execution
# ---------------------------------------------------------------------------


def load_runner(spec: str) -> Runner:
    if ":" not in spec:
        raise HarnessError(f"runner must be 'module:function', got {spec!r}")
    module_name, _, function_name = spec.partition(":")
    if not module_name.startswith("mas.evals."):
        raise HarnessError(f"runner module must live under mas.evals, got {module_name!r}")
    module = importlib.import_module(module_name)
    function = getattr(module, function_name, None)
    if not callable(function):
        raise HarnessError(f"runner {spec!r} is not callable")
    return cast(Runner, function)


def _execute(
    runner: Runner, spec: Mapping[str, Any], workdir: Path, timeout_s: float
) -> tuple[Mapping[str, Any] | None, str | None]:
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["result"] = runner(spec, workdir)
        except BaseException as exc:  # a runner crash is an unmeasured case
            box["error"] = f"{type(exc).__name__}: {exc}"
            box["traceback"] = traceback.format_exc()

    thread = threading.Thread(target=target, name="mas-eval-runner", daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive():
        return None, f"runner did not finish within {timeout_s}s"
    if "error" in box:
        return None, f"{box['error']}\n{box.get('traceback', '')}".strip()
    result = box.get("result")
    if not isinstance(result, Mapping):
        return None, f"runner returned {type(result).__name__}, expected an object"
    return dict(result), None


# ---------------------------------------------------------------------------
# Check evaluation
# ---------------------------------------------------------------------------


def evaluate_check(check: CheckSpec, document: Mapping[str, Any]) -> CheckResult:
    predicate = PREDICATES.get(check.predicate)
    if predicate is None:
        return CheckResult(
            id=check.id,
            status="unmeasured",
            detail=f"unknown predicate {check.predicate!r}",
            expected=check.expected,
        )
    actual = resolve_path(document, check.path)
    if actual is _MISSING and check.predicate not in _PREDICATES_WITHOUT_PATH:
        return CheckResult(
            id=check.id,
            status="unmeasured",
            detail=f"result has no value at {check.path!r}",
            expected=check.expected,
        )
    try:
        ok = predicate(actual, check.expected)
    except (TypeError, ValueError) as exc:
        return CheckResult(
            id=check.id,
            status="unmeasured",
            detail=f"predicate {check.predicate!r} could not compare: {exc}",
            expected=check.expected,
            actual=_short(actual),
        )
    return CheckResult(
        id=check.id,
        status="pass" if ok else "fail",
        detail="" if ok else f"expected {_short(check.expected)!r}, got {_short(actual)!r}",
        expected=_short(check.expected),
        actual=_short(actual),
    )


def case_status(checks: Sequence[CheckResult]) -> CaseStatus:
    if any(check.status == "fail" for check in checks):
        return "fail"
    if any(check.status == "unmeasured" for check in checks):
        return "unmeasured"
    if not checks:
        return "unmeasured"
    return "pass"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class Harness:
    """Loads suites, runs them and compares the result to a committed baseline."""

    def __init__(
        self,
        cases_dir: str | Path | None = None,
        results_dir: str | Path | None = None,
        baselines_dir: str | Path | None = None,
        input_defaults: Mapping[str, Any] | None = None,
    ) -> None:
        self.cases_dir = Path(cases_dir) if cases_dir is not None else DEFAULT_CASES_DIR
        self.results_dir = Path(results_dir) if results_dir is not None else DEFAULT_RESULTS_DIR
        self.baselines_dir = (
            Path(baselines_dir) if baselines_dir is not None else DEFAULT_BASELINES_DIR
        )
        # A runner-input field supplied for the whole run (``allow_network`` is
        # the one that matters: a live case must be told to go online, and a case
        # never overrides the flag itself).
        self.input_defaults: dict[str, Any] = dict(input_defaults or {})

    # -- cases -------------------------------------------------------------

    def _read_case_file(self, path: Path) -> list[Case]:
        try:
            raw: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HarnessError(f"cannot read {path.name}: {exc}") from exc
        entries = raw.get("cases") if isinstance(raw, dict) else raw
        if not isinstance(entries, list):
            raise HarnessError(f"{path.name} must hold a case list or a 'cases' list")
        cases: list[Case] = []
        for entry in entries:
            try:
                cases.append(Case.model_validate(entry))
            except ValidationError as exc:
                raise HarnessError(f"invalid case in {path.name}: {exc}") from exc
        return cases

    def suite_names(self) -> list[str]:
        """Every suite that has at least one case, sorted by name."""
        if not self.cases_dir.is_dir():
            raise HarnessError(f"cases directory does not exist: {self.cases_dir}")
        names: set[str] = set()
        for path in sorted(self.cases_dir.glob("*.json")):
            names.update(case.suite for case in self._read_case_file(path))
        if not names:
            raise HarnessError(f"no cases found in {self.cases_dir}")
        return sorted(names)

    def load_cases(self, suite: str) -> list[Case]:
        if not self.cases_dir.is_dir():
            raise HarnessError(f"cases directory does not exist: {self.cases_dir}")
        cases = [
            case
            for path in sorted(self.cases_dir.glob("*.json"))
            for case in self._read_case_file(path)
            if case.suite == suite
        ]
        if not cases:
            raise HarnessError(f"no cases for suite {suite!r} in {self.cases_dir}")
        seen: set[str] = set()
        for case in cases:
            if case.id in seen:
                raise HarnessError(f"duplicate case id: {case.id!r}")
            seen.add(case.id)
        return cases

    # -- run ---------------------------------------------------------------

    def run_case(self, case: Case) -> CaseResult:
        started = time.perf_counter()
        spec = {**self.input_defaults, **case.input}
        try:
            runner = load_runner(str(spec.get("runner", "")))
        except Exception as exc:  # a broken runner module is an unmeasured case
            return CaseResult(
                id=case.id,
                suite=case.suite,
                premise=case.premise,
                status="unmeasured",
                duration_ms=_elapsed_ms(started),
                reason=f"cannot load runner: {exc}",
            )
        with tempfile.TemporaryDirectory(prefix="mas-eval-", ignore_cleanup_errors=True) as tmp:
            result, problem = _execute(runner, spec, Path(tmp), case.timeout_s)
        duration = _elapsed_ms(started)
        if problem is not None:
            return CaseResult(
                id=case.id,
                suite=case.suite,
                premise=case.premise,
                status="unmeasured",
                duration_ms=duration,
                reason=problem,
            )
        assert result is not None
        document = dict(result)
        try:
            json.dumps(document)
        except (TypeError, ValueError) as exc:
            return CaseResult(
                id=case.id,
                suite=case.suite,
                premise=case.premise,
                status="unmeasured",
                duration_ms=duration,
                reason=f"runner result is not JSON-serialisable: {exc}",
            )
        checks = [evaluate_check(check, document) for check in case.checks]
        return CaseResult(
            id=case.id,
            suite=case.suite,
            premise=case.premise,
            status=case_status(checks),
            duration_ms=duration,
            checks=checks,
            result=document,
        )

    def run(self, suite: str) -> SuiteResult:
        started = time.perf_counter()
        cases = self.load_cases(suite)
        results = [self.run_case(case) for case in cases]
        return SuiteResult(
            suite=suite,
            generated_at=_utc_stamp(),
            duration_ms=_elapsed_ms(started),
            status=_suite_status(results),
            cases=results,
        )

    def write_results(self, result: SuiteResult) -> Path:
        self.results_dir.mkdir(parents=True, exist_ok=True)
        path = self.results_dir / f"{_utc_stamp(compact=True)}.json"
        path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        return path

    # -- baseline ----------------------------------------------------------

    def baseline_path(self, suite: str) -> Path:
        return self.baselines_dir / f"{suite}.json"

    def load_baseline(self, suite: str) -> Baseline | None:
        path = self.baseline_path(suite)
        if not path.exists():
            return None
        try:
            return Baseline.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise HarnessError(f"baseline {path.name} is unreadable: {exc}") from exc

    def save_baseline(self, result: SuiteResult) -> Path:
        if result.status != "pass":
            raise HarnessError(
                f"refusing to write a baseline from a {result.status} suite; "
                "fix or measure every case first"
            )
        baseline = Baseline(
            suite=result.suite,
            generated_at=result.generated_at,
            cases={
                case.id: BaselineCase(
                    status=case.status,
                    checks={check.id: check.status for check in case.checks},
                )
                for case in result.cases
            },
        )
        self.baselines_dir.mkdir(parents=True, exist_ok=True)
        path = self.baseline_path(result.suite)
        path.write_text(baseline.model_dump_json(indent=2), encoding="utf-8")
        return path

    def compare(self, result: SuiteResult, baseline: Baseline) -> list[Regression]:
        regressions: list[Regression] = []
        current = {case.id: case for case in result.cases}
        for case_id, base_case in baseline.cases.items():
            case = current.get(case_id)
            if case is None:
                regressions.append(Regression(case_id=case_id, reason="case missing from this run"))
                continue
            explained_by_a_check = any(
                check.status == "fail" and base_case.checks.get(check.id) == "pass"
                for check in case.checks
            )
            if base_case.status == "pass" and case.status == "fail" and not explained_by_a_check:
                regressions.append(
                    Regression(
                        case_id=case_id,
                        reason=f"case was pass, now fail: {case.reason or 'a check failed'}",
                    )
                )
            for check_id, base_status in base_case.checks.items():
                check = next((item for item in case.checks if item.id == check_id), None)
                if check is None:
                    regressions.append(
                        Regression(
                            case_id=case_id,
                            check_id=check_id,
                            reason="check missing from this run",
                        )
                    )
                elif base_status == "pass" and check.status == "fail":
                    regressions.append(
                        Regression(
                            case_id=case_id,
                            check_id=check_id,
                            reason=f"check was pass, now fail: {check.detail}",
                        )
                    )
        return regressions


def _suite_status(cases: Sequence[CaseResult]) -> CaseStatus:
    if not cases:
        return "unmeasured"
    if any(case.status == "fail" for case in cases):
        return "fail"
    if any(case.status == "unmeasured" for case in cases):
        return "unmeasured"
    return "pass"


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.perf_counter() - started) * 1000))


def _utc_stamp(compact: bool = False) -> str:
    now = datetime.now(timezone.utc)
    if compact:
        return now.strftime("%Y%m%dT%H%M%S%fZ")
    return now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def exit_code(result: SuiteResult, regressions: Sequence[Regression] = ()) -> int:
    """0 pass, 2 regression or failing check, 3 something was not measured."""
    if regressions or result.status == "fail":
        return EXIT_REGRESSION
    if result.status == "unmeasured":
        return EXIT_UNMEASURED
    return EXIT_PASS
