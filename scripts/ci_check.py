#!/usr/bin/env python3
"""Dispatch Policy CI and the dial gate for one YueLink commit.

Prints one failing id per line. Empty output and exit 0 means both runs
finished without a failing job. A missing run is a failure. This does not
dispatch the release build. With --json, stdout is one result containing
the dispatched run IDs and the same failure identifiers.
"""

from __future__ import annotations

import json
import math
import os
import re
import runpy
import subprocess
import sys
import threading
import time
from pathlib import Path

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RUN_URL_RE = re.compile(r"https://[^/\s]+/([^/\s]+/[^/\s]+)/actions/runs/([1-9][0-9]*)")

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
PASSING = {"success", "skipped"}


def _gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        timeout=_LIMITS["GH_COMMAND_TIMEOUT_SECONDS"],
        check=False,
    )


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def dispatch(repo: str, ref: str, sha: str) -> tuple[int, dict[str, str | None]]:
    checks = (
        ("policy-ci", "policy-ci.yml", ["-f", f"yuelink_sha={sha}"]),
        ("dial", "dial-gate.yml", ["-f", f"source_sha={sha}", "-f", "run_pr_checks=true"]),
    )
    run_ids: dict[str, str | None] = {}
    expected_repo = "/".join(repo.split("/")[-2:])
    for label, workflow, fields in checks:
        if workflow == "build.yml":
            return _fail("refusing to dispatch the release build"), {}
        try:
            proc = _gh(["workflow", "run", workflow, "--repo", repo, "--ref", ref, *fields])
        except subprocess.TimeoutExpired:
            return _fail(f"{label} dispatch timed out"), run_ids
        except (OSError, UnicodeError, subprocess.SubprocessError):
            return _fail(f"{label} dispatch failed"), run_ids
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            print(detail[0] if detail else "workflow dispatch failed", file=sys.stderr)
            return proc.returncode, run_ids
        # Modern gh prints the new run URL on captured stdout when GitHub
        # returns run details. A missing identity must fail closed.
        match = RUN_URL_RE.fullmatch(proc.stdout.strip())
        run_id = match[2] if match and match[1].lower() == expected_repo.lower() else None
        run_ids[label] = run_id if run_id not in run_ids.values() else None
    return 0, run_ids


def _run(repo: str, run_id: str) -> dict:
    proc = _gh(["run", "view", run_id, "--repo", repo, "--json", "status,jobs"])
    if proc.returncode != 0:
        raise RuntimeError("run view failed")
    payload = json.loads(proc.stdout)
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str) or not payload["status"].strip():
        raise RuntimeError("run view failed")
    return payload


def wait_for(repo: str, label: str, run_id: str | None, attempts: int, interval: float) -> list[str]:
    print(f"waiting {label}", file=sys.stderr)
    if run_id is None:
        return [f"{label}/missing"]
    run: dict | None = None
    for attempt in range(attempts):
        try:
            run = _run(repo, run_id)
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError):
            run = None
        if run and run.get("status") == "completed":
            break
        if interval and attempt + 1 < attempts:
            time.sleep(interval)
    if run is None:
        return [f"{label}/unreadable"]
    if run.get("status") != "completed":
        return [f"{label}/incomplete"]
    jobs = run.get("jobs")
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        return [f"{label}/unreadable"]
    failing: list[str] = []
    for job in jobs:
        conclusion = job.get("conclusion")
        name = job.get("name")
        if not isinstance(conclusion, str) or not conclusion.strip():
            return [f"{label}/unreadable"]
        if name is not None and (not isinstance(name, str) or not name.isprintable() or not name.strip()):
            return [f"{label}/unreadable"]
        if conclusion in PASSING:
            continue
        failing.append(f"{label}/{(name or 'unknown').replace(' ', '-')}")
    if not jobs:
        failing.append(f"{label}/no-jobs")
    return failing


def attempt_budget() -> tuple[int, float]:
    """Deploy-specific attempt count and interval, with the reviewed defaults."""
    raw = os.environ.get("CI_CHECK_ATTEMPTS", str(_LIMITS["CI_CHECK_ATTEMPTS"]))
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError("invalid CI_CHECK_ATTEMPTS")
    attempts = int(raw)
    interval = float(os.environ.get("CI_CHECK_INTERVAL", str(_LIMITS["CI_CHECK_INTERVAL_SECONDS"])))
    if not 1 <= attempts <= sys.maxsize or not math.isfinite(interval) or not 0 <= interval <= threading.TIMEOUT_MAX:
        raise ValueError("invalid CI check polling budget")
    return attempts, interval


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    json_output = "--json" in args
    if json_output:
        args.remove("--json")
    sha = args[0] if len(args) == 1 and SHA_RE.fullmatch(args[0]) else None
    run_ids: dict[str, str | None] = {}
    failing: list[str] = []

    def finish(code: int, error: str | None = None) -> int:
        if json_output:
            report = {"ok": code == 0, "exit_code": code, "sha": sha,
                      "runs": run_ids, "failures": failing}
            if error:
                report["error"] = error
            print(json.dumps(report))
        else:
            for item in failing:
                print(item)
        return code

    repo = os.environ.get("CI_CHECK_REPO", "onesyue/yuelink-ci")
    ref = os.environ.get("CI_CHECK_REF", "master")
    try:
        if sha is None or any(not s or s.startswith("-") or re.search(r"\s", s) for s in (repo, ref)):
            raise ValueError("invalid SHA, repository or ref")
        attempts, interval = attempt_budget()
    except ValueError:
        print("usage: ci-check.sh [--json] <40-hex-sha>", file=sys.stderr)
        return finish(2, "invalid arguments or CI_CHECK configuration")
    dispatched, run_ids = dispatch(repo, ref, sha)
    if dispatched:
        return finish(dispatched, "workflow dispatch failed")
    for label, run_id in run_ids.items():
        failing.extend(wait_for(repo, label, run_id, attempts, interval))
    return finish(1, "workflow checks failed") if failing else finish(0)


if __name__ == "__main__":
    raise SystemExit(main())
