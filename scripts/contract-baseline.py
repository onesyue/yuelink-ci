#!/usr/bin/env python3
"""Select a signed, reviewed update floor from the exact builder checkout."""

import argparse
import importlib.util
import json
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


def _exact_sha(baseline: object) -> str:
    if not isinstance(baseline, str) or not re.fullmatch(r"[0-9a-f]{40}", baseline):
        raise ValueError("signed contract baseline must be an exact source SHA")
    return baseline


def select_baseline(manifest_path: Path) -> str:
    # Historical policy verifies the pinned signing key and complete schema.
    # Do not discover a baseline from the candidate, a tag, or a live CDN.
    manifest = VERIFIER.verify_historical_archive(manifest_path.read_bytes())
    return _exact_sha(manifest.get("sourceCommit"))


def validate_baseline(source: Path, baseline: str) -> None:
    _exact_sha(baseline)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=source, text=True, stderr=subprocess.PIPE
        ).strip()

    candidate = git("rev-parse", "HEAD")
    if baseline == candidate:
        raise ValueError("contract baseline is the candidate itself")
    if git("rev-parse", baseline + "^{commit}") != baseline:
        raise ValueError("contract baseline must identify a commit")
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", baseline, candidate],
        cwd=source,
        check=True,
        stderr=subprocess.PIPE,
    )
    if git("rev-parse", baseline + "^{tree}") == git("rev-parse", "HEAD^{tree}"):
        raise ValueError("contract baseline has the same tree as the candidate")


def main() -> int:
    as_json = "--json" in sys.argv[1:]
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error=not as_json)
    parser.add_argument("--source", type=Path)
    parser.add_argument(
        "--json", action="store_true", help="print a verification summary"
    )
    counts = {"baselines": 0, "sources": 0}

    def finish(code: int, finding: str | None = None) -> int:
        if as_json:
            result = {
                "check": "contract-baseline",
                "ok": code == 0,
                "counts": counts,
                "findings": [finding] if finding else [],
            }
            print(json.dumps(result))
        elif finding:
            print(f"contract-baseline: {finding}", file=sys.stderr)
        return code

    try:
        args = parser.parse_args()
    except argparse.ArgumentError:
        return finish(2, "invalid_arguments")
    try:
        baseline = select_baseline(ROOT / "tests/fixtures/update-manifest-v1.json")
    except OSError:
        return finish(1, "baseline_unreadable")
    except (ValueError, RecursionError):
        return finish(1, "invalid_baseline")
    counts["baselines"] = 1
    if args.source is not None:
        try:
            validate_baseline(args.source, baseline)
        except (OSError, ValueError, subprocess.CalledProcessError):
            return finish(1, "source_validation_failed")
        counts["sources"] = 1
    if not as_json:
        print(baseline)
    return finish(0)


if __name__ == "__main__":
    raise SystemExit(main())
