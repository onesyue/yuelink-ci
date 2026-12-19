"""scripts/advance-replay-floor.py: the replay floor is advanced by a tool, not by hand."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests/fixtures"
SPEC = importlib.util.spec_from_file_location("advance_replay_floor", ROOT / "scripts/advance-replay-floor.py")
assert SPEC and SPEC.loader
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)

V210 = (FIX / "update-manifest-v1.3.210.json").read_bytes()
V211 = (FIX / "update-manifest-v1.3.211.json").read_bytes()
CURRENT = (FIX / "update-manifest-v1.json").read_bytes()


class AdvanceReplayFloor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_advance_archives_old_floor_and_writes_new_root(self) -> None:
        writes = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        self.assertEqual([(p.name, raw) for p, raw in writes],
                         [("update-manifest-v1.3.210.json", V210), ("update-manifest-v1.json", V211)])

    def test_existing_identical_archive_is_not_rewritten(self) -> None:
        (self.tmp / "update-manifest-v1.3.210.json").write_bytes(V210)
        writes = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        self.assertEqual([p.name for p, _ in writes], ["update-manifest-v1.json"])

    def test_archive_with_different_bytes_refuses(self) -> None:
        (self.tmp / "update-manifest-v1.3.210.json").write_bytes(V210 + b" ")
        with self.assertRaisesRegex(SystemExit, "different bytes"):
            tool.plan(V211, floor_raw=V210, fixtures=self.tmp)

    def test_reused_archive_is_checked_again_before_advancing(self) -> None:
        archive = self.tmp / "update-manifest-v1.3.210.json"
        floor = self.tmp / tool.FLOOR.name
        floor.write_bytes(V210)
        archive.write_bytes(V210)
        writes = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        archive.write_bytes(b"conflict")
        with self.assertRaisesRegex(ValueError, "changed while planning"):
            tool.apply_plan(writes, V210)
        self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()},
                         {floor.name: V210, archive.name: b"conflict"})

    def test_same_root_is_noop(self) -> None:
        self.assertEqual(tool.plan(CURRENT, floor_raw=CURRENT, fixtures=self.tmp), [])

    def test_older_root_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "REFUSED"):
            tool.plan(V210, floor_raw=V211, fixtures=self.tmp)

    def test_stale_plan_cannot_replace_a_newer_floor(self) -> None:
        floor = self.tmp / tool.FLOOR.name
        floor.write_bytes(V210)
        writes = tool.plan(V211, floor_raw=floor.read_bytes(), fixtures=self.tmp)
        floor.write_bytes(CURRENT)
        with self.assertRaisesRegex(ValueError, "floor changed"):
            tool.apply_plan(writes, V210)
        self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()}, {floor.name: CURRENT})

    def test_concurrent_writer_or_archive_creation_is_not_overwritten(self) -> None:
        floor = self.tmp / tool.FLOOR.name
        floor.write_bytes(V210)
        writes = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        for path in (floor.with_suffix(".json.pending"), writes[0][0]):
            with self.subTest(path=path):
                path.write_bytes(b"other writer")
                with self.assertRaises(FileExistsError):
                    tool.apply_plan(writes, V210)
                self.assertEqual(path.read_bytes(), b"other writer")
                self.assertEqual(floor.read_bytes(), V210)
                path.unlink()
                self.assertEqual(list(self.tmp.iterdir()), [floor])

    def test_same_version_different_bytes_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "same version with different bytes"):
            tool.plan(V211 + b"\n", floor_raw=V211, fixtures=self.tmp)

    def test_tampered_root_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "REFUSED"):
            tool.plan(V211.replace(b"1.3.211", b"1.3.299"), floor_raw=V210, fixtures=self.tmp)

    def test_newest_archive_is_derived(self) -> None:
        for name in ("update-manifest-v1.3.9.json", "update-manifest-v1.3.24.json",
                     "update-manifest-v1.3.211.json", "update-manifest-v1.json",
                     "update-manifest-v02.0.0.json", "update-manifest-v９.0.0.json",
                     "update-manifest-v3.0.0.json\n", "update-manifest-v4.0.0-rc1.json"):
            (self.tmp / name).write_bytes(b"{}")
        (self.tmp / "update-manifest-v5.0.0.json").mkdir()
        self.assertEqual(tool.archived_versions(self.tmp), [(1, 3, 9), (1, 3, 24), (1, 3, 211)])
        self.assertEqual(tool.newest_archive(self.tmp).name, "update-manifest-v1.3.211.json")

    def test_repo_archive_is_older_than_floor(self) -> None:
        floor = tool.verifier.verify_historical_archive(CURRENT)
        newest = tool.newest_archive()
        old = tool.verifier.verify_historical_archive(newest.read_bytes())
        self.assertLess(tool.verifier._stable_version(old["version"]),
                        tool.verifier._stable_version(floor["version"]))

    def test_cli_check_writes_nothing(self) -> None:
        before = sorted(p.name for p in FIX.iterdir())
        rc = subprocess.run([sys.executable, str(ROOT / "scripts/advance-replay-floor.py"),
                             str(FIX / "update-manifest-v1.json"), "--check"],
                            capture_output=True, text=True, check=False)
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn("no change", rc.stdout)
        self.assertEqual(sorted(p.name for p in FIX.iterdir()), before)

    def run_cli(self, *flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/advance-replay-floor.py"),
             str(FIX / "update-manifest-v1.3.211.json"), *flags],
            env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(self.tmp)},
            capture_output=True, text=True, check=False,
        )

    def test_cli_check_against_newer_root_writes_nothing(self) -> None:
        (self.tmp / "update-manifest-v1.json").write_bytes(V210)
        before = {p.name: p.read_bytes() for p in self.tmp.iterdir()}
        rc = self.run_cli("--check")
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn("would write", rc.stdout)
        self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()}, before)

    def test_json_preview_matches_real_writes_and_exact_root_noop(self) -> None:
        floor = self.tmp / tool.FLOOR.name
        archive = self.tmp / "update-manifest-v1.3.210.json"
        floor.write_bytes(V210)
        preview = self.run_cli("--dry-run", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()}, {floor.name: V210})
        self.assertEqual(json.loads(preview.stdout), {
            "dry_run": True, "changed": True, "from_version": "1.3.210", "to_version": "1.3.211",
            "writes": [{"path": str(archive), "bytes": len(V210)}, {"path": str(floor), "bytes": len(V211)}],
        })
        applied = self.run_cli()
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()},
                         {floor.name: V211, archive.name: V210})
        noop = self.run_cli("--check", "--json")
        self.assertEqual(noop.returncode, 0, noop.stderr)
        self.assertEqual(json.loads(noop.stdout), {
            "dry_run": True, "changed": False, "from_version": "1.3.211", "to_version": "1.3.211",
            "writes": [],
        })

    def test_json_refuses_implicit_write_and_floor_regression(self) -> None:
        floor = self.tmp / tool.FLOOR.name
        for raw, flags, reason in (
            (V210, ("--json",), "requires --dry-run"),
            (CURRENT, ("--dry-run", "--json"), "REFUSED"),
            (V211 + b" ", ("--dry-run", "--json"), "same version"),
        ):
            with self.subTest(reason=reason):
                floor.write_bytes(raw)
                rc = self.run_cli(*flags)
                self.assertEqual(rc.returncode, 2)
                self.assertEqual(rc.stdout, "")
                self.assertIn(reason, rc.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()}, {floor.name: raw})


if __name__ == "__main__":
    unittest.main()
