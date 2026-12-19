#!/usr/bin/env python3
"""Select a signed, reviewed update floor from the exact builder checkout."""
import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMIT = re.compile(r"[0-9a-f]{40}")
SPEC = importlib.util.spec_from_file_location(
    "update_manifest", ROOT / "scripts/verify-update-manifest.py"
)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("update manifest verifier is unavailable")
VERIFIER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFIER)


def select_baseline(manifest_path: Path) -> str:
    # Historical policy verifies the pinned signing key and complete schema.
    # Do not discover a baseline from the candidate, a tag, or a live CDN.
    manifest = VERIFIER.verify_historical_archive(manifest_path.read_bytes())
    baseline = manifest.get("sourceCommit")
    if not isinstance(baseline, str) or not COMMIT.fullmatch(baseline):
        raise ValueError("signed contract baseline must be an exact source SHA")
    return baseline


def validate_baseline(source: Path, baseline: str) -> None:
    if not isinstance(baseline, str) or not COMMIT.fullmatch(baseline):
        raise ValueError("基线提交标识无效")
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file")

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=source, env=env, stderr=subprocess.PIPE, text=True,
        ).rstrip("\n")

    if Path(git("rev-parse", "--show-toplevel")).resolve() != source.resolve():
        raise ValueError("源码目录必须是检出仓库的根目录")
    candidate = git("rev-parse", "HEAD")
    if baseline == candidate:
        raise ValueError("contract baseline is the candidate itself")
    if git("rev-parse", baseline + "^{commit}") != baseline:
        raise ValueError("contract baseline must identify a commit")
    git("merge-base", "--is-ancestor", baseline, candidate)
    if git("rev-parse", baseline + "^{tree}") == git("rev-parse", candidate + "^{tree}"):
        raise ValueError("contract baseline has the same tree as the candidate")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--summary-json", action="store_true", help="离线输出签名清单与源码的验证计数")
    parser.add_argument("--manifest", type=Path, help="仅供摘要模式验证本地签名清单")
    args = parser.parse_args()
    if args.manifest is not None and not args.summary_json:
        parser.error("--manifest 仅可用于 --summary-json")
    counts = {}
    code = 0
    try:
        baseline = select_baseline(args.manifest or ROOT / "tests/fixtures/update-manifest-v1.json")
        counts["manifest_verified"] = 1
        if args.source is not None:
            validate_baseline(args.source, baseline)
            counts["source_validated"] = 1
        if not args.summary_json:
            print(baseline)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        code = 1
        counts["source_rejected" if "manifest_verified" in counts else "manifest_rejected"] = 1
        if not args.summary_json:
            print("合约基线验证失败，请检查签名清单和源码仓库", file=sys.stderr)
    if args.summary_json:
        print(json.dumps({"check": "contract_baseline", "counts": counts, "exit_code": code}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
