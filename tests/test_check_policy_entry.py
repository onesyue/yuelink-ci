"""Exercise the commands launched by the shared policy entry without recursion."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
# Policy commands from git show 67a58bc:.github/workflows/policy-ci.yml.
# Globs below are expanded against the small fixture repository.
DISCOVER = ["python3", "scripts/run-policy-tests.py"]
HANDLE = ["python3", "scripts/check_bot_handle.py"]
LINT = ["actionlint", ".github/workflows/policy-ci.yml"]
SHELL = ["shellcheck", "--severity=warning", "./sync-build.sh", "scripts/check-policy.sh"]
BASE_POLICY = [DISCOVER, HANDLE, LINT, SHELL]


class CheckPolicyEntryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.entry = self.root / "scripts/check-policy.sh"
        self.entry.parent.mkdir()
        shutil.copy2(ROOT / "scripts/check-policy.sh", self.entry)
        shutil.copy2(ROOT / "scripts/run-policy-tests.py", self.root / "scripts/run-policy-tests.py")
        workflow = self.root / LINT[1]
        workflow.parent.mkdir(parents=True)
        workflow.touch()
        self.source = self.root / "YueLink source"
        self.source.mkdir()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.trace = self.root / "trace"
        self.env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}",
                        TRACE=str(self.trace), GITHUB_ACTIONS="false", HOME=str(self.root))
        for tool in ("python3", "actionlint", "shellcheck", "sync-build.sh"):
            stub = (self.root if tool == "sync-build.sh" else bin_dir) / tool
            stub.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
command = [Path(sys.argv[0]).name, *sys.argv[1:]]
if command == ["actionlint", "-version"]:
    print(os.environ.get("STUB_VERSION", "1.7.12"))
elif command[0] == "python3" and len(command) >= 2 and command[1] in {"-", "-c"}:
    if os.environ.get("STUB_FAIL_CLASS_SCAN") == "1":
        raise SystemExit(1)
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
elif command[:3] == ["python3", "-m", "unittest"] and os.environ.get("STUB_EXEC_UNITTEST") == "1":
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
else:
    with open(os.environ["TRACE"], "a") as trace:
        print(json.dumps(command), file=trace)
    if command[0] == "sync-build.sh" and os.environ.get("CHECK_ARCHIVE"):
        marker = Path(command[2]) / "marker"
        assert marker.read_text() == "committed" and not marker.stat().st_mode & 0o222
""")
            stub.chmod(0o755)

    def invoke(self, *args):
        self.trace.write_text("")
        proc = subprocess.run(["bash", str(self.entry), *args], cwd=self.root,
                              env=self.env, capture_output=True, text=True, timeout=30)
        commands = [json.loads(line) for line in self.trace.read_text().splitlines()]
        return proc, commands

    def _git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], env=self.env, check=True,
                       capture_output=True, timeout=10)

    def _commit_quick_baseline(self, extra_paths=()):
        (self.root / ".gitignore").write_text("bin/\ntrace\nsync-build.sh\n")
        self._git("-c", "init.defaultBranch=master", "init")
        self._git("add", ".gitignore", "scripts/check-policy.sh", "scripts/run-policy-tests.py",
                  ".github/workflows/policy-ci.yml", *extra_paths)
        self._git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-m", "baseline")

    def _unittest_commands(self, commands):
        return [command for command in commands if command[:3] == ["python3", "-m", "unittest"]]

    def test_ci_matches_baseline_plus_mirror_check(self):
        proc, commands = self.invoke("ci", "--yuelink", str(self.source))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(commands, [DISCOVER, ["sync-build.sh", "--check", str(self.source)],
                                    *BASE_POLICY[1:]])

    def test_ci_runs_workflow_security_gate_when_present(self):
        (self.root / "scripts/check_workflow_security.py").write_text("# stub\n")
        proc, commands = self.invoke("ci", "--yuelink", str(self.source))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            commands,
            [
                DISCOVER,
                ["python3", "scripts/check_workflow_security.py"],
                ["sync-build.sh", "--check", str(self.source)],
                *BASE_POLICY[1:],
            ],
        )

    def test_quick_runs_discovery_and_workflow_lint(self):
        proc, commands = self.invoke("quick")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(commands, [DISCOVER, LINT])

    def test_removing_handle_check_breaks_golden_list(self):
        self.entry.write_text(self.entry.read_text().replace("python3 scripts/check_bot_handle.py", ":"))
        self.env["GITHUB_ACTIONS"] = "true"
        proc, commands = self.invoke("ci")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(commands.pop(1), ["sync-build.sh", "--check"])
        self.assertNotEqual(commands, BASE_POLICY)
        self.assertEqual(commands, [DISCOVER, LINT, SHELL])

    def test_wrong_actionlint_version_fails_before_checks(self):
        self.env["STUB_VERSION"] = "0.0.0"
        proc, commands = self.invoke("quick")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("requires actionlint 1.7.12", proc.stderr)
        self.assertEqual(commands, [])

    def test_default_archive_uses_origin_master_and_is_cleaned_up(self):
        repo = self.root / "Projects/yueto/yuelink"
        repo.mkdir(parents=True)

        def git(*args):
            subprocess.run(["git", "-C", str(repo), *args], env=self.env, check=True,
                           capture_output=True, timeout=10)

        git("init")
        marker = repo / "marker"
        marker.write_text("committed")
        git("add", "marker")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
        git("update-ref", "refs/remotes/origin/master", "HEAD")
        marker.write_text("local")
        self.env["CHECK_ARCHIVE"] = "1"
        proc, commands = self.invoke("ci")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(commands[1][:2], ["sync-build.sh", "--check"])
        self.assertFalse(Path(commands[1][2]).exists())
        self.assertEqual(marker.read_text(), "local")

    def test_git_worktree_rejects_escaped_tests_outside_top_level_tests_dir(self):
        top_test = self.root / "tests/test_top.py"
        top_test.parent.mkdir(parents=True)
        top_test.write_text(
            "import unittest\nclass TopTest(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
        )
        gate = self.root / "tests/fixtures/source-version-gate/version_gate.py"
        gate.parent.mkdir(parents=True)
        gate.write_text("def version():\n    return 1\n")

        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], env=self.env, check=True,
                           capture_output=True, timeout=10)

        git("init")
        git(
            "add",
            "scripts/check-policy.sh",
            "scripts/run-policy-tests.py",
            "tests/test_top.py",
            "tests/fixtures/source-version-gate/version_gate.py",
        )
        self.env["GITHUB_ACTIONS"] = "true"
        proc, _ = self.invoke("ci")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        for escaped_rel in (
            "scripts/test_escaped.py",
            "tests/nested/test_escaped.py",
            "tests/fixtures/test_escaped.py",
            "tests/fixtures/nested/test_escaped.py",
            "tests/fixtures/source-version-gate/hidden_test.py",
            "tests/fixtures/mytest.py",
        ):
            escaped = self.root / escaped_rel
            escaped.parent.mkdir(parents=True, exist_ok=True)
            escaped.write_text("def test_hidden():\n    assert True\n")
            git("add", escaped_rel)
            proc, _ = self.invoke("ci")
            self.assertEqual(proc.returncode, 1)
            self.assertIn(f"escaped execution: {escaped_rel}", proc.stderr)
            git("rm", "-f", "-q", escaped_rel)

    def test_quick_git_runs_sibling_imports_and_narrow_suite_selection(self):
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "__init__.py").write_text("")
        (tests / "test_helper.py").write_text("VALUE = 1\n")
        (tests / "test_consumer.py").write_text(
            "import unittest\n"
            "from test_helper import VALUE\n"
            "class ConsumerTests(unittest.TestCase):\n"
            "    def test_consumer(self):\n"
            "        self.assertEqual(VALUE, 1)\n"
        )
        (tests / "test_windows_desktop.py").write_text(
            "import unittest\n"
            "class WindowsDesktopTests(unittest.TestCase):\n"
            "    def test_fetch_windows_desktop_selected(self):\n"
            "        self.assertIn('fetch_windows_desktop', 'from scripts import fetch_windows_desktop')\n"
        )
        (tests / "test_record_ledger_after_golive.py").write_text(
            '"""--quick-generate-key"""\n'
            "import unittest\n"
            "class LedgerTests(unittest.TestCase):\n"
            "    def test_ledger(self):\n"
            "        pass\n"
        )
        (tests / "test_version_release_gates.py").write_text(
            '"""--quick-generate-key"""\n'
            "import unittest\n"
            "class SourceVersionTests(unittest.TestCase):\n"
            "    def test_source_version(self):\n"
            "        self.assertIn('source_version.py', 'scripts/source_version.py')\n"
            "class OpenPGPTrustTests(unittest.TestCase):\n"
            "    def test_openpgp(self):\n"
            "        self.fail('openpgp ran')\n"
            "class DriftTests(unittest.TestCase):\n"
            "    def test_drift(self):\n"
            "        self.fail('drift ran')\n"
        )
        self._commit_quick_baseline((
            "tests/__init__.py",
            "tests/test_helper.py",
            "tests/test_consumer.py",
            "tests/test_windows_desktop.py",
            "tests/test_record_ledger_after_golive.py",
            "tests/test_version_release_gates.py",
        ))
        (self.root / "scripts/consumer.py").write_text("# dirty\n")
        (self.root / "scripts/fetch_windows_desktop.py").write_text("# dirty\n")
        (self.root / "scripts/record-ledger-after-golive.sh").write_text("#!/bin/sh\ntrue\n")
        (self.root / "scripts/source_version.py").write_text("# dirty\n")
        self.env["STUB_EXEC_UNITTEST"] = "1"
        proc, _commands = self.invoke("quick")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        for name in (
            "test_consumer",
            "test_fetch_windows_desktop_selected",
            "test_ledger",
            "test_source_version",
            "SourceVersionTests",
        ):
            self.assertIn(name, output)
        self.assertNotIn("openpgp ran", output)
        self.assertNotIn("drift ran", output)

    def test_quick_git_test_failure_is_not_masked(self):
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_consumer.py").write_text(
            "import unittest\n"
            "class ConsumerTests(unittest.TestCase):\n"
            "    def test_consumer(self):\n"
            "        self.fail('boom')\n"
        )
        self._commit_quick_baseline(("tests/test_consumer.py",))
        (self.root / "scripts/consumer.py").write_text("# dirty\n")
        self.env["STUB_EXEC_UNITTEST"] = "1"
        proc, _commands = self.invoke("quick")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("boom", proc.stdout + proc.stderr)

    def test_quick_git_broad_basename_selects_nothing(self):
        tests = self.root / "tests"
        tests.mkdir()
        extras = []
        for index in range(13):
            name = f"tests/test_broad_{index:02d}.py"
            (self.root / name).write_text(f"# mentions broad_tool.py {index}\n")
            extras.append(name)
        self._commit_quick_baseline(extras)
        (self.root / "scripts/broad_tool.py").write_text("# dirty\n")
        proc, commands = self.invoke("quick")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._unittest_commands(commands), [])

    def test_quick_git_convention_keeps_dedicated_suite_when_basename_is_broad(self):
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_ci_check.py").write_text(
            "import unittest\n"
            "class CiCheckTests(unittest.TestCase):\n"
            "    def test_ci_check_selected(self):\n"
            "        pass\n"
        )
        extras = ["tests/test_ci_check.py"]
        for index in range(13):
            name = f"tests/test_extra_{index:02d}.py"
            (self.root / name).write_text("ci_check.py\n")
            extras.append(name)
        self._commit_quick_baseline(extras)
        (self.root / "scripts/ci_check.py").write_text("# dirty\n")
        proc, commands = self.invoke("quick")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self._unittest_commands(commands),
            [["python3", "-m", "unittest", "tests/test_ci_check.py", "-v"]],
        )

    def test_quick_git_class_scan_failure_fails_closed(self):
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_version_release_gates.py").write_text(
            '"""--quick-generate-key"""\n'
            "import unittest\n"
            "class SourceVersionTests(unittest.TestCase):\n"
            "    def test_source_version(self):\n"
            "        self.assertIn('source_version.py', 'scripts/source_version.py')\n"
        )
        self._commit_quick_baseline(("tests/test_version_release_gates.py",))
        (self.root / "scripts/source_version.py").write_text("# dirty\n")
        self.env["STUB_FAIL_CLASS_SCAN"] = "1"
        proc, commands = self.invoke("quick")
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self._unittest_commands(commands), [])

    def test_quick_git_class_scan_keeps_behavioral_cases_from_shared_file(self):
        tests = self.root / "tests"
        tests.mkdir()
        shutil.copy2(ROOT / "tests/test_version_release_gates.py", tests / "test_version_release_gates.py")
        self._commit_quick_baseline(("tests/test_version_release_gates.py",))
        (self.root / "scripts/source_version.py").write_text("# dirty\n")
        (self.root / "scripts/release_drift.py").write_text("# dirty\n")
        (self.root / "scripts/release-drift.sh").write_text("#!/bin/sh\ntrue\n")
        proc, commands = self.invoke("quick")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        unittest_commands = self._unittest_commands(commands)
        self.assertEqual(len(unittest_commands), 1, commands)
        args = unittest_commands[0]
        for case in (
            "tests.test_version_release_gates.SourceVersionTests",
            "tests.test_version_release_gates.DriftTests",
            "tests.test_version_release_gates.SourceServiceIntegrationTests",
        ):
            self.assertIn(case, args)
        for case in (
            "tests.test_version_release_gates.OpenPGPTrustTests",
            "tests.test_version_release_gates.ReleaseChangelogTests",
            "tests.test_version_release_gates.SourceTagTests",
            "tests.test_version_release_gates.WiringTests",
            "tests/test_version_release_gates.py",
        ):
            self.assertNotIn(case, args)

    def test_quick_git_whole_file_subsumes_class_ids(self):
        tests = self.root / "tests"
        tests.mkdir()
        gate = tests / "test_version_release_gates.py"
        gate.write_text(
            '"""--quick-generate-key"""\n'
            "import unittest\n"
            "class SourceVersionTests(unittest.TestCase):\n"
            "    def test_source_version(self):\n"
            "        self.assertIn('source_version.py', 'scripts/source_version.py')\n"
        )
        self._commit_quick_baseline(("tests/test_version_release_gates.py",))
        (self.root / "scripts/source_version.py").write_text("# dirty\n")
        gate.write_text(gate.read_text() + "# touched\n")
        proc, commands = self.invoke("quick")
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        unittest_commands = self._unittest_commands(commands)
        self.assertEqual(len(unittest_commands), 1, commands)
        args = unittest_commands[0]
        self.assertIn("tests/test_version_release_gates.py", args)
        self.assertNotIn("tests.test_version_release_gates.SourceVersionTests", args)


if __name__ == "__main__":
    unittest.main()
