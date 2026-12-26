"""Offline LCOV parser and coverage boundary tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flutter_coverage.runner import coverage_rows  # noqa: E402

COVERAGE = ROOT / "scripts/run-flutter-coverage.py"


class FlutterCoverageLcovTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def diagnostic(self, cwd: Path, script: Path, *args: object, expected: int = 0, env: dict[str, str] | None = None) -> dict:
        result = subprocess.run(
            [sys.executable, str(script), "--json", *map(str, args)],
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
            timeout=40,
            check=False,
        )
        self.assertEqual(result.returncode, expected, (result.stdout, result.stderr))
        data = json.loads(result.stdout)
        self.assertIs(data["ok"], expected == 0)
        if expected:
            self.assertTrue(data["error"])
            self.assertNotIn("Traceback", result.stderr)
        return data

    def test_lcov_counts_distinct_lines_across_records(self) -> None:
        trace = self.tmp_path / "lcov.info"
        trace.write_text(
            "TN:\nSF:lib/a.dart\nFN:1,foo\nFNDA:2,foo\nBRDA:1,0,1,-\n"
            "DA:1,0\nDA:2,0\nLF:2\nLH:0\nend_of_record\n"
            "SF:lib/a.dart\nDA:1,5,checksum\nend_of_record\n"
            "SF:lib/b.dart\nDA:1,1\nend_of_record\n"
        )
        data = self.diagnostic(self.tmp_path, COVERAGE, "--lcov", trace)
        total = {"lines_found": 3, "lines_hit": 2, "line_percent": 66.67}
        self.assertEqual(
            data,
            {
                "ok": True,
                **total,
                "per_file": {
                    "lib/a.dart": {"lines_found": 2, "lines_hit": 1, "line_percent": 50},
                    "lib/b.dart": {"lines_found": 1, "lines_hit": 1, "line_percent": 100},
                },
                "per_package": {".": total},
            },
        )
        self.assertFalse((self.tmp_path / "coverage").exists())

    def test_sorted_file_and_package_metrics_are_independent_of_record_order(self) -> None:
        trace = self.tmp_path / "lcov.info"
        records = [
            "SF:packages\\z\\lib\\empty.dart\nLF:0\nLH:0\nend_of_record\n",
            "SF:packages/a/lib/src/b.dart\nDA:1,0\nDA:2,0\nend_of_record\n",
            "SF:.\\packages\\a\\lib\\src\\b.dart\nDA:1,3\nend_of_record\n",
            "SF:packages/a/lib/a.dart\nDA:1,1\nend_of_record\n",
            f"SF:{self.tmp_path.resolve()}/lib/a.dart\nDA:1,0\nend_of_record\n",
            "SF:lib\\.\\a.dart\nDA:1,1\nend_of_record\n",
        ]
        trace.write_bytes("".join(records).replace("\n", "\r\n").encode())
        data = self.diagnostic(self.tmp_path, COVERAGE, "--lcov", trace)
        trace.write_text("".join(reversed(records)))
        self.assertEqual(
            json.dumps(self.diagnostic(self.tmp_path, COVERAGE, "--lcov", trace)),
            json.dumps(data),
        )
        self.assertEqual(
            list(data["per_file"]),
            [
                "lib/a.dart",
                "packages/a/lib/a.dart",
                "packages/a/lib/src/b.dart",
                "packages/z/lib/empty.dart",
            ],
        )
        self.assertEqual(list(data["per_package"]), [".", "a", "z"])
        empty = {"lines_found": 0, "lines_hit": 0, "line_percent": None}
        self.assertEqual(data["per_file"]["packages/z/lib/empty.dart"], empty)
        self.assertEqual(data["per_package"]["z"], empty)
        self.assertEqual(data["per_package"]["a"], {"lines_found": 3, "lines_hit": 2, "line_percent": 66.67})
        self.assertEqual(data["line_percent"], 75)
        with self.assertRaisesRegex(ValueError, "LCOV"):
            coverage_rows(trace, self.tmp_path)

    def test_windows_worker_uses_only_its_own_application_tree(self) -> None:
        trace = self.tmp_path / "lcov.info"
        worker = Path(r"C:\checkout")
        trace.write_text("SF:c:\\checkout\\lib\\a.dart\nDA:1,1\nend_of_record\n")
        self.assertEqual(
            coverage_rows(trace, worker),
            {("lib/a.dart", "DA", "1", False), ("lib/a.dart", "DA", "1", True)},
        )
        for source in (r"D:\checkout\lib\a.dart", r"C:\other\lib\a.dart", r"lib\..\a.dart"):
            with self.subTest(source=source):
                trace.write_text(f"SF:{source}\nDA:1,1\nend_of_record\n")
                with self.assertRaisesRegex(ValueError, "LCOV"):
                    coverage_rows(trace, worker)

    def test_no_lines_is_not_a_percentage(self) -> None:
        trace = self.tmp_path / "lcov.info"
        for text in ("", " \n", "SF:lib/a.dart\nLF:0\nLH:0\nend_of_record\n"):
            with self.subTest(text=text):
                trace.write_text(text)
                self.assertEqual(coverage_rows(trace, self.tmp_path), set())
                data = self.diagnostic(self.tmp_path, COVERAGE, "--lcov", trace, expected=1)
                self.assertEqual(data["lines_found"], 0)
                self.assertEqual(data["lines_hit"], 0)
                self.assertIsNone(data["line_percent"])
                self.assertEqual(list(data["per_file"]), ["lib/a.dart"] if "SF:" in text else [])

    def test_bad_record_cannot_hide_among_valid_lines(self) -> None:
        trace = self.tmp_path / "lcov.info"
        for record in (
            "DA:0,1",
            "DA:1",
            "DA:x,1",
            "DA:2,-1",
            "DA:1,-",
            "DA:1,2,3,4",
            "DA:1, 1",
            "BRDA:1,0",
            "BRDA:1,2,3,-2",
            "FNDA:1,",
            "FNDA:bad,name",
            "LF:x",
            "LF:0",
            "LH:0",
            "LF:1\nLF:1",
            "LF:" + "9" * 5000,
            "FNDA:1, name",
            "garbage",
            "SF:lib/b.dart",
        ):
            with self.subTest(record=record[:30]):
                trace.write_text(f"SF:lib/a.dart\nDA:1,1\n{record}\nend_of_record\n")
                with self.assertRaisesRegex(ValueError, "LCOV"):
                    coverage_rows(trace, self.tmp_path)

    def test_lcov_errors_are_json(self) -> None:
        trace = self.tmp_path / "lcov.info"
        for raw in (
            b"DA:1,1\n",
            b"SF:lib/a.dart\nDA:1,1\n",
            b"end_of_record\n",
            b"\xff",
            b"SF:lib/../other.dart\nDA:1,1\nend_of_record\n",
        ):
            with self.subTest(raw=raw):
                trace.write_bytes(raw)
                self.diagnostic(self.tmp_path, COVERAGE, "--lcov", trace, expected=1)

    def test_bad_record_reports_location_without_partial_metrics(self) -> None:
        trace = self.tmp_path / "lcov.info"
        for entry in (
            "DA:1,1",
            "SF:lib/.",
            r"SF:lib\a.dart\.",
            r"SF:packages\a\lib\..\b.dart",
            "SF:packages/a/test/file.dart",
            "SF:/outside/lib/file.dart",
            r"SF:\\server\share\lib\a.dart",
            "SF:lib/a.dart:stream",
        ):
            with self.subTest(entry=entry):
                trace.write_text(f"SF:lib/a.dart\nDA:1,1\nend_of_record\n{entry}\n")
                data = self.diagnostic(self.tmp_path, COVERAGE, "--lcov", trace, expected=1)
                self.assertIn("line 4", data["error"])
                self.assertNotIn("per_file", data)
                self.assertNotIn("lines_found", data)

    def test_json_gate_keeps_child_output_off_stdout(self) -> None:
        from tests.test_flutter_coverage_runner import CoverageRunnerTests

        for empty in (False, True):
            with self.subTest(empty=empty):
                fixture = CoverageRunnerTests()
                try:
                    fixture.setUp()
                    env = dict(
                        os.environ,
                        PATH=str(fixture.bin) + os.pathsep + os.environ["PATH"],
                        FIXTURE_GROUPED_PLAN_SHA256=fixture.grouped_digest,
                        FIXTURE_RESOURCES=json.dumps(
                            {
                                "capacity_status": "UNKNOWN",
                                "effective_cpus": None,
                                "available_memory_bytes": None,
                            }
                        ),
                        COVERAGE_JOB_SHARD=f"0/{len(fixture.plan['groups'])}",
                        FIXTURE_GROUPS="1",
                        ALL_EMPTY_COVERAGE="1" if empty else "",
                    )
                    data = self.diagnostic(fixture.root, fixture.entry, env=env)
                    self.assertEqual(data["shard"], env["COVERAGE_JOB_SHARD"])
                    self.assertEqual(data["groups"], 1)
                    self.assertEqual(data["files"], 1)
                    self.assertEqual(data["inventory_groups"], len(fixture.plan["groups"]))
                    self.assertEqual(data["inventory_files"], len(fixture.plan["files"]))
                    self.assertEqual(data["tests_observed"], 5)
                    self.assertEqual(data["lines_found"], 0 if empty else 1)
                    self.assertEqual(data["lines_hit"], 0 if empty else 1)
                    self.assertEqual(data["line_percent"], None if empty else 100)
                    self.assertEqual(list(data["per_file"]), [] if empty else ["lib/a.dart"])
                    self.assertEqual(list(data["per_package"]), [] if empty else ["."])
                finally:
                    fixture.doCleanups()


if __name__ == "__main__":
    unittest.main()
