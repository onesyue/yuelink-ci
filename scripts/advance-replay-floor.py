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
  --json    print a single JSON diagnostic, combine with --check for a dry run
Exit: 0 advanced / already current, 1 I/O error, 2 refused.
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
ARCHIVE_RE = re.compile(r"update-manifest-v([0-9.]+)\.json")

_SPEC = importlib.util.spec_from_file_location(
    "verify_update_manifest_for_floor", ROOT / "scripts/verify-update-manifest.py"
)
assert _SPEC and _SPEC.loader
verifier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verifier)


class Refused(SystemExit):
    """Keep the original refusal text separate from the public diagnostic."""

    def __init__(self, issue: str, message: str):
        super().__init__(f"REFUSED: {message}")
        self.issue = issue


def archived_versions(fixtures: Path = FIXTURES) -> list[tuple[int, int, int]]:
    out = []
    for path in fixtures.iterdir():
        match = ARCHIVE_RE.fullmatch(path.name)
        if match and path.is_file() and not path.is_symlink():
            try:
                out.append(verifier._stable_version(match[1]))
            except ValueError:
                continue  # Never normalize a noncanonical name into another path.
    return sorted(out)


def newest_archive(fixtures: Path = FIXTURES) -> Path:
    versions = archived_versions(fixtures)
    if not versions:
        raise SystemExit("no archived update-manifest-vX.Y.Z.json fixture")
    major, minor, patch = versions[-1]
    return fixtures / f"update-manifest-v{major}.{minor}.{patch}.json"


def plan(new_raw: bytes, *, floor_raw: bytes, fixtures: Path) -> list[tuple[Path, bytes]]:
    """Return the exact file writes, or [] when the floor is already this root."""
    issue = "invalid_floor"
    try:
        floor = verifier.verify_historical_archive(floor_raw)
        old_v = verifier._stable_version(floor.get("version"))
        issue = "manifest_rejected"
        manifest = verifier.verify(new_raw, minimum_raw=floor_raw)
        new_v = verifier._stable_version(manifest.get("version"))
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise Refused(issue, str(exc)) from None
    if new_raw == floor_raw:
        return []
    if new_v <= old_v:
        raise Refused(
            "version_not_newer",
            f"{manifest['version']} is not newer than the floor {floor['version']}"
            " (same version with different bytes is never silently replaced)"
        )
    archive = fixtures / f"update-manifest-v{floor['version']}.json"
    writes: list[tuple[Path, bytes]] = []
    if archive.is_symlink():
        raise Refused("archive_conflict", f"{archive.name} is a symbolic link")
    if archive.exists():
        if archive.read_bytes() != floor_raw:
            raise Refused("archive_conflict", f"{archive.name} exists with different bytes")
    else:
        writes.append((archive, floor_raw))
    writes.append((fixtures / FLOOR.name, new_raw))
    return writes


def main(argv: list[str]) -> int:
    check = "--check" in argv
    as_json = "--json" in argv
    args = [a for a in argv if a not in ("--check", "--json")]
    issue = "invalid_arguments"
    try:
        if len(args) != 1 or args[0].startswith("-"):
            raise SystemExit("usage: advance-replay-floor.py MANIFEST [--check]")
        issue = "manifest_unavailable"
        new_raw = Path(args[0]).read_bytes()
        issue = "floor_unavailable"
        if FLOOR.is_symlink():
            raise SystemExit("REFUSED: replay floor is a symbolic link")
        floor_raw = FLOOR.read_bytes()
        issue = "verification_failed"
        writes = plan(new_raw, floor_raw=floor_raw, fixtures=FIXTURES)
        issue = "write_failed"
        for path, raw in writes:
            if not as_json:
                print(f"{'would write' if check else 'write'} {path} ({len(raw)} bytes)")
            if not check:
                path.write_bytes(raw)
    except (SystemExit, OSError) as exc:
        if as_json:
            if isinstance(exc, Refused):
                issue = exc.issue
            print(json.dumps({"ok": False, "issues": [issue], "dry_run": check}, sort_keys=True))
        else:
            print(exc if isinstance(exc, SystemExit) else f"REFUSED: {exc}", file=sys.stderr)
        return 1 if isinstance(exc, OSError) else 2
    if as_json:
        print(json.dumps({
            "ok": True, "issues": [], "dry_run": check,
            "writes": [{"file": path.name, "bytes": len(raw)} for path, raw in writes],
        }, sort_keys=True))
    elif not writes:
        print("OK: replay floor already at this exact root (no change)")
    else:
        print("OK: commit these as 'Advance the signed updater replay floor to v<version>' and land with yt-push")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
