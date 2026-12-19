"""Pull requests rerun a dial platform only when its inputs changed."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import pr_platform_scope as scope
from tests import test_antifreeze_lint, test_mihomo_upgrade_compat

ROOT = Path(__file__).resolve().parents[1]

DIAL = ROOT / ".github" / "workflows" / "dial-gate.yml"
BUILD = ROOT / ".github" / "workflows" / "build.yml"


def _reader(path: str) -> bytes | None:
    file = ROOT / path
    return file.read_bytes() if file.is_file() else None


class PlatformScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = DIAL.read_text(encoding="utf-8")

    def test_non_pull_request_runs_every_platform(self) -> None:
        decision = scope.decide("push", self.workflow, _reader)
        self.assertEqual(decision["names"], list(scope.DIAL_PLATFORMS))
        self.assertEqual(decision["skipped"], [])
        self.assertIs(decision["ios"], True)
        self.assertIs(decision["auth"], True)

    def test_identical_head_and_base_skip_every_platform(self) -> None:
        decision = scope.decide(
            "pull_request", self.workflow, _reader, self.workflow, _reader
        )
        self.assertEqual(decision["names"], [])
        self.assertEqual(decision["skipped"], list(scope.DIAL_PLATFORMS))
        self.assertIs(decision["ios"], False)
        self.assertIs(decision["auth"], False)

    def test_android_row_change_runs_only_android(self) -> None:
        def head_reader(path: str) -> bytes | None:
            data = _reader(path)
            if path == scope.MATRIX_FILE and data is not None:
                return data.replace(b"sample_timeout: 12s", b"sample_timeout: 13s", 1)
            return data

        self.assertNotEqual(head_reader(scope.MATRIX_FILE), _reader(scope.MATRIX_FILE))
        decision = scope.decide(
            "pull_request", self.workflow, head_reader, self.workflow, _reader
        )
        self.assertEqual(decision["names"], ["android"])
        rows = decision["rows"]
        assert isinstance(rows, list)
        self.assertEqual([row["name"] for row in rows], ["android"])
        self.assertIs(decision["ios"], False)
        self.assertIs(decision["auth"], False)

    def test_matrix_last_field_and_crlf_are_significant(self) -> None:
        matrix = "".join(f"- name: {name}\n  timeout_minutes: 2\n  sample_timeout: 5s\n"
                         for name in scope.DIAL_PLATFORMS)
        rows, records = scope._matrix_rows(matrix)
        self.assertEqual(scope._matrix_rows(matrix.replace("\n", "\r\n").rstrip()), (rows, records))
        self.assertEqual(records["android"]["sample_timeout"], "5s")
        self.assertEqual(records["android"]["timeout_minutes"], 2)

    def test_ambiguous_matrix_fails_closed(self) -> None:
        matrix = (ROOT / scope.MATRIX_FILE).read_text()
        empty_rows = "".join(f"- name: {name}\n" for name in scope.DIAL_PLATFORMS)
        for bad in ("", empty_rows, matrix + "- name: android\n", matrix + "  name: linux\n",
                    matrix + "  sample_timeout: 1s\n", matrix + "  extra:  \n",
                    "  extra: first\n" + matrix, matrix + "bad row\n"):
            with self.subTest(length=len(bad)), self.assertRaises(scope.ScopeError):
                scope._matrix_rows(bad)

    def test_unreadable_base_matrix_reruns_all_platforms(self) -> None:
        def bad_base(path):
            return b"\xff" if path == scope.MATRIX_FILE else _reader(path)
        result = scope.decide("pull_request", self.workflow, _reader, self.workflow, bad_base)
        self.assertEqual(result["names"], list(scope.DIAL_PLATFORMS))
        self.assertTrue(result["ios"] and result["auth"])

    def test_uncertain_step_predicates_cannot_skip_host_changes(self) -> None:
        for predicate in ("matrix.kind != 'android'", "matrix.kind == 'android' || success()",
                          "contains('linux', matrix.name) == false",
                          "matrix.kind == 'android'\n          || success()"):
            step = f"      - name: test\n        if: {predicate}\n"
            self.assertTrue(scope._step_applies(step, "windows"))
        self.assertFalse(scope._step_applies("        if: matrix.kind == 'android'\n", "windows"))

    def test_script_paths_are_repository_relative(self) -> None:
        self.assertIn("scripts/example.py", scope._paths("run: ./scripts/./example.py"))
        with self.assertRaises(scope.ScopeError):
            scope._paths("run: scripts/../../outside.py")

    def test_absolute_workflow_uses_relative_git_path_and_bad_base_reruns(self) -> None:
        def show(revision, path):
            if revision == "HEAD":
                return _reader(path)
            self.assertEqual(path, DIAL.relative_to(ROOT).as_posix())
            return b"\xff"

        with tempfile.TemporaryDirectory() as temp, patch.object(scope, "_git_show", show), \
                patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(temp) / "out")}):
            output = Path(temp) / "scope.json"
            status = scope.main(["--workflow", str(DIAL), "--event", "pull_request",
                                 "--base", "a" * 40, "--json", str(output)])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(output.read_text())["names"], list(scope.DIAL_PLATFORMS))

    def test_invalid_head_input_does_not_emit(self) -> None:
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stderr(io.StringIO()):
            workflow = Path(temp) / "workflow"
            output = Path(temp) / "scope.json"
            args = ["--workflow", str(workflow), "--event", "push", "--json", str(output)]
            self.assertEqual(scope.main(args), 1)
            workflow.write_bytes(b"\xff")
            self.assertEqual(scope.main(args), 1)
            self.assertFalse(output.exists())

    def test_symlink_workflow_never_uses_target_as_its_base(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch.object(scope, "_git_show") as show, \
                patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(temp) / "out")}):
            show.side_effect = lambda rev, path: _reader(path)
            link = Path(temp) / "workflow.yml"
            link.symlink_to(DIAL)
            output = Path(temp) / "scope.json"
            status = scope.main(["--workflow", str(link), "--event", "pull_request",
                                 "--base", "a" * 40, "--json", str(output)])
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(output.read_text())["names"], list(scope.DIAL_PLATFORMS))
            self.assertTrue(all(call.args[0] == "HEAD" for call in show.call_args_list))

    def test_shared_baseline_change_reruns_dial_ios_and_auth(self) -> None:
        head = self.workflow.replace("timeout-minutes: 15\n", "timeout-minutes: 16\n", 1)
        self.assertNotEqual(head, self.workflow)
        decision = scope.decide("pull_request", head, _reader, self.workflow, _reader)
        self.assertEqual(decision["names"], list(scope.DIAL_PLATFORMS))
        self.assertIs(decision["ios"], True)
        self.assertIs(decision["auth"], True)

    def test_workflow_settings_rerun_dial_ios_and_auth(self) -> None:
        for pin in ("GO_VERSION", "FLUTTER_VERSION"):
            with self.subTest(pin=pin):
                head, changes = re.subn(
                    rf"(?m)^  {pin}: '[^']+'$", f"  {pin}: '1.2.3'", self.workflow
                )
                self.assertEqual(changes, 1)
                decision = scope.decide(
                    "pull_request", head, _reader, self.workflow, _reader
                )
                self.assertEqual(decision["names"], list(scope.DIAL_PLATFORMS))
                self.assertIs(decision["ios"], True)
                self.assertIs(decision["auth"], True)

    def test_shared_defaults_after_jobs_rerun_dial_ios_and_auth(self) -> None:
        defaults = "\ndefaults:\n  run:\n    shell: "
        base = self.workflow + defaults + "bash\n"
        head = self.workflow + defaults + "sh\n"
        decision = scope.decide("pull_request", head, _reader, base, _reader)
        self.assertEqual(decision["names"], list(scope.DIAL_PLATFORMS))
        self.assertIs(decision["ios"], True)
        self.assertIs(decision["auth"], True)

    def test_ios_job_change_runs_only_ios(self) -> None:
        needle = "flutter build ios --simulator --config-only --no-pub"
        head = self.workflow.replace(needle, needle + " --verbose", 1)
        self.assertNotEqual(head, self.workflow)
        decision = scope.decide("pull_request", head, _reader, self.workflow, _reader)
        self.assertEqual(decision["names"], [])
        self.assertIs(decision["ios"], True)
        self.assertIs(decision["auth"], False)

    def test_unreadable_base_runs_every_platform(self) -> None:
        base = self.workflow.replace("  platform_scope:\n", "  removed_scope:\n", 1)
        decision = scope.decide("pull_request", self.workflow, _reader, base, _reader)
        self.assertEqual(decision["names"], list(scope.DIAL_PLATFORMS))
        self.assertEqual(decision["skipped"], [])
        self.assertIs(decision["ios"], True)
        self.assertIs(decision["auth"], True)

    def test_live_workflow_parses_and_matches_itself(self) -> None:
        decision = scope.decide(
            "pull_request", self.workflow, _reader, self.workflow, _reader
        )
        self.assertEqual(decision["skipped"], list(scope.DIAL_PLATFORMS))
        build = BUILD.read_text(encoding="utf-8")
        self.assertIn("name: dial-platform-scope", build)
        self.assertIn('Path("dial-scope/scope.json")', build)
        self.assertIn("skipped platform also produced dial evidence", build)
        self.assertIn("for platform in required:", build)

    def test_main_rejects_a_non_hex_pull_request_base(self) -> None:
        code = scope.main(
            [
                "--event",
                "pull_request",
                "--base",
                "master",
                "--workflow",
                str(DIAL),
                "--json",
                str(ROOT / "scope.json"),
            ]
        )
        self.assertEqual(code, 1)
        self.assertFalse((ROOT / "scope.json").exists())


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "checkout"
        self.baseline = test_antifreeze_lint.AntifreezeCliTests().make_repository(self.root)
        for path in (scope.CALLER, scope.SCOPE_SCRIPT, scope.MATRIX_FILE):
            target = self.root / path
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes((ROOT / path).read_bytes())
        self.workflow = self.root / "workflow.yml"
        self.workflow.write_text(
            "jobs:\n  baseline_binding:\n    runs-on: linux\n  platform_scope:\n    runs-on: linux\n"
            "  dial_gate:\n    runs-on: linux\n    steps:\n      - run: true\n"
            "  ios_unsigned_compile:\n    runs-on: macos\n"
            "  linux_auth_storage:\n    runs-on: linux\n"
        )
        self.ledger = self.root / "ledger.json"
        self.ledger.write_text(json.dumps(test_mihomo_upgrade_compat.valid_ledger()))
        self.gate = self.root / "gate.json"
        self.row = {
            "protocol": "hysteria2", "pass": False, "candidate_samples": 100, "baseline_samples": 100,
            "baseline_ok": 100, "candidate_ok": 98, "baseline_median_ms": 100, "candidate_median_ms": 207,
        }
        self.write_gate(self.gate, "linux", [self.row])

    def write_gate(self, path, platform, rows):
        path.write_text(json.dumps({"platform": platform, "pass": False, "rows": rows}))

    def invoke(self, *args):
        env = {**os.environ, "GITHUB_OUTPUT": str(self.root / "out"),
               "GITHUB_STEP_SUMMARY": str(self.root / "summary")}
        return subprocess.run(
            [sys.executable, "-I", str(ROOT / scope.SCOPE_SCRIPT), "--workflow", self.workflow.name,
             "--event", "push", "--diagnose", *args],
            cwd=self.root, env=env, text=True, capture_output=True, check=False,
        )

    def test_read_only_report_is_deterministic_even_when_thresholds_fail(self):
        second = self.root / "other.json"
        self.write_gate(second, "android", [{**self.row, "baseline_ok": 0,
                                             "baseline_median_ms": None, "candidate_ok": 95}])
        pin = "workflow.yml" + ":123"
        (self.root / "tests/test_case_0.py").write_text(f"# {pin}\n")
        self.baseline.write_text("stale\n")
        inputs = [self.gate, second, self.ledger, self.baseline]
        before = [path.read_bytes() for path in inputs]
        first = self.invoke("--dial-gate", self.gate, "--dial-gate", second, "--compat-ledger", self.ledger)
        other = self.invoke("--compat-ledger", self.ledger, "--dial-gate", second, "--dial-gate", self.gate)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual((first.stdout, first.stderr), (other.stdout, other.stderr))
        data = json.loads(first.stdout)
        self.assertEqual(data["scope"], {"names": list(scope.DIAL_PLATFORMS), "skipped": [],
                                         "ios": True, "auth": True})
        android, linux = data["dial"]
        self.assertEqual(linux, {"platform": "linux", "protocol": "hysteria2", "minimum_ok": 99,
                                 "success_delta": -1, "latency_limit_ms": 200, "latency_delta_ms": 7})
        self.assertIsNone(android["latency_delta_ms"])
        self.assertEqual(android["success_delta"], 0)
        self.assertEqual(data["antifreeze"], {"hits": 1, "added": 1, "stale": 1, "grown": 1})
        self.assertEqual(data["compat"]["ledger"], {"runtime_commits": 2, "assurance_commits": 1,
                                                     "backport_commits": 1, "commit_order": 4})
        self.assertGreater(data["compat"]["floor_patches"], 0)
        self.assertEqual(len(first.stderr.splitlines()), 1)
        for label in ("运行", "鉴权", "-1", "+7.00", "防冻结命中 1", "账本提交 4"):
            self.assertIn(label, first.stderr)
        self.assertNotIn(pin, first.stdout + first.stderr)
        self.assertEqual(before, [path.read_bytes() for path in inputs])
        for output in ("out", "summary"):
            self.assertFalse((self.root / output).exists())

    def test_optional_ledger_and_missing_limit_are_explicit(self):
        self.write_gate(self.gate, "linux", [{**self.row, "baseline_median_ms": 0}])
        result = self.invoke("--dial-gate", self.gate)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(json.loads(result.stdout)["compat"]["ledger"])
        self.assertIn("无可比值", result.stderr)

    def test_diagnostic_rejects_conflicts_and_bad_inputs_without_partial_output(self):
        self.ledger.write_text("{}")
        for args, code in [
            ([], 2), (["--json", "out"], 2), (["--dial-gate", self.gate, "--dial-gate", self.gate], 1),
            (["--dial-gate", self.gate, "--compat-ledger", self.ledger], 1),
        ]:
            result = self.invoke(*args)
            self.assertEqual((result.returncode, result.stdout), (code, ""))
        self.assertFalse((self.root / "out").exists())
        for raw in (b"", b"\xff", b'{"rows":[]}', b'{"rows":[],"rows":[]}', b'{"extra":NaN}'):
            self.gate.write_bytes(raw)
            result = self.invoke("--dial-gate", self.gate)
            self.assertEqual((result.returncode, result.stdout), (1, ""))
            self.assertNotIn("Traceback", result.stderr)
        self.write_gate(self.gate, "linux", [{**self.row, "protocol": "private-marker"}])
        result = self.invoke("--dial-gate", self.gate)
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("private-marker", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
