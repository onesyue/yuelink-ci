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

usage: advance-replay-floor.py MANIFEST [--check] [--json]
  --check   print what would change, write nothing (exit 0 = would advance or no-op)
  --json    report the verified versions and planned writes offline, imply --check
Exit: 0 advanced / already current, 2 refused.
"""
from __future__ import annotations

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
ARCHIVE_RE = re.compile(r"update-manifest-v(.+)\.json")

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
        if match and path.name != FLOOR.name and path.is_file():
            try:
                out.append(verifier._stable_version(match[1]))
            except verifier.ManifestError:
                continue  # Never normalize a malformed filename to a different path.
    return sorted(out)


def newest_archive(fixtures: Path = FIXTURES) -> Path:
    versions = archived_versions(fixtures)
    if not versions:
        raise SystemExit("no archived update-manifest-vX.Y.Z.json fixture")
    major, minor, patch = versions[-1]
    return fixtures / f"update-manifest-v{major}.{minor}.{patch}.json"


def plan(new_raw: bytes, *, floor_raw: bytes, fixtures: Path) -> list[tuple[Path, bytes]]:
    """Return the exact file writes, or [] when the floor is already this root."""
    return replay_diff(new_raw, floor_raw=floor_raw, fixtures=fixtures)[2]


def replay_diff(
    new_raw: bytes, *, floor_raw: bytes, fixtures: Path
) -> tuple[str, str, list[tuple[Path, bytes]]]:
    """Compare only authenticated versions and refuse a checkout behind its archives."""
    try:
        floor = verifier.verify_historical_archive(floor_raw)
        manifest = verifier.verify(new_raw, minimum_raw=floor_raw)
        old_v = verifier._stable_version(floor["version"])
        new_v = verifier._stable_version(manifest["version"])
    except (ValueError, RecursionError) as exc:
        raise SystemExit(f"REFUSED: {exc}") from None
    versions = archived_versions(fixtures)
    if versions and versions[-1] > old_v:
        newest = ".".join(map(str, versions[-1]))
        raise SystemExit(f"REFUSED: archive {newest} is newer than the floor {floor['version']}")
    archive = fixtures / f"update-manifest-v{floor['version']}.json"
    archived = archive.exists()
    if archived and archive.read_bytes() != floor_raw:
        raise SystemExit(f"REFUSED: {archive.name} exists with different bytes")
    if new_raw == floor_raw:
        return floor["version"], manifest["version"], []
    if new_v <= old_v:
        raise SystemExit(
            f"REFUSED: {manifest['version']} is not newer than the floor {floor['version']}"
            " (same version with different bytes is never silently replaced)"
        )
    writes: list[tuple[Path, bytes]] = []
    if not archived:
        writes.append((archive, floor_raw))
    writes.append((fixtures / FLOOR.name, new_raw))
    return floor["version"], manifest["version"], writes


def apply_plan(floor_raw: bytes, writes: list[tuple[Path, bytes]]) -> None:
    """Serialize writers and publish complete files only if the plan is still current."""
    lock = FLOOR.with_name(".advance-replay-floor.lock")
    try:
        lock.mkdir()
    except FileExistsError:
        raise SystemExit(f"REFUSED: replay floor is locked ({lock})") from None
    staged = lock / "pending"
    try:
        if FLOOR.read_bytes() != floor_raw:
            raise SystemExit("REFUSED: replay floor changed during verification")
        for path, raw in writes:
            if path != FLOOR and path.exists():
                raise SystemExit(f"REFUSED: {path.name} appeared during verification")
            print(f"write {path} ({len(raw)} bytes)")
            staged.write_bytes(raw)
            staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
        lock.rmdir()


def main(argv: list[str]) -> int:
    check = "--check" in argv
    as_json = "--json" in argv
    args = [a for a in argv if a not in ("--check", "--json")]
    if len(args) != 1:
        if as_json:
            print(json.dumps({"status": "refused", "reason": "expected one manifest"}))
        else:
            print("usage: advance-replay-floor.py MANIFEST [--check]", file=sys.stderr)
        return 2
    try:
        new_raw = Path(args[0]).read_bytes()
        floor_raw = FLOOR.read_bytes()
        old, new, writes = replay_diff(new_raw, floor_raw=floor_raw, fixtures=FIXTURES)
        if writes and not (as_json or check):
            apply_plan(floor_raw, writes)
    except (SystemExit, OSError) as exc:
        if as_json:
            print(json.dumps({"status": "refused", "reason": str(exc)}))
        else:
            print(exc, file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps({
            "status": "would_advance" if writes else "current",
            "floor_version": old, "candidate_version": new,
            "writes": [{"file": path.name, "bytes": len(raw)} for path, raw in writes],
        }))
        return 0
    if not writes:
        print("OK: replay floor already at this exact root (no change)")
        return 0
    if check:
        for path, raw in writes:
            print(f"would write {path} ({len(raw)} bytes)")
    print("OK: commit these as 'Advance the signed updater replay floor to v<version>' and land with yt-push")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
