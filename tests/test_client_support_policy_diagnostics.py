"""Exercise the offline policy CLI independently of the shared signed fixtures."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "scripts/lib/client_support_policy.py"
GOLDEN = ROOT / "tests/fixtures/client-support-policy-golden.json"


class PolicyDiagnosticTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "private-fixture.json"

    def diagnostic(self, *args, expected=1):
        result = subprocess.run(
            [sys.executable, POLICY, "--json", self.path, *args],
            cwd=self.path.parent,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(
            result.stdout, json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
        )
        self.assertIs(report["ok"], expected == 0)
        return report

    def test_unreadable_policy_does_not_expose_paths(self):
        error = "compatibility: cannot read policy input"
        self.assertEqual(self.diagnostic()["error"], error)
        self.path.mkdir()
        self.assertEqual(self.diagnostic()["error"], error)

    def test_invalid_policy_json(self):
        for raw in (
            b"\xffprivate-fixture",
            b'{"private-fixture":',
            # Unclosed even on interpreters that can decode very deep arrays.
            b"[" * 30000,
            GOLDEN.read_bytes().replace(
                b'"policyRevision": 1', b'"policyRevision": 2, "policyRevision": 1'
            ),
        ):
            with self.subTest(raw=raw[:40]):
                self.path.write_bytes(raw)
                self.assertEqual(
                    self.diagnostic(), {"ok": False, "error": "compatibility: invalid policy JSON"}
                )

    def test_invalid_policy_root_retains_schema_diagnostic(self):
        self.path.write_bytes(b"[]")
        self.assertEqual(self.diagnostic()["error"], "compatibility: policy shape is not exact")

    def test_bad_evidence_url_does_not_echo_input(self):
        document = json.loads(GOLDEN.read_bytes())
        document["compatibility"]["releases"][0]["evidence"]["url"] = "https://[private-fixture]/"
        self.path.write_text(json.dumps(document))
        self.assertEqual(self.diagnostic()["error"], "compatibility: invalid public evidence URL")

    def test_stable_floor_remains_syntax_only(self):
        self.path.write_bytes(GOLDEN.read_bytes())
        for floor in ("0.0.0", "1.2.3", "1.10.0", "1000.0.0"):
            with self.subTest(floor=floor):
                self.assertEqual(self.diagnostic("--floor", floor, expected=0)["floor"], floor)
