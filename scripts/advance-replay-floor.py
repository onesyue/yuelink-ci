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
  --json    print only a structured summary; use --check for a dry run
Exit: 0 advanced / already current, 2 refused.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Override only for tests of the release hook; real runs edit this checkout.
FIXTURES = Path(os.environ.get("REPLAY_FLOOR_FIXTURES_DIR") or ROOT / "tests/fixtures")
FLOOR = FIXTURES / "update-manifest-v1.json"
ARCHIVE_RE = re.compile(r"^update-manifest-v(\d+)\.(\d+)\.(\d+)\.json$")

_SPEC = importlib.util.spec_from_file_location(
    "verify_update_manifest_for_floor", ROOT / "scripts/verify-update-manifest.py"
)
assert _SPEC and _SPEC.loader
verifier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verifier)


class Refusal(SystemExit):
    """Keep the human diagnostic separate from the public finding code."""

    def __init__(self, finding: str, message: str):
        super().__init__(f"REFUSED: {message}")
        self.finding = finding


def archived_versions(fixtures: Path = FIXTURES) -> list[tuple[int, int, int]]:
    out = []
    for path in fixtures.iterdir():
        match = ARCHIVE_RE.match(path.name)
        if match:
            out.append(tuple(int(part) for part in match.groups()))
    return sorted(out)


def newest_archive(fixtures: Path = FIXTURES) -> Path:
    versions = archived_versions(fixtures)
    if not versions:
        raise SystemExit("no archived update-manifest-vX.Y.Z.json fixture")
    major, minor, patch = versions[-1]
    return fixtures / f"update-manifest-v{major}.{minor}.{patch}.json"


def _archive_matches(archive: Path, snapshot: bytes) -> bool:
    floor = archive.with_name(FLOOR.name)
    if floor.exists() and archive.samefile(floor):
        return False
    return archive.read_bytes() == snapshot


def plan(
    new_raw: bytes, *, floor_raw: bytes, fixtures: Path
) -> list[tuple[Path, bytes]]:
    """Return the exact file writes, or [] when the floor is already this root."""
    try:
        floor = verifier.verify_historical_archive(floor_raw)
        old_v = verifier._stable_version(floor.get("version"))
    except (ValueError, RecursionError) as exc:
        raise Refusal("invalid_floor", str(exc)) from None
    try:
        manifest = verifier.verify(new_raw, minimum_raw=floor_raw)
        new_v = verifier._stable_version(manifest.get("version"))
    except (ValueError, RecursionError) as exc:
        raise Refusal("manifest_rejected", str(exc)) from None
    if new_raw == floor_raw:
        return []
    if new_v <= old_v:
        raise Refusal(
            "non_monotonic_version",
            f"{manifest['version']} is not newer than the floor {floor['version']}"
            " (same version with different bytes is never silently replaced)",
        )
    archive = fixtures / f"update-manifest-v{floor['version']}.json"
    writes: list[tuple[Path, bytes]] = []
    if archive.exists():
        if not _archive_matches(archive, floor_raw):
            raise Refusal(
                "archive_conflict",
                f"{archive.name} exists with different bytes or aliases the floor",
            )
    else:
        writes.append((archive, floor_raw))
    writes.append((fixtures / FLOOR.name, new_raw))
    return writes


@contextmanager
def _locked_floor(snapshot: bytes):
    # Serialize cooperating writers, then recheck the verified snapshot.
    with FLOOR.open("r+b") as current:
        if os.name == "posix":
            import fcntl

            fcntl.flock(current, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if current.read() != snapshot:
            raise Refusal("floor_changed", "replay floor changed after verification")
        yield current


def _check_saved_archive(snapshot: bytes) -> None:
    # The snapshot already passed signature, schema and canonical version checks.
    version = json.loads(snapshot)["version"]
    archive = FIXTURES / f"update-manifest-v{version}.json"
    if not archive.exists() or not _archive_matches(archive, snapshot):
        raise Refusal("archive_changed", "archive changed after verification")


def main(argv: list[str]) -> int:
    check = "--check" in argv
    as_json = "--json" in argv
    args = [a for a in argv if a not in ("--check", "--json")]
    counts = {"planned_writes": 0, "completed_writes": 0}

    def finish(finding: str | None = None, message: str = "") -> int:
        if as_json:
            result = {
                "check": "advance-replay-floor",
                "ok": finding is None,
                "counts": counts,
                "findings": [finding] if finding else [],
            }
            print(json.dumps(result))
        elif finding:
            print(message, file=sys.stderr)
        return 2 if finding else 0

    if len(args) != 1:
        return finish(
            "invalid_arguments", "usage: advance-replay-floor.py MANIFEST [--check]"
        )
    failure = "manifest_unreadable"
    try:
        new_raw = Path(args[0]).read_bytes()
        failure = "floor_unreadable"
        floor_raw = FLOOR.read_bytes()
        failure = "archive_unreadable"
        writes = plan(new_raw, floor_raw=floor_raw, fixtures=FIXTURES)
        counts["planned_writes"] = len(writes)
        failure = "write_failed"
        with (
            _locked_floor(floor_raw) if writes and not check else nullcontext()
        ) as current:
            for path, raw in writes:
                if not as_json:
                    print(
                        f"{'would write' if check else 'write'} {path} ({len(raw)} bytes)"
                    )
                if current is None:
                    continue
                if path == FLOOR:
                    _check_saved_archive(floor_raw)
                    current.seek(0)
                    current.write(raw)
                    current.truncate()
                else:
                    with path.open("xb") as archive:
                        archive.write(raw)
                counts["completed_writes"] += 1
    except Refusal as exc:
        return finish(exc.finding, str(exc))
    except FileExistsError:
        return finish("archive_changed", "REFUSED: archive appeared after verification")
    except OSError:
        return finish(failure, f"REFUSED: {failure}")
    if not as_json:
        if not writes:
            print("OK: replay floor already at this exact root (no change)")
        else:
            print(
                "OK: commit these as 'Advance the signed updater replay floor to v<version>' and land with yt-push"
            )
    return finish()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
