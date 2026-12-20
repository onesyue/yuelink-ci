"""Synthetic candidates and policy revisions against the reviewed previous root."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.constants import MAX_UPDATE_MANIFEST_BYTES

ROOT = Path(__file__).resolve().parents[1]
ATTACH = ROOT / "scripts/attach-client-support-policy.py"
PREVIOUS = ROOT / "tests/fixtures/update-manifest-v1.json"


class SupportPolicyIdempotencyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        self.candidate = path / "candidate.json"
        self.source = path / "policy.json"
        self.previous = path / "previous.json"
        self.output = path / "output.json"
        self.previous.write_bytes(PREVIOUS.read_bytes())
        self.policy = json.loads(self.previous.read_bytes())["compatibility"]
        del self.policy["policySourceSha256"]
        self.policy["policyRevision"] += 1
        self.source.write_bytes(json.dumps(self.policy, indent=2).encode())
        self.value = {
            "version": "99.0.0",
            "schemaVersion": 1,
            "channel": "stable",
            "publishedAt": "2099-01-01T00:00:00Z",
            "notes": "更新说明",
        }
        self.candidate.write_bytes(json.dumps(self.value).encode())

    def run_attach(self, *, reject=False):
        original = self.candidate.read_bytes()
        before = self.output.read_bytes() if self.output.is_file() else None
        result = subprocess.run(
            [
                sys.executable,
                ATTACH,
                "--candidate",
                self.candidate,
                "--policy",
                self.source,
                "--previous-manifest",
                self.previous,
                "--output",
                self.output,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(self.candidate.read_bytes(), original)
        if reject:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
            if before is None:
                self.assertFalse(self.output.exists())
            else:
                self.assertEqual(self.output.read_bytes(), before)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_repeating_the_command_or_reattaching_preserves_exact_output(self):
        self.run_attach()
        raw = self.output.read_bytes()
        stat = self.output.stat()
        self.run_attach()
        self.candidate.write_bytes(raw)
        self.run_attach()
        self.assertEqual(self.output.read_bytes(), raw)
        self.assertEqual(self.output.stat().st_ino, stat.st_ino)
        self.assertEqual(self.output.stat().st_mtime_ns, stat.st_mtime_ns)

    def test_sorted_utf8_output_is_independent_of_candidate_key_order(self):
        self.run_attach()
        raw = self.output.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        self.assertIn("更新说明".encode(), raw)
        attached = json.loads(raw)
        self.assertEqual(list(attached), sorted(attached))
        policy = attached["compatibility"]
        self.assertEqual(list(policy), sorted(policy))
        self.assertEqual(
            policy["policySourceSha256"], hashlib.sha256(self.source.read_bytes()).hexdigest()
        )
        self.output.unlink()
        self.candidate.write_bytes(json.dumps(dict(reversed(self.value.items())), indent=4).encode())
        self.run_attach()
        self.assertEqual(self.output.read_bytes(), raw)

    def test_no_op_still_checks_the_previous_signature_and_source_bytes(self):
        self.run_attach()
        self.candidate.write_bytes(self.output.read_bytes())
        source = self.source.read_bytes()
        self.source.write_bytes(source + b"\n")
        self.run_attach(reject=True)
        self.source.write_bytes(source)
        old = json.loads(self.previous.read_bytes())
        old["notes"] = "changed"
        self.previous.write_bytes(json.dumps(old).encode())
        self.run_attach(reject=True)

    def test_equal_python_values_with_different_json_types_are_conflicts(self):
        self.run_attach()
        attached = json.loads(self.output.read_bytes())
        self.output.unlink()
        attached["compatibility"]["schemaVersion"] = True
        self.candidate.write_bytes(json.dumps(attached).encode())
        self.run_attach(reject=True)

    def test_invalid_candidate_never_creates_partial_output(self):
        for fields in (
            {"version": None},
            {"version": "01.0.0"},
            {"channel": "beta"},
            {"schemaVersion": True},
            {"schemaVersion": 2},
            {"publishedAt": "bad"},
            {"notes": "\ud800"},
            {"notes": float("nan")},
            {"notes": float("inf")},
        ):
            with self.subTest(fields=fields):
                self.candidate.write_bytes(json.dumps({**self.value, **fields}).encode())
                self.run_attach(reject=True)
        for key in ("version", "publishedAt"):
            self.candidate.write_bytes(
                json.dumps({k: v for k, v in self.value.items() if k != key}).encode()
            )
            self.run_attach(reject=True)

    def test_rejects_invalid_policy_shape_and_types(self):
        for fields in (
            {"policySourceSha256": "0" * 64},
            {"extra": 1},
            {"releases": {}},
            {"policyRevision": True},
            {"schemaVersion": 1.0},
            {"enforcement": "block"},
        ):
            with self.subTest(fields=fields):
                self.source.write_bytes(json.dumps({**self.policy, **fields}).encode())
                self.run_attach(reject=True)

    def test_policy_must_fit_before_creating_output(self):
        self.value["notes"] = "x" * (MAX_UPDATE_MANIFEST_BYTES - 300)
        self.candidate.write_bytes(json.dumps(self.value).encode())
        self.assertLess(self.candidate.stat().st_size, MAX_UPDATE_MANIFEST_BYTES)
        self.run_attach(reject=True)

    def test_symlink_is_never_an_idempotent_output(self):
        self.run_attach()
        saved = self.output.with_suffix(".saved")
        self.output.rename(saved)
        self.output.symlink_to(saved)
        self.run_attach(reject=True)
        self.assertTrue(self.output.is_symlink())
