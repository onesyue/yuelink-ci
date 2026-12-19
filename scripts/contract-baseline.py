#!/usr/bin/env python3
"""Select a signed, reviewed update floor from the exact builder checkout."""
import argparse
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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
    if not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise ValueError("signed contract baseline must be an exact source SHA")
    return baseline


def validate_baseline(source: Path, baseline: str) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=source, text=True, stderr=subprocess.PIPE
        ).strip()

    if not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise ValueError("基线必须是完整的提交哈希")
    if git("rev-parse", "--show-prefix"):
        raise ValueError("源目录必须是仓库根目录")
    candidate = git("rev-parse", "HEAD")
    if baseline == candidate:
        raise ValueError("contract baseline is the candidate itself")
    if git("rev-parse", baseline + "^{commit}") != baseline:
        raise ValueError("contract baseline must identify a commit")
    subprocess.run(["git", "merge-base", "--is-ancestor", baseline, candidate],
                   cwd=source, check=True, stderr=subprocess.PIPE)
    if git("rev-parse", baseline + "^{tree}") == git("rev-parse", candidate + "^{tree}"):
        raise ValueError("contract baseline has the same tree as the candidate")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source")
    args = parser.parse_args()
    if args.source is not None and not args.source.strip():
        parser.error("--source 不能为空")
    try:
        baseline = select_baseline(ROOT / "tests/fixtures/update-manifest-v1.json")
        if args.source is not None:
            validate_baseline(Path(args.source), baseline)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("签名基线或源仓库校验失败", file=sys.stderr)
        return 1
    print(baseline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
