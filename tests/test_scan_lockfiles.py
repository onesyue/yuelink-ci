"""Regression tests for decisions made from the pinned scanner's JSON."""

import io
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/scan-lockfiles.py"
SCAN = runpy.run_path(str(SCRIPT))
PACKAGE = {"name": "example.test/core", "ecosystem": "Go", "version": "v1.2.3"}


def report(score, events, *, name=PACKAGE["name"], range_type="SEMVER"):
    return {"results": [{"packages": [{
        "package": PACKAGE,
        "groups": [{"ids": ["TEST-1"], "max_severity": score}],
        "vulnerabilities": [{
            "id": "TEST-1",
            "affected": [{
                "package": {"name": name, "ecosystem": "Go"},
                "ranges": [{"type": range_type, "events": events}],
            }],
        }],
    }]}]}


class LockfileScanTests(unittest.TestCase):
    def test_only_fixable_high_and_critical_findings_block(self):
        for score, level, expected in (
            ("9.0", "CRITICAL", 1), ("7.0", "HIGH", 1), ("6.9", "MEDIUM", 0),
            ("3.9", "LOW", 0), ("", "UNKNOWN", 0),
        ):
            with self.subTest(score=score):
                counts, blocking = SCAN["summarize"](report(score, [{"fixed": "1.2.4"}]))
                self.assertEqual(counts[level], 1)
                self.assertEqual(blocking, expected)

    def test_fix_must_be_a_newer_package_version(self):
        for kwargs, events in (
            ({}, [{"last_affected": "1.2.3"}]),
            ({}, [{"fixed": "1.2.2"}, {"introduced": "1.2.3"}]),
            ({"name": "example.test/other"}, [{"fixed": "1.3.0"}]),
            ({"range_type": "GIT"}, [{"fixed": "deadbeef"}]),
        ):
            with self.subTest(kwargs=kwargs, events=events):
                counts, blocking = SCAN["summarize"](report("9.8", events, **kwargs))
                self.assertEqual(counts["CRITICAL"], 1)
                self.assertEqual(blocking, 0)

    @mock.patch.object(subprocess, "run")
    def test_go_sbom_scans_effective_versions_of_tidy_requirements(self, run):
        requirements = [
            {"Path": "example.test/core", "Version": "v1.2.3"},
            {"Path": "example.test/forked", "Version": "v1.0.0", "Indirect": True},
            {"Path": "example.test/local", "Version": "v0.0.0"},
        ]
        run.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=""),
            subprocess.CompletedProcess([], 0, stdout=json.dumps({"Require": requirements})),
            subprocess.CompletedProcess(
                [], 0, stdout="example.test/core\tv1.2.3\nexample.test/fork\tv1.1.0\n",
            ),
        ]
        with tempfile.TemporaryDirectory() as directory:
            core = Path(directory)
            (core / "go.mod").write_text("module example.test/app\n")
            (core / "go.sum").write_text(
                "example.test/core v1.2.3 h1:module\n"
                "example.test/core v1.2.3/go.mod h1:manifest\n"
                "example.test/core v1.2.2 h1:old-version\n"
                "example.test/unimported v1.0.0/go.mod h1:graph-only\n"
            )
            components = SCAN["go_sbom"](core)["components"]
        self.assertEqual(
            [item["purl"] for item in components],
            ["pkg:golang/example.test/core@v1.2.3", "pkg:golang/example.test/fork@v1.1.0"],
        )
        self.assertEqual(run.call_args_list[0].args[0], ["go", "mod", "tidy", "-diff"])
        self.assertEqual(run.call_args_list[1].args[0], ["go", "mod", "edit", "-json"])
        args = run.call_args_list[2].args[0]
        self.assertIn("-mod=readonly", args)
        self.assertEqual(args[-3:], [item["Path"] for item in requirements])

    @mock.patch.object(subprocess, "run")
    def test_go_inventory_drift_leaves_the_gate_unverified(self, run):
        run.side_effect = subprocess.CalledProcessError(1, ["go", "mod", "tidy"])
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            core = source / "core"
            core.mkdir()
            (core / "go.mod").write_text("module example.test/app\n")
            (core / "go.sum").write_text("example.test/core v1.2.3 h1:module\n")
            self.assertEqual(SCAN["main"]("osv-scanner", source), 2)
        run.assert_called_once()

    def test_clean_scan_is_reported_without_blocking(self):
        counts, blocking = SCAN["summarize"](json.loads('{"results": []}'))
        self.assertEqual(sum(counts.values()), 0)
        self.assertEqual(blocking, 0)

    def test_pub_build_suffixes_are_ordered_and_go_build_metadata_is_ignored(self):
        version_key = SCAN["version_key"]
        self.assertGreater(version_key("1.2.3+2", "Pub"), version_key("1.2.3+1", "Pub"))
        self.assertEqual(version_key("v2.0.0+incompatible", "Go"), version_key("v2.0.0", "Go"))


