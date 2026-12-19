#!/usr/bin/env python3
"""Select a signed, reviewed update floor from the exact builder checkout."""
import argparse
import importlib.util
import json
import os
import re
import subprocess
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


def validate_baseline(source: Path, baseline: str, *, offline: bool = False) -> None:
    # Partial clones can otherwise fetch missing objects during a dry run.
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""} if offline else None
    stderr = subprocess.PIPE if offline else None

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=source, text=True, env=env, stderr=stderr
        ).strip()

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
    parser.add_argument("--json", action="store_true", help="validate offline and print JSON")
    parser.add_argument("--baseline", type=Path, help="local signed JSON manifest to inspect with --json only")
    args = parser.parse_args()
    if args.baseline is not None and not args.json:
        parser.error("--baseline is only available with --json")
    checks = {}
    check = "baseline"
    try:
        baseline = select_baseline(args.baseline or ROOT / "tests/fixtures/update-manifest-v1.json")
        checks[check] = "passed"
        check = "source"
        if args.source is not None:
            validate_baseline(args.source, baseline, offline=args.json)
            checks[check] = "passed"
        else:
            checks[check] = "skipped"
    except (ValueError, OSError, subprocess.CalledProcessError, RecursionError) as exc:
        if not args.json:
            raise
        checks[check] = "failed"
        hint = (
            "Supply the reviewed signed UTF-8 JSON manifest with an exact sourceCommit. YAML is unsupported."
            if check == "baseline" else
            "Use a local checkout containing the baseline as an ancestor with a different tree."
        )
        print(json.dumps({"ok": False, "dry_run": True, "checks": checks,
                          "error": str(exc), "hints": [hint]}))
        return 1
    if args.json:
        print(json.dumps({"ok": True, "dry_run": True, "checks": checks,
                          "baseline": baseline, "hints": []}))
    else:
        print(baseline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
