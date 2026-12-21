"""Offline CLI checks, also collected by the policy unittest runner."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_artifact_size_budget.py"


def write_manifest(path: Path, sizes: dict) -> None:
    artifacts = {name: {"size": size} for name, size in sizes.items()}
    path.write_text(json.dumps({"artifacts": artifacts}), encoding="utf-8")


class ArtifactSizeBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.baseline = self.root / "baseline.json"
        self.candidate = self.root / "candidate.json"
        write_manifest(self.baseline, {"app.zip": 100})
        write_manifest(self.candidate, {"app.zip": 110})

    def cli(self, *args: str, code: int = 0) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--baseline",
                str(self.baseline),
                "--candidate",
                str(self.candidate),
                *args,
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def report(self, *args: str, code: int = 0) -> dict:
        result = self.cli("--json", *args, code=code)
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertEqual(data["check"], "artifact_size_budget")
        self.assertEqual(data["exit_code"], code)
        self.assertIs(data["ok"], code == 0)
        return data

    def test_directory_matches_release_versions_without_merging_architectures(self):
        self.candidate = self.root / "dist"
        self.candidate.mkdir()
        arm = "android-arm64-v8a.apk"
        x86 = "android-x86_64.apk"
        write_manifest(
            self.baseline, {f"YueLink-1.2.3-{x86}": 60, f"YueLink-1.2.3-{arm}": 40}
        )
        (self.candidate / f"YueLink-1.3.0-{x86}").write_bytes(b"x" * 59)
        (self.candidate / f"YueLink-1.3.0-{arm}").write_bytes(b"x" * 45)
        (self.candidate / f"YueLink-1.3.0-{arm}.sha256").write_text("ignored")
        rows = self.report("--max-growth-bytes", "5", "--max-growth-percent", "12.5")[
            "artifacts"
        ]
        self.assertEqual(
            [r["artifact"] for r in rows],
            [f"YueLink-1.3.0-{arm}", f"YueLink-1.3.0-{x86}"],
        )
        self.assertEqual([r["growth_bytes"] for r in rows], [5, -1])
        self.assertEqual(rows[0]["growth_percent"], 12.5)
        self.assertEqual(rows[0]["exceeded"], [])

    def test_independent_limits_and_all_overruns_reported(self):
        write_manifest(self.baseline, {"b.zip": 50, "a.zip": 200, "c.zip": 100})
        write_manifest(self.candidate, {"c.zip": 111, "a.zip": 211, "b.zip": 56})
        report = self.report(
            "--max-growth-bytes", "10", "--max-growth-percent", "10", code=1
        )
        self.assertEqual(report["issues"], ["growth_exceeded"])
        self.assertEqual(
            {row["artifact"]: row["exceeded"] for row in report["artifacts"]},
            {"a.zip": ["bytes"], "b.zip": ["percent"], "c.zip": ["bytes", "percent"]},
        )

    def test_percent_boundary_uses_exact_decimal_even_if_display_rounds(self):
        write_manifest(self.baseline, {"app.zip": 10**10})
        write_manifest(self.candidate, {"app.zip": 10**10 + 29_000_000})
        self.report("--max-growth-percent", "0.29")
        write_manifest(self.candidate, {"app.zip": 10**10 + 29_000_001})
        row = self.report("--max-growth-percent", "0.29", code=1)["artifacts"][0]
        self.assertEqual(row["allowed_growth_bytes"], 29_000_000)
        self.assertEqual(row["exceeded"], ["percent"])

    def test_zero_growth_allows_equal_sizes_and_shrinkage(self):
        for size in (100, 99):
            with self.subTest(size=size):
                write_manifest(self.candidate, {"app.zip": size})
                self.report("--max-growth-bytes", "0")
        write_manifest(self.candidate, {"app.zip": 101})
        self.report("--max-growth-percent", "0", code=1)

    def test_text_shows_sizes_and_offending_limit(self):
        result = self.cli("--max-growth-bytes", "9", code=1)
        self.assertIn("FAIL bytes app.zip", result.stdout)
        self.assertIn("100 -> 110", result.stdout)
        self.assertIn("+10 bytes", result.stdout)
        self.assertIn("PASS app.zip", self.cli("--max-growth-bytes", "10").stdout)

    def test_incomplete_and_unexpected_manifest_entries(self):
        write_manifest(self.candidate, {"APP.zip": 10})
        report = self.report("--max-growth-percent", "5", code=2)
        self.assertEqual(report["missing"], ["app.zip"])
        self.assertEqual(report["unexpected"], ["APP.zip"])

    def test_directory_rejects_missing_empty_symlink_and_non_file(self):
        self.candidate = self.root / "dist"
        self.candidate.mkdir()
        target = self.candidate / "app.zip"
        self.assertEqual(
            self.report("--max-growth-bytes", "0", code=2)["missing"], ["app.zip"]
        )
        target.touch()
        self.report("--max-growth-bytes", "0", code=2)
        target.unlink()
        target.symlink_to(self.baseline)
        self.report("--max-growth-bytes", "0", code=2)
        target.unlink()
        target.mkdir()
        self.report("--max-growth-bytes", "0", code=2)

    def test_ambiguous_versions_are_rejected(self):
        old, new = "YueLink-1.2.3-ios.ipa", "YueLink-1.2.4-ios.ipa"
        self.candidate = self.root / "dist"
        self.candidate.mkdir()
        for name in (old, new):
            (self.candidate / name).write_bytes(b"x")
        write_manifest(self.baseline, {old: 10})
        self.assertEqual(
            self.report("--max-growth-bytes", "0", code=2)["issues"],
            ["invalid_candidate"],
        )
        write_manifest(self.baseline, {old: 10, new: 10})
        self.assertEqual(
            self.report("--max-growth-bytes", "0", code=2)["issues"],
            ["invalid_baseline"],
        )

    def test_candidate_cannot_mix_versions_across_platforms(self):
        write_manifest(
            self.baseline, {"YueLink-1.2.3-ios.ipa": 1, "YueLink-1.2.3-linux.zip": 1}
        )
        write_manifest(
            self.candidate, {"YueLink-1.2.3-ios.ipa": 1, "YueLink-1.2.4-linux.zip": 1}
        )
        self.assertEqual(
            self.report("--max-growth-bytes", "0", code=2)["issues"],
            ["invalid_candidate"],
        )

    def test_bad_sizes_and_manifest_fields_fail_closed(self):
        for size in (True, 0, -1, 1.5, "1", None):
            with self.subTest(size=size):
                write_manifest(self.candidate, {"app.zip": size})
                self.report("--max-growth-bytes", "0", code=2)
        for raw in (
            "{",
            "[]",
            "{}",
            '{"artifacts":{}}',
            '{"artifacts":{"app.zip":{}}}',
            '{"artifacts":{"app.zip":{"size":1,"size":2}}}',
            '{"artifacts":{"../app.zip":{"size":1}}}',
        ):
            with self.subTest(raw=raw):
                self.baseline.write_text(raw, encoding="utf-8")
                report = self.report("--max-growth-bytes", "0", code=2)
                self.assertEqual(report["issues"], ["invalid_baseline"])

    def test_missing_and_invalid_limits_are_json_errors(self):
        for args in (
            (),
            ("--max-growth-bytes", "-1"),
            ("--max-growth-bytes", "1.5"),
            ("--max-growth-percent", "-1"),
            ("--max-growth-percent", "NaN"),
            ("--max-growth-percent", "inf"),
            ("--max-growth-percent", "1e9"),
        ):
            with self.subTest(args=args):
                self.report(*args, code=2)
