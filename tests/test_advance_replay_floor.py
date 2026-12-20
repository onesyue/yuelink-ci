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
                     "update-manifest-v1.3.211.json", "update-manifest-v1.json",
                     "update-manifest-v02.0.0.json", "update-manifest-v９.0.0.json",
                     "update-manifest-v5.0.0.json\n"):
            (self.tmp / name).write_bytes(b"{}")
        (self.tmp / "update-manifest-v7.0.0.json").mkdir()
        self.assertEqual(tool.newest_archive(self.tmp).name, "update-manifest-v1.3.211.json")

    def diagnostic(self, *args: str, code: int = 0) -> dict:
        run = subprocess.run(
            [sys.executable, str(ROOT / "scripts/advance-replay-floor.py"), "--json", *args],
            env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(self.tmp)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, code, run.stderr)
        self.assertEqual(run.stderr, "")
        self.assertNotIn(str(self.tmp), run.stdout)
        result = json.loads(run.stdout)
        self.assertIs(result["ok"], code == 0)
        self.assertEqual(bool(result["issues"]), code != 0)
        return result

    def test_json_check_advance_and_noop_preserve_exact_roots(self) -> None:
        floor = self.tmp / "update-manifest-v1.json"
        floor.write_bytes(V210)
        candidate = str(FIX / "update-manifest-v1.3.211.json")
        preview = self.diagnostic(candidate, "--check")
        self.assertTrue(preview["dry_run"])
        self.assertEqual(list(self.tmp.iterdir()), [floor])
        self.assertEqual(floor.read_bytes(), V210)
        applied = self.diagnostic(candidate)
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["writes"], preview["writes"])
        self.assertEqual(len(applied["writes"]), 2)
        self.assertEqual((self.tmp / "update-manifest-v1.3.210.json").read_bytes(), V210)
        self.assertEqual(floor.read_bytes(), V211)
        self.assertEqual(self.diagnostic(candidate)["writes"], [])

    def test_json_refuses_invalid_inputs_without_writes(self) -> None:
        self.diagnostic(code=2)
        floor = self.tmp / "update-manifest-v1.json"
        candidate = self.tmp / "candidate"
        self.assertEqual(self.diagnostic(str(candidate), code=1)["issues"], ["manifest_unavailable"])
        for old, new in (
            (b"{", V211), (b"{}", V211), (V210, b"\xff"), (V210, b'{"version":"1.3"}'),
            (V211, V210), (V211, V211 + b"\n"),
        ):
            with self.subTest(old_size=len(old), new_size=len(new)):
                floor.write_bytes(old)
                candidate.write_bytes(new)
                result = self.diagnostic(str(candidate), code=2)
                if old in (b"{", b"{}"):
                    self.assertEqual(result["issues"], ["invalid_floor"])
                self.assertEqual(floor.read_bytes(), old)
                self.assertEqual(set(self.tmp.iterdir()), {candidate, floor})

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
