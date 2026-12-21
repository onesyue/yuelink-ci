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
  --dry-run, --check   plan changes without writing (exit 0 = would advance or no-op)
  --json               change output only; combine with --dry-run for a preview
Exit: 0 advanced / already current, 2 refused.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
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
MAX_BYTES = verifier._LIMITS["MAX_UPDATE_MANIFEST_BYTES"]


class Refusal(SystemExit):
    """Keep the CLI explanation separate from the public diagnostic code."""

    def __init__(self, issue: str, message: str):
        super().__init__(f"REFUSED: {message}")
        self.issue = issue


def archived_versions(fixtures: Path = FIXTURES) -> list[tuple[int, int, int]]:
    out = []
    for path in fixtures.iterdir():
        if path.name == FLOOR.name or not path.match("update-manifest-v*.json"):
            continue
        match = ARCHIVE_RE.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            raise Refusal("invalid_archive", "expected a regular update-manifest-vX.Y.Z.json archive")
        out.append(tuple(int(part) for part in match.groups()))
    return sorted(out)


def newest_archive(fixtures: Path = FIXTURES) -> Path:
    versions = archived_versions(fixtures)
    if not versions:
        raise SystemExit("no archived update-manifest-vX.Y.Z.json fixture")
    major, minor, patch = versions[-1]
    return fixtures / f"update-manifest-v{major}.{minor}.{patch}.json"


def read_input(path: Path, label: str) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise Refusal(f"invalid_{label}", f"expected a regular file for {label}")
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise Refusal(f"invalid_{label}", f"{label} exceeds size limit")
    return raw


def check_archive(floor: dict, floor_raw: bytes, fixtures: Path, *, advancing: bool = False) -> bool:
    """Reject a restored older floor. Return whether its archive already exists."""
    versions = archived_versions(fixtures)
    if not versions:
        return False
    newest = versions[-1]
    current = verifier._stable_version(floor.get("version"))
    if current < newest:
        raise Refusal("floor_rollback", "replay floor is below the newest archive")
    version = ".".join(map(str, newest))
    raw = read_input(fixtures / f"update-manifest-v{version}.json", "archive")
    if current == newest:
        # A previous advance may have published the archive before interruption.
        if raw != floor_raw:
            raise Refusal("archive_conflict", "floor archive exists with different bytes")
        if not advancing:
            raise Refusal("floor_rollback", "replay floor is already archived")
        return True
    try:
        previous = verifier.verify_historical_archive(raw)
        if previous["version"] != version:
            raise Refusal("invalid_archive", "archive name differs from signed version")
        verifier._enforce_minimum(floor, previous)
    except ValueError as exc:
        raise Refusal("invalid_archive", "cannot verify the floor against the newest archive") from exc
    return False


def plan(new_raw: bytes, *, floor_raw: bytes, fixtures: Path) -> list[tuple[Path, bytes]]:
    """Return the exact file writes, or [] when the floor is already this root."""
    if len(floor_raw) > MAX_BYTES or len(new_raw) > MAX_BYTES:
        raise Refusal("input_too_large", "replay floor input exceeds size limit")
    try:
        floor = verifier.verify_historical_archive(floor_raw)
        old_v = verifier._stable_version(floor.get("version"))
    except ValueError as exc:
        raise Refusal("invalid_floor", str(exc)) from None
    try:
        manifest = verifier.verify(new_raw, minimum_raw=floor_raw)
        new_v = verifier._stable_version(manifest.get("version"))
    except ValueError as exc:
        raise Refusal("manifest_rejected", str(exc)) from None
    archived = check_archive(floor, floor_raw, fixtures, advancing=new_v > old_v)
    if new_raw == floor_raw:
        return []
    if new_v <= old_v:
        raise Refusal(
            "not_newer", f"{manifest['version']} is not newer than the floor {floor['version']}"
            " (same version with different bytes is never silently replaced)"
        )
    archive = fixtures / f"update-manifest-v{floor['version']}.json"
    writes: list[tuple[Path, bytes]] = []
    if not archived:
        writes.append((archive, floor_raw))
    writes.append((fixtures / FLOOR.name, new_raw))
    return writes


