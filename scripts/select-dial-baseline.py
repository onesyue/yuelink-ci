#!/usr/bin/env python3
"""Freeze the latest GitHub stable release with exact public promotion evidence.

No production endpoint is read. A receipt proves a public pipeline promotion,
not the live version after a possible manual rollback. Missing proof never
causes a fallback to an older release.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPOSITORY = "onesyue/yuelink-ci"
SCRIPTS = Path(__file__).resolve().parent
STABLE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
PROMOTION_STEP = "Sign root manifest and promote (in-pipeline)"


class EvidenceError(ValueError):
    """A closed diagnostic without remote payload content."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def timestamp(value: Any) -> datetime:
    require(isinstance(value, str) and value.endswith("Z"), "invalid GitHub timestamp")
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise EvidenceError("invalid GitHub timestamp") from exc


def positive_id(value: Any) -> int:
    require(type(value) is int and value > 0, "invalid GitHub identifier")
    return value


class GitHub:
    def get(self, endpoint: str) -> Any:
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "gh-read-retry.py"),
                "gh",
                "api",
                f"repos/{REPOSITORY}/{endpoint}",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    def tag(self, tag: str) -> dict:
        result = subprocess.run(
            ["bash", str(SCRIPTS / "resolve-release-tag.sh"), tag],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    def attest(self, binding: dict, release_id: int) -> None:
        # Reuse every identity, artifact-closure and Sigstore provenance check.
        subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "preserve-source-proof.py"),
                binding["tag"],
                binding["source"],
                binding["builder"],
                binding["attestation_run"],
                "--release-id",
                str(release_id),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
        )


def pages(api: GitHub, endpoint: str, key: str | None = None) -> list[dict]:
    values: list[dict] = []
    seen: set[int] = set()
    separator = "&" if "?" in endpoint else "?"
    for page in range(1, 101):
        data = api.get(f"{endpoint}{separator}per_page=100&page={page}")
        entries = data if key is None else data.get(key)
        require(isinstance(entries, list), "missing GitHub result page")
        for entry in entries:
            require(isinstance(entry, dict), "invalid GitHub result entry")
            identity = positive_id(entry.get("id"))
            require(
                identity not in seen, "duplicate entry while paginating GitHub evidence"
            )
            seen.add(identity)
            values.append(entry)
        if len(entries) < 100:
            if key is not None:
                require(
                    data.get("total_count") == len(values),
                    "incomplete GitHub pagination",
                )
            return values
    raise EvidenceError("GitHub evidence pagination exhausted")


def run_identity(run: dict) -> tuple:
    # Ignore counters/URLs that can change without changing executed evidence.
    return tuple(
        run.get(key)
        for key in (
            "id",
            "run_attempt",
            "workflow_id",
            "name",
            "path",
            "event",
            "head_branch",
            "head_sha",
            "status",
            "conclusion",
            "created_at",
            "updated_at",
        )
    )


def exact_run(run: dict, workflow_id: int, binding: dict, cutoff: datetime) -> None:
    require(
        run.get("workflow_id") == workflow_id
        and run.get("name") == "Build YueLink"
        and run.get("path") == ".github/workflows/build.yml"
        and run.get("event") == "push"
        and run.get("head_branch") == binding["tag"]
        and run.get("head_sha") == binding["builder"]
        and run.get("repository", {}).get("full_name") == REPOSITORY,
        "Build run does not match the release tag and builder",
    )
    require(
        run.get("status") == "completed" and run.get("conclusion") == "success",
        "latest release Build run is not successful",
    )
    require(
        timestamp(run.get("created_at")) <= cutoff
        and timestamp(run.get("updated_at")) <= cutoff,
        "Build evidence is newer than the selection cutoff",
    )
    positive_id(run.get("id"))
    positive_id(run.get("run_attempt"))


def latest(records, field, cutoff, decision, empty_message):
    """Apply the same cutoff and total ordering to releases and Build runs."""
    dated = [(timestamp(item.get(field)), item) for item in records]
    eligible = [(date, item) for date, item in dated if date <= cutoff]
    decision["eligible"] = len(eligible)
    require(bool(eligible), empty_message)
    date, chosen = max(eligible, key=lambda pair: (pair[0], pair[1]["id"]))
    tied = sum(when == date for when, _ in eligible)
    decision.update(
        id=chosen["id"],
        time=date.isoformat().replace("+00:00", "Z"),
        tied=tied,
        reason="时间相同，选择编号最大的记录"
        if tied > 1
        else "选择截止时间前最新的记录",
    )
    return chosen


