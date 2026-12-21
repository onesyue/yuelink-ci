"""Offline package comparisons through the public Flutter coverage entry point."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/run-flutter-coverage.py"
BASE = ROOT / "tests/fixtures/flutter-coverage-baseline.info"
HEAD = ROOT / "tests/fixtures/flutter-coverage-current.info"


class PackageRatchetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def invoke(self, *args, code=0):
        result = subprocess.run(
            [sys.executable, CLI, *args],
            cwd=self.root,
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertEqual(result.stderr, "")
        self.assertFalse((self.root / "coverage").exists())
        if "--json" in args:
            data = json.loads(result.stdout)
            self.assertIs(data["ok"], code == 0)
            if code:
                self.assertTrue(data["error"])
            self.assertNotIn(str(self.root), result.stdout)
        return result.stdout

    def compare(self, *options, base=BASE, head=HEAD, code=0):
        return self.invoke("--baseline-lcov", base, "--lcov", head, *options, code=code)

    def trace(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_aggregate_gain_cannot_mask_package_loss(self):
        result = json.loads(self.compare("--json", code=1))
        self.assertEqual(result["line_percent"], 75)
        self.assertEqual(result["max_drop_pp"], 0)
        rows = result["packages"]
        self.assertEqual(
            [r["package"] for r in rows],
            ["lib", "lib/core", "packages/core", "packages/new"],
        )
        self.assertEqual([r["delta_pp"] for r in rows], [100, -25, 50, None])
        self.assertEqual([r["passed"] for r in rows], [True, False, True, True])
        self.assertEqual(rows[1]["status"], "regressed")
        self.assertEqual(
            rows[1]["baseline"],
            {"lines_found": 4, "lines_hit": 4, "line_percent": 100},
        )
        self.assertEqual(
            rows[1]["current"],
            {"lines_found": 4, "lines_hit": 3, "line_percent": 75},
        )
        self.assertEqual(rows[-1]["status"], "new")
        self.assertIsNone(rows[-1]["baseline"])
        self.assertEqual(rows[-1]["current"]["line_percent"], 0)

    def test_missing_package_fails_even_at_maximum_allowance(self):
        result = json.loads(
            self.compare("--json", "--max-drop-pp=100", base=HEAD, head=BASE, code=1)
        )
        missing = [row for row in result["packages"] if not row["passed"]]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["package"], "packages/new")
        self.assertEqual(missing[0]["status"], "missing")
        self.assertIsNone(missing[0]["current"])
        self.assertIsNone(missing[0]["delta_pp"])

    def test_exact_allowance_and_independent_aggregate_minimum(self):
        result = json.loads(self.compare("--json", "--max-drop-pp", "25"))
        self.assertTrue(all(r["passed"] for r in result["packages"]))
        self.compare("--json", "--max-drop-pp=24.999999", code=1)
        failed = json.loads(
            self.compare("--json", "--max-drop-pp=25", "--min-line-percent=76", code=1)
        )
        self.assertFalse(failed["thresholds"]["line_percent"]["passed"])
        self.assertTrue(all(r["passed"] for r in failed["packages"]))

    def test_neither_display_rate_nor_rounded_delta_controls_verdict(self):
        def trace(name, hits, found):
            counters = "".join(
                f"DA:{i},{int(i <= hits)}\n" for i in range(1, found + 1)
            )
            return self.trace(name, f"SF:lib/a.dart\n{counters}end_of_record\n")

        # The exact drop is 100/39999 pp, just above 0.002500 pp.
        pair = {"base": trace("base", 100, 201), "head": trace("head", 99, 199)}
        result = json.loads(
            self.compare("--json", "--max-drop-pp=0.002500", **pair, code=1)
        )
        row = result["packages"][0]
        self.assertEqual(
            row["baseline"]["line_percent"], row["current"]["line_percent"]
        )
        self.assertAlmostEqual(row["delta_pp"], -100 / 39999, places=12)
        self.compare("--json", "--max-drop-pp=0.002501", **pair)

        tiny_drop = self.compare(
            base=trace("base", 14999, 15000),
            head=trace("head", 14998, 14999),
            code=1,
        )
        self.assertIn("| -4.44474e-07 | regressed |", tiny_drop)

    def test_shuffled_records_and_local_absolute_paths_are_equivalent(self):
        records = HEAD.read_text().split("end_of_record\n")
        shuffled = "".join(f"{r}end_of_record\n" for r in reversed(records) if r)
        path = self.trace("shuffled", shuffled.replace("SF:", f"SF:{self.root}/"))
        for args in (("--json",), ("--markdown",)):
            with self.subTest(args=args):
                self.assertEqual(
                    self.compare(*args, code=1), self.compare(*args, head=path, code=1)
                )
        same = json.loads(self.compare("--json", base=HEAD, head=path))
        self.assertTrue(all(row["delta_pp"] == 0 for row in same["packages"]))

    def test_markdown_shows_gate_result_and_signed_percentage_points(self):
        table = self.compare(code=1)
        self.assertIn("FAIL", table)
        self.assertIn("| `lib/core` | 100.00% | 75.00% | -25.00 | regressed |", table)
        self.assertIn("| `packages/core` | 50.00% | 100.00% | +50.00 | passed |", table)
        self.assertIn("| `packages/new` | — | 0.00% | — | new |", table)
        self.assertIn("PASS", self.compare("--markdown", "--max-drop-pp=25"))

    def test_empty_or_invalid_reports_fail_closed_on_either_side(self):
        for text in (
            "",
            "SF:lib/a.dart\nLF:0\nLH:0\nend_of_record\n",
            "SF:lib/a.dart\nDA:1,1\nLH:0\nend_of_record\n",
            "SF:packages/x/test/a.dart\nDA:1,1\nend_of_record\n",
            "SF:packages/x/lib/../bad.dart\nDA:1,1\nend_of_record\n",
        ):
            with self.subTest(text=text):
                path = self.trace("bad", text)
                self.compare("--json", base=path, code=1)
                self.compare("--json", head=path, code=1)
        self.compare("--json", base=self.root / "absent", code=1)

    def test_single_trace_attributes_package_sources_and_rejects_escapes(self):
        result = json.loads(self.invoke("--json", "--lcov", HEAD))
        self.assertIn("packages/new/lib/a.dart", result["per_file"])
        self.assertIn("packages/core/lib/src/store.dart", result["per_file"])
        self.assertIn("new", result["per_package"])
        escaped = self.trace("outside", "SF:/outside/lib/file.dart\nDA:1,1\nend_of_record\n")
        refused = json.loads(self.invoke("--json", "--lcov", escaped, code=1))
        self.assertIn("escaped", refused["error"])
        self.assertNotIn("per_file", refused)

    def test_invalid_arguments_never_start_a_run(self):
        for args in (
            ("--baseline-lcov", BASE),
            ("--max-drop-pp=1",),
            ("--markdown",),
            ("--lcov", HEAD, "--max-drop-pp=0"),
        ):
            with self.subTest(args=args):
                self.invoke("--json", *args, code=2)
        for value in ("-1", "101", "nan", "0.0000001"):
            with self.subTest(value=value):
                self.compare("--json", f"--max-drop-pp={value}", code=2)
        self.compare("--json", "--baseline-lcov", HEAD, code=2)
