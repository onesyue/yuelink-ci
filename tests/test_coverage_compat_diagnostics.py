"""Synthetic offline checks for the coverage and compatibility tools."""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli(name, *args):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / f"{name}.py"), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def ledger():
    return {
        "schema": 1,
        "upstream": {
            "channel": "Meta",
            "base": "a" * 40,
            "assessed_meta_head": "b" * 40,
            "stable_tag": "v1.0.0",
            "latest_stable_tag": "v1.1.0",
        },
        "fork": {"pinned_head": "c" * 40, "ahead_by": 1, "behind_by": 0},
        "commit_order": ["c" * 40],
        "runtime_commits": [{"sha": "c" * 40, "intent": "示例补丁"}],
        "assurance_commits": [],
        "backport_commits": [],
        "retired_backports": [],
    }


class OfflineTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path


class AdmissionTests(OfflineTests):
    def test_coverage_tools_distinguish_usage_mismatch_and_match(self):
        sha = "a" * 40
        for args, status in (
            ([], 2),
            ([sha] * 3, 2),
            (["", ""], 1),
            ([sha, "b" * 40], 1),
            ([sha] * 2, 0),
        ):
            result = cli("coverage_tools", *args)
            self.assertEqual(result.returncode, status)
            self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(load("coverage_tools").coverage_tools_ready(None, None))

    def test_mihomo_does_not_accept_boolean_or_float_schema(self):
        checker = load("check-mihomo-upgrade-compat")
        for schema in (True, 1.0):
            with self.subTest(schema=schema):
                with self.assertRaisesRegex(checker.CompatError, "schema"):
                    checker.inspect(dict(ledger(), schema=schema))
                path = self.write("floor", {"schema": schema, "patch_ids": ["d" * 40]})
                with self.assertRaisesRegex(checker.CompatError, "schema"):
                    checker.load_floor(path)

    def test_mihomo_corrupt_input_is_a_controlled_failure(self):
        checker = load("check-mihomo-upgrade-compat")
        path = self.root / "private-input"
        for data in (b"\xff", b'{"n":NaN}', b'{"private-input":1,"private-input":2}'):
            path.write_bytes(data)
            for reader in (checker.load_ledger, checker.load_floor):
                with (
                    self.subTest(reader=reader.__name__),
                    self.assertRaises(checker.CompatError),
                ):
                    reader(path)
            result = cli("check-mihomo-upgrade-compat", "--ledger", path)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("Traceback", result.stderr)
            self.assertNotIn(path.name, result.stderr)

    def test_mihomo_cannot_silently_skip_requested_checks(self):
        path = self.write("ledger", ledger())
        for args, status in (
            (["--ledger", path, "--gitlink", ""], 1),
            (["--source-root", self.root, "--ledger", path], 2),
            (["--source-root", self.root, "--gitlink", "c" * 40], 2),
            (["--ledger", path, "--floor", path], 1),
        ):
            with self.subTest(status=status):
                result = cli("check-mihomo-upgrade-compat", *args)
                self.assertEqual(result.returncode, status)
                self.assertNotIn("PASS", result.stdout)
        result = cli(
            "check-mihomo-upgrade-compat", "--ledger", path, "--gitlink", "c" * 40
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("未核验", result.stdout)


class FlagTests(OfflineTests):
    def setUp(self):
        super().setUp()
        self.flags = load("check_flag_manifest")
        (self.root / "policy").mkdir()
        self.manifest = self.write(
            "policy/flags.json", {"workflows": {}, "variables": {}}
        )
        self.workflows = self.root / ".github/workflows"
        self.workflows.mkdir(parents=True)
        (self.workflows / "build.yml").write_text("name: build\n", encoding="utf-8")

    def test_both_yaml_suffixes_are_checked_in_stable_order(self):
        path = self.workflows / "other.yaml"
        for keys in ("SKIP_Z: '1', SKIP_A: '0'", "SKIP_A: '0', SKIP_Z: '1'"):
            path.write_text("env: {" + keys + "}", encoding="utf-8")
            self.assertEqual(
                self.flags.check(self.root),
                [
                    "other.yaml env SKIP_A: missing manifest row",
                    "other.yaml env SKIP_Z: missing manifest row",
                ],
            )

    def test_invalid_or_ambiguous_workflows_are_rejected(self):
        for data in (b"", b"[]", b"{}", b"\xff", b"env: {MODE: 1, MODE: normal}"):
            (self.workflows / "build.yml").write_bytes(data)
            with self.subTest(data=data):
                self.assertTrue(self.flags.check(self.root))

    def test_corrupt_manifest_returns_bounded_diagnostics(self):
        for data in (
            b"\xff",
            b"[]",
            b'{"workflows":null,"variables":{}}',
            b'{"workflows":{},"workflows":{},"variables":{}}',
            b'{"workflows":{},"variables":{"X":{"env_workflows":""}}}',
        ):
            self.manifest.write_bytes(data)
            with self.subTest(data=data):
                self.assertEqual(
                    self.flags.check(self.root), ["开关清单无效或无法读取"]
                )

    def test_invalid_variable_bindings_and_script_paths_fail_closed(self):
        variable = {
            "env_workflows": [],
            "workflow_default": "",
            "constant": "SETTING",
            "script": "missing.py",
            "script_default": "",
        }
        for change in (
            {"env_workflows": ["build.yml", "build.yml"]},
            {"script": "../other.py"},
            {"constant": None},
            {},
        ):
            self.write(
                "policy/flags.json",
                {"workflows": {}, "variables": {"X": variable | change}},
            )
            with self.subTest(change=change):
                errors = self.flags.check(self.root)
                self.assertTrue(any("开关清单" in error for error in errors))


class DiagnosticTests(OfflineTests):
    def setUp(self):
        super().setUp()
        self.rows = [
            ["lib/example.dart", "DA", "1", False],
            ["lib/example.dart", "DA", "1", True],
            ["lib/example.dart", "DA", "2", False],
            ["lib/example.dart", "BRDA", "2,0,0", False],
            ["lib/example.dart", "FNDA", "main", False],
        ]
        self.before = self.write("before", self.rows)
        self.after = self.write(
            "after", self.rows + [["lib/example.dart", "DA", "2", True]]
        )
        self.ledger = self.write("ledger", ledger())

    def run_tool(self, *extra, actual="a" * 40):
        return cli(
            "coverage_compat_diagnostics",
            "--before",
            self.before,
            "--after",
            self.after,
            "--ledger",
            self.ledger,
            "--expected-baseline",
            "a" * 40,
            "--actual-baseline",
            actual,
            *extra,
        )

    def test_deterministic_read_only_summary_uses_line_counters_only(self):
        def inputs():
            return {
                p.name: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.root.iterdir()
            }

        snapshot = inputs()
        result = self.run_tool("--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(inputs(), snapshot)
        data = json.loads(result.stdout)
        self.assertEqual(
            data,
            {
                "schema": 1,
                "baseline": {"drift": False},
                "compat": {
                    "scope": "ledger_only",
                    "findings": [],
                    "gitlink_checked": False,
                    "transition_checked": False,
                },
                "coverage": {
                    "before": {"covered": 1, "lines": 2},
                    "after": {"covered": 2, "lines": 2},
                    "delta_pp": 50.0,
                    "decreased": False,
                },
            },
        )
        self.assertEqual(result.stdout, json.dumps(data, sort_keys=True) + "\n")
        self.write("before", self.rows[::-1])
        self.write("ledger", dict(reversed(list(ledger().items()))))
        self.assertEqual(result.stdout, self.run_tool("--json").stdout)
        self.assertIn("合同基线一致", self.run_tool().stdout)

    def test_sorted_findings_and_baseline_drift_are_not_a_pass(self):
        prior = ledger()
        prior["upstream"]["stable_tag"] = "v0.9.0"
        args = [
            "--previous-ledger",
            self.write("previous", prior),
            "--gitlink",
            "d" * 40,
        ]
        result = self.run_tool("--json", *args, actual="e" * 40)
        self.assertEqual(result.returncode, 1)
        data = json.loads(result.stdout)
        self.assertEqual(
            data["compat"]["findings"], ["gitlink_mismatch", "invalid_transition"]
        )
        self.assertTrue(data["compat"]["gitlink_checked"])
        self.assertTrue(data["compat"]["transition_checked"])
        self.assertTrue(data["baseline"]["drift"])
        human = self.run_tool(*args, actual="e" * 40)
        self.assertEqual(human.returncode, 1)
        self.assertIn("子模块提交与账本不符", human.stdout)
        self.assertIn("合同基线发生偏移", human.stdout)
        self.assertIn("未核验", human.stdout)
        self.assertEqual(len(human.stdout.splitlines()), 3)
        self.assertNotIn("e" * 40, human.stdout + result.stdout)

    def test_each_problem_independently_sets_exit_status(self):
        self.assertEqual(self.run_tool(actual="f" * 40).returncode, 1)
        self.write("ledger", dict(ledger(), schema=False))
        result = self.run_tool(
            "--json", "--gitlink", "c" * 40, "--previous-ledger", self.ledger
        )
        self.assertEqual(result.returncode, 1)
        compat = json.loads(result.stdout)["compat"]
        self.assertEqual(
            compat["findings"], ["invalid_ledger", "invalid_previous_ledger"]
        )
        self.assertFalse(compat["gitlink_checked"])
        self.assertFalse(compat["transition_checked"])
        self.write("ledger", ledger())
        self.write("after", [self.rows[0]])
        result = self.run_tool("--json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["coverage"]["delta_pp"], -50.0)

    def test_no_line_data_is_not_zero_percent_or_success(self):
        for name, rows in (("before", []), ("after", self.rows[3:])):
            self.write("before", self.rows)
            self.write(name, rows)
            result = self.run_tool("--json")
            self.assertEqual(result.returncode, 1)
            self.assertIsNone(json.loads(result.stdout)["coverage"]["delta_pp"])
            self.assertIn("无法比较", self.run_tool().stdout)

    def test_invalid_inputs_are_not_echoed_or_partially_reported(self):
        for rows in (
            None,
            {},
            [None],
            [self.rows[1]],
            [self.rows[0]] * 2,
            [["lib/example.dart", "DA", "1", 1]],
            [["lib/example.dart", "DA", "0", False]],
            [["lib/../private-input", "DA", "1", False]],
        ):
            self.write("before", rows)
            with self.subTest(rows=rows):
                self.assert_invalid(self.run_tool("--json"))
        self.write("before", self.rows)
        self.assert_invalid(self.run_tool("--json", actual="private-input"))
        self.assert_invalid(self.run_tool("--gitlink", "private-input"))
        self.assert_invalid(
            self.run_tool("--previous-ledger", self.root / "private-input")
        )
        self.assert_invalid(self.run_tool("--private-input"))
        self.ledger.write_bytes(b"\xff")
        self.assert_invalid(self.run_tool())

    def assert_invalid(self, result):
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertTrue(result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("private-input", result.stderr)


if __name__ == "__main__":
    unittest.main()
