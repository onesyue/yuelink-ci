"""Exercise the workflow judgement with native-shaped reports and exit codes."""

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import dial_thresholds as dial

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "vless-reality"
PLATFORMS = ("windows", "macos", "linux", "android")


class DialThresholdTests(unittest.TestCase):
    def fixture(self, directory):
        gate = {"platform": "linux", "pass": True, "rows": []}
        reports = {role: {"proxies": {}} for role in ("baseline", "candidate")}
        for protocol, ms in [("private-a", 200), ("private-b", 201)]:
            row = {"protocol": protocol, "pass": True, "rounds": [{"success_pass": True}] * dial.ROUNDS}
            gate["rows"].append(row)
            for role, report in reports.items():
                row[role + "_samples"] = row[role + "_ok"] = dial.MEASURED_SAMPLES
                observation = {"warmup": False, "ok": True, "latency_ms": 100 if role == "baseline" else ms}
                report["proxies"][protocol] = {"observations": [observation] * dial.MEASURED_SAMPLES}
        for name, data in {"gate": gate, **reports}.items():
            (directory / (name + ".json")).write_text(json.dumps(data))
        return gate

    def summarize(self, directory, *args, option="--summary-json"):
        return subprocess.run(
            [sys.executable, str(ROOT / "scripts/dial_thresholds.py"), option, str(directory), *args],
            cwd=directory, capture_output=True, text=True, check=False, timeout=15,
            env={**os.environ, "DIALGATE_OUT": str(directory), "GITHUB_STEP_SUMMARY": str(directory / "summary")},
        )

    def test_json_alias_is_read_only_for_valid_empty_and_malformed_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.fixture(directory)
            candidate = directory / "candidate.json"
            report = json.loads(candidate.read_text())
            for sample in report["proxies"]["private-b"]["observations"]:
                sample["latency_ms"] = 200
            for raw, code, counts in ((json.dumps(report), 0, {"passed": 2}),
                                      ("", 1, {"invalid_input": 1}),
                                      ("private-value", 1, {"invalid_input": 1})):
                candidate.write_text(raw)
                before = {p.name: p.read_bytes() for p in directory.iterdir()}
                result = self.summarize(directory, option="--json")
                self.assertEqual(result.returncode, code)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), {
                    "check": "dial_thresholds", "exit_code": code, "counts": counts,
                })
                self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)

    def test_decimal_latency_boundaries_do_not_drift_by_one_float(self):
        for baseline, limit in ((333.4, 433.42), (333.6, 433.68), (0.1, 100.1)):
            with self.subTest(baseline=baseline):
                row = {"baseline_ok": 100, "candidate_ok": 100, "baseline_median_ms": baseline,
                       "candidate_median_ms": limit}
                self.assertTrue(dial.within_thresholds(row))
                row["candidate_median_ms"] = math.nextafter(limit, math.inf)
                self.assertFalse(dial.within_thresholds(row))

    def test_even_median_does_not_shift_the_inclusive_limit(self):
        for latency, code in ((435.24, 0), (math.nextafter(435.24, math.inf), 1)):
            result, gate = self.run_dial([latency] * 100, base=[334.7] * 50 + [334.9] * 50)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertEqual(gate["rows"][0]["baseline_median_ms"], 334.8)

    def test_json_usage_error_redacts_native_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.summarize(Path(tmp), "--native-status", "private-value", option="--json")
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(result.stdout)["exit_code"], 2)
            self.assertNotIn("private-value", result.stderr + result.stdout)

    def test_offline_summary_is_read_only_and_counts_each_protocol_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.fixture(directory)
            before = {p.name: p.read_bytes() for p in directory.iterdir()}
            result = self.summarize(directory)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout), {
                "check": "dial_thresholds", "exit_code": 1,
                "counts": {"passed": 1, "latency_failed": 1},
            })
            self.assertEqual({p.name: p.read_bytes() for p in directory.iterdir()}, before)

    def test_invalid_rows_cannot_rewrite_native_verdict(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / "gate.json"
            gate = self.fixture(directory)
            original = gate["rows"][0]
            for patch in ({"candidate_samples": 0}, {"baseline_samples": 99}, {"candidate_samples": 101},
                          {"candidate_ok": 100.0}, {"pass": 1}, {"rounds": {}},
                          {"protocol": "private-b"}):
                with self.subTest(patch=patch):
                    gate["rows"][0] = {**original, **patch}
                    raw = json.dumps(gate)
                    path.write_text(raw)
                    with self.assertRaises(ValueError):
                        dial.judge(directory, 0)
                    self.assertEqual(path.read_text(), raw)
            result = self.summarize(directory)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["counts"], {"invalid_input": 1})
            self.assertEqual(result.stderr, "")

    def test_offline_native_refusal_requires_exact_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            gate = self.fixture(directory)
            gate["pass"] = False
            gate["rows"] = gate["rows"][:1]
            row = gate["rows"][0]
            row.update({"pass": False, "reason": dial.NATIVE_LATENCY_REASON})
            path = directory / "gate.json"
            path.write_text(json.dumps(gate))
            args = ("--native-status", "1")
            marker = directory / "native.stderr"
            for last, code, category in (("interrupted", 1, "invalid_input"),
                                         ("interrupted\v" + dial.NATIVE_VERDICT_FAILURE, 1, "invalid_input"),
                                         (dial.NATIVE_VERDICT_FAILURE, 0, "passed")):
                marker.write_text(last + "\n")
                result = self.summarize(directory, *args)
                self.assertEqual(result.returncode, code)
                self.assertEqual(json.loads(result.stdout)["counts"], {category: 1})
            row["reason"] = "private refusal"
            path.write_text(json.dumps(gate))
            result = self.summarize(directory, *args)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["counts"], {"native_refused": 1})

    def test_invalid_json_and_command_failure_are_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for raw in ('{"a":1,"a":2}', '{"sample":NaN}', '{"sample":1e999}'):
                path = directory / "invalid.json"
                path.write_text(raw)
                with self.assertRaises(ValueError):
                    dial.read_evidence(path)
            for command, code in (([], 2), ([str(directory / "missing")], 1)):
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/dial_thresholds.py"), *command],
                    env={**os.environ, "DIALGATE_OUT": tmp}, cwd=tmp,
                    capture_output=True, text=True, check=False, timeout=15,
                )
                self.assertEqual(result.returncode, code)
                self.assertNotIn("Traceback", result.stderr)

    def test_inexact_observations_and_overflow_are_invalid(self):
        row = {"protocol": PROTOCOL, "candidate_ok": 100}
        for sample in ({"warmup": False, "ok": True, "latency_ms": 1e308},
                       {"warmup": False, "ok": True, "latency_ms": 10 ** 400},
                       {"warmup": False, "ok": True, "latency_ms": True}):
            observations = [sample] * dial.MEASURED_SAMPLES
            report = {"proxies": {PROTOCOL: {"observations": observations}}}
            with self.assertRaises(ValueError):
                dial.measured_median(report, row, "candidate")
        observations = [{"warmup": False, "ok": True, "latency_ms": 100}] * dial.MEASURED_SAMPLES
        observations.append({"warmup": 0, "ok": True, "latency_ms": 5})
        report = {"proxies": {PROTOCOL: {"observations": observations}}}
        with self.assertRaises(ValueError):
            dial.measured_median(report, row, "candidate")
        with self.assertRaises(ValueError):
            dial.latency_limit(1.7e308)

    def run_dial(self, candidate, *, base=None, reason=None, diagnostic=None, success_pass=True):
        if base is None:
            base = [100] * 100
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            row = {"protocol": PROTOCOL, "pass": reason is None,
                   "rounds": [{"success_pass": success_pass} for _ in range(5)]}
            if reason is not None:
                row["reason"] = reason
            for role, values in [("baseline", base), ("candidate", candidate)]:
                observations = [{"warmup": False, "ok": ms is not None, "latency_ms": ms or 0}
                                for ms in values]
                observations.insert(0, {"warmup": True, "ok": True, "latency_ms": 9999})
                row[role + "_samples"] = len(values)
                row[role + "_ok"] = sum(o["ok"] for o in observations[1:])
                (directory / (role + ".json")).write_text(json.dumps(
                    {"proxies": {PROTOCOL: {"observations": observations}}}
                ))
            (directory / "native.json").write_text(json.dumps({"platform": "linux", "pass": reason is None, "rows": [row]}))
            producer = ('import pathlib,sys; pathlib.Path("native.json").rename("gate.json"); '
                        'print(sys.argv[1], file=sys.stderr); sys.exit(int(sys.argv[2]))')
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts/dial_thresholds.py"), sys.executable, "-c",
                 producer, diagnostic or dial.NATIVE_VERDICT_FAILURE, str(int(reason is not None))],
                env={**os.environ, "DIALGATE_OUT": tmp}, cwd=tmp, capture_output=True, text=True, check=False,
            )
            return result, json.loads((directory / "gate.json").read_text())

    def test_median_of_all_successes_excludes_warmup_and_replaces_p95(self):
        result, gate = self.run_dial([99] * 50 + [101] * 40 + [999] * 10,
                                     reason=dial.NATIVE_LATENCY_REASON)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gate["rows"][0]["candidate_median_ms"], 100)

    def test_latency_limits_are_inclusive_and_the_next_value_fails(self):
        for baseline, limit in [(100, 200), (1000, 1300)]:
            for candidate, expected in [(limit, 0), (limit + 0.1, 1)]:
                with self.subTest(baseline=baseline, candidate=candidate):
                    result, _ = self.run_dial([candidate] * 100, base=[baseline] * 100)
                    self.assertEqual(result.returncode, expected, result.stderr)

    def test_success_rate_absolute_relative_and_per_round_limits(self):
        cases = [
            ([100] * 95 + [None] * 5, [None] * 100, True, 0),
            ([100] * 94 + [None] * 6, [None] * 100, True, 1),
            ([100] * 99 + [None], [100] * 100, True, 0),
            ([100] * 98 + [None] * 2, [100] * 100, True, 1),
            ([100] * 100, [100] * 100, False, 1),
        ]
        for candidate, base, rounds_pass, expected in cases:
            result, _ = self.run_dial(candidate, base=base, success_pass=rounds_pass)
            self.assertEqual(result.returncode, expected, result.stderr)

    def test_incomplete_evidence_infrastructure_and_unknown_refusals_stay_red(self):
        for candidate, reason, diagnostic in [
            ([10] * 99, None, None),
            ([10] * 100, "other refusal", dial.NATIVE_VERDICT_FAILURE),
            ([10] * 100, dial.NATIVE_LATENCY_REASON, "measurement interrupted"),
        ]:
            result, _ = self.run_dial(candidate, reason=reason, diagnostic=diagnostic)
            self.assertNotEqual(result.returncode, 0)

    def compare(self, root, *args, code=0):
        def snapshot():
            return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

        before = snapshot()
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/dial_thresholds.py"), *args],
            env={**os.environ, "DIALGATE_OUT": str(root), "GITHUB_STEP_SUMMARY": str(root / "summary"),
                 "PYTHONIOENCODING": "ascii"},
            cwd=root, capture_output=True, encoding="utf-8", check=False, timeout=15,
        )
        self.assertEqual(result.returncode, code, result.stderr or result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(snapshot(), before)
        if "--json" in args:
            self.assertEqual(json.loads(result.stdout)["exit_code"], code)
        return result.stdout

    def test_simulation_is_repeatable_and_includes_both_inclusive_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = self.compare(root, "--simulate", "--json")
            self.assertEqual(raw, self.compare(root, "--json", "--simulate"))
            doc = json.loads(raw)
            self.assertEqual(doc["percentile"], 50)
            self.assertEqual([r["platform"] for r in doc["rows"]], list(PLATFORMS))
            for row in doc["rows"]:
                self.assertEqual(row, {
                    "platform": row["platform"], "protocol": None, "result": "passed",
                    "baseline_ok": 100, "candidate_ok": 99, "success_delta": -1,
                    "success_minimum": 99, "success_margin": 0,
                    "baseline_ms": 100, "candidate_ms": 200, "latency_delta_ms": 100,
                    "latency_limit_ms": 200, "latency_margin_ms": 0,
                })
            table = self.compare(root, "--simulate")
            self.assertEqual(table.count("通过"), len(PLATFORMS))
            self.assertIn("| windows | — | 100→99 | -1 | 99 | 0 | 100→200 | 100 | 200 | 0 |", table)

    def test_matrix_drives_order_and_rejects_duplicate_or_missing_platforms(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "matrix.yml"
            first = "- name: runner\n  platform: test\n"
            with patch.object(dial, "MATRIX", path):
                path.write_text(first + "- name: second\n  platform: other\n")
                rows = dial.matrix_diff(None, None, 50)
                self.assertEqual([r["platform"] for r in rows], ["test", "other"])
                for text in ("", first * 2, first + "- name: b\n  platform: test\n", "- name: a\n"):
                    path.write_text(text)
                    with self.assertRaises(ValueError):
                        dial.matrix_platforms()

    def test_signed_margins_and_zero_baselines(self):
        pairs = {
            "android": {"baseline": [0] * 100, "candidate": [None] * 100},
            "linux": {"baseline": [None] * 100, "candidate": [999] * 95 + [None] * 5},
            "macos": {"baseline": [100] * 100, "candidate": [90] * 98 + [None] * 2},
            "windows": {"baseline": [333.4] * 100, "candidate": [433.43] * 100},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pairs.json").write_text(json.dumps(pairs))
            raw = self.compare(root, "--simulate", "pairs.json", "--json", code=1)
            windows, macos, linux, android = json.loads(raw)["rows"]
            self.assertEqual(windows["latency_margin_ms"], -0.01)
            self.assertEqual(windows["result"], "latency_failed")
            self.assertEqual(macos["success_margin"], -1)
            self.assertEqual(macos["latency_delta_ms"], -10)
            self.assertEqual(macos["result"], "success_drop_failed")
            self.assertEqual(linux["result"], "passed")
            self.assertEqual(linux["success_minimum"], 95)
            self.assertIsNone(linux["latency_delta_ms"])
            self.assertEqual(android["result"], "success_rate_failed")
            self.assertEqual(android["success_margin"], -99)
            for row in (linux, android):
                self.assertIsNone(row["latency_limit_ms"])
                self.assertIsNone(row["latency_margin_ms"])
            table = self.compare(root, "--simulate", "pairs.json", code=1)
            self.assertIn("| -0.01 | 延迟超限 |", table)
            self.assertIn("成功数下降", table)

    def test_percentiles_interpolate_successes_and_do_not_change_gate_median(self):
        values = [40, 0, 20, 10, 30]
        for p, expected in [(0, 0), (12.5, 5), (50, 20), (95, 38), (100, 40)]:
            self.assertEqual(dial.percentile(values, p), expected)
        self.assertEqual(values, [40, 0, 20, 10, 30])
        self.assertIsNone(dial.percentile([], 50))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pair = {"baseline": [100] * 100, "candidate": [100] * 90 + [400] * 9 + [None]}
            (root / "pairs.json").write_text(json.dumps(dict.fromkeys(PLATFORMS, pair)))
            self.compare(root, "--simulate", "pairs.json", "--json")
            raw = self.compare(root, "--simulate", "pairs.json", "--percentile", "95", "--json", code=1)
            self.assertEqual(json.loads(raw)["rows"][0]["latency_margin_ms"], -200)

    def test_invalid_percentiles_and_bad_options_are_bounded(self):
        for p in (True, None, -1, 101, math.nan, math.inf):
            with self.assertRaises(ValueError):
                dial.percentile([], p)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for value in ("-0.01", "100.1", "nan", "inf", "private-value"):
                raw = self.compare(root, "--simulate", "--percentile", value, "--json", code=2)
                self.assertEqual(json.loads(raw)["error"], "invalid_arguments")
                self.assertNotIn(value, raw)
            self.compare(root, "--diff", ".", "--percentile", "99", "--json", code=2)
            self.compare(root, "--simulate", "--diff", ".", "--json", code=2)

    def test_missing_and_nonfinite_samples_never_become_a_passing_example(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "pairs.json"
            valid = [1] * 100
            path.write_text(json.dumps({
                "windows": {"baseline": valid, "candidate": []},
                "macos": {"baseline": valid[:-1], "candidate": valid},
                "linux": {"baseline": valid, "candidate": valid},
            }))
            raw = self.compare(root, "--simulate", path.name, "--json", code=1)
            self.assertEqual([row["result"] for row in json.loads(raw)["rows"]],
                             ["invalid_input", "invalid_input", "passed", "invalid_input"])
            for text in ('null', '{"linux":NaN}', '{"linux":1e999}', '{"bogus":{}}', '{"linux":1,"linux":2}'):
                path.write_text(text)
                raw = self.compare(root, "--simulate", path.name, "--json", code=1)
                self.assertEqual(json.loads(raw)["error"], "invalid_input")
                self.assertNotIn("NaN", raw)
        for value in (-1, math.nan, math.inf, True, "10", 10 ** 400):
            with self.assertRaises(ValueError):
                dial.simulate({"baseline": valid, "candidate": valid[:-1] + [value]}, 50)

    def test_invalid_direct_threshold_inputs_and_zero_denominator(self):
        row = {"baseline_ok": 100, "candidate_ok": 100, "protocol": PROTOCOL,
               "baseline_samples": 100, "candidate_samples": 100,
               "baseline_median_ms": 100, "candidate_median_ms": 200}
        for role in ("candidate", "baseline"):
            for value in (math.nan, math.inf, -1, None, True):
                self.assertFalse(dial.within_thresholds({**row, role + "_median_ms": value}))
            invalid = {**row, role + "_samples": 0}
            self.assertFalse(dial.within_thresholds(invalid))
            self.assertIn("n/a", dial.format_row("linux", invalid, False))
            del invalid[role + "_samples"]
            self.assertIn("n/a", dial.format_row("linux", invalid, False))

    def test_artifact_diff_recomputes_measurements_and_preserves_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for platform in PLATFORMS:
                folder = root / ("dial-gate-" + platform)
                folder.mkdir()
                gate = self.fixture(folder)
                gate["platform"] = platform
                gate["rows"][0]["candidate_median_ms"] = 999
                if platform == "linux":
                    gate["pass"] = gate["rows"][0]["pass"] = False
                if platform == "android":
                    gate["rows"][0]["rounds"][0]["success_pass"] = False
                gate["rows"].reverse()
                (folder / "gate.json").write_text(json.dumps(gate))
            raw = self.compare(root, "--diff", ".", "--json", code=1)
            rows = json.loads(raw)["rows"]
            self.assertEqual([(r["platform"], r["protocol"]) for r in rows],
                             [(p, name) for p in PLATFORMS for name in ("private-a", "private-b")])
            self.assertEqual([r["result"] for r in rows[::2]],
                             ["passed", "passed", "native_refused", "round_failed"])
            self.assertTrue(all(r["latency_margin_ms"] == -1 for r in rows[1::2]))
            table = self.compare(root, "--diff", ".", code=1)
            self.assertEqual(table.count("延迟超限"), 4)
            self.assertIn("轮次未通过", table)
            (root / "dial-gate-windows" / "candidate.json").unlink()
            (root / "dial-gate-macos" / "gate.json").write_bytes(
                (root / "dial-gate-linux" / "gate.json").read_bytes())
            gate_path = root / "dial-gate-android" / "gate.json"
            gate = json.loads(gate_path.read_text())
            gate["rows"].pop()
            gate_path.write_text(json.dumps(gate))
            raw = self.compare(root, "--diff", ".", "--json", code=1)
            self.assertEqual([r for r in json.loads(raw)["rows"] if r["result"] == "invalid_input"], [
                {"platform": "windows", "result": "invalid_input"},
                {"platform": "macos", "result": "invalid_input"},
                {"platform": "android", "result": "invalid_input"},
            ])
