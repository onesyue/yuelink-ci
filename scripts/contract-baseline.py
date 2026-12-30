#!/usr/bin/env python3
"""Select a signed, reviewed update floor from the exact builder checkout."""
import argparse
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLOOR = ROOT / "tests/fixtures/update-manifest-v1.json"
COMMIT = re.compile(r"[0-9a-f]{40}")
SPEC = importlib.util.spec_from_file_location(
    "replay_floor", ROOT / "scripts/advance-replay-floor.py"
)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("replay floor guard is unavailable")
GUARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GUARD)
VERIFIER = GUARD.verifier


class Rejected(ValueError):
    """A public diagnostic code with no untrusted data."""


def _read_manifest(manifest_path: Path) -> bytes:
    if not stat.S_ISREG(manifest_path.lstat().st_mode):
        raise ValueError("signed contract baseline must be a regular file")
    return VERIFIER.read_manifest_bytes(manifest_path)


def _selection(manifest_path: Path) -> tuple[str, str]:
    # The release hook's test fixture override must never select a CI baseline.
    floor_raw = _read_manifest(FLOOR)
    raw = floor_raw if manifest_path == FLOOR else _read_manifest(manifest_path)
    manifest = VERIFIER.verify_historical_archive(raw)
    baseline = manifest.get("sourceCommit") if isinstance(manifest, dict) else None
    if not isinstance(baseline, str) or not COMMIT.fullmatch(baseline):
        raise ValueError("signed contract baseline must be an exact source SHA")
    floor = manifest if raw == floor_raw else VERIFIER.verify_historical_archive(floor_raw)
    try:
        GUARD.check_archive(floor, floor_raw, FLOOR.parent)
    except GUARD.Refusal as exc:
        raise Rejected(exc.issue) from exc
    if raw != floor_raw:
        version = VERIFIER._stable_version(manifest["version"])
        minimum = VERIFIER._stable_version(floor["version"])
        if version < minimum:
            raise Rejected("version_rollback")
        if version == minimum:
            raise Rejected("same_version_conflict")
        VERIFIER._enforce_minimum(manifest, floor)
    return baseline, manifest["version"]


def select_baseline(manifest_path: Path) -> str:
    return _selection(manifest_path)[0]


def validate_baseline(source: Path, baseline: str, reviewed_version: str | None = None) -> None:
    if not isinstance(baseline, str) or not COMMIT.fullmatch(baseline):
        raise ValueError("基线提交标识无效")
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file")

    def git(*args: str) -> str:
        # A commit-graph can report ancestry after the linking object is gone.
        return subprocess.check_output(
            ["git", "-c", "core.commitGraph=false", *args],
            cwd=source, env=env, stderr=subprocess.PIPE, text=True,
        ).rstrip("\n")

    def object_id(revision: str) -> str:
        value = git("rev-parse", revision)
        if not COMMIT.fullmatch(value):
            raise ValueError("incomplete Git object identifier")
        return value

    def release(revision: str, label: str) -> tuple[tuple[int, int, int], int]:
        # Inspect only committed bytes. The working copy may have local edits.
        try:
            pubspec = git("cat-file", "blob", f"{revision}:pubspec.yaml")
            lines = re.findall(r"^version[ \t]*:.*$", pubspec, re.MULTILINE)
            match = re.fullmatch(r"version:[ \t]+([^+\s]+)\+([1-9][0-9]*)", lines[0]) if len(lines) == 1 else None
            if not match:
                raise ValueError
            return VERIFIER._stable_version(match[1]), int(match[2])
        except (ValueError, subprocess.CalledProcessError) as exc:
            raise Rejected(f"invalid_{label}_version") from exc

    top = git("rev-parse", "--show-toplevel")
    if not top or Path(top).resolve() != source.resolve():
        raise ValueError("源码目录必须是检出仓库的根目录")
    candidate = object_id("HEAD")
    if baseline == candidate:
        raise ValueError("contract baseline is the candidate itself")
    if object_id(baseline + "^{commit}") != baseline:
        raise ValueError("contract baseline must identify a commit")
    git("merge-base", "--is-ancestor", baseline, candidate)
    if object_id(baseline + "^{tree}") == object_id(candidate + "^{tree}"):
        raise ValueError("contract baseline has the same tree as the candidate")
    old, old_build = release(baseline, "baseline")
    new, new_build = release(candidate, "candidate")
    if reviewed_version is not None and old != VERIFIER._stable_version(reviewed_version):
        raise Rejected("baseline_version_mismatch")
    if new < old:
        raise Rejected("version_rollback")
    if new_build < old_build:
        raise Rejected("build_rollback")


def _summary(counts: dict[str, int], code: int, issue: str | None = None) -> int:
    report = {"check": "contract_baseline", "counts": counts, "exit_code": code}
    if "--dry-run" in sys.argv:
        report.update(dry_run=True, ok=code == 0, issues=[issue] if issue else [])
    print(json.dumps(report, sort_keys=True))
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--dry-run", action="store_true", help="只读校验合约基线，不输出提交标识")
    parser.add_argument("--summary-json", "--json", action="store_true", help="离线输出签名清单与源码的验证计数")
    parser.add_argument("--manifest", type=Path, help="仅供摘要模式验证本地签名清单")
    if "--json" in sys.argv or "--summary-json" in sys.argv:
        try:
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                args = parser.parse_args()
        except SystemExit as exc:
            return _summary({"usage": 1}, 0 if exc.code == 0 else 2, "usage" if exc.code else None)
    else:
        args = parser.parse_args()
    if args.manifest is not None and not args.summary_json:
        parser.error("--manifest 仅可用于 --summary-json")
    counts = {}
    code = 0
    issue = None
    try:
        baseline, version = _selection(args.manifest or FLOOR)
        counts["manifest_verified"] = 1
        if args.source is not None:
            validate_baseline(args.source, baseline, version)
            counts["source_validated"] = 1
        if not args.summary_json:
            print("合约基线预演通过" if args.dry_run else baseline)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError) as exc:
        code = 1
        rejected = "source_rejected" if "manifest_verified" in counts else "manifest_rejected"
        counts[rejected] = 1
        issue = str(exc) if isinstance(exc, Rejected) else rejected
        if not args.summary_json:
            print(f"合约基线验证失败（{issue}），请检查签名清单和源码版本 X.Y.Z+N", file=sys.stderr)
    if args.summary_json:
        return _summary(counts, code, issue)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
