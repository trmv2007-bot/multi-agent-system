"""Run the fixed audit question set through the CLI and record every run.

This is the audit's instrument, not product code. It is deliberately thin: it
uses the same command round 1 used (``python -m mas.runtime.cli run "<q>"
--max-sources 4``), from this checkout, and then replays the run's own trace,
ledger and state into one JSON file through :mod:`docs.audit.collect_run`. The
only things it adds are the ones a comparison needs: an independent wall clock,
per-question file names, and a ``runs.json`` index written after every run so a
network drop cannot lose the runs that already happened.

``--env-file`` is for a checkout without its own ``.env`` (the live copy holds
the gateway key). The values are passed to the child process and never printed.
An audit of the code must run the code under audit; pointing it at a config file
is configuration, not a code difference.

    python docs/audit/run_round.py --out docs/audit/2026-12-11 \
        --env-file C:\\Users\\rishi\\multi-agent-system\\.env
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
QUESTIONS = ROOT / "docs" / "audit" / "questions.json"
COLLECTOR = ROOT / "docs" / "audit" / "collect_run.py"
_RUN_ID = re.compile(r"^run\s+(run_\S+)\s*$", re.MULTILINE)
_TABLE_ROW = re.compile(r"^(status|phase|outcome)\s{2,}(.+)$", re.MULTILINE)


def _count_events(data: dict[str, Any], kind: str, reason: str | None = None) -> int:
    """How many source events of ``kind`` the run wrote (phase 28, additive)."""
    count = 0
    for item in data.get("source_events") or []:
        if item.get("kind") != kind:
            continue
        if reason is not None and (item.get("payload") or {}).get("reason") != reason:
            continue
        count += 1
    return count


def _child_env(env_file: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env.pop("MAS_TRACE_DIR", None)
    env.pop("MAS_LEDGER_DIR", None)
    env.pop("MAS_STATE_DIR", None)
    if env_file is not None:
        from dotenv import dotenv_values

        for key, value in dotenv_values(env_file, encoding="utf-8").items():
            if value is not None and key not in env:
                env[key] = value
    return env


def _run_one(  # noqa: PLR0913 - the run's inputs are explicit
    question: dict[str, Any],
    *,
    out: Path,
    env: dict[str, str],
    max_sources: int,
    attempt: int,
    deadline_s: float,
) -> dict[str, Any]:
    suffix = "" if attempt == 1 else f"_retry{attempt - 1}"
    raw_path = out / "raw" / f"{question['id'][:2]}{suffix}.out"
    evidence_path = out / f"{question['id'][:2]}{suffix}.json"
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "mas.runtime.cli",
        "run",
        question["question"],
        "--max-sources",
        str(max_sources),
    ]
    started = time.monotonic()
    completed = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=deadline_s + 180,
        check=False,
    )
    elapsed = round(time.monotonic() - started, 1)
    raw_path.write_text(
        completed.stdout + ("\nSTDERR\n" + completed.stderr if completed.stderr else ""),
        encoding="utf-8",
    )
    record: dict[str, Any] = {
        "id": question["id"],
        "kind": question["kind"],
        "question": question["question"],
        "attempt": attempt,
        "run_id": "",
        "exit_code": completed.returncode,
        "wall_s": elapsed,
        "evidence": evidence_path.name,
        "stdout": str(raw_path.relative_to(out)),
        "status": "",
        "outcome": "",
        "drilldown": {},
    }
    match = _RUN_ID.search(completed.stdout)
    if match:
        record["run_id"] = match.group(1)
        collected = subprocess.run(
            [
                sys.executable,
                str(COLLECTOR),
                "--run-id",
                record["run_id"],
                "--out",
                str(evidence_path),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if collected.returncode == 0:
            data = json.loads(evidence_path.read_text(encoding="utf-8"))
            record["status"] = data["status"]
            record["outcome"] = data["outcome"] or ""
            record["drilldown"] = {
                "wall_s": data["wall_s"],
                "tokens": data["tokens"],
                "sources": len(data["sources"]),
                "sources_analysed": data["counters"].get("sources_analysed", 0),
                "sources_failed": data["counters"].get("sources_failed", 0),
                "claims": len(data["claims"]),
                "plan_path": data.get("plan_path", ""),
                "queries": data.get("queries", []),
                "search_providers": [
                    item["provider"] for item in (data.get("search") or {}).get("providers", [])
                ],
                "rotations": (data.get("search") or {}).get("rotations", 0),
                "period_flags": len((data.get("completeness") or {}).get("period_flags", [])),
                # Phase 28 (additive): phase 26's repair outcome, and phase 25's
                # cache and fetch records, counted from the run's own event log.
                "period_repairs": len(
                    (data.get("completeness") or {}).get("period_repairs") or []
                ),
                "period_repair_attempted": bool(
                    (data.get("completeness") or {}).get("period_repair_attempted")
                ),
                "cache_challenge_misses": _count_events(
                    data, "source.cache_missed", reason="challenge"
                ),
                "fetch_retries": _count_events(data, "source.fetch_retry"),
                "cache_reuses": _count_events(data, "source.reused"),
                "degraded_causes": [
                    item["code"] for item in data.get("degraded_causes", [])
                ],
                "model_calls": len(data.get("model_calls", [])),
            }
        else:
            record["collector_error"] = collected.stderr[-2000:]
    return record


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--max-sources", type=int, default=4)
    parser.add_argument("--deadline-s", type=float, default=600.0)
    parser.add_argument("--only", default="")
    parser.add_argument("--attempt", type=int, default=1)
    args = parser.parse_args()

    out = Path(args.out)
    if not out.is_absolute():
        out = ROOT / out
    out.mkdir(parents=True, exist_ok=True)
    questions = json.loads(QUESTIONS.read_text(encoding="utf-8"))["questions"]
    wanted = {item.strip() for item in args.only.split(",") if item.strip()}
    if wanted:
        questions = [item for item in questions if item["id"] in wanted]
    env = _child_env(Path(args.env_file) if args.env_file else None)

    index_path = out / "runs.json"
    index: dict[str, Any] = {
        "date": out.name,
        "gateway": "http://127.0.0.1:8787/v1",
        "model": "pooled-model",
        "cache": "enabled (default 7-day window)",
        "max_sources": args.max_sources,
        "deadline_s": args.deadline_s,
        "command": 'python -m mas.runtime.cli run "<question>" --max-sources {max_sources}',
        "note": (
            "Executed from the audit worktree at the branch head, against the live "
            "gateway, with MAS_TRACE_DIR/MAS_LEDGER_DIR/MAS_STATE_DIR defaulting to "
            "this worktree's .mas."
        ),
        "questions": [],
    }
    if index_path.exists():
        # A retry invocation must not erase the runs that already succeeded.
        previous = json.loads(index_path.read_text(encoding="utf-8"))
        index["questions"] = previous.get("questions", [])
        index["retries"] = previous.get("retries", [])
    for question in questions:
        print(f"--- {question['id']}", flush=True)
        record = _run_one(
            question,
            out=out,
            env=env,
            max_sources=args.max_sources,
            attempt=args.attempt,
            deadline_s=args.deadline_s,
        )
        print(json.dumps(record["drilldown"], ensure_ascii=False), flush=True)
        print(
            f"{record['run_id']} exit={record['exit_code']} "
            f"status={record['status']!r} wall={record['wall_s']}s",
            flush=True,
        )
        bucket = "questions" if record["attempt"] == 1 else "retries"
        index.setdefault(bucket, [])
        index[bucket] = [
            item
            for item in index[bucket]
            if not (item["id"] == record["id"] and item["attempt"] == record["attempt"])
        ]
        index[bucket].append(record)
        index_path.write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
