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

    def test_ci_matches_baseline_plus_mirror_check(self):
        proc, commands = self.invoke("ci", "--yuelink", str(self.source))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(commands, [DISCOVER, ["sync-build.sh", "--check", str(self.source)],
                                    *BASE_POLICY[1:]])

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

    def test_pytest_script_tests_fail_closed_when_pytest_unavailable_and_locate_venv(self):
        script_test = self.root / "scripts/test_sample_diag.py"
        script_test.write_text("import pytest\n\ndef test_ok():\n    assert True\n")
        python_stub = self.root / "bin/python3"
        python_stub.write_text(f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
command = [Path(sys.argv[0]).name, *sys.argv[1:]]
if sys.argv[1:3] == ["-c", "import pytest"]:
    sys.exit(1)
with open(os.environ["TRACE"], "a") as trace:
    print(json.dumps(command), file=trace)
""")
        python_stub.chmod(0o755)
        self.env["GITHUB_ACTIONS"] = "true"
        self.env["PATH"] = f"{self.root / 'bin'}:/usr/bin:/bin"
        self.env["YUELINK_POLICY_NO_FALLBACK_VENV"] = "1"
        proc, _ = self.invoke("ci")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("policy requires pytest to run: scripts/test_sample_diag.py", proc.stderr)

        self.env.pop("YUELINK_POLICY_NO_FALLBACK_VENV", None)
        venv_python = self.root / ".venvs/yueto/bin/python"
        venv_python.parent.mkdir(parents=True)
        venv_python.write_text(f"""#!{sys.executable}
import json, os, sys
if sys.argv[1:3] == ["-c", "import pytest"]:
    sys.exit(0)
with open(os.environ["TRACE"], "a") as trace:
    print(json.dumps([sys.argv[0], *sys.argv[1:]]), file=trace)
""")
        venv_python.chmod(0o755)
        proc, commands = self.invoke("ci")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            [str(venv_python), "-m", "pytest", "-q", "-p", "no:cacheprovider", "scripts/test_sample_diag.py"],
            commands,
        )

    def test_git_worktree_discovers_nested_script_tests_and_rejects_escaped_tests(self):
        nested = self.root / "scripts/flutter_coverage/test_diagnostics.py"
        nested.parent.mkdir(parents=True)
        nested.write_text("import pytest\n\ndef test_nested():\n    assert True\n")
        top_test = self.root / "tests/test_top.py"
        top_test.parent.mkdir(parents=True)
        top_test.write_text(
            "import unittest\nclass TopTest(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
        )

        def git(*args):
            subprocess.run(["git", "-C", str(self.root), *args], env=self.env, check=True,
                           capture_output=True, timeout=10)

        git("init")
        git(
            "add",
            "scripts/check-policy.sh",
            "scripts/run-policy-tests.py",
            "scripts/flutter_coverage/test_diagnostics.py",
            "tests/test_top.py",
        )
        self.env["GITHUB_ACTIONS"] = "true"
        proc, commands = self.invoke("ci")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(
            ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider", "scripts/flutter_coverage/test_diagnostics.py"],
            commands,
        )

        escaped = self.root / "tests/nested/test_escaped.py"
        escaped.parent.mkdir(parents=True)
        escaped.write_text("def test_hidden():\n    assert True\n")
        git("add", "tests/nested/test_escaped.py")
        proc, _ = self.invoke("ci")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("escaped execution: tests/nested/test_escaped.py", proc.stderr)
