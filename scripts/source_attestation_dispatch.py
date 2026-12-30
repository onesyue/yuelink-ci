#!/usr/bin/env python3
"""Deduplicate Source attestation dispatches and reuse verified green runs.

Tag verification and OIDC SLSA provenance bind ``workflowSha`` and
``--source-digest`` / ``--signer-digest`` to the exact ``yuelink-ci`` builder
commit (``head_sha``). Reuse therefore operates on ``(source_sha, builder_sha)``:

1. Before dispatching ``source-attestation.yml``, check whether a completed
   ``success`` run for ``(source_sha, builder_sha)`` on ``master`` already
   passes ``scripts/verify-source-attestation.sh`` (including artifact proof and
   GitHub OIDC provenance), or whether an identical run is already active
   (``queued`` / ``in_progress``). If so, reuse or join that run instead of
   re-compiling macOS and Windows from scratch.
2. Inside ``source-attestation.yml``, ``check-existing`` detects when a raw
   ``gh workflow run`` was triggered despite an already-verified green run on
   the same ``(source_sha, builder_sha)`` (excluding the current ``run_id``), so
   the duplicate workflow run can cancel itself within seconds.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
_LIMITS = runpy.run_path(str(SCRIPT_DIR / "constants.py"))

REPOSITORY = "onesyue/yuelink-ci"
WORKFLOW_NAME = "Source attestation"
WORKFLOW_FILE = "source-attestation.yml"
WORKFLOW_PATH = f".github/workflows/{WORKFLOW_FILE}"
HEX_40 = re.compile(r"[0-9a-f]{40}")
STABLE_TAG = re.compile(_LIMITS["STABLE_TAG_PATTERN"])
RUN_ID_RE = re.compile(r"[1-9][0-9]*")
ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})

MAX_PAGES = _LIMITS["SOURCE_ATTESTATION_MAX_PAGES"]
PAGE_SIZE = _LIMITS["SOURCE_ATTESTATION_PAGE_SIZE"]
COMMAND_TIMEOUT = _LIMITS["GH_COMMAND_TIMEOUT_SECONDS"]
DOWNLOAD_TIMEOUT = _LIMITS["ATTESTATION_DOWNLOAD_TIMEOUT_SECONDS"]
MAX_PROOF_BYTES = _LIMITS["MAX_UPDATE_MANIFEST_BYTES"]


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class AttestationDispatchError(RuntimeError):
    """Raised when workflow metadata, API reads, or inputs fail closed."""


def _gh_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GH_PROMPT_DISABLED"] = "1"
    return env


def _gh_read(*gh_args: str, timeout: int = COMMAND_TIMEOUT) -> str:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "gh-read-retry.py"), "gh", *gh_args],
        env=_gh_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        raise AttestationDispatchError(f"GitHub read failed ({' '.join(gh_args[:2])}): {detail}")
    return proc.stdout


def active_workflow_id() -> str:
    raw = _gh_read("api", f"repos/{REPOSITORY}/actions/workflows/{WORKFLOW_FILE}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AttestationDispatchError("invalid workflow metadata JSON") from exc
    workflow_id = str(data.get("id", ""))
    if (
        data.get("name") != WORKFLOW_NAME
        or data.get("path") != WORKFLOW_PATH
        or data.get("state") != "active"
        or not RUN_ID_RE.fullmatch(workflow_id)
    ):
        raise AttestationDispatchError(
            "source-attestation workflow identity is not the exact active workflow"
        )
    return workflow_id


def list_matching_runs(
    source_sha: str,
    builder_sha: str,
    workflow_id: str,
    *,
    exclude_run_id: str = "",
    status_filter: str = "",
) -> list[dict[str, Any]]:
    expected_title = f"{WORKFLOW_NAME} {source_sha}"
    matched: list[dict[str, Any]] = []
    query_prefix = (
        f"repos/{REPOSITORY}/actions/workflows/{WORKFLOW_FILE}/runs"
        f"?event=workflow_dispatch&branch=master&per_page={PAGE_SIZE}"
    )
    if status_filter:
        query_prefix += f"&status={status_filter}"
    for page in range(1, MAX_PAGES + 1):
        raw = _gh_read("api", f"{query_prefix}&page={page}")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AttestationDispatchError("invalid workflow runs page JSON") from exc
        runs = payload.get("workflow_runs")
        if not isinstance(runs, list):
            raise AttestationDispatchError("invalid Source attestation run page")
        for item in runs:
            if not isinstance(item, dict):
                continue
            run_id = str(item.get("id", ""))
            if not RUN_ID_RE.fullmatch(run_id) or run_id == exclude_run_id:
                continue
            repo = item.get("repository")
            repo_name = repo.get("full_name") if isinstance(repo, dict) else None
            name = item.get("name")
            if (
                str(item.get("workflow_id", "")) == workflow_id
                and name in (WORKFLOW_NAME, expected_title)
                and item.get("display_title") == expected_title
                and item.get("path") == WORKFLOW_PATH
                and item.get("event") == "workflow_dispatch"
                and item.get("head_branch") == "master"
                and item.get("head_sha") == builder_sha
                and repo_name == REPOSITORY
                and isinstance(item.get("created_at"), str)
            ):
                matched.append(item)
        if len(runs) < PAGE_SIZE:
            break
    matched.sort(key=lambda r: (str(r.get("created_at", "")), int(r["id"])), reverse=True)
    return matched


def verify_candidate_green_run(
    run_id: str,
    source_sha: str,
    builder_sha: str,
    *,
    explicit_tag: str = "",
) -> bool:
    tmp_base = Path(tempfile.gettempdir()).resolve()
    with tempfile.TemporaryDirectory(dir=tmp_base, prefix="yuelink-attest-reuse-") as tmp_dir:
        os.chmod(tmp_dir, 0o700)
        proof_dir = Path(tmp_dir) / "proof"
        proof_dir.mkdir(mode=0o700)
        try:
            _gh_read(
                "run",
                "download",
                run_id,
                "-R",
                REPOSITORY,
                "--name",
                f"yuelink-source-attestation-{source_sha}",
                "--dir",
                str(proof_dir),
                timeout=DOWNLOAD_TIMEOUT,
            )
        except AttestationDispatchError:
            return False
        proof_file = proof_dir / "source-attestation.json"
        try:
            entries = list(proof_dir.iterdir())
        except OSError:
            return False
        if entries != [proof_file] or not proof_file.is_file() or proof_file.is_symlink():
            return False
        try:
            with proof_file.open("rb") as stream:
                raw_proof = stream.read(MAX_PROOF_BYTES + 1)
            if len(raw_proof) > MAX_PROOF_BYTES:
                return False
            proof_data = json.loads(
                raw_proof.decode("utf-8"), object_pairs_hook=_reject_duplicate_keys
            )
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            return False
        if not isinstance(proof_data, dict) or proof_data.get("sourceSha") != source_sha:
            return False
        release_tag = explicit_tag or str(proof_data.get("releaseTag", ""))
        if not STABLE_TAG.fullmatch(release_tag):
            return False
        verified = subprocess.run(
            [
                "bash",
                str(SCRIPT_DIR / "verify-source-attestation.sh"),
                "proof",
                release_tag,
                source_sha,
                builder_sha,
                run_id,
                "--proof-file",
                str(proof_file),
            ],
            env=_gh_env(),
            capture_output=True,
            text=True,
            timeout=DOWNLOAD_TIMEOUT,
            check=False,
        )
        return verified.returncode == 0


def find_verified_green_run(
    runs: list[dict[str, Any]],
    source_sha: str,
    builder_sha: str,
    *,
    explicit_tag: str = "",
) -> str:
    for item in runs:
        if item.get("status") == "completed" and item.get("conclusion") == "success":
            run_id = str(item["id"])
            if verify_candidate_green_run(
                run_id, source_sha, builder_sha, explicit_tag=explicit_tag
            ):
                return run_id
    return ""


def _write_github_output(key: str, value: str) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with Path(target).open("a", encoding="utf-8") as handle:
            handle.write(f"{key}={value}\n")


def cmd_find_green(args: argparse.Namespace) -> int:
    if not HEX_40.fullmatch(args.source_sha) or not HEX_40.fullmatch(args.builder_sha):
        print("::error::source_sha and builder_sha must be 40 lowercase hex", file=sys.stderr)
        return 2
    if args.tag is not None and not STABLE_TAG.fullmatch(args.tag):
        print("::error::tag must be stable vX.Y.Z", file=sys.stderr)
        return 2
    workflow_id = active_workflow_id()
    runs = list_matching_runs(
        args.source_sha, args.builder_sha, workflow_id, status_filter="success"
    )
    reusable = find_verified_green_run(
        runs, args.source_sha, args.builder_sha, explicit_tag=args.tag or ""
    )
    if not reusable:
        return 1
    print(reusable)
    return 0


def cmd_check_existing(args: argparse.Namespace) -> int:
    if not HEX_40.fullmatch(args.source_sha) or not HEX_40.fullmatch(args.builder_sha):
        _write_github_output("reusable_run_id", "")
        return 0
    if args.exclude_run_id and not RUN_ID_RE.fullmatch(args.exclude_run_id):
        print("::error::exclude_run_id must be a positive integer", file=sys.stderr)
        return 2
    workflow_id = active_workflow_id()
    runs = list_matching_runs(
        args.source_sha,
        args.builder_sha,
        workflow_id,
        exclude_run_id=args.exclude_run_id,
        status_filter="success",
    )
    reusable = find_verified_green_run(runs, args.source_sha, args.builder_sha)
    _write_github_output("reusable_run_id", reusable)
    if reusable:
        print(
            f"::notice::verified green Source attestation run {reusable} already exists "
            f"for {args.source_sha} on builder {args.builder_sha}"
        )
    return 0


def cmd_ensure(args: argparse.Namespace) -> int:
    if not HEX_40.fullmatch(args.source_sha) or not HEX_40.fullmatch(args.builder_sha):
        print("::error::source_sha and builder_sha must be 40 lowercase hex", file=sys.stderr)
        return 2
    if args.tag is not None and not STABLE_TAG.fullmatch(args.tag):
        print("::error::tag must be stable vX.Y.Z", file=sys.stderr)
        return 2
    workflow_id = active_workflow_id()
    runs = list_matching_runs(args.source_sha, args.builder_sha, workflow_id)
    reusable = find_verified_green_run(
        runs, args.source_sha, args.builder_sha, explicit_tag=args.tag or ""
    )
    if reusable:
        print(
            f"✓ reusing verified green Source attestation run {reusable} "
            f"for source={args.source_sha} builder={args.builder_sha}"
        )
        print(f"REUSED_GREEN_RUN_ID={reusable}")
        return 0
    for item in runs:
        if item.get("status") in ACTIVE_STATUSES:
            active_id = str(item["id"])
            print(
                f"::notice::Source attestation run {active_id} is already "
                f"{item.get('status')} for source={args.source_sha} "
                f"builder={args.builder_sha}; skipping duplicate dispatch"
            )
            print(f"JOINED_ACTIVE_RUN_ID={active_id}")
            return 0
    dispatched = subprocess.run(
        [
            "gh",
            "workflow",
            "run",
            WORKFLOW_FILE,
            "-R",
            REPOSITORY,
            "--ref",
            "master",
            "-f",
            f"source_sha={args.source_sha}",
        ],
        env=_gh_env(),
        capture_output=True,
        text=True,
        timeout=COMMAND_TIMEOUT,
        check=False,
    )
    if dispatched.returncode != 0:
        detail = dispatched.stderr.strip() or f"exit {dispatched.returncode}"
        raise AttestationDispatchError(f"failed to dispatch {WORKFLOW_FILE}: {detail}")
    print(
        f"✓ dispatched {WORKFLOW_FILE} for source={args.source_sha} "
        f"builder={args.builder_sha}"
    )
    print(f"DISPATCHED_SOURCE_ATTESTATION={args.source_sha}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    ensure = sub.add_parser("ensure", help="reuse green/active run or dispatch once")
    ensure.add_argument("--source-sha", required=True)
    ensure.add_argument("--builder-sha", required=True)
    ensure.add_argument("--tag")

    check = sub.add_parser(
        "check-existing", help="detect an earlier verified green run on the same builder"
    )
    check.add_argument("--source-sha", required=True)
    check.add_argument("--builder-sha", required=True)
    check.add_argument("--exclude-run-id", default="")

    find_green = sub.add_parser(
        "find-green", help="print the verified green run id across paginated history"
    )
    find_green.add_argument("--source-sha", required=True)
    find_green.add_argument("--builder-sha", required=True)
    find_green.add_argument("--tag")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "ensure":
            return cmd_ensure(args)
        if args.command == "check-existing":
            return cmd_check_existing(args)
        return cmd_find_green(args)
    except AttestationDispatchError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
