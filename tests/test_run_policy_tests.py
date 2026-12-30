"""Unit tests for the parallel policy test runner and policy-ci lockfile/gating."""

from __future__ import annotations

import importlib.util
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "scripts" / "run-policy-tests.py"
SPEC = importlib.util.spec_from_file_location("yuelink_run_policy_tests", RUNNER_PATH)
assert SPEC is not None and SPEC.loader is not None
RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER)


class ParallelPolicyRunnerTests(unittest.TestCase):
    def test_parallel_runner_executes_all_modules_in_deterministic_order(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            for name, count in (("test_zeta", 2), ("test_alpha", 1)):
                cases = "\n".join(
                    f"    def test_{idx}(self):\n        self.assertTrue(True)\n"
                    for idx in range(count)
                )
                (tests_dir / f"{name}.py").write_text(
                    "import unittest\n"
                    f"class Case(unittest.TestCase):\n{cases}",
                    encoding="utf-8",
                )
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = RUNNER.run_policy_tests(
                    tests_dir, cwd=root, workers=2, python_exe=sys.executable
                )
            self.assertEqual(rc, 0, err.getvalue())
            lines = out.getvalue().splitlines()
            self.assertTrue(lines[0].startswith("ok test_alpha (1 tests,"))
            self.assertTrue(lines[1].startswith("ok test_zeta (2 tests,"))
            self.assertEqual(lines[2], "policy tests ok: 2 modules, 3 tests")

            sharded_out = io.StringIO()
            with redirect_stdout(sharded_out), redirect_stderr(io.StringIO()):
                sharded_rc = RUNNER.run_policy_tests(
                    tests_dir,
                    cwd=root,
                    workers=2,
                    python_exe=sys.executable,
                    shard_from=2,
                    shard_size=1,
                )
            self.assertEqual(sharded_rc, 0)
            self.assertIn("policy tests ok: 2 modules, 3 tests", sharded_out.getvalue())

    def test_parallel_runner_fails_closed_on_zero_modules_zero_cases_or_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            empty_dir = root / "empty"
            empty_dir.mkdir()
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                self.assertEqual(
                    RUNNER.run_policy_tests(empty_dir, cwd=root, python_exe=sys.executable),
                    1,
                )
            self.assertIn("found no test modules", err.getvalue())

            zero_cases_dir = root / "zero"
            zero_cases_dir.mkdir()
            (zero_cases_dir / "test_empty.py").write_text("X = 1\n", encoding="utf-8")
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(
                    RUNNER.run_policy_tests(zero_cases_dir, cwd=root, python_exe=sys.executable),
                    1,
                )
            self.assertIn("FAIL test_empty", out.getvalue())

            failing_dir = root / "failing"
            failing_dir.mkdir()
            (failing_dir / "test_ok.py").write_text(
                "import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): pass\n",
                encoding="utf-8",
            )
            (failing_dir / "test_bad.py").write_text(
                "import unittest\nclass Bad(unittest.TestCase):\n    def test_bad(self): self.fail('boom')\n",
                encoding="utf-8",
            )
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(
                    RUNNER.run_policy_tests(
                        failing_dir, cwd=root, workers=2, python_exe=sys.executable
                    ),
                    1,
                )
            self.assertIn("FAIL test_bad", out.getvalue())
            self.assertIn("policy tests failed: 1 of 2 modules", err.getvalue())

    def test_parallel_runner_does_not_drop_subclass_or_mixin_tests_when_sharding(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_subclass.py").write_text(
                "import unittest\n"
                "class Base(unittest.TestCase):\n"
                "    def test_a(self): self.assertTrue(True)\n"
                "    def test_b(self): self.assertTrue(True)\n"
                "class Child(Base):\n"
                "    def test_child_failure(self): self.fail('subclass ran')\n",
                encoding="utf-8",
            )
            (tests_dir / "test_mixin.py").write_text(
                "import unittest\n"
                "class Mixin:\n"
                "    def test_from_mixin(self): self.fail('mixin ran')\n"
                "class Combined(Mixin, unittest.TestCase):\n"
                "    def test_a(self): self.assertTrue(True)\n"
                "    def test_b(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            self.assertIsNone(RUNNER._shardable_targets(tests_dir / "test_subclass.py", split_from=2))
            self.assertIsNone(RUNNER._shardable_targets(tests_dir / "test_mixin.py", split_from=2))
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = RUNNER.run_policy_tests(
                    tests_dir,
                    cwd=root,
                    workers=2,
                    python_exe=sys.executable,
                    shard_from=2,
                    shard_size=1,
                )
            self.assertEqual(rc, 1)
            self.assertIn("FAIL test_subclass", out.getvalue())
            self.assertIn("FAIL test_mixin", out.getvalue())
            self.assertIn("subclass ran", out.getvalue())
            self.assertIn("mixin ran", out.getvalue())


class PolicyCiSupplyChainAndLaneGatingTests(unittest.TestCase):
    def test_policy_ci_uses_hashed_lockfile_without_duplicate_flag_step(self) -> None:
        workflow_path = ROOT / ".github" / "workflows" / "policy-ci.yml"
        text = workflow_path.read_text(encoding="utf-8")
        document = yaml.safe_load(text)
        steps = document["jobs"]["manifest_contract"]["steps"]
        step_names = [step.get("name") for step in steps]
        self.assertNotIn("Check reviewed CI and release switches", step_names)

        install = next(step for step in steps if step.get("name") == "Install policy test dependencies")
        self.assertIn(
            "--require-hashes --only-binary=:all: -r policy/requirements-policy.txt",
            install["run"],
        )

        lockfile = (ROOT / "policy" / "requirements-policy.txt").read_text(encoding="utf-8")
        logical_lines: list[str] = []
        current = ""
        for raw_line in lockfile.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.endswith("\\"):
                current += stripped[:-1].strip() + " "
            else:
                logical_lines.append((current + stripped).strip())
                current = ""
        self.assertGreaterEqual(len(logical_lines), 6)
        names = set()
        for entry in logical_lines:
            pkg = entry.split()[0].split("==")[0]
            names.add(pkg)
            self.assertIn("--hash=sha256:", entry)
        self.assertTrue({"PyYAML", "pytest", "iniconfig", "packaging", "pluggy", "pygments"} <= names)

    def test_live_manifest_fetch_is_gated_away_from_offline_lane_pushes(self) -> None:
        document = yaml.safe_load((ROOT / ".github" / "workflows" / "policy-ci.yml").read_text(encoding="utf-8"))
        steps = document["jobs"]["manifest_contract"]["steps"]
        live = next(step for step in steps if step.get("name") == "Verify current live signed manifest")
        condition = live.get("if", "")
        self.assertIn("github.event_name == 'push' && github.ref == 'refs/heads/master'", condition)
        self.assertIn("github.event_name == 'schedule'", condition)
        self.assertIn("github.event_name == 'workflow_dispatch'", condition)
        self.assertNotIn("lane/", condition)


if __name__ == "__main__":
    unittest.main()
