"""Synthetic Flutter machine streams, including interleaved and partial runs."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_flutter_machine_count import ROOT, counter

SCRIPT = ROOT / "scripts/count-flutter-machine-tests.py"
START = {"type": "start"}
DONE = {"type": "done", "success": True}


def begin(identity):
    return {"type": "testStart", "test": {"id": identity, "name": "private-case"}}


def finish(identity, **flags):
    return {"type": "testDone", "testID": identity, "result": "success", **flags}


def lines(*events):
    return [json.dumps(event) for event in events]


class FlutterMachineSummaryTests(unittest.TestCase):
    def diagnostic(self, records, code=0):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-stream"
            # A complete JSON record may lack the final newline.
            path.write_text("\r\n".join(records), encoding="utf-8")
            process = subprocess.run(
                [sys.executable, SCRIPT, "--json", str(path)],
                capture_output=True, text=True, timeout=10, check=False,
            )
        self.assertEqual(process.returncode, code, process.stderr)
        self.assertEqual(process.stderr, "")
        self.assertEqual(len(process.stdout.splitlines()), 1)
        self.assertNotIn("private", process.stdout)
        data = json.loads(process.stdout)
        self.assertEqual(data["check"], "flutter_machine_tests")
        self.assertEqual(data["exit_code"], code)
        self.assertEqual(data["ok"], code == 0)
        return data

    def test_interleaved_identical_names_and_hidden_skips_are_counted_once(self):
        records = ["[ +15 ms] Resolving dependencies...", ""] + lines(
            START, begin(0), begin(1), [{"event": "test.startedProcess"}],
            finish(1, skipped=True, hidden=False), begin(2), begin(3),
            finish(3, hidden=True, skipped=True), finish(0, hidden=False, skipped=False),
            finish(2, hidden=True), DONE,
        )
        self.assertEqual(counter.count_test_starts(iter(records)), 4)
        data = self.diagnostic(records)
        self.assertEqual(data["tests_observed"], 4)
        self.assertEqual(data["tests_passed"], 1)
        self.assertEqual(data["tests_hidden"], 2)
        self.assertEqual(data["tests_skipped"], 1)
        self.assertEqual(data["tests_unfinished"], 0)

    def test_successful_legacy_stream_does_not_infer_passes(self):
        data = self.diagnostic(lines(START, begin(1), finish(1), begin(2), DONE))
        self.assertEqual(data["tests_observed"], 2)
        self.assertEqual(data["tests_passed"], 1)
        self.assertEqual(data["tests_unfinished"], 1)
        self.assertEqual(data["tests_hidden"], 0)
        self.assertEqual(data["tests_skipped"], 0)

    def test_malformed_identity_or_reused_id_is_rejected(self):
        for value in (True, False, -1, 1.0, "1", None, [], {}):
            for events in ([begin(value)], [begin(1), finish(value)]):
                with self.subTest(events=events), self.assertRaisesRegex(counter.ProtocolError, "ID at line"):
                    counter.count_test_starts(lines(START, *events, DONE))
        for events in (
            [{"type": "testStart"}], [{"type": "testStart", "test": {}}],
            [begin(1), {"type": "testDone", "result": "success"}],
            [begin(1), begin(1)], [finish(1)], [begin(1), finish(2)],
            [begin(1), finish(1), finish(1)], [begin(1), finish(1), begin(1)],
        ):
            with self.subTest(events=events), self.assertRaisesRegex(counter.ProtocolError, "line"):
                counter.count_test_starts(lines(START, *events, DONE))

    def test_successful_done_cannot_mask_a_failed_or_malformed_terminal(self):
        for record in (
            {"type": "testDone", "testID": 1},
            finish(1, result="error"), finish(1, result="failure", hidden=True),
            finish(1, result=None), finish(1, skipped=1), finish(1, hidden="false"),
            finish(1, skipped=None), finish(1, hidden=[]),
        ):
            with self.subTest(record=record), self.assertRaisesRegex(counter.ProtocolError, "line 3"):
                counter.count_test_starts(lines(START, begin(1), record, DONE))

    def test_truncated_preamble_records_are_not_tool_status(self):
        for record in ('[{"event":', '{"type":"start"', '"private'):
            with self.subTest(record=record), self.assertRaisesRegex(counter.ProtocolError, "line 1"):
                counter.count_test_starts([record, *lines(START, DONE)])

    def test_explicit_error_cannot_be_overridden_by_success(self):
        failure = {"type": "error", "testID": 3, "isFailure": True, "error": "private"}
        data = self.diagnostic(lines(START, begin(3), failure, finish(3), DONE), code=1)
        self.assertIn("line 3", data["error"])
        self.assertIsNone(data["tests_observed"])

    def test_malformed_service_arrays_and_padded_types_cannot_hide_events(self):
        for record in (
            [], [None], [begin(1)], [{"event": ""}], [{"event": "test.startedProcess"}, False],
            {"type": "testStart "}, {"type": " testDone"}, {"type": "done\n"},
        ):
            with self.subTest(record=record), self.assertRaisesRegex(counter.ProtocolError, "line 2"):
                counter.count_test_starts(lines(START, record, DONE))

    def test_partial_or_corrupt_stream_never_reports_partial_counts(self):
        prefix = lines(START, begin(1), finish(1, skipped=True))
        for suffix in (
            [], ['{"type":"done","success":tr'], ['{"private":1,"private":2}', *lines(DONE)],
            lines(finish(1), DONE), lines({"type": "done", "success": 1}),
            [*lines(DONE), "private-trailer"],
        ):
            with self.subTest(suffix=suffix):
                data = self.diagnostic(prefix + suffix, code=1)
                self.assertTrue(data["error"])
                self.assertIsNone(data["tests_observed"])
                for key, value in data.items():
                    if key.startswith("tests_"):
                        self.assertIsNone(value)


if __name__ == "__main__":
    unittest.main()
