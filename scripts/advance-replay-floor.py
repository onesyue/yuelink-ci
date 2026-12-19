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
  --json    以 JSON 输出原下限、候选版本和处理结果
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
ARCHIVE_RE = re.compile(r"^update-manifest-v(\d+)\.(\d+)\.(\d+)\.json$")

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
            try:
                out.append(verifier._stable_version(".".join(match.groups())))
            except verifier.ManifestError:
                continue
    return sorted(out)


def newest_archive(fixtures: Path = FIXTURES) -> Path:
    versions = archived_versions(fixtures)
    if not versions:
        raise SystemExit("no archived update-manifest-vX.Y.Z.json fixture")
    major, minor, patch = versions[-1]
    return fixtures / f"update-manifest-v{major}.{minor}.{patch}.json"


def plan(
    new_raw: bytes,
    *,
    floor_raw: bytes,
    fixtures: Path,
    versions: dict[str, str] | None = None,
) -> list[tuple[Path, bytes]]:
    """Return the exact file writes, or [] when the floor is already this root."""
    try:
        floor = verifier.verify_historical_archive(floor_raw)
        if versions is not None:
            versions["floor_version"] = floor["version"]
        manifest = verifier.verify(new_raw, minimum_raw=floor_raw)
        if versions is not None:
            versions["candidate_version"] = manifest["version"]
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
    if archive.exists():
        if archive.read_bytes() != floor_raw:
            raise SystemExit(f"REFUSED: {archive.name} exists with different bytes")
    else:
        writes.append((archive, floor_raw))
    writes.append((fixtures / FLOOR.name, new_raw))
    return writes


def main(argv: list[str]) -> int:
    check = "--check" in argv
    as_json = "--json" in argv
    args = [a for a in argv if a not in ("--check", "--json")]
    versions: dict[str, str] = {}

    def report(**result: object) -> None:
        print(
            json.dumps(
                {"check": check, **versions, **result},
                ensure_ascii=False,
                sort_keys=True,
            )
        )

    if len(args) != 1:
        if as_json:
            report(ok=False, error="请指定一个清单文件")
        else:
            print("usage: advance-replay-floor.py MANIFEST [--check]", file=sys.stderr)
        return 2
    try:
        new_raw = Path(args[0]).read_bytes()
        floor_raw = FLOOR.read_bytes()
        writes = plan(
            new_raw, floor_raw=floor_raw, fixtures=FIXTURES, versions=versions
        )
        for path, raw in writes:
            if not as_json:
                print(
                    f"{'would write' if check else 'write'} {path} ({len(raw)} bytes)"
                )
            if not check:
                path.write_bytes(raw)
    except SystemExit as exc:
        if as_json:
            report(ok=False, error="无法推进防重放版本下限")
        else:
            print(exc, file=sys.stderr)
        return 2
    except OSError:
        if as_json:
            report(ok=False, error="清单文件读写失败")
        else:
            print("清单文件读写失败", file=sys.stderr)
        return 1
    if as_json:
        action = "无需更新" if not writes else "将更新" if check else "已更新"
        report(ok=True, action=action)
    elif not writes:
        print("OK: replay floor already at this exact root (no change)")
    else:
        print(
            "OK: commit these as 'Advance the signed updater replay floor to v<version>' and land with yt-push"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
