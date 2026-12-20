from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/flutter-machine-protocol.jsonl"
COUNTER = ROOT / "scripts/count-flutter-machine-tests.py"
SPEC = importlib.util.spec_from_file_location("count_flutter_machine_tests", COUNTER)
assert SPEC and SPEC.loader
counter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(counter)


class FlutterMachineCountTests(unittest.TestCase):
    def test_tool_preamble_and_array_protocol_events_are_accepted(self) -> None:
        with FIXTURE.open(encoding="utf-8") as stream:
            self.assertEqual(counter.count_test_starts(stream), 2)

    def test_malformed_record_after_start_fails_closed(self) -> None:
        with self.assertRaisesRegex(
            counter.ProtocolError, "malformed Flutter machine JSON"
        ):
            counter.count_test_starts(
                io.StringIO('{"type":"start"}\n{"type":"testStart"\n')
            )

    def test_json_record_before_start_is_rejected(self) -> None:
        with self.assertRaisesRegex(
            counter.ProtocolError, "before Flutter protocol start"
        ):
            counter.count_test_starts(
                io.StringIO('{"type":"testStart","test":{"id":1}}\n')
            )

    def test_missing_start_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "start record is missing"):
            counter.count_test_starts(io.StringIO("Resolving dependencies...\n"))

    def test_missing_done_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "done record is missing"):
            counter.count_test_starts(
                io.StringIO('{"type":"start"}\n{"type":"testStart","test":{"id":1}}\n')
            )

    def test_unsuccessful_done_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "without success=true"):
            counter.count_test_starts(
                io.StringIO('{"type":"start"}\n{"type":"done","success":false}\n')
            )

    def test_duplicate_start_is_rejected(self) -> None:
        with self.assertRaisesRegex(
            counter.ProtocolError, "duplicate Flutter protocol start"
        ):
            counter.count_test_starts(
                io.StringIO('{"type":"start"}\n{"type":"start"}\n')
            )

    def test_record_after_done_is_rejected(self) -> None:
        with self.assertRaisesRegex(
            counter.ProtocolError, "after Flutter protocol done"
        ):
            counter.count_test_starts(
                io.StringIO(
                    '{"type":"start"}\n'
                    '{"type":"done","success":true}\n'
                    '[{"event":"late"}]\n'
                )
            )

    def test_floor_accepts_equal_or_higher_count(self) -> None:
        counter.enforce_floor(2044, 2044)
        counter.enforce_floor(2045, 2044)

    def test_floor_rejects_a_single_missing_test(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "observed 2043"):
            counter.enforce_floor(2043, 2044)

    def diagnostic(self, payload: bytes, expected: int = 0) -> dict:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_bytes(payload)
            result = subprocess.run(
                [sys.executable, COUNTER, "--json", path, "--minimum", "999"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertEqual(data["ok"], expected == 0)
        return data

    def test_json_explains_skips_and_ignored_records_without_changing_count(self):
        data = self.diagnostic(
            b"Building...\n\n"
            b'{"type":"start"}\n[{"event":"connected"}]\n{"type":"print"}\n'
            b'{"type":"testStart","test":{"id":0,"metadata":{"skipReason":"platform"}}}\n'
            b'{"type":"testDone","testID":0,"result":"success","skipped":true}\n'
            b'{"type":"testStart","test":{"id":1}}\n'
            b'{"type":"testDone","testID":1,"result":"success","hidden":true}\n'
            b'{"type":"testStart","test":{"id":2}}\n'
            b'{"type":"done","success":true}\n'
        )
        self.assertEqual(data["tests_observed"], 3)
        self.assertEqual(data["skip_reasons"], {"platform": 1})
        self.assertEqual(
            (data["skipped"], data["hidden"], data["unfinished"]), (1, 1, 1)
        )
        self.assertEqual(
            data["ignored_records"],
            {"preamble": 1, "blank": 1, "vm_service": 1, "other_events": 1},
        )

    def test_json_empty_input_is_not_a_successful_empty_run(self):
        data = self.diagnostic(b"", 1)
        self.assertIn("start record is missing", data["error"])
        self.assertEqual(data["tests_observed"], 0)
        framed = self.diagnostic(b'{"type":"start"}\n{"type":"done","success":true}')
        self.assertEqual(framed["tests_observed"], 0)

    def test_json_partial_failure_retains_only_valid_starts(self):
        prefix = b'{"type":"start"}\n{"type":"testStart","test":{"id":1}}\n'
        for suffix in (b"", b"\xff", b'{"type":', b'{"type":"done","success":false}'):
            with self.subTest(suffix=suffix):
                data = self.diagnostic(prefix + suffix, 1)
                self.assertTrue(data["error"])
                self.assertEqual(data["tests_observed"], 1)
                self.assertEqual(data["unfinished"], 1)

    def test_malformed_records_cannot_inflate_count(self):
        for record in (
            "null",
            "NaN",
            "{}",
            '{"type":"testStart","test":null}',
            '{"type":"testStart","test":{"id":true}}',
            '{"type":"testStart","test":{"id":[]}}',
            '{"type":"testStart","test":{"id":1}}',
            '{"type":"testDone","testID":1,"result":"success","skipped":1}',
            '{"type":"testDone","testID":2,"result":"success"}',
            '{"type":"error","type":"print"}',
        ):
            with self.subTest(record=record), self.assertRaises(counter.ProtocolError):
                counter.count_test_starts(
                    [
                        '{"type":"start"}',
                        '{"type":"testStart","test":{"id":1}}',
                        record,
                        '{"type":"done","success":true}',
                    ]
                )

    def test_cli_reports_the_count_and_ignores_a_floor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text(
                '{"type":"start"}\n'
                '{"type":"testStart","test":{"id":1}}\n'
                '{"type":"done","success":true}\n',
                encoding="utf-8",
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/count-flutter-machine-tests.py"),
                    str(path),
                    "--minimum",
                    "999",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("Flutter tests observed: 1", completed.stdout)

    def test_cli_protocol_error_is_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text('{"type":"start"}\nnot-json\n', encoding="utf-8")
            completed = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/count-flutter-machine-tests.py"),
                    str(path),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("malformed Flutter machine JSON", completed.stderr)


if __name__ == "__main__":
    unittest.main()
