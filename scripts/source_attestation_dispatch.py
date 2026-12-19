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
STABLE_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
RUN_ID_RE = re.compile(r"[1-9][0-9]*")
ACTIVE_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})

MAX_PAGES = _LIMITS["SOURCE_ATTESTATION_MAX_PAGES"]
PAGE_SIZE = _LIMITS["SOURCE_ATTESTATION_PAGE_SIZE"]
COMMAND_TIMEOUT = _LIMITS["GH_COMMAND_TIMEOUT_SECONDS"]
DOWNLOAD_TIMEOUT = _LIMITS["ATTESTATION_DOWNLOAD_TIMEOUT_SECONDS"]


class AttestationDispatchError(RuntimeError):
    """Raised when workflow metadata, API reads, or inputs fail closed."""


def _json_error(message: str, code: int) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False))
    return code


class DiagnosticParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(_json_error("请检查源码证明的子命令和参数", 2))


def _plan(args: argparse.Namespace, action: str, run_id: str = "") -> int:
    # Only validated identifiers belong here. Never include gh output or its environment.
    print(json.dumps({
        "command": args.command, "repository": REPOSITORY, "workflow": WORKFLOW_FILE,
        "ref": "master", "source_sha": args.source_sha, "builder_sha": args.builder_sha,
        "tag": getattr(args, "tag", ""), "action": action, "run_id": run_id or None,
        "dry_run": True,
    }, sort_keys=True))
    return 1 if args.command == "find-green" and not run_id else 0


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
    if not isinstance(data, dict):
        raise AttestationDispatchError("工作流信息格式无效")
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
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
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
        if not proof_file.is_file() or proof_file.is_symlink():
            return False
        try:
            proof_data = json.loads(proof_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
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


def _valid_target(args: argparse.Namespace) -> bool:
    if not HEX_40.fullmatch(args.source_sha) or not HEX_40.fullmatch(args.builder_sha):
        if args.json:
            _json_error("源码和构建器提交号必须是 40 位小写十六进制字符串", 2)
        else:
            print("::error::source_sha and builder_sha must be 40 lowercase hex", file=sys.stderr)
        return False
    if args.tag and not STABLE_TAG.fullmatch(args.tag):
        if args.json:
            _json_error("标签必须是 vX.Y.Z 格式的稳定版本", 2)
        else:
            print("::error::tag must be stable vX.Y.Z", file=sys.stderr)
        return False
    return True


def cmd_find_green(args: argparse.Namespace) -> int:
    if not _valid_target(args):
        return 2
    workflow_id = active_workflow_id()
    runs = list_matching_runs(
        args.source_sha, args.builder_sha, workflow_id, status_filter="success"
    )
    reusable = find_verified_green_run(
        runs, args.source_sha, args.builder_sha, explicit_tag=args.tag
    )
    if args.json:
        return _plan(args, "reuse" if reusable else "none", reusable)
    if not reusable:
        return 1
    print(reusable)
    return 0


def cmd_check_existing(args: argparse.Namespace) -> int:
    if not HEX_40.fullmatch(args.source_sha) or not HEX_40.fullmatch(args.builder_sha):
        if args.json:
            return _json_error("提交号无效，跳过复用检查", 0)
        _write_github_output("reusable_run_id", "")
        return 0
    if args.exclude_run_id and not RUN_ID_RE.fullmatch(args.exclude_run_id):
        if args.json:
            return _json_error("要排除的运行编号必须是正整数", 2)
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
    if args.json:
        return _plan(args, "reuse" if reusable else "none", reusable)
    _write_github_output("reusable_run_id", reusable)
    if reusable:
        print(
            f"::notice::verified green Source attestation run {reusable} already exists "
            f"for {args.source_sha} on builder {args.builder_sha}"
        )
    return 0


def cmd_ensure(args: argparse.Namespace) -> int:
    if not _valid_target(args):
        return 2
    workflow_id = active_workflow_id()
    runs = list_matching_runs(args.source_sha, args.builder_sha, workflow_id)
    reusable = find_verified_green_run(
        runs, args.source_sha, args.builder_sha, explicit_tag=args.tag
    )
    if reusable:
        if args.json:
            return _plan(args, "reuse", reusable)
        print(
            f"✓ reusing verified green Source attestation run {reusable} "
            f"for source={args.source_sha} builder={args.builder_sha}"
        )
        print(f"REUSED_GREEN_RUN_ID={reusable}")
        return 0
    for item in runs:
        if not isinstance(item.get("status"), str):
            raise AttestationDispatchError("源码证明运行状态格式无效")
        if item.get("status") in ACTIVE_STATUSES:
            active_id = str(item["id"])
            if args.json:
                return _plan(args, "join", active_id)
            print(
                f"::notice::Source attestation run {active_id} is already "
                f"{item.get('status')} for source={args.source_sha} "
                f"builder={args.builder_sha}; skipping duplicate dispatch"
            )
            print(f"JOINED_ACTIVE_RUN_ID={active_id}")
            return 0
    if args.json:
        return _plan(args, "dispatch")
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


def build_parser(*, diagnostic: bool = False) -> argparse.ArgumentParser:
    parser_type = DiagnosticParser if diagnostic else argparse.ArgumentParser
    parser = parser_type(description=__doc__)
    parser.add_argument("--json", action="store_true", help="只读查询源码证明并输出 JSON 计划")
    sub = parser.add_subparsers(dest="command", required=True)

    ensure = sub.add_parser("ensure", help="reuse green/active run or dispatch once")
    ensure.add_argument("--source-sha", required=True)
    ensure.add_argument("--builder-sha", required=True)
    ensure.add_argument("--tag", default="")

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
    find_green.add_argument("--tag", default="")
    for command in (ensure, check, find_green):
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                             help="输出 JSON 计划，不触发工作流")
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser(diagnostic="--json" in argv).parse_args(argv)
    try:
        if args.command == "check-existing":
            return cmd_check_existing(args)
        if args.command == "ensure":
            return cmd_ensure(args)
        return cmd_find_green(args)
    except (AttestationDispatchError, OSError, subprocess.SubprocessError, ValueError) as exc:
        if args.json:
            return _json_error("无法核验源码证明，请检查工作流状态和读取权限", 1)
        if not isinstance(exc, AttestationDispatchError):
            raise
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
