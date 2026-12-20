"""Exercise the rollout CLI with a synthetic, unsigned candidate."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.release_drift import MAX_MANIFEST_BYTES

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/apply-update-rollout.py"
ASSET = {"url": "https://example.invalid/update.ipa", "sha256": "a" * 64}
SALT = "private-marker"


class RolloutPreviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "private-marker.json"
        self.policy = self.path.with_name("force.json")
        self.manifest = {
            "schemaVersion": 1,
            "version": "1.2.3",
            "channel": "stable",
            "platforms": {"ios": ASSET},
            "notes": "测试",
        }
        self.path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def stdout(self, *args, code=0):
        before = self.path.read_bytes()
        stat = self.path.stat()
        result = subprocess.run(
            [sys.executable, SCRIPT, "--manifest", self.path, "--force-policy", self.policy, *args],
            env={k: v for k, v in os.environ.items() if not k.startswith("YUELINK_UPDATE_")},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual((result.returncode, result.stderr), (code, ""))
        self.assertNotIn(SALT, result.stdout)
        if code or "--dry-run" in args:
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(self.path.stat().st_ino, stat.st_ino)
            self.assertEqual(self.path.stat().st_mtime_ns, stat.st_mtime_ns)
        return result.stdout

    def run_cli(self, *args, code=0) -> dict:
        report = json.loads(self.stdout(*args, code=code))
        self.assertEqual(report["exit_code"], code)
        self.assertEqual(report["ok"], code == 0)
        self.assertEqual(report["dry_run"], "--dry-run" in args)
        if code or "--dry-run" in args:
            self.assertFalse(report["changed"])
        return report

    def test_preview_and_apply_agree_at_both_bounds(self):
        for percent in (0, 100):
            with self.subTest(percent=percent):
                args = ("--json", "--salt", SALT, "--percent", str(percent), "--force-platforms", "ios")
                preview = self.run_cli(*args, "--dry-run")
                self.assertTrue(preview["would_change"])
                self.assertEqual(preview["channel"], "stable")
                self.assertEqual(preview["percent"], percent)
                self.assertEqual(preview["force_platforms_count"], 1)
                applied = self.run_cli(*args)
                self.assertTrue(applied["changed"])
                self.assertEqual(preview, {**applied, "dry_run": True, "changed": False})
                updated = json.loads(self.path.read_bytes())
                self.assertEqual(updated["rollout"], {"salt": SALT, "percent": percent})
                self.assertEqual(updated["forcePlatforms"], ["ios"])
                self.assertEqual(updated["notes"], "测试")

    def test_unset_and_repeated_values_are_no_ops(self):
        report = self.run_cli("--dry-run", "--json")
        self.assertFalse(report["would_change"])
        self.assertEqual(report["percent"], 100)
        self.manifest.update(rollout={"salt": SALT, "percent": 17}, forcePlatforms=["ios"])
        before = json.dumps(self.manifest, indent=4).encode()
        self.path.write_bytes(before)
        args = ("--salt", SALT, "--percent", "17", "--force-platforms", "ios", "--json")
        self.assertFalse(self.run_cli(*args, "--dry-run")["would_change"])
        self.assertFalse(self.run_cli(*args)["changed"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_force_policy_preview_is_version_bound(self):
        policy = {"version": "1.2.4", "force": "hard", "forceReason": "security"}
        self.policy.write_bytes(json.dumps(policy).encode())
        self.assertFalse(self.run_cli("--dry-run", "--json")["would_change"])
        self.policy.write_bytes(json.dumps(dict(policy, version="1.2.3")).encode())
        preview = self.run_cli("--dry-run", "--json")
        self.assertTrue(preview["would_change"])
        self.assertTrue(preview["force_policy_matched"])
        self.assertFalse(preview["force_policy_applied"])
        self.assertTrue(self.run_cli("--json")["force_policy_applied"])

    def test_plain_preview_never_writes(self):
        summary = self.stdout("--dry-run", "--salt", SALT, "--percent", "42")
        self.assertIn("42", summary)

    def test_rejects_noncanonical_percentages_and_invalid_extensions(self):
        for percent in ("-1", "101", "01", "25.0", "+1", "1e1", "１", ""):
            with self.subTest(percent=percent):
                report = self.run_cli(
                    "--json", "--dry-run", "--salt", SALT, "--percent", percent, code=1
                )
                self.assertEqual(report["issues"], ["invalid_rollout"])
        report = self.run_cli("--dry-run", "--json", "--force-platforms", "missing", code=1)
        self.assertEqual(report["issues"], ["invalid_rollout"])
        self.policy.write_bytes(b'{"private-marker": true}')
        self.assertEqual(
            self.run_cli("--dry-run", "--json", code=1)["issues"], ["invalid_force_policy"]
        )

    def test_rejects_malformed_or_signed_candidates_even_when_replacing_rollout(self):
        for fields in (
            {"sig": None},
            {"sig": SALT},
            {"channel": "beta"},
            {"channel": " stable"},
            {"channel": 1},
            {"channel": None},
            {"schemaVersion": True},
            {"schemaVersion": 1.0},
            {"schemaVersion": 2},
            {"platforms": {"": ASSET}},
            {"platforms": {"ios": []}},
            {"platforms": {"ios": {**ASSET, "url": "not a URL"}}},
            {"rollout": {"percent": True, "salt": SALT}},
            {"rollout": {"percent": 101, "salt": SALT}},
        ):
            with self.subTest(fields=fields):
                self.path.write_bytes(json.dumps({**self.manifest, **fields}).encode())
                report = self.run_cli("--json", "--salt", SALT, "--percent", "5", code=1)
                self.assertEqual(report["issues"], ["invalid_manifest"])
        for key in ("channel", "schemaVersion"):
            self.path.write_bytes(
                json.dumps({k: v for k, v in self.manifest.items() if k != key}).encode()
            )
            self.assertEqual(
                self.run_cli("--dry-run", "--json", code=1)["issues"], ["invalid_manifest"]
            )

    def test_custom_verifier_cannot_expose_unchecked_percent_or_write_before_summary(self):
        verifier = self.path.with_name("verifier.py")
        verifier.write_text("def _validate_rollout_extension(manifest): pass\n", encoding="utf-8")
        for rollout in (None, {"salt": "test", "percent": SALT}):
            self.path.write_bytes(json.dumps(dict(self.manifest, rollout=rollout)).encode())
            self.run_cli("--json", "--force-platforms", "ios", "--verifier", verifier, code=1)

    def test_preview_enforces_the_encoded_output_limit(self):
        self.manifest["notes"] = ""
        room = MAX_MANIFEST_BYTES - len(json.dumps(self.manifest, separators=(",", ":")))
        self.manifest["notes"] = "x" * room
        self.path.write_bytes(json.dumps(self.manifest, separators=(",", ":")).encode())
        self.assertFalse(self.run_cli("--json", "--dry-run")["would_change"])
        for mode in (("--dry-run",), ()):
            report = self.run_cli("--json", "--salt", SALT, "--percent", "1", *mode, code=1)
            self.assertEqual(report["issues"], ["invalid_rollout"])
