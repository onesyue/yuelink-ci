"""Offline CLI contracts for unsigned candidates and the signed contract floor."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROLLOUT = ROOT / "scripts/apply-update-rollout.py"
ATTACH = ROOT / "scripts/attach-client-support-policy.py"
BASELINE = ROOT / "scripts/contract-baseline.py"
REVIEWED = ROOT / "tests/fixtures/update-manifest-v1.json"
POLICY = ROOT / "policy/client-support-policy.json"


class OfflineDiagnostics(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.candidate = self.directory / "candidate.json"
        self.candidate.write_text(
            json.dumps(
                {
                    "version": "99.0.0",
                    "publishedAt": "2099-01-01T00:00:00Z",
                    "platforms": {"ios": {}},
                }
            )
        )
        self.force = self.directory / "force.json"
        self.rollout = (ROLLOUT, "--manifest", self.candidate, "--force-policy", self.force)
        self.policy = self.directory / "policy.json"
        self.policy.write_bytes(POLICY.read_bytes())
        self.previous = self.directory / "previous.json"
        self.previous.write_bytes(REVIEWED.read_bytes())
        self.attach = (
            ATTACH,
            "--candidate",
            self.candidate,
            "--policy",
            self.policy,
            "--previous-manifest",
            self.previous,
        )

    def cli(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("YUELINK_UPDATE_")}
        return subprocess.run(
            [sys.executable, *args],
            cwd=self.directory,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def diagnose(self, *args, failed=None):
        before = {p: p.read_bytes() for p in self.directory.iterdir()}
        result = self.cli(*args, "--json")
        self.assertEqual(result.returncode, 1 if failed else 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(before, {p: p.read_bytes() for p in self.directory.iterdir()})
        report = json.loads(result.stdout)
        self.assertIs(report["dry_run"], True)
        self.assertIs(report["ok"], failed is None)
        if failed:
            self.assertEqual(report["checks"][failed], "failed")
            self.assertTrue(report["error"])
            self.assertTrue(report["hints"][0])
        else:
            self.assertEqual(report["hints"], [])
        return report

    def test_effective_rollout_and_force_policy(self):
        default = self.diagnose(*self.rollout)
        self.assertEqual(default["percent"], 100)
        self.assertFalse(default["would_write"])
        for version, status in (("99.0.0", "applied"), ("99.0.1", "version_mismatch")):
            self.force.write_text(
                json.dumps(
                    {
                        "version": version,
                        "force": "hard",
                        "forceReason": "security",
                    }
                )
            )
            for percent in (0, 100):
                with self.subTest(version=version, percent=percent):
                    report = self.diagnose(
                        *self.rollout,
                        "--salt",
                        "private-token",
                        "--percent",
                        str(percent),
                        "--force-platforms",
                        "ios",
                    )
                    self.assertEqual(report["checks"]["force_policy"], status)
                    self.assertEqual(report["force"], "hard" if status == "applied" else None)
                    self.assertEqual(report["percent"], percent)
                    self.assertEqual(report["forcePlatforms"], ["ios"])
                    self.assertTrue(report["would_write"])
                    self.assertNotIn("private-token", json.dumps(report))

    def test_bad_percentages_never_write(self):
        for percent in ("-1", "101", "+1", "00", "1.0", "1e1", "１２", "NaN", ""):
            with self.subTest(percent=percent):
                report = self.diagnose(
                    *self.rollout, "--salt", "private-token", "--percent", percent, failed="rollout"
                )
                self.assertNotIn("private-token", json.dumps(report))
        for percent in ("true", "null", "0.5", '"25"', "-1", "101"):
            with self.subTest(embedded=percent):
                self.candidate.write_text('{"rollout":{"salt":"abc","percent":' + percent + "}}")
                self.diagnose(*self.rollout, failed="extension")
        self.candidate.write_text('{"rollout":{"salt":"abc","percent":101,"percent":10}}')
        self.diagnose(*self.rollout, failed="manifest")

    def test_force_policy_rejects_ambiguous_versions_and_values(self):
        for version in (
            "01.2.3",
            "0.00.1",
            "1.2.3\n",
            "v1.2.3",
            "1.2.3-rc",
            "１.2.3",
            "9" * 5000 + ".0.0",
            None,
        ):
            with self.subTest(version=version):
                self.force.write_text(
                    json.dumps(
                        {
                            "version": version,
                            "force": "hard",
                            "forceReason": "security",
                        }
                    )
                )
                self.diagnose(*self.rollout, failed="force_policy")
        for fields in ('"force":[]', '"force":"hard","force":"soft"'):
            self.force.write_text('{"version":"1.2.3","forceReason":"security",' + fields + "}")
            self.diagnose(*self.rollout, failed="force_policy")

    def test_candidate_and_policy_versions(self):
        original = self.candidate.read_bytes()
        for version in ("99.0.00", "99.0.0+1", " 99.0.0", "9" * 5000 + ".0.0", False):
            with self.subTest(version=version):
                self.candidate.write_text(json.dumps({**json.loads(original), "version": version}))
                self.diagnose(*self.rollout, failed="manifest")
                self.diagnose(*self.attach, failed="candidate")
        self.candidate.write_bytes(original)
        source = json.loads(self.policy.read_bytes())
        source["releases"][0]["version"] = "01.2.3"
        self.policy.write_text(json.dumps(source))
        self.diagnose(*self.attach, failed="policy")

    def test_policy_dry_run_keeps_signature_and_transition_checks(self):
        output = self.directory / "out.json"
        report = self.diagnose(*self.attach, "--output", output)
        self.assertEqual(report["checks"]["transition"], "passed")
        self.assertEqual(report["policyRevision"], json.loads(POLICY.read_bytes())["policyRevision"])
        self.assertEqual(self.cli(*self.attach).returncode, 2)
        self.policy.write_bytes(POLICY.read_bytes() + b" ")
        self.diagnose(*self.attach, failed="transition")
        self.previous.write_text(json.dumps({**json.loads(REVIEWED.read_bytes()), "version": "2.0.0"}))
        self.diagnose(*self.attach, failed="previous_manifest")

    def test_baseline_default_is_still_only_the_reviewed_commit(self):
        expected = json.loads(REVIEWED.read_bytes())["sourceCommit"]
        result = self.cli(BASELINE)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, expected + "\n", ""))
        report = self.diagnose(BASELINE)
        self.assertEqual(report["baseline"], expected)
        self.assertEqual(report["checks"], {"baseline": "passed", "source": "skipped"})
        self.assertEqual(self.cli(BASELINE, "--baseline", self.previous).returncode, 2)
        self.diagnose(BASELINE, "--source", self.directory, failed="source")

    def test_malformed_or_unsigned_baselines_are_never_selected(self):
        for name, raw in (
            ("empty.json", b""),
            ("truncated.json", b'{"sourceCommit":'),
            ("list.json", b"[]"),
            ("invalid.json", b"\xff"),
            ("duplicate.json", b'{"sourceCommit":null,"sourceCommit":null}'),
            ("bad.yaml", b"sourceCommit: [unterminated"),
            ("unsigned.yml", b"sourceCommit: " + b"a" * 40),
            (
                "tampered.json",
                json.dumps({**json.loads(REVIEWED.read_bytes()), "sourceCommit": "a" * 40}).encode(),
            ),
        ):
            with self.subTest(name=name):
                path = self.directory / name
                path.write_bytes(raw)
                report = self.diagnose(BASELINE, "--baseline", path, failed="baseline")
                self.assertNotIn("baseline", report)
                self.assertIn("JSON", report["hints"][0])
