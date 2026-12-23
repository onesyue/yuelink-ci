"""Release test and build steps must carry a named timeout."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import check_step_timeouts as guard

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts/check_step_timeouts.py"


def run_checker(*args, cwd=ROOT):
    return subprocess.run(
        [sys.executable, str(CHECKER), *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def run_text(workflow):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "workflow.yml"
        path.write_text(workflow, encoding="utf-8")
        return run_checker(str(path))


def sample(run, timeout=None, minutes="90", job_timeout=None, env_name="SAMPLE_STEP_TIMEOUT_MINUTES"):
    timeout_line = "" if timeout is None else f"        timeout-minutes: {timeout}\n"
    job_line = "" if job_timeout is None else f"    timeout-minutes: {job_timeout}\n"
    return (
        "env:\n"
        f"  {env_name}: '{minutes}'\n"
        "jobs:\n"
        "  build:\n"
        f"{job_line}"
        "    steps:\n"
        "      - name: Build sample\n"
        f"{timeout_line}"
        "        run: |\n"
        f"          {run}\n"
    )


class StepTimeoutTests(unittest.TestCase):
    def test_cli_accepts_the_release_workflows(self):
        result = run_checker()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")

    def test_default_scan_is_only_the_three_release_workflows(self):
        self.assertEqual(
            [path.name for path in guard.DEFAULT_WORKFLOWS],
            ["build-matrix.yml", "validate.yml", "build.yml"],
        )
        checked, errors = guard.check_paths(guard.DEFAULT_WORKFLOWS)
        self.assertEqual(errors, [])
        # Seven platform build/test steps, the release gates, and one coverage shard.
        self.assertEqual(checked, 9)

    def test_removing_a_matrix_build_timeout_fails(self):
        original = (ROOT / ".github/workflows/build-matrix.yml").read_text(encoding="utf-8")
        needle = "        timeout-minutes: ${{ fromJSON(env.RELEASE_BUILD_STEP_TIMEOUT_MINUTES) }}\n"
        self.assertGreaterEqual(original.count(needle), 7)
        result = run_text(original.replace(needle, "", 1))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Build APKs (split-per-abi + universal)", result.stderr)
        self.assertIn("must reference a named step timeout", result.stderr)

    def test_removing_validate_gate_timeouts_fails(self):
        original = (ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8")
        cases = (
            (
                "        timeout-minutes: ${{ fromJSON(env.RELEASE_PREFLIGHT_STEP_TIMEOUT_MINUTES) }}\n",
                "Run in-workflow release gates",
            ),
            (
                "        timeout-minutes: ${{ fromJSON(env.COVERAGE_SHARD_STEP_TIMEOUT_MINUTES) }}\n",
                "Run one coverage shard",
            ),
        )
        for needle, name in cases:
            with self.subTest(name=name):
                self.assertEqual(original.count(needle), 1)
                result = run_text(original.replace(needle, "", 1))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)
                self.assertIn("must reference a named step timeout", result.stderr)

    def test_heavy_commands_require_a_named_budget(self):
        reference = "${{ fromJSON(env.SAMPLE_STEP_TIMEOUT_MINUTES) }}"
        commands = (
            "bash scripts/ci/release_preflight.sh",
            "bash scripts/ci/run_flutter_coverage.sh",
            "flutter build apk",
            "flutter test",
            "go test ./...",
            "go build -o out ./...",
        )
        for command in commands:
            with self.subTest(command=command):
                missing = run_text(sample(command))
                self.assertNotEqual(missing.returncode, 0)
                self.assertIn("Build sample", missing.stderr)
                integer = run_text(sample(command, timeout="90"))
                self.assertNotEqual(integer.returncode, 0)
                self.assertIn("must reference a named step timeout", integer.stderr)
                named = run_text(sample(command, timeout=reference))
                self.assertEqual(named.returncode, 0, named.stderr)

    def test_a_preflight_filename_mention_is_not_a_heavy_step(self):
        workflow = """
jobs:
  preflight:
    steps:
      - name: Place coverage outside preflight when the source allows it
        run: |
          if grep -q 'COVERAGE_EXTERNAL' scripts/ci/release_preflight.sh; then
            echo external=1
          fi
          # bash scripts/ci/release_preflight.sh
"""
        result = run_text(workflow)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no test or build steps found", result.stderr)

    def test_undefined_or_nonpositive_budget_is_rejected(self):
        reference = "${{ fromJSON(env.SAMPLE_STEP_TIMEOUT_MINUTES) }}"
        undefined = run_text(sample("go test ./...", timeout=reference, env_name="OTHER_STEP_TIMEOUT_MINUTES"))
        self.assertNotEqual(undefined.returncode, 0)
        self.assertIn("workflow env does not define SAMPLE_STEP_TIMEOUT_MINUTES", undefined.stderr)
        for minutes in ("0", "01", "+1", "361", "1.5"):
            with self.subTest(minutes=minutes):
                result = run_text(sample("flutter build apk", timeout=reference, minutes=minutes))
                self.assertNotEqual(result.returncode, 0)

    def test_step_budget_must_be_below_the_job(self):
        reference = "${{ fromJSON(env.SAMPLE_STEP_TIMEOUT_MINUTES) }}"
        blocked = run_text(sample("go build ./...", timeout=reference, minutes="30", job_timeout="30"))
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("must be below job timeout-minutes (30)", blocked.stderr)
        allowed = run_text(sample("go build ./...", timeout=reference, minutes="29", job_timeout="30"))
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_sensitive_budget_names_are_not_echoed(self):
        reference = "${{ fromJSON(env.SECRET_STEP_TIMEOUT_MINUTES) }}"
        result = run_text(sample(
            "go test ./...",
            timeout=reference,
            minutes="0",
            env_name="SECRET_STEP_TIMEOUT_MINUTES",
        ))
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("SECRET_STEP_TIMEOUT_MINUTES", result.stderr)
        self.assertIn("step timeout variable", result.stderr)

    def test_step_names_with_shell_metacharacters_are_not_echoed(self):
        workflow = sample("go test ./...").replace("Build sample", "Build $(uname)")
        result = run_text(workflow)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("$(uname)", result.stderr)
        self.assertIn("build / step 1:", result.stderr)

    def test_duplicate_workflow_keys_are_rejected(self):
        workflow = """
jobs:
  build:
    steps:
      - name: Build sample
        name: Build sample again
        run: go test ./...
"""
        result = run_text(workflow)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid workflow YAML", result.stderr)

    def test_explicit_path_does_not_scan_the_other_release_workflows(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "build.yml"
            path.write_text(sample("echo policy only"), encoding="utf-8")
            isolated = run_checker(str(path))
            self.assertIn("no test or build steps found", isolated.stderr)
            self.assertNotIn("Build APKs", isolated.stderr)


if __name__ == "__main__":
    unittest.main()
