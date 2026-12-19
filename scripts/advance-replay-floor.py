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

usage: advance-replay-floor.py MANIFEST [--check]
  --check   print what would change, write nothing (exit 0 = would advance or no-op)
Exit: 0 advanced / already current, 2 refused.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Override only for tests of the release hook; real runs edit this checkout.
FIXTURES = Path(os.environ.get("REPLAY_FLOOR_FIXTURES_DIR") or ROOT / "tests/fixtures")
FLOOR = FIXTURES / "update-manifest-v1.json"
ARCHIVE_RE = re.compile(r"update-manifest-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.json")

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
        if match:
            out.append(tuple(int(part) for part in match.groups()))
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
    except verifier.ManifestError as exc:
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
    if archive.is_symlink():
        raise SystemExit(f"REFUSED: {archive.name} is a symbolic link")
    if archive.exists():
        if archive.read_bytes() != floor_raw:
            raise SystemExit(f"REFUSED: {archive.name} exists with different bytes")
    else:
        writes.append((archive, floor_raw))
    writes.append((fixtures / FLOOR.name, new_raw))
    return writes


def main(argv: list[str]) -> int:
    check = "--check" in argv
    args = [a for a in argv if a != "--check"]
    if len(args) != 1:
        print("usage: advance-replay-floor.py MANIFEST [--check]", file=sys.stderr)
        return 2
    try:
        # Updating a linked floor in place could silently rewrite its archive.
        if FLOOR.is_symlink() or FLOOR.stat().st_nlink != 1:
            raise SystemExit("REFUSED: replay floor must be an independent file")
        new_raw = Path(args[0]).read_bytes()
        floor_raw = FLOOR.read_bytes()
        writes = plan(new_raw, floor_raw=floor_raw, fixtures=FIXTURES)
        for path, raw in writes:
            print(f"{'would write' if check else 'write'} {path} ({len(raw)} bytes)")
            if not check:
                path.write_bytes(raw)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    if not writes:
        print("OK: replay floor already at this exact root (no change)")
        return 0
    print("OK: commit these as 'Advance the signed updater replay floor to v<version>' and land with yt-push")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
