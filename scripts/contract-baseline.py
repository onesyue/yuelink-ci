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


def explain_baseline(source: Path, baseline: str, *, offline: bool = True) -> dict:
    """Compare commits and their trees, pinning HEAD once for the whole check."""
    if not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise ValueError("contract baseline must identify an exact commit")
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="") if offline else None

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=source, text=True, errors="replace", env=env,
            stderr=subprocess.PIPE if offline else None,
        ).strip()

    candidate = git("rev-parse", "HEAD")
    if baseline == candidate:
        raise ValueError("contract baseline is the candidate itself")
    if git("rev-parse", baseline + "^{commit}") != baseline:
        raise ValueError("contract baseline must identify a commit")
    git("merge-base", "--is-ancestor", baseline, candidate)
    base_tree = git("rev-parse", baseline + "^{tree}")
    candidate_tree = git("rev-parse", candidate + "^{tree}")
    if base_tree == candidate_tree:
        raise ValueError("contract baseline has the same tree as the candidate")
    diff = {"candidate": candidate, "ancestor": True, "baseline_tree": base_tree,
            "candidate_tree": candidate_tree}
    if offline:
        # Count paths without exposing names or requiring blob contents.
        names = git("diff", "--name-only", "--no-renames", "-z", baseline, candidate, "--")
        diff["changed_paths"] = names.count("\0")
    return diff


def validate_baseline(source: Path, baseline: str) -> None:
    explain_baseline(source, baseline, offline=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--json", action="store_true",
                        help="report the signed baseline and optionally compare local commits offline")
    args = parser.parse_args()
    summary = {}
    try:
        baseline = select_baseline(ROOT / "tests/fixtures/update-manifest-v1.json")
        summary["baseline"] = baseline
        if args.source is not None:
            summary.update(explain_baseline(args.source, baseline, offline=args.json))
    except subprocess.CalledProcessError as exc:
        if exc.cmd[1] == "merge-base" and exc.returncode == 1:
            summary.update(ancestor=False, reason="contract baseline is not an ancestor")
        else:
            summary["reason"] = "unable to resolve local contract commits"
    except (OSError, ValueError, RecursionError) as exc:
        summary["reason"] = str(exc)
    failed = "reason" in summary
    if args.json:
        print(json.dumps({"status": "failed" if failed else "passed", **summary}))
    elif failed:
        print(summary["reason"], file=sys.stderr)
    else:
        print(summary["baseline"])
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