def select(
    api: GitHub,
    cutoff: datetime,
    *,
    event_name: str = "",
    ref: str = "",
    diagnostics: dict | None = None,
) -> dict:
    # Only the trusted caller event/ref can exclude its own release. In
    # particular, PR refs and dispatch inputs cannot skip an unproven stable.
    excluded_candidate_tag = ""
    if event_name == "push" and ref.startswith("refs/tags/"):
        candidate_tag = ref.removeprefix("refs/tags/")
        if STABLE.fullmatch(candidate_tag):
            excluded_candidate_tag = candidate_tag
    if diagnostics is None:
        diagnostics = {}
    diagnostics.update(
        selection_cutoff=cutoff.isoformat().replace("+00:00", "Z"),
        excluded_candidate_tag=excluded_candidate_tag,
        stage="release",
        release={},
    )
    releases = pages(api, "releases")
    eligible = []
    for release in releases:
        require(
            type(release.get("draft")) is bool
            and type(release.get("prerelease")) is bool,
            "invalid release eligibility metadata",
        )
        if release["draft"] or release["prerelease"]:
            continue
        if not isinstance(release.get("tag_name"), str) or not STABLE.fullmatch(
            release["tag_name"]
        ):
            continue
        if release["tag_name"] == excluded_candidate_tag:
            continue
        eligible.append(release)
    release = latest(
        eligible,
        "published_at",
        cutoff,
        diagnostics["release"],
        "no published stable release at the selection cutoff",
    )
    tag = release["tag_name"]
    diagnostics.update(tag=tag, stage="tag")
    binding = api.tag(tag)
    require(binding.get("tag") == tag, "tag resolver returned a different release")
    for field in ("source", "builder", "tag_object"):
        require(
            isinstance(binding.get(field), str) and bool(SHA.fullmatch(binding[field])),
            "invalid resolved tag binding",
        )
    require(
        isinstance(binding.get("attestation_run"), str)
        and bool(re.fullmatch(r"[1-9][0-9]*", binding["attestation_run"])),
        "invalid attestation run binding",
    )
    diagnostics["stage"] = "attestation"
    attestation = api.get(f"actions/runs/{binding['attestation_run']}")
    attestation_attempt = positive_id(attestation.get("run_attempt"))
    require(
        timestamp(attestation.get("updated_at")) <= cutoff,
        "attestation is newer than the selection cutoff",
    )
    api.attest(binding, release["id"])
    # The existing verifier authenticates the current attempt. Reject concurrent reruns.
    require(
        run_identity(api.get(f"actions/runs/{binding['attestation_run']}"))
        == run_identity(attestation),
        "attestation changed during verification",
    )
    diagnostics.update(stage="build", build={})
    workflow = api.get("actions/workflows/build.yml")
    require(
        workflow.get("name") == "Build YueLink"
        and workflow.get("path") == ".github/workflows/build.yml"
        and workflow.get("state") == "active",
        "invalid Build workflow identity",
    )
    workflow_id = positive_id(workflow.get("id"))
    runs = pages(
        api,
        f"actions/workflows/build.yml/runs?event=push&branch={tag}",
        "workflow_runs",
    )
    # Never select an older green attempt/run after a newer failed or partial run.
    run = latest(
        runs,
        "created_at",
        cutoff,
        diagnostics["build"],
        "latest stable release has no Build run",
    )
    exact_run(run, workflow_id, binding, cutoff)
    run_id, attempt = run["id"], run["run_attempt"]
    attempt_run = api.get(f"actions/runs/{run_id}/attempts/{attempt}")
    exact_run(attempt_run, workflow_id, binding, cutoff)
    require(
        attempt_run["id"] == run_id and attempt_run["run_attempt"] == attempt,
        "Build attempt identity mismatch",
    )
    diagnostics.update(stage="promotion", build_attempt=attempt)
    jobs = pages(api, f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    matches = []
    for job in jobs:
        require(
            job.get("run_id") == run_id
            and job.get("run_attempt") == attempt
            and job.get("head_sha") == binding["builder"],
            "job identity differs from exact Build attempt",
        )
        require(isinstance(job.get("steps"), list), "missing Build job steps")
        for step in job["steps"]:
            if step.get("name") == PROMOTION_STEP:
                matches.append((job, step))
    require(len(matches) == 1, "promotion step is missing or ambiguous")
    job, step = matches[0]
    require(
        job.get("status") == "completed"
        and job.get("conclusion") == "success"
        and step.get("status") == "completed"
        and step.get("conclusion") == "success",
        "promotion did not explicitly succeed",
    )
    require(
        timestamp(job.get("completed_at")) <= cutoff
        and timestamp(step.get("completed_at")) <= cutoff,
        "promotion is newer than selection cutoff",
    )
    step_number = positive_id(step.get("number"))
    diagnostics["stage"] = "reread"
    require(
        run_identity(api.get(f"actions/runs/{run_id}")) == run_identity(run),
        "Build run changed during verification",
    )
    reread = api.get(f"releases/{release['id']}")
    require(
        all(
            reread.get(key) == release.get(key)
            for key in ("id", "tag_name", "published_at", "draft", "prerelease")
        ),
        "release changed during verification",
    )
    require(api.tag(tag) == binding, "release tag moved during verification")
    return {
        "schema_version": 1,
        "scope": "latest-public-pipeline-promoted-stable-release",
        "repository": REPOSITORY,
        "excluded_candidate_tag": excluded_candidate_tag,
        "selection_cutoff": cutoff.isoformat().replace("+00:00", "Z"),
        "release_id": release["id"],
        "published_at": release["published_at"],
        **binding,
        "attestation_attempt": attestation_attempt,
        "build_run": run_id,
        "build_attempt": attempt,
        "promotion_job": job["id"],
        "promotion_step": step_number,
    }


def diagnostic(report, code, reason):
    report.update(exit_code=code, reason=reason)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return code


class Parser(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in sys.argv[1:]:
            raise SystemExit(
                diagnostic(
                    {"schema_version": 1, "stage": "arguments"},
                    2,
                    "参数无效，请指定 --receipt 文件",
                )
            )
        super().error(message)


def main() -> int:
    parser = Parser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--json", action="store_true", help="以 JSON 输出基线选择依据")
    args = parser.parse_args()
    # Freeze time before any GitHub reads; callers cannot supply a historical cutoff.
    cutoff = datetime.now(timezone.utc).replace(microsecond=0)
    report = {"schema_version": 1, "stage": "release"}
    try:
        receipt = select(
            GitHub(),
            cutoff,
            event_name=os.environ.get("BASELINE_CALLER_EVENT", ""),
            ref=os.environ.get("BASELINE_CALLER_REF", ""),
            diagnostics=report,
        )
        report["stage"] = "receipt"
        encoded = (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode()
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        with args.receipt.open("xb") as output:
            output.write(encoded)
        digest = hashlib.sha256(encoded).hexdigest()
        if output_path := os.environ.get("GITHUB_OUTPUT"):
            with open(output_path, "a", encoding="utf-8") as output:
                output.write(
                    f"baseline_source={receipt['source']}\nbaseline_receipt_sha256={digest}\n"
                )
        if args.json:
            report.update(stage="verified", receipt_sha256=digest)
            return diagnostic(report, 0, "最新稳定版本的来源、构建和发布证据均已核实")
        print(
            f"Verified dial baseline: {receipt['tag']} source={receipt['source']} receipt_sha256={digest}"
        )
        return 0
    except EvidenceError as exc:
        error = str(exc)
    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OSError,
        OverflowError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        error = "latest stable release promotion evidence is incomplete or invalid"
    if args.json:
        # Never serialize arbitrary API payloads, commands, paths or exception text.
        reason = {
            "release": "未找到符合条件的稳定版本或版本列表无效",
            "tag": "版本标签与来源绑定无效",
            "attestation": "来源证明未通过核验",
            "build": "未找到符合条件的构建或最新构建未通过核验",
            "promotion": "发布步骤未通过核验",
            "reread": "复核时发布证据不一致或无法读取",
            "receipt": "无法写入回执或工作流输出",
        }[report["stage"]]
        return diagnostic(report, 1, reason + "，未回退到旧版")
    print(f"::error::{error}; no older baseline selected", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