class LockfileDiagnosticsTests(unittest.TestCase):
    secret = "private-token-fixture"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix=self.secret)
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name)
        core = self.source / "core"
        core.mkdir()
        (core / "go.mod").write_text("module example.test/app\n")
        (core / "go.sum").write_text("example.test/core v1.2.3 h1:module\n")
        self.lock = self.source / "pubspec.lock"
        self.lock.write_text(
            '# generated\npackages:\n  example:\n    version: "1.2.3"\nsdks:\n'
        )

    def invoke(
        self, status, *, json_mode=True, pub=None, go=None, tidy=None, args=None
    ) -> dict:
        clean = (0, '{"results":[]}')
        pub_code, pub_text = pub or clean
        go_code, go_text = go or clean
        responses = [
            tidy or subprocess.CompletedProcess([], 0, ""),
            subprocess.CompletedProcess(
                [], 0, json.dumps({"Require": [{"Path": self.secret}]})
            ),
            subprocess.CompletedProcess([], 0, f"{self.secret}\tv1.2.3\n"),
            subprocess.CompletedProcess([], pub_code, pub_text, stderr=self.secret),
            subprocess.CompletedProcess([], go_code, go_text, stderr=self.secret),
        ]
        if args is None:
            args = ["scanner", str(self.source)]
        argv = [str(SCRIPT), *args, *(["--json"] if json_mode else [])]
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(subprocess, "run", side_effect=responses),
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as stopped,
        ):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        self.assertEqual(stopped.exception.code, status)
        self.assertNotIn(self.secret, out.getvalue() + err.getvalue())
        if not json_mode:
            return {"stdout": out.getvalue(), "stderr": err.getvalue()}
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertIs(result["ok"], status == 0)
        self.assertEqual(result["exit_code"], status)
        return result

    def test_clean_blocked_and_unverified_exit_codes(self):
        self.assertEqual(len(self.invoke(0)["scans"]), 2)
        finding = (1, json.dumps(report(10, [{"fixed": "1.2.4"}])))
        plain = self.invoke(1, pub=finding, json_mode=False)
        self.assertIn("- `pubspec.lock` (OSV exit 1): CRITICAL 1", plain["stdout"])
        self.assertEqual(plain["stderr"], "")
        blocked = self.invoke(1, pub=finding)
        self.assertEqual(blocked["status"], "blocked")
        self.assertEqual([item["blocking"] for item in blocked["scans"]], [1, 0])
        self.assertEqual(
            self.invoke(0, go=(1, json.dumps(report(4, []))))["status"], "ok"
        )
        self.assertEqual(self.invoke(2, args=[self.secret])["stage"], "arguments")

    def test_missing_and_corrupt_inputs_do_not_pass_with_a_clean_scanner(self):
        for name, invalid in (
            ("core/go.mod", [None, b""]),
            ("core/go.sum", [None, b"", b"invalid", b"bad 1 wrong", b"\xff"]),
            (
                "pubspec.lock",
                [
                    None,
                    b"\xff",
                    b"bad: [",
                    b"packages: {}",
                    b"packages:\n  foo: null",
                    b"packages:\n  foo:\n    version: private-token-fixture\n",
                ],
            ),
        ):
            path = self.source / name
            original = path.read_bytes()
            for payload in invalid:
                with self.subTest(name=name, payload=payload):
                    if payload is None:
                        path.unlink()
                    else:
                        path.write_bytes(payload)
                    result = self.invoke(2)
                    self.assertEqual(result["scans"], [])
                    self.assertIn(name.split("/")[-1], result["input"])
            path.write_bytes(original)

    def test_standalone_osv_job_needs_no_yaml_library(self):
        with mock.patch.dict(sys.modules, {"yaml": None}):
            self.invoke(0)
            self.lock.write_text(
                'packages:\n  one:\n    version: "1.2.3"\n  two: null\n'
            )
            self.assertEqual(self.invoke(2)["stage"], "pub_lockfile")

    def test_repeated_package_or_version_is_not_a_clean_inventory(self):
        for duplicate in ("    version: 1.0.0\n", "  example:\n    version: 1.0.0\n"):
            self.lock.write_text(
                "packages:\n  example:\n    version: 1.2.3\n" + duplicate
            )
            with self.subTest(duplicate=duplicate):
                self.assertEqual(self.invoke(2)["stage"], "pub_lockfile")
                with mock.patch.dict(sys.modules, {"yaml": None}):
                    self.assertEqual(self.invoke(2)["stage"], "pub_lockfile")

    def test_looping_path_is_unverified_without_echoing_the_path(self):
        loop = self.source / self.secret
        loop.symlink_to(loop.name)
        self.invoke(2, args=["scanner", str(loop)])

    def test_drift_headers_do_not_expose_the_diff_or_tool_errors(self):
        for header, drift in (
            ("diff current/go.sum tidy/go.sum", ["core/go.sum"]),
            ("", []),
        ):
            error = subprocess.CalledProcessError(
                1, ["go", "mod", "tidy", "-diff"], output=f"{header}\n{self.secret}"
            )
            self.assertEqual(self.invoke(2, tidy=error)["drift"], drift)
        self.assertEqual(
            self.invoke(2, tidy=subprocess.TimeoutExpired(self.secret, 1))["scans"], []
        )

    def test_bad_second_report_keeps_first_scan_but_cannot_pass(self):
        for response in (
            (3, self.secret),
            (0, self.secret),
            (0, '{"results":{}}'),
            (1, '{"results":[]}'),
            (0, '{"results":null,"results":[]}'),
            (1, '{"results":[{"packages":[null]}]}'),
            *(
                (1, json.dumps(report(score, [])))
                for score in ("NaN", "Infinity", True, -1, 10.1)
            ),
        ):
            with self.subTest(response=response):
                result = self.invoke(2, go=response)
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["input"], "core/go.mod + go.sum")
                self.assertEqual(
                    [item["lockfile"] for item in result["scans"]], ["pubspec.lock"]
                )
