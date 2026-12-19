"""Offline CLI contracts for packaging, workflows, flags and Flutter test reports."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests import test_packaging_icons as icons

ROOT = Path(__file__).resolve().parents[1]
PACKAGING = ROOT / "scripts/check_packaging_icons.py"
PUBLIC = ROOT / "scripts/check_public_build.py"
FLAGS = ROOT / "scripts/check_flag_manifest.py"
COUNTER = ROOT / "scripts/count-flutter-machine-tests.py"


def run_cli(script, *args):
    return subprocess.run(
        [sys.executable, str(script), *args], cwd=ROOT, text=True, capture_output=True, check=False
    )


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def report(self, check, script, *args, status=0):
        result = run_cli(script, *args, "--json")
        self.assertEqual(result.returncode, status, result.stderr or result.stdout)
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        self.assertEqual(set(report), {"check", "ok", "details", "violations"})
        self.assertEqual(report["check"], check)
        self.assertIs(report["ok"], status == 0)
        self.assertIsInstance(report["details"], dict)
        violations = report["violations"]
        self.assertIsInstance(violations, list)
        self.assertEqual(bool(violations), status != 0)
        pairs = [(item["code"], item["hint"]) for item in violations]
        self.assertEqual(pairs, sorted(pairs))
        for code, hint in pairs:
            self.assertTrue(code.strip())
            self.assertTrue(hint.strip())
        return report

    def test_default_and_json_success(self):
        build = ".github/workflows/build.yml"
        fixture = "tests/fixtures/flutter-machine-protocol.jsonl"
        cases = [
            ("public_build", PUBLIC, [build], "public build workflow self-check passed\n"),
            ("flag_manifest", FLAGS, [], ""),
            (
                "flutter_machine_tests",
                COUNTER,
                [fixture, "--minimum", "999"],
                "Flutter tests observed: 2\n",
            ),
        ]
        for check, script, args, output in cases:
            with self.subTest(check=check):
                result = run_cli(script, *args)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, output, ""))
                details = self.report(check, script, *args)["details"]
                if script == COUNTER:
                    self.assertEqual(details["count"], 2)
                elif script == FLAGS:
                    self.assertGreater(details["settings"], 0)
                else:
                    self.assertEqual(details["workflow"], build)

        details = self.report("packaging_icons", PACKAGING)["details"]
        result = run_cli(PACKAGING)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            f"packaging-icons builder gate: scanned {details['scanned_files']} files, "
            f"packaging_paths={details['packaging_paths']}, compare_wiring={details['compare_wiring']}\n",
        )

    def test_public_workflow_usage_and_missing_siblings(self):
        usage = run_cli(PUBLIC)
        self.assertEqual(usage.returncode, 2)
        self.assertEqual(usage.stderr, "usage: check_public_build.py <build.yml>\n")
        self.report("public_build", PUBLIC, status=2)
        build = self.root / "build.yml"
        missing = self.report("public_build", PUBLIC, build, status=1)
        self.assertEqual(missing["violations"][0]["code"], "PUBLIC-WORKFLOW-MISSING")
        build.touch()
        result = run_cli(PUBLIC, build)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr,
            "".join(
                f"::error::missing reusable workflow {name}.yml\n"
                for name in ("plan", "validate", "build-matrix", "publish")
            ),
        )
        report = self.report("public_build", PUBLIC, build, status=1)
        self.assertEqual(len(report["violations"]), 4)

    def test_builder_and_brand_manifest_failures(self):
        builder = self.report("packaging_icons", PACKAGING, "--builder-root", self.root, status=1)
        self.assertEqual(len(builder["violations"]), 3)
        manifest = self.root / "brand/brand-assets.manifest.json"
        manifest.parent.mkdir()
        for contents in (None, b"", b"  ", b'{"schema":1,"repo":"yuelink","targets":[]}'):
            with self.subTest(contents=contents):
                if contents is not None:
                    manifest.write_bytes(contents)
                report = self.report(
                    "packaging_icons", PACKAGING, "--source-root", self.root, status=1
                )
                code = "BRAND-MANIFEST-MISSING" if contents is None else "BRAND-MANIFEST-INVALID"
                self.assertEqual(report["violations"][0]["code"], code)

    def test_source_comparison_and_invalid_catalog(self):
        manifest = icons.SourcePackagingManifestGateTests()._build_source_fixture(self.root)
        args = ["--source-root", self.root, "--require-all-targets"]
        report = self.report("packaging_icons", PACKAGING, *args)
        self.assertEqual(report["details"]["manifest_targets"], len(manifest["targets"]))
        self.assertGreater(report["details"]["compare_samples"], 0)
        catalog = self.root / "macos/Runner/Assets.xcassets/AppIcon.appiconset/Contents.json"
        catalog.write_text("null", encoding="utf-8")
        failure = self.report("packaging_icons", PACKAGING, *args, status=1)
        self.assertEqual(failure["violations"][0]["code"], "PACKAGING-CATALOG-INVALID")

    def test_invalid_flag_manifests_fail_without_tracebacks(self):
        script = self.root / "scripts" / FLAGS.name
        script.parent.mkdir()
        shutil.copyfile(FLAGS, script)
        manifest = self.root / "policy/flags.json"
        manifest.parent.mkdir()
        cases = (
            None,
            b"",
            b" \t\n",
            b"\xff",
            b"{",
            b"null",
            b"{}",
            b'{"workflows":{},"variables":{}}',
            b'{"workflows":{"build.yml":[]},"variables":{}}',
            b'{"workflows":{},"variables":{"FLAG":{"env_workflows":null}}}',
        )
        for contents in cases:
            with self.subTest(contents=contents):
                if contents is not None:
                    manifest.write_bytes(contents)
                report = self.report("flag_manifest", script, status=1)
                code = "FLAG-MANIFEST-MISSING" if contents is None else "FLAG-MANIFEST-INVALID"
                self.assertEqual(report["violations"][0]["code"], code)
        result = run_cli(script)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "policy/flags.json: FLAG: invalid variable bindings\n")

    def test_flag_report_is_independent_of_workflow_key_order(self):
        script = self.root / "scripts" / FLAGS.name
        script.parent.mkdir()
        shutil.copyfile(FLAGS, script)
        workflow = self.root / ".github/workflows/build.yml"
        workflow.parent.mkdir(parents=True)
        manifest = self.root / "policy/flags.json"
        manifest.parent.mkdir()
        manifest.write_text(
            '{"workflows":{"build.yml":{"env":{"SKIP_A":"1"}}},"variables":{}}', encoding="utf-8"
        )
        reports = []
        for keys in ("SKIP_Z: 1, SKIP_B: 1, SKIP_A: 0", "SKIP_A: 0, SKIP_B: 1, SKIP_Z: 1"):
            workflow.write_text(f"env: {{{keys}}}\n", encoding="utf-8")
            reports.append(self.report("flag_manifest", script, status=1))
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(
            [item["code"] for item in reports[0]["violations"]],
            ["FLAG-MISMATCH", "FLAG-UNREVIEWED", "FLAG-UNREVIEWED"],
        )

    def test_corrupt_machine_records_do_not_return_partial_counts(self):
        path = self.root / "machine.jsonl"
        prefix = b'Preparing...\n{"type":"start"}\n{"type":"testStart","test":{"id":1}}\n'
        suffix = b'\n{"type":"done","success":true}\n'
        for record in (
            b'{"type":',
            b"\xff",
            b'{"time":NaN,"type":"testStart"}',
            b"null",
            b"42",
            b"{}",
            b'{"type":0}',
            b'{"type":"testStart","test":null}',
            b'{"type":"testStart","test":42}',
        ):
            with self.subTest(record=record):
                path.write_bytes(prefix + record + suffix)
                report = self.report("flutter_machine_tests", COUNTER, path, status=1)
                self.assertEqual(report["details"], {"count": None, "line": 4})
                self.assertIn("line 4", report["violations"][0]["hint"])
        result = run_cli(COUNTER, path)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("line 4", result.stderr)

    def test_minimal_test_start_still_counts(self):
        path = self.root / "machine.jsonl"
        path.write_bytes(
            b'{"type":"start"}\n{"type":"testStart"}\n{"type":"done","success":true}\n'
        )
        report = self.report("flutter_machine_tests", COUNTER, path)
        self.assertEqual(report["details"]["count"], 1)

    def test_missing_and_incomplete_machine_reports(self):
        path = self.root / "machine.jsonl"
        for contents in (
            None,
            b"",
            b'{"type":"start"}\n',
            b'{"type":"start"}\n{"type":"done","success":false}\n',
        ):
            with self.subTest(contents=contents):
                if contents is not None:
                    path.write_bytes(contents)
                report = self.report("flutter_machine_tests", COUNTER, path, status=1)
                self.assertIsNone(report["details"]["count"])