def apply_plan(writes: list[tuple[Path, bytes]], floor_raw: bytes) -> None:
    # Two concurrent advances must not install an older root over a newer one.
    lock = FIXTURES / ".advance-replay-floor.lock"
    try:
        lock.mkdir()
    except FileExistsError:
        raise Refusal("locked", "replay floor is locked") from None
    try:
        # plan has already verified this exact signed version. An archive can
        # be omitted from writes when it existed before we acquired the lock.
        floor = json.loads(floor_raw)
        archive = FIXTURES / f"update-manifest-v{floor['version']}.json"
        # The archive listing can also change between planning and locking.
        versions = archived_versions(FIXTURES)
        if versions and verifier._stable_version(floor["version"]) < versions[-1]:
            raise Refusal("floor_rollback", "replay floor is below the newest archive")
        with tempfile.TemporaryDirectory(dir=FIXTURES) as staging:
            for path, raw in writes:
                (Path(staging) / path.name).write_bytes(raw)
            staged_archive = Path(staging) / archive.name
            if staged_archive.exists():
                # Publish complete bytes without overwriting an existing archive.
                os.link(staged_archive, archive)
            try:
                if read_input(archive, "archive") != floor_raw or read_input(FLOOR, "floor") != floor_raw:
                    raise Refusal("inputs_changed", "replay floor or archive changed during verification")
                (Path(staging) / FLOOR.name).replace(FLOOR)
            except (OSError, SystemExit):
                if staged_archive.exists() and not archive.is_symlink() and staged_archive.samefile(archive):
                    archive.unlink()
                raise
    finally:
        lock.rmdir()


def main(argv: list[str]) -> int:
    previews = argv.count("--check") + argv.count("--dry-run")
    check = previews > 0
    args = [arg for arg in argv if arg not in {"--check", "--dry-run", "--json"}]
    writes = []
    error = None
    issue = "usage"
    try:
        if (
            len(args) != 1 or not args[0].strip() or args[0].startswith("-")
            or previews > 1 or argv.count("--json") > 1
        ):
            raise SystemExit("usage: advance-replay-floor.py MANIFEST [--check | --dry-run] [--json]")
        issue = "invalid_fixtures"
        if not os.environ.get("REPLAY_FLOOR_FIXTURES_DIR", ".").strip() or FIXTURES.is_symlink() or not FIXTURES.is_dir():
            raise SystemExit("REFUSED: invalid fixture directory")
        issue = "invalid_manifest"
        new_raw = read_input(Path(args[0]), "manifest")
        issue = "invalid_floor"
        floor_raw = read_input(FLOOR, "floor")
        issue = "verification_failed"
        writes = plan(new_raw, floor_raw=floor_raw, fixtures=FIXTURES)
        if writes and not check:
            issue = "write_failed"
            apply_plan(writes, floor_raw)
    except SystemExit as exc:
        if isinstance(exc, Refusal):
            issue = exc.issue
        error = str(exc)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        error = "REFUSED: cannot read, verify or write replay floor inputs"

    code = 2 if error else 0
    if "--json" in argv:
        print(json.dumps({
            "check": "replay_floor", "ok": not error, "issues": [issue] if error else [], "exit_code": code,
            "dry_run": check,
            "writes": [{"file": path.name, "bytes": len(raw)} for path, raw in writes] if not error else [],
        }, sort_keys=True))
    elif error:
        print(error, file=sys.stderr)
    elif not writes:
        print("OK: replay floor already at this exact root (no change)")
    else:
        for path, raw in writes:
            print(f"{'would write' if check else 'write'} {path} ({len(raw)} bytes)")
        print("OK: commit these as 'Advance the signed updater replay floor to v<version>' and land with yt-push")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
