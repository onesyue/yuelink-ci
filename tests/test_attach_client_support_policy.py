"""Exercise the offline builder CLI with the reviewed policy and signed fixtures."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ATTACH = ROOT / "scripts/attach-client-support-policy.py"
SOURCE = ROOT / "policy/client-support-policy.json"
REVIEWED = ROOT / "tests/fixtures/update-manifest-v1.json"
OLDER = ROOT / "tests/fixtures/update-manifest-v1.3.173.json"


class AttachClientSupportPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.candidate = directory / "candidate.json"
        self.source = directory / "policy.json"
        self.previous = directory / "previous.json"
        self.output = directory / "attached.json"
        self.previous.write_bytes(REVIEWED.read_bytes())
        self.source.write_bytes(SOURCE.read_bytes())
        self.candidate_value = {
            "version": "99.0.0",
            "publishedAt": "2099-01-01T00:00:00Z",
        }
        self.candidate.write_text(json.dumps(self.candidate_value), encoding="utf-8")

    def run_attach(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(ATTACH),
                "--candidate",
                str(self.candidate),
                "--policy",
                str(self.source),
                "--previous-manifest",
                str(self.previous),
                "--output",
                str(self.output),
                *args,
            ],
            cwd=self.output.parent,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def assert_rejected(self, reason: str) -> None:
        completed = self.run_attach()
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn(reason, completed.stderr)
        self.assertFalse(self.output.exists())

    def test_attaches_exact_policy_bytes_without_mutating_inputs(self) -> None:
        inputs = [self.candidate, self.source, self.previous]
        original = [path.read_bytes() for path in inputs]
        completed = self.run_attach()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((completed.stdout, completed.stderr), ("", ""))
        self.assertEqual(
            json.loads(self.output.read_bytes()),
            {
                **self.candidate_value,
                "compatibility": {
                    **json.loads(original[1]),
                    "policySourceSha256": hashlib.sha256(original[1]).hexdigest(),
                },
            },
        )
        for path, before in zip(inputs, original, strict=True):
            self.assertTrue(path.read_bytes() == before, f"{path.name} changed")

    def diagnostic(self, code: int, *args: str) -> dict:
        run = self.run_attach("--json", *args)
        self.assertEqual(run.returncode, code, run.stderr)
        self.assertEqual(run.stderr, "")
        self.assertNotIn(str(self.output.parent), run.stdout)
        result = json.loads(run.stdout)
        self.assertIs(result["ok"], code == 0)
        self.assertEqual(bool(result["issues"]), code != 0)
        return result

    def test_json_reports_attachment_and_never_overwrites(self) -> None:
        result = self.diagnostic(0)
        raw = self.output.read_bytes()
        attached = json.loads(raw)
        self.assertEqual(result["version"], self.candidate_value["version"])
        self.assertEqual(result["policy_revision"], attached["compatibility"]["policyRevision"])
        self.assertEqual(result["release_count"], len(attached["compatibility"]["releases"]))
        self.assertEqual(self.diagnostic(1)["issues"], ["output_unavailable"])
        self.assertEqual(self.output.read_bytes(), raw)

    def test_json_rejects_invalid_or_older_candidates(self) -> None:
        for candidate in (
            {}, {"version": "1.2.3"}, {"publishedAt": self.candidate_value["publishedAt"]},
            {**self.candidate_value, "version": "099.0.0"},
            {**self.candidate_value, "version": "0.0.1"},
            {**self.candidate_value, "version": None},
            {**self.candidate_value, "publishedAt": "bad"},
            {**self.candidate_value, "notes": "\ud800"},
        ):
            with self.subTest(candidate=candidate):
                self.candidate.write_text(json.dumps(candidate))
                self.diagnostic(1)
                self.assertFalse(self.output.exists())

    def test_json_corruption_and_missing_files_do_not_create_output(self) -> None:
        for path in (self.candidate, self.source, self.previous):
            with self.subTest(name=path.name):
                original = path.read_bytes()
                path.write_bytes(b"{")
                self.diagnostic(1)
                path.unlink()
                self.diagnostic(1)
                self.assertFalse(self.output.exists())
                path.write_bytes(original)

    def test_json_usage_error(self) -> None:
        run = subprocess.run([sys.executable, str(ATTACH), "--json"], capture_output=True, check=False)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stderr, b"")
        self.assertEqual(json.loads(run.stdout)["issues"], ["invalid_arguments"])

    def test_json_incomplete_verifier_rejected_without_traceback(self) -> None:
        broken = self.output.parent / "broken.py"
        broken.write_text(
            "MINIMUM_MANIFEST = None\n"
            "def _verify_signed_manifest(raw): return {}\n"
            "def _enforce_minimum(current, floor): pass\n"
        )
        for verifier in (ROOT / "scripts/constants.py", broken):
            result = self.diagnostic(1, "--verifier", str(verifier))
            self.assertEqual(result["issues"], ["verifier_unavailable"])
            self.assertFalse(self.output.exists())

    def test_legacy_verifier_does_not_replace_local_transition_check(self) -> None:
        legacy = self.output.parent / "legacy.py"
        legacy.write_text(
            "import json\nfrom pathlib import Path\n"
            "MINIMUM_MANIFEST = Path(__file__).with_name('previous.json')\n"
            "_verify_signed_manifest = json.loads\n"
            "def _enforce_minimum(current, floor):\n"
            "    if current['publishedAt'] < floor['publishedAt']:\n"
            "        raise ValueError('publication decreased')\n"
        )
        self.source.write_bytes(self.source.read_bytes() + b"\n")
        run = self.run_attach("--verifier", str(legacy))
        self.assertEqual(run.returncode, 1)
        self.assertIn("same policyRevision changed", run.stderr)
        self.assertFalse(self.output.exists())

    def test_rejects_signed_or_already_attached_candidate(self) -> None:
        for existing_field in ({"sig": "test-signature"}, {"compatibility": {}}):
            with self.subTest(field=next(iter(existing_field))):
                self.candidate.write_text(
                    json.dumps({**self.candidate_value, **existing_field}),
                    encoding="utf-8",
                )
                self.assert_rejected("only an unsigned candidate without compatibility")

    def test_rejects_duplicate_keys_in_candidate_and_policy(self) -> None:
        original_candidate = self.candidate.read_bytes()
        self.candidate.write_bytes(b'{"publishedAt": null, "publishedAt": null}')
        self.assert_rejected("duplicate JSON key: publishedAt")

        self.candidate.write_bytes(original_candidate)
        self.source.write_bytes(b'{"policyRevision": 1, "policyRevision": 2}')
        self.assert_rejected("duplicate JSON key: policyRevision")

    def test_rejects_tampered_previous_manifest(self) -> None:
        previous = json.loads(self.previous.read_bytes())
        previous["notes"] += " Synthetic edit after signing."
        self.previous.write_text(json.dumps(previous), encoding="utf-8")
        self.assert_rejected("manifest signature is invalid")

    def test_rejects_signed_previous_manifest_below_reviewed_floor(self) -> None:
        prior = OLDER.read_bytes()
        self.previous.write_bytes(prior)
        # Some older authentic roots predate compatibility entirely.
        reason = (
            "manifest version is below the reviewed minimum"
            if "compatibility" in json.loads(prior)
            else "cannot silently remove existing policy"
        )
        self.assert_rejected(reason)

    def test_rejects_changed_policy_bytes_at_same_revision(self) -> None:
        previous_policy = json.loads(self.previous.read_bytes())["compatibility"]
        previous_digest = previous_policy.pop("policySourceSha256")
        reencoded = json.dumps(previous_policy).encode()
        if hashlib.sha256(reencoded).hexdigest() == previous_digest:
            reencoded += b" "
        self.source.write_bytes(reencoded)
        self.assert_rejected("same policyRevision changed")

    def test_existing_output_is_preserved(self) -> None:
        existing = b"synthetic existing output\n"
        self.output.write_bytes(existing)
        completed = self.run_attach()
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("FileExistsError", completed.stderr)
        self.assertEqual(self.output.read_bytes(), existing)
