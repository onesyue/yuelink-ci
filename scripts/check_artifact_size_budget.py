#!/usr/bin/env python3
r"""Check per-artifact growth offline before publishing a release.

Example baseline (sizes are positive integer byte counts):
  {"artifacts": {"YueLink-1.2.3-ios.ipa": {"size": 1000000}}}

  python3 scripts/check_artifact_size_budget.py --baseline previous.json \
      --candidate dist/ --max-growth-bytes 50000 --max-growth-percent 3.5 --json

The baseline selects files in a flat candidate directory, ignoring sidecars and
other unlisted files. A candidate manifest must list exactly the same artifacts.
Only the stable version in YueLink-X.Y.Z- filenames may change. Use a single
version per input. Supply at least one limit. Equality passes and either limit
can fail an artifact.
Exit 0 for success, 1 for excessive growth, 2 for invalid or incomplete input.
"""

from __future__ import annotations

import argparse
import re
import stat
import sys
from fractions import Fraction
from pathlib import Path

from release_drift import STABLE_VERSION, ReleaseParser, diagnostic, read_manifest

CHECK = "artifact_size_budget"
RELEASE_PREFIX = re.compile(rf"^YueLink-{STABLE_VERSION.pattern}-")


def artifact_key(name: str) -> str:
    # A slash cannot occur in a basename, so literal names stay distinct.
    return RELEASE_PREFIX.sub("YueLink/", name)


def manifest_sizes(path: Path) -> dict[str, int]:
    if not path.is_file():
        raise ValueError("expected a manifest file")
    with path.open("rb") as stream:
        artifacts = read_manifest(stream).get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        raise ValueError("expected a nonempty artifacts object")
    sizes = {}
    for name, record in artifacts.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", name):
            raise ValueError("expected a release filename")
        size = record.get("size") if isinstance(record, dict) else None
        if type(size) is not int or not 0 < size < 2**63:
            raise ValueError("expected a positive file size")
        sizes[name] = size
    return sizes


def directory_sizes(path: Path, expected: set[str]) -> dict[str, int]:
    sizes = {}
    for entry in path.iterdir():
        if artifact_key(entry.name) not in expected:
            continue
        info = entry.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            raise ValueError("expected a nonempty regular file")
        sizes[entry.name] = info.st_size
    return sizes


def index_sizes(sizes: dict[str, int]) -> dict[str, tuple[str, int]]:
    indexed = {}
    prefixes = set()
    for name, size in sizes.items():
        if match := RELEASE_PREFIX.match(name):
            prefixes.add(match.group())
        indexed[artifact_key(name)] = (name, size)
    if len(prefixes) > 1:
        raise ValueError("mixed release versions")
    return indexed


def compare(
    name: str,
    before: int,
    after: int,
    max_bytes: int | None,
    max_percent: Fraction | None,
) -> dict:
    growth = after - before
    limits = {}
    if max_bytes is not None:
        limits["bytes"] = max_bytes
    if max_percent is not None:
        # Fractional bytes cannot be spent. Round only the displayed percentage.
        limits["percent"] = before * max_percent // 100
    return {
        "artifact": name,
        "baseline_bytes": before,
        "candidate_bytes": after,
        "growth_bytes": growth,
        "growth_percent": round(growth * 100 / before, 6),
        "allowed_growth_bytes": min(limits.values()),
        "exceeded": [unit for unit, limit in limits.items() if growth > limit],
    }


def percent_limit(value: str) -> Fraction:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise argparse.ArgumentTypeError("expected a nonnegative decimal percentage")
    return Fraction(value)


def main() -> int:
    parser = ReleaseParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--baseline", type=Path, required=True, help="previous size manifest"
    )
    parser.add_argument(
        "--candidate", type=Path, required=True, help="directory or size manifest"
    )
    parser.add_argument(
        "--max-growth-bytes", type=int, help="allowed increase in bytes per file"
    )
    parser.add_argument(
        "--max-growth-percent",
        type=percent_limit,
        help="allowed percentage increase per file",
    )
    args = parser.parse_cli(CHECK)
    if isinstance(args, int):
        return args

    def invalid(issue: str, **details: object) -> int:
        if args.json:
            return diagnostic(CHECK, 2, issue, **details)
        print(f"{CHECK}: {issue}", file=sys.stderr)
        for key, value in details.items():
            print(f"{key}: {value}", file=sys.stderr)
        return 2

    max_bytes, max_percent = args.max_growth_bytes, args.max_growth_percent
    if max_bytes is None and max_percent is None:
        return invalid("missing_growth_limit")
    if max_bytes is not None and max_bytes < 0:
        return invalid("negative_byte_limit")
    source = "baseline"
    try:
        baseline = index_sizes(manifest_sizes(args.baseline))
        source = "candidate"
        sizes = (
            directory_sizes(args.candidate, set(baseline))
            if args.candidate.is_dir()
            else manifest_sizes(args.candidate)
        )
        candidate = index_sizes(sizes)
    except (OSError, ValueError, RecursionError) as error:
        if not args.json:
            print(error, file=sys.stderr)
        return invalid(f"invalid_{source}")

    if baseline.keys() != candidate.keys():
        return invalid(
            "artifact_set_mismatch",
            missing=sorted(baseline[k][0] for k in baseline.keys() - candidate.keys()),
            unexpected=sorted(
                candidate[k][0] for k in candidate.keys() - baseline.keys()
            ),
        )
    rows = [
        compare(
            candidate[k][0], baseline[k][1], candidate[k][1], max_bytes, max_percent
        )
        for k in sorted(baseline)
    ]
    failed = any(row["exceeded"] for row in rows)
    if args.json:
        issues = ["growth_exceeded"] if failed else []
        return diagnostic(CHECK, int(failed), *issues, artifacts=rows)
    for row in rows:
        status = "FAIL " + ", ".join(row["exceeded"]) if row["exceeded"] else "PASS"
        print(
            f"{status} {row['artifact']}: {row['baseline_bytes']} -> {row['candidate_bytes']} "
            f"({row['growth_bytes']:+d} bytes, {row['growth_percent']:+g}%), "
            f"allowed +{row['allowed_growth_bytes']} bytes"
        )
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
