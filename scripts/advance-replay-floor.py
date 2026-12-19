#!/usr/bin/env python3
"""Advance the signed updater replay floor from an exact live root.

Replaces the hand edit that every stable release needed (e.g. 982d120):
  * archive the current floor bytes as tests/fixtures/update-manifest-v<old>.json
  * write the new signed root bytes to tests/fixtures/update-manifest-v1.json

The new root must verify against the pinned key AND the current floor
(scripts/verify-update-manifest.py `verify`), and must be strictly newer.
Nothing is learned from the CDN at verify time: this only edits the working
tree; the change still lands as a reviewed, gated, signed commit.
The replay-regression test derives its "previous root" fixture from the
archive (newest versioned fixture), so no test constant is edited by hand.

usage: advance-replay-floor.py MANIFEST [--check | --dry-run] [--json]
  --check, --dry-run   print what would change, write nothing
  --json               show the verified version transition and planned writes
Exit: 0 advanced / already current, 2 refused.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Override only for tests of the release hook; real runs edit this checkout.
FIXTURES = Path(os.environ.get("REPLAY_FLOOR_FIXTURES_DIR") or ROOT / "tests/fixtures")
FLOOR = FIXTURES / "update-manifest-v1.json"
ARCHIVE_RE = re.compile(r"update-manifest-v([0-9]+\.[0-9]+\.[0-9]+)\.json")

_SPEC = importlib.util.spec_from_file_location(
    "verify_update_manifest_for_floor", ROOT / "scripts/verify-update-manifest.py"
)
assert _SPEC and _SPEC.loader
verifier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verifier)


def archived_versions(fixtures: Path = FIXTURES) -> list[tuple[int, int, int]]:
    out = []
    for path in fixtures.iterdir():
        match = ARCHIVE_RE.fullmatch(path.name)
        if match and path.is_file():
            try:
                out.append(verifier._stable_version(match[1]))
            except verifier.ManifestError:
                continue  # Noncanonical names cannot round-trip through newest_archive.
    return sorted(out)


def newest_archive(fixtures: Path = FIXTURES) -> Path:
    versions = archived_versions(fixtures)
    if not versions:
        raise SystemExit("no archived update-manifest-vX.Y.Z.json fixture")
    major, minor, patch = versions[-1]
    return fixtures / f"update-manifest-v{major}.{minor}.{patch}.json"


def plan(new_raw: bytes, *, floor_raw: bytes, fixtures: Path) -> list[tuple[Path, bytes]]:
    """Return the exact file writes, or [] when the floor is already this root."""
    try:
        floor = verifier.verify_historical_archive(floor_raw)
        manifest = verifier.verify(new_raw, minimum_raw=floor_raw)
    except ValueError as exc:
        raise SystemExit(f"REFUSED: {exc}") from None
    if new_raw == floor_raw:
        return []
    old_v = verifier._stable_version(floor["version"])
    new_v = verifier._stable_version(manifest["version"])
    if new_v <= old_v:
        raise SystemExit(
            f"REFUSED: {manifest['version']} is not newer than the floor {floor['version']}"
            " (same version with different bytes is never silently replaced)"
        )
    archive = fixtures / f"update-manifest-v{floor['version']}.json"
    writes: list[tuple[Path, bytes]] = []
    if archive.exists():
        if archive.read_bytes() != floor_raw:
            raise SystemExit(f"REFUSED: {archive.name} exists with different bytes")
    else:
        writes.append((archive, floor_raw))
    writes.append((fixtures / FLOOR.name, new_raw))
    return writes


def apply_plan(writes: list[tuple[Path, bytes]], floor_raw: bytes) -> None:
    """Claim the pending root exclusively, then reject a stale plan before any archive write."""
    floor, new_raw = writes[-1]
    pending = floor.with_suffix(".json.pending")
    stream = pending.open("xb")
    try:
        with stream:
            stream.write(new_raw)
        if floor.read_bytes() != floor_raw:
            raise ValueError("replay floor changed while planning")
        if len(writes) == 1:
            # The plan relied on an identical archive already being present.
            archive = floor.with_name(f"update-manifest-v{json.loads(floor_raw)['version']}.json")
            if archive.read_bytes() != floor_raw:
                raise ValueError(f"{archive.name} changed while planning")
        else:
            archive, raw = writes[0]
            with archive.open("xb") as output:
                output.write(raw)
        pending.replace(floor)
    except BaseException:
        pending.unlink(missing_ok=True)
        raise


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("manifest", type=Path, metavar="MANIFEST")
    parser.add_argument("--check", "--dry-run", action="store_true", help="preview without writing")
    parser.add_argument("--json", action="store_true", help="print the dry-run plan as JSON")
    args = parser.parse_args(argv)
    if args.json and not args.check:
        parser.error("--json requires --dry-run or --check")
    try:
        new_raw = args.manifest.read_bytes()
        floor_raw = FLOOR.read_bytes()
        writes = plan(new_raw, floor_raw=floor_raw, fixtures=FIXTURES)
        if writes and not args.check:
            apply_plan(writes, floor_raw)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, ValueError, RecursionError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({
            "dry_run": True,
            "changed": bool(writes),
            "from_version": json.loads(floor_raw)["version"],
            "to_version": json.loads(new_raw)["version"],
            "writes": [{"path": str(path), "bytes": len(raw)} for path, raw in writes],
        }, sort_keys=True))
        return 0
    if not writes:
        print("OK: replay floor already at this exact root (no change)")
        return 0
    for path, raw in writes:
        print(f"{'would write' if args.check else 'write'} {path} ({len(raw)} bytes)")
    print("OK: commit these as 'Advance the signed updater replay floor to v<version>' and land with yt-push")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
