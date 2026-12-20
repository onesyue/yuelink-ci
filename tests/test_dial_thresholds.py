"""Exercise the workflow judgement with native-shaped reports and exit codes."""

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import dial_thresholds as dial

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "vless-reality"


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
                env={**os.environ, "DIALGATE_OUT": tmp}, cwd=tmp, capture_output=True, text=True,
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
