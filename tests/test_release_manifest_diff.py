"""Exercise offline manifest comparisons with the publisher's real asset layout."""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import release_manifest_diff as diff

FIXTURES = Path(__file__).parent / "fixtures"
BASELINE = FIXTURES / "update-manifest-v1.3.210.json"
CANDIDATE = FIXTURES / "update-manifest-v1.3.211.json"


def manifest(version: str) -> dict:
    data = json.loads(BASELINE.read_bytes())
    for asset in data["platforms"].values():
        asset["url"] = asset["url"].replace(data["version"], version)
    data["version"] = version
    return data


class ReleaseManifestDiffTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.before = directory / "before.json"
        self.after = directory / "after.json"

    def summary(self, *args, code=1):
        with (
            patch.object(sys, "argv", ["diff", *map(str, args), "--json"]),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(diff.main(), code)
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn("private-marker", output.getvalue())
        result = json.loads(output.getvalue())
        self.assertEqual(result["check"], "release_manifest_diff")
        self.assertEqual((result["ok"], result["exit_code"]), (code == 0, code))
        return result

    def compare(self, before, after, code=1):
        self.before.write_text(json.dumps(before))
        self.after.write_text(json.dumps(after))
        return self.summary(self.before, self.after, code=code)

    def test_cli_accepts_archived_roots_and_prints_human_summary(self):
        for flags in ([], ["--json"]):
            with self.subTest(flags=flags):
                run = subprocess.run(
                    [sys.executable, diff.__file__, *flags, BASELINE, CANDIDATE],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stderr, "")
                if flags:
                    report = json.loads(run.stdout)
                    self.assertEqual(report["issues"], [])
                    self.assertEqual(report["baseline_version"], "1.3.210")
                    self.assertEqual(report["candidate_version"], "1.3.211")
                else:
                    self.assertIn("1.3.210 -> 1.3.211", run.stdout)
                    self.assertIn("changed", run.stdout)

    def test_cli_failure_identifies_regression_without_printing_input_values(self):
        candidate = json.loads(BASELINE.read_bytes())
        candidate["platforms"]["ios"]["url"] = "private-marker"
        del candidate["platforms"]["ios"]["sha256"]
        self.after.write_text(json.dumps(candidate))
        run = subprocess.run(
            [sys.executable, diff.__file__, CANDIDATE, self.after],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("version_regression", run.stderr)
        self.assertIn("candidate.ios.missing_sha256", run.stderr)
        self.assertNotIn("private-marker", run.stdout + run.stderr)

    def test_numeric_advance_diffs_payloads_without_counting_url_churn(self):
        before, after = manifest("1.9.99"), manifest("1.10.0")
        after.pop("sig")
        after.pop("promotionEvidence")
        after["platforms"]["ios"]["sha256"] = "a" * 64
        result = self.compare(before, after, code=0)
        self.assertEqual(result["changed"], ["ios"])
        self.assertEqual(
            result["unchanged"], sorted(set(before["platforms"]) - {"ios"})
        )
        self.assertEqual(result["added"], [])
        self.assertEqual(result["removed"], [])
        after["platforms"] = dict(reversed(after["platforms"].items()))
        self.assertEqual(self.compare(before, after, code=0), result)

    def test_equal_or_decreasing_version_fails(self):
        for version, issue in (
            ("2.0.0", "version_unchanged"),
            ("1.99.9", "version_regression"),
        ):
            with self.subTest(version=version):
                self.assertEqual(
                    self.compare(manifest("2.0.0"), manifest(version))["issues"],
                    [issue],
                )

    def test_both_versions_must_be_canonical(self):
        before = manifest("1.0.0")
        del before["version"]
        for value in (
            True,
            None,
            "v1.2.3",
            "1.2",
            "1.02.3",
            "1.2.3+4",
            "1.2.3\n",
            "private-marker",
        ):
            with self.subTest(value=value):
                result = self.compare(before, dict(manifest("1.2.3"), version=value))
                self.assertEqual(
                    result["issues"],
                    ["baseline.invalid_version", "candidate.invalid_version"],
                )
                self.assertIsNone(result["candidate_version"])

    def test_matrix_uses_reviewed_targets_even_when_count_or_both_inputs_match(self):
        before, after = manifest("1.0.0"), manifest("1.0.1")
        del before["platforms"]["ios"]
        del after["platforms"]["ios"]
        result = self.compare(before, after)
        self.assertEqual(
            result["issues"],
            ["baseline.ios.missing_asset", "candidate.ios.missing_asset"],
        )
        after = manifest("1.0.1")
        after["platforms"]["private-marker"] = after["platforms"].pop("android-x86_64")
        result = self.compare(before, after)
        self.assertEqual(result["added"], ["ios"])
        self.assertEqual(result["removed"], ["android-x86_64"])
        self.assertIn("candidate.unexpected_platforms", result["issues"])
        self.assertIn("candidate.android-x86_64.missing_asset", result["issues"])

    def test_missing_and_malformed_digests_do_not_count_as_payload_changes(self):
        before, after = manifest("1.0.0"), manifest("1.0.1")
        del before["platforms"]["ios"]["sha256"]
        for digest in (
            None,
            True,
            {},
            "",
            "a" * 63,
            "A" * 64,
            "a" * 64 + "\n",
            "g" * 64,
        ):
            with self.subTest(digest=digest):
                after["platforms"]["macos-universal"]["sha256"] = digest
                result = self.compare(before, after)
                self.assertEqual(
                    result["issues"],
                    [
                        "baseline.ios.missing_sha256",
                        "candidate.macos-universal.invalid_sha256",
                    ],
                )
                self.assertEqual(result["changed"], [])
                self.assertNotIn("ios", result["unchanged"])
                self.assertNotIn("macos-universal", result["unchanged"])

    def test_sums_digest_cannot_be_corrupted_or_dropped(self):
        before, after = manifest("1.0.0"), manifest("1.0.1")
        after["sha256SumsSha256"] = "private-marker"
        self.assertEqual(
            self.compare(before, after)["issues"], ["candidate.invalid_sums_sha256"]
        )
        del after["sha256SumsSha256"]
        self.assertEqual(
            self.compare(before, after)["issues"], ["candidate.missing_sums_sha256"]
        )
        del before["sha256SumsSha256"]
        self.compare(before, after, code=0)

    def test_invalid_asset_shapes_and_misdirected_urls(self):
        before, after = manifest("1.0.0"), manifest("1.0.1")
        assets = after["platforms"]
        assets["ios"] = []
        del assets["macos-universal"]["url"]
        assets["android-universal"]["url"] = assets["android-x86_64"]["url"]
        assets["android-arm64-v8a"]["url"] = before["platforms"]["android-arm64-v8a"][
            "url"
        ]
        result = self.compare(before, after)
        self.assertEqual(
            result["issues"],
            [
                "candidate.android-arm64-v8a.invalid_url",
                "candidate.android-universal.invalid_url",
                "candidate.ios.invalid_asset",
                "candidate.macos-universal.invalid_url",
            ],
        )
        for platforms in (None, [], "private-marker"):
            with self.subTest(platforms=platforms):
                after["platforms"] = platforms
                self.assertEqual(
                    self.compare(before, after)["issues"],
                    ["candidate.invalid_platforms"],
                )

    def test_input_errors_are_bounded_and_redacted(self):
        for raw in (
            b"[]",
            b"\xff",
            b"{",
            b'{"notes":NaN}',
            b'{"notes":1e999}',
            b'{"platforms":{"ios":{},"ios":{}}}',
            b"[" * 2000,
            CANDIDATE.read_bytes() + b" " * diff.release_drift.MAX_MANIFEST_BYTES,
        ):
            with self.subTest(size=len(raw)):
                self.after.write_bytes(raw)
                self.assertEqual(
                    self.summary(BASELINE, self.after)["issues"],
                    ["candidate.invalid_manifest"],
                )
        self.assertEqual(
            self.summary(self.before.with_name("private-marker"), CANDIDATE)["issues"],
            ["baseline.unreadable"],
        )
        self.assertEqual(self.summary("--private-marker", code=2)["issues"], ["usage"])
