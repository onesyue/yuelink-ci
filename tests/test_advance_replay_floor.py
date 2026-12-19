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
SCRIPT = ROOT / "scripts/advance-replay-floor.py"
SPEC = importlib.util.spec_from_file_location("advance_replay_floor", SCRIPT)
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

    def test_same_root_is_noop(self) -> None:
        self.assertEqual(tool.plan(CURRENT, floor_raw=CURRENT, fixtures=self.tmp), [])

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

    def test_archive_names_must_be_canonical_and_refer_to_files(self) -> None:
        for name in ("1.3.9", "1.03.11", "1.3.１２", "1.3.13-rc1", "1.4", "1.3.14.0"):
            (self.tmp / f"update-manifest-v{name}.json").touch()
        (self.tmp / "update-manifest-v1.4.0.json").mkdir()
        self.assertEqual(tool.archived_versions(self.tmp), [(1, 3, 9)])

    def test_floor_behind_archive_refuses_even_noop_or_newer_candidate(self) -> None:
        (self.tmp / "update-manifest-v1.3.211.json").write_bytes(V211)
        for candidate in (V210, V211, CURRENT):
            with self.assertRaisesRegex(SystemExit, "archive 1.3.211 is newer"):
                tool.plan(candidate, floor_raw=V210, fixtures=self.tmp)

    def test_stale_writer_cannot_roll_back_a_newer_floor(self) -> None:
        floor = self.tmp / "update-manifest-v1.json"
        floor.write_bytes(V210)
        stale = tool.plan(V211, floor_raw=V210, fixtures=self.tmp)
        latest = tool.plan(CURRENT, floor_raw=V210, fixtures=self.tmp)
        with patch.object(tool, "FLOOR", floor):
            tool.apply_plan(V210, latest)
            with self.assertRaisesRegex(SystemExit, "changed during verification"):
                tool.apply_plan(V210, stale)
        self.assertEqual({p.name: p.read_bytes() for p in self.tmp.iterdir()},
                         {floor.name: CURRENT, "update-manifest-v1.3.210.json": V210})

    def test_json_is_read_only_for_advance_noop_and_refusal(self) -> None:
        floor = self.tmp / "update-manifest-v1.json"
        candidate = self.tmp / "candidate"
        for old, new, code, status in (
            (V210, V211, 0, "would_advance"), (V211, V211, 0, "current"),
            (V211, V210, 2, "refused"), (b"{", V211, 2, "refused"),
            (V210, b'{"version":"1.2"}', 2, "refused"), (V210, b"[" * 1500, 2, "refused"),
        ):
            floor.write_bytes(old)
            candidate.write_bytes(new)
            result = subprocess.run(
                [sys.executable, SCRIPT, "--json", candidate],
                env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(self.tmp)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            summary = json.loads(result.stdout)
            self.assertEqual(summary["status"], status)
            if status == "would_advance":
                self.assertEqual(summary["floor_version"], "1.3.210")
                self.assertEqual(summary["candidate_version"], "1.3.211")
                self.assertEqual([item["file"] for item in summary["writes"]],
                                 ["update-manifest-v1.3.210.json", floor.name])
            self.assertEqual({p: p.read_bytes() for p in self.tmp.iterdir()}, {floor: old, candidate: new})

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
