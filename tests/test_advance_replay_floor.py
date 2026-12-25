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
from unittest.mock import patch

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

    def test_advance_updates_floor_in_place_without_creating_archive(self) -> None:
        writes = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        self.assertEqual([(p.name, raw) for p, raw in writes],
                         [("update-manifest-v1.json", V211)])

    def test_existing_identical_archive_keeps_in_place_floor_update(self) -> None:
        (self.tmp / "update-manifest-v1.3.210.json").write_bytes(V210)
        writes = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        self.assertEqual([p.name for p, _ in writes], ["update-manifest-v1.json"])

    def test_archive_with_different_bytes_refuses(self) -> None:
        (self.tmp / "update-manifest-v1.3.210.json").write_bytes(V210 + b" ")
        with self.assertRaisesRegex(SystemExit, "different bytes"):
            tool.plan(V211, floor_raw=V210, fixtures=self.tmp)

    def test_same_root_is_noop(self) -> None:
        self.assertEqual(tool.plan(CURRENT, floor_raw=CURRENT, fixtures=self.tmp), [])

    def test_signed_floor_cannot_roll_back_behind_archive_even_on_noop(self) -> None:
        (self.tmp / "update-manifest-v1.3.211.json").write_bytes(V211)
        for candidate in (V210, CURRENT):
            with self.subTest(candidate_is_floor=candidate == V210), self.assertRaisesRegex(
                tool.Refusal, "below.*archive"
            ):
                tool.plan(candidate, floor_raw=V210, fixtures=self.tmp)
        with self.assertRaisesRegex(tool.Refusal, "already archived"):
            tool.plan(V211, floor_raw=V211, fixtures=self.tmp)

    def test_corrupt_or_misnamed_archive_cannot_anchor_floor(self) -> None:
        for name, raw in (("1.3.210", b"{"), ("1.3.209", V210), ("1.3.0210", V210)):
            archive = self.tmp / f"update-manifest-v{name}.json"
            archive.write_bytes(raw)
            with self.subTest(name=name), self.assertRaises(tool.Refusal):
                tool.plan(CURRENT, floor_raw=V211, fixtures=self.tmp)
            archive.unlink()

    def test_newer_archive_arriving_before_lock_prevents_install(self) -> None:
        floor = self.tmp / tool.FLOOR.name
        floor.write_bytes(V210)
        writes = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        newer = self.tmp / "update-manifest-v1.3.211.json"
        newer.write_bytes(V211)
        with (
            patch.object(tool, "FIXTURES", self.tmp),
            patch.object(tool, "FLOOR", floor),
            self.assertRaisesRegex(tool.Refusal, "below.*archive"),
        ):
            tool.apply_plan(writes, V210)
        self.assertEqual({p: p.read_bytes() for p in self.tmp.iterdir()}, {floor: V210, newer: V211})

    def test_broken_archive_link_cannot_hide_a_rollback(self) -> None:
        (self.tmp / "update-manifest-v1.3.211.json").symlink_to(self.tmp / "missing")
        with self.assertRaises(tool.Refusal) as caught:
            tool.plan(V210, floor_raw=V210, fixtures=self.tmp)
        self.assertEqual(caught.exception.issue, "invalid_archive")

    def test_hardlinked_floor_is_refused_without_mutating_archive(self) -> None:
        floor = self.tmp / tool.FLOOR.name
        archive = self.tmp / "update-manifest-v1.3.210.json"
        floor.write_bytes(V210)
        archive.hardlink_to(floor)
        candidate = self.tmp / "candidate.json"
        candidate.write_bytes(V211)
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/advance-replay-floor.py"), str(candidate)],
            env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(self.tmp)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("REFUSED", result.stderr)
        self.assertEqual(floor.read_bytes(), V210)
        self.assertEqual(archive.read_bytes(), V210)

    def test_dry_run_json_is_read_only_for_advance_equal_rollback_and_corruption(self) -> None:
        floor = self.tmp / tool.FLOOR.name
        candidate = self.tmp / "private-marker"
        for old, new, code, planned in (
            (V210, V211, 0, [floor.name]),
            (V211, V211, 0, []),
            (V211, V210, 2, []),
            (V211, V211 + b" ", 2, []),
            (V210, b"{", 2, []),
            (b"{", V211, 2, []),
        ):
            floor.write_bytes(old)
            candidate.write_bytes(new)
            for flag in ("--dry-run", "--check"):
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/advance-replay-floor.py"),
                     flag, "--json", str(candidate)],
                    env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(self.tmp)},
                    capture_output=True, text=True, timeout=15, check=False,
                )
                with self.subTest(flag=flag, code=code):
                    self.assertEqual((result.returncode, result.stderr), (code, ""))
                    self.assertNotIn("private-marker", result.stdout)
                    report = json.loads(result.stdout)
                    self.assertEqual(result.stdout, json.dumps(report, sort_keys=True) + "\n")
                    self.assertTrue(report["dry_run"])
                    self.assertEqual((report["exit_code"], report["ok"]), (code, code == 0))
                    self.assertEqual([row["file"] for row in report["writes"]], planned)
                    self.assertEqual(
                        {p: p.read_bytes() for p in self.tmp.iterdir()}, {floor: old, candidate: new}
                    )

    def test_diagnostic_rejections_are_redacted_and_leave_no_writes(self) -> None:
        duplicate = b'{"private-marker":1,"private-marker":2}'
        for old, new, expected in (
            (b"", V211, "invalid_floor"),
            (b"[]", V211, "invalid_floor"),
            (V210.replace(b"1.3.210", b"1.3.209"), V211, "invalid_floor"),
            (duplicate, V211, "invalid_floor"),
            (duplicate, duplicate, "invalid_floor"),
            (V210, duplicate, "manifest_rejected"),
            (V211, V210, "manifest_rejected"),
            (V211, V211 + b"\n", "not_newer"),
            (V210 + b" " * tool.MAX_BYTES, V211, "invalid_floor"),
        ):
            with self.subTest(expected=expected):
                floor = self.tmp / tool.FLOOR.name
                floor.write_bytes(old)
                candidate = self.tmp / "private-marker"
                candidate.write_bytes(new)
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/advance-replay-floor.py"), str(candidate), "--json"],
                    env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(self.tmp)},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual((result.returncode, result.stderr), (2, ""))
                self.assertNotIn("private-marker", result.stdout)
                report = json.loads(result.stdout)
                self.assertEqual((report["issues"], report["writes"]), ([expected], []))
                self.assertEqual({p: p.read_bytes() for p in self.tmp.iterdir()}, {floor: old, candidate: new})

    def test_oversize_floor_is_refused_even_for_in_memory_plan(self) -> None:
        oversized = V210 + b" " * tool.MAX_BYTES
        with self.assertRaisesRegex(SystemExit, "size limit"):
            tool.plan(oversized, floor_raw=oversized, fixtures=self.tmp)

    def test_older_root_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "REFUSED"):
            tool.plan(V210, floor_raw=V211, fixtures=self.tmp)

    def test_same_version_different_bytes_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "same version with different bytes"):
            tool.plan(V211 + b"\n", floor_raw=V211, fixtures=self.tmp)

    def test_tampered_root_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "REFUSED"):
            tool.plan(V211.replace(b"1.3.211", b"1.3.299"), floor_raw=V210, fixtures=self.tmp)

    def test_newest_archive_is_derived(self) -> None:
        for name in ("update-manifest-v1.3.9.json", "update-manifest-v1.3.24.json",
                     "update-manifest-v1.3.211.json", "update-manifest-v1.json"):
            (self.tmp / name).write_bytes(b"{}")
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

    def test_cli_check_against_newer_root_writes_nothing(self) -> None:
        (self.tmp / "update-manifest-v1.json").write_bytes(V210)
        before = {p.name: p.read_bytes() for p in self.tmp.iterdir()}
        rc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/advance-replay-floor.py"),
             str(FIX / "update-manifest-v1.3.211.json"), "--check"],
            env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(self.tmp)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(rc.returncode, 0, rc.stderr)
        self.assertIn("would write", rc.stdout)
        self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()}, before)


if __name__ == "__main__":
    unittest.main()
