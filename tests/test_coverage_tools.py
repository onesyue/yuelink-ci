"""Offline CLI tests for the standalone coverage builder check."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[1] / "scripts/coverage_tools.py"
BUILDER = "a" * 40


class CoverageToolsTests(unittest.TestCase):
    def setUp(self):
        # The workflow extracts just this file from the builder commit.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.script = Path(temp.name) / CHECKER.name
        self.script.write_bytes(CHECKER.read_bytes())

    def run_check(self, *args, code):
        result = subprocess.run(
            [sys.executable, str(self.script), *args],
            cwd=self.script.parent, text=True, capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-value", result.stdout)
        return result.stdout

    def test_standalone_check_preserves_text_and_redacts_json(self):
        for actual, builder, code in (
            (BUILDER, BUILDER, 0), ("b" * 40, BUILDER, 1),
            ("", "", 1), ("private-value", "private-value", 1),
        ):
            with self.subTest(actual=actual):
                text = self.run_check(actual, builder, code=code)
                if code:
                    self.assertEqual(text, "NOT-READY coverage_sha coverage tools differ from the exact builder\n")
                else:
                    self.assertEqual(text, f"READY coverage_sha coverage tools match builder {BUILDER}\n")
                data = json.loads(self.run_check("--json", actual, builder, code=code))
                self.assertEqual(data, {"check": "coverage_sha", "ok": code == 0, "exit_code": code})

    def test_json_usage_error_omits_arguments(self):
        data = json.loads(self.run_check("--json", "private-value", code=2))
        self.assertEqual(data["exit_code"], 2)
