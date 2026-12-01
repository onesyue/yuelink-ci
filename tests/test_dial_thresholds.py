"""Exercise the workflow judgement with native-shaped reports and exit codes."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import dial_thresholds as dial


ROOT = Path(__file__).resolve().parents[1]
PROTOCOL = "vless-reality"


class DialThresholdTests(unittest.TestCase):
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
