"""Offline gate for YueLink generated panel client OpenAPI drift."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_openapi_panel_drift as gate  # noqa: E402

VALIDATE = ROOT / ".github" / "workflows" / "validate.yml"
DRIFT_STEP_NAME = "Check generated panel client OpenAPI drift"
SCRIPT_PATH = ROOT / "scripts" / "check_openapi_panel_drift.py"

# RFC 5737 documentation address. Fixtures cite the gate constant and never dial it.
TEST_NET_1_HOST = gate.TEST_NET_1_HOST


def _write_real(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _complete_tree(root: Path, checker: str) -> None:
    tool = root / gate.OPENAPI_TOOL_DIR
    tool.mkdir(parents=True)
    for name in gate.REQUIRED_TOOL_FILES:
        if name == gate.DRIFT_SCRIPT_NAME:
            body = checker
        elif name == gate.SOURCE_FILE_NAME:
            body = json.dumps({"documentation_host": TEST_NET_1_HOST}) + "\n"
        else:
            body = "{}\n"
        _write_real(tool / name, body)
    _write_real(
        root / gate.GENERATED_PANEL_CLIENT,
        f"// synthetic panel client {TEST_NET_1_HOST}\n",
    )


def _run_cli(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), str(root)],
        check=False,
        capture_output=True,
        text=True,
    )


class OpenApiPanelDriftTest(unittest.TestCase):
    def test_absent_tool_directory_skips_without_running_a_checker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _write_real(root / "tool" / "automation" / "release_guard.dart", "// older tree\n")
            with patch.object(gate.subprocess, "run", side_effect=AssertionError("ran")):
                code = gate.check_root(root)
            result = _run_cli(root)
        self.assertEqual(code, 0)
        self.assertEqual(result.returncode, 0)
        self.assertIn(gate.SKIP_MESSAGE, result.stdout)
        self.assertNotIn(gate.FAIL_PREFIX, result.stderr)
        self.assertEqual(TEST_NET_1_HOST, "192.0.2.10")

    def test_partial_directory_fails_and_does_not_run(self) -> None:
        cases = ("empty", "source-only", "symlink-dir", "symlink-script", "regular-file", "no-client")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                ran = root / "should-not-run"
                checker = "from pathlib import Path\nPath(%r).write_text('ran')\n" % str(ran)
                if case == "empty":
                    (root / gate.OPENAPI_TOOL_DIR).mkdir(parents=True)
                elif case == "source-only":
                    _write_real(root / gate.OPENAPI_TOOL_DIR / gate.SOURCE_FILE_NAME, "{}\n")
                elif case == "symlink-dir":
                    target = root / "elsewhere"
                    _complete_tree(target, checker)
                    (root / "tool").mkdir()
                    (root / gate.OPENAPI_TOOL_DIR).symlink_to(target / gate.OPENAPI_TOOL_DIR, target_is_directory=True)
                elif case == "symlink-script":
                    _complete_tree(root, checker)
                    script = root / gate.OPENAPI_TOOL_DIR / gate.DRIFT_SCRIPT_NAME
                    script.unlink()
                    script.symlink_to(root / gate.OPENAPI_TOOL_DIR / gate.GENERATOR_SCRIPT_NAME)
                elif case == "regular-file":
                    _write_real(root / gate.OPENAPI_TOOL_DIR, "not-a-directory\n")
                else:
                    _complete_tree(root, checker)
                    (root / gate.GENERATED_PANEL_CLIENT).unlink()
                with patch.object(gate.subprocess, "run", side_effect=AssertionError("ran")):
                    code = gate.check_root(root)
                result = _run_cli(root)
                self.assertEqual(code, 1)
                self.assertEqual(result.returncode, 1)
                self.assertIn("partial", result.stderr)
                self.assertNotIn(gate.SKIP_MESSAGE, result.stdout)
                self.assertFalse(ran.exists())
                if case == "no-client":
                    self.assertIn(gate.GENERATED_PANEL_CLIENT.as_posix(), result.stderr)
                if case == "source-only":
                    self.assertIn(gate.DRIFT_SCRIPT_NAME, result.stderr)

    def test_complete_tree_runs_the_source_checker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_tree(
                root,
                "import sys\n"
                "sys.stdout.write('OK synthetic\\n')\n"
                "raise SystemExit(0)\n",
            )
            source = (root / gate.OPENAPI_TOOL_DIR / gate.SOURCE_FILE_NAME).read_text(encoding="utf-8")
            self.assertIn(TEST_NET_1_HOST, source)
            self.assertIn(TEST_NET_1_HOST, (root / gate.GENERATED_PANEL_CLIENT).read_text(encoding="utf-8"))
            captured: dict[str, object] = {}

            def fake_run(argv, cwd, check, timeout):
                captured["argv"] = argv
                captured["cwd"] = cwd
                captured["check"] = check
                captured["timeout"] = timeout
                return subprocess.CompletedProcess(argv, 0)

            with patch.object(gate.subprocess, "run", fake_run):
                code = gate.check_root(root)
            result = _run_cli(root)
        script = root / gate.OPENAPI_TOOL_DIR / gate.DRIFT_SCRIPT_NAME
        self.assertEqual(code, 0)
        self.assertEqual(captured["argv"], [sys.executable, str(script)])
        self.assertEqual(captured["cwd"], root)
        self.assertIs(captured["check"], False)
        self.assertEqual(captured["timeout"], gate.OPENAPI_DRIFT_TIMEOUT_SECONDS)
        self.assertEqual(result.returncode, 0)
        self.assertIn("OK synthetic", result.stdout)

    def test_checker_failure_and_timeout_stay_failures(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _complete_tree(
                root,
                "import sys\n"
                "sys.stderr.write('generated panel client drifted from the pinned OpenAPI slice\\n')\n"
                "raise SystemExit(1)\n",
            )
            result = _run_cli(root)

            def expire(argv, cwd, check, timeout):
                raise subprocess.TimeoutExpired(argv, timeout)

            with patch.object(gate.subprocess, "run", expire):
                timed_out = gate.check_root(root)
        self.assertEqual(result.returncode, 1)
        self.assertIn("generated panel client drifted", result.stderr)
        self.assertEqual(timed_out, gate.TIMEOUT_EXIT_CODE)

    def test_usage_rejects_a_missing_root(self) -> None:
        self.assertEqual(gate.main([]), 2)
        self.assertEqual(gate.main(["--help"]), 2)
        self.assertEqual(gate.main(["one", "two"]), 2)
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "absent"
            self.assertEqual(gate.main([str(missing)]), 2)

    def test_validate_preflight_runs_the_gate_after_flutter(self) -> None:
        document = yaml.safe_load(VALIDATE.read_text(encoding="utf-8"))
        steps = document["jobs"]["preflight"]["steps"]
        names = [step.get("name") for step in steps]
        uses = [str(step.get("uses", "")) for step in steps]
        drift_at = names.index(DRIFT_STEP_NAME)
        flutter_at = next(index for index, item in enumerate(uses) if "setup-flutter@" in item)
        tools_at = names.index("Checkout exact public preflight tools")
        step = steps[drift_at]
        self.assertGreater(drift_at, flutter_at)
        self.assertGreater(drift_at, tools_at)
        self.assertNotIn("if", step)
        self.assertNotIn("${{", step["run"])
        self.assertIn("check_openapi_panel_drift.py", step["run"])
        self.assertIn('"$GITHUB_WORKSPACE"', step["run"])
        self.assertIn("canonical-tools/scripts", step["env"]["YUELINK_CI_TOOLS_DIR"])
        self.assertIn("set -euo pipefail", step["run"])


if __name__ == "__main__":
    unittest.main()
