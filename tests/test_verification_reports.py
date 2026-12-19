"""CLI contracts for the four offline verification reports."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUILD = ".github/workflows/build.yml"


def run_check(script, *args):
    return subprocess.run(
        [sys.executable, f"scripts/{script}.py", *args],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )


class VerificationReportTests(unittest.TestCase):
    def report(self, script, *args, expected=0):
        result = run_check(script, *args)
        self.assertEqual(result.returncode, expected, result.stderr or result.stdout)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(report["check"], script.removeprefix("check_").replace("_", "-"))
        self.assertIs(report["ok"], expected == 0)
        for field in ("errors", "hints"):
            self.assertEqual(bool(report[field]), bool(expected))
            self.assertEqual(report[field], sorted(report[field]))
        return report

    def test_success_reports_and_default_output(self):
        icons = self.report("check_packaging_icons", "--json")["summary"]
        bot = self.report("check_bot_handle", "--json")["summary"]
        public = self.report("check_public_build", BUILD, "--json")["summary"]
        self.assertEqual(public, {"workflow": BUILD, "issues": 0})
        baseline = self.report("contract-baseline", "--json")["summary"]
        self.assertFalse(baseline["source_validated"])
        self.assertRegex(baseline["baseline"], r"^[0-9a-f]{40}$")
        for script, args, expected in (
            ("contract-baseline", [], baseline["baseline"]),
            ("check_public_build", [BUILD], "public build workflow self-check passed"),
            ("check_bot_handle", [], f"bot-handle gate: scanned {bot['scanned_files']} first-party files"),
            ("check_packaging_icons", [],
             "packaging-icons builder gate: scanned {scanned_files} files, "
             "packaging_paths={packaging_paths}, compare_wiring={compare_wiring}".format(**icons)),
        ):
            with self.subTest(script=script):
                result = run_check(script, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected + "\n")
                self.assertEqual(result.stderr, "")

    def test_bot_hits_sorted_and_actionable(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / "scripts"
            scripts.mkdir()
            for name in ("z.py", "a.py"):
                (scripts / name).write_text("t.me/yue" + "_to_bot")
            report = self.report("check_bot_handle", tmp, "--json", expected=1)
        self.assertEqual(report["summary"]["hits"], 4)
        self.assertIn("scripts/a.py: retired-url", report["errors"])
        self.assertIn("@yuetoo_bot", " ".join(report["hints"]))

    def test_missing_workflows_keep_plain_annotations_and_sorted_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.yml"
            path.touch()
            report = self.report("check_public_build", "--json", path, expected=1)
            plain = run_check("check_public_build", path)
        self.assertEqual(plain.returncode, 1)
        self.assertEqual(plain.stdout, "")
        self.assertTrue(plain.stderr.startswith("::error::missing reusable workflow plan.yml\n"))
        self.assertEqual(report["summary"]["issues"], 4)
        self.assertEqual(report["errors"], sorted(line.removeprefix("::error::") for line in plain.stderr.splitlines()))
        self.assertIn("Restore", report["hints"][0])

    def test_missing_builder_surfaces_and_invalid_source_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            icons = self.report("check_packaging_icons", "--json", "--builder-root", tmp, expected=1)
            self.assertEqual(icons["summary"]["scanned_files"], 0)
            self.assertTrue(all("BUILDER-SURFACE-MISSING" in item for item in icons["errors"]))
            self.assertIn("builder root", icons["hints"][0])
            baseline = self.report("contract-baseline", "--json", "--source", tmp, expected=1)
            self.assertFalse(baseline["summary"]["source_validated"])
            self.assertIn("ancestor", baseline["hints"][0])
            self.assertIn("rev-parse", baseline["errors"][0])
