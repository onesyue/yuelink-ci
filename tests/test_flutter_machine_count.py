from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/flutter-machine-protocol.jsonl"
SPEC = importlib.util.spec_from_file_location(
    "count_flutter_machine_tests", ROOT / "scripts/count-flutter-machine-tests.py"
)
assert SPEC and SPEC.loader
counter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(counter)


class FlutterMachineCountTests(unittest.TestCase):
    def test_tool_preamble_and_array_protocol_events_are_accepted(self) -> None:
        with FIXTURE.open(encoding="utf-8") as stream:
            self.assertEqual(counter.count_test_starts(stream), 2)

    def test_malformed_record_after_start_fails_closed(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "malformed Flutter machine JSON"):
            counter.count_test_starts(
                io.StringIO('{"type":"start"}\n{"type":"testStart"\n')
            )

    def test_json_record_before_start_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "before Flutter protocol start"):
            counter.count_test_starts(
                io.StringIO('{"type":"testStart","test":{"id":1}}\n')
            )

    def test_missing_start_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "start record is missing"):
            counter.count_test_starts(io.StringIO("Resolving dependencies...\n"))

    def test_missing_done_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "done record is missing"):
            counter.count_test_starts(
                io.StringIO(
                    '{"type":"start"}\n'
                    '{"type":"testStart","test":{"id":1}}\n'
                )
            )

    def test_unsuccessful_done_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "without success=true"):
            counter.count_test_starts(
                io.StringIO('{"type":"start"}\n{"type":"done","success":false}\n')
            )

    def test_duplicate_start_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "duplicate Flutter protocol start"):
            counter.count_test_starts(
                io.StringIO('{"type":"start"}\n{"type":"start"}\n')
            )

    def test_record_after_done_is_rejected(self) -> None:
        with self.assertRaisesRegex(counter.ProtocolError, "after Flutter protocol done"):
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

    def test_zero_starts_is_reportable_but_does_not_meet_a_positive_floor(self):
        count = counter.count_test_starts(['{"type":"start"}', '{"type":"done","success":true}'])
        self.assertEqual(count, 0)
        with self.assertRaises(counter.ProtocolError):
            counter.enforce_floor(count, 1)
        with self.assertRaises(counter.ProtocolError):
            counter.count_test_starts([])

    def test_invalid_numbers_cannot_satisfy_the_floor(self):
        for count, floor in ((True, 1), (1, False), (1.5, 1), (0, -1), (float("nan"), 1)):
            with self.subTest(count=count, floor=floor), self.assertRaises(counter.ProtocolError):
                counter.enforce_floor(count, floor)

    def test_invalid_test_identities_cannot_inflate_the_count(self):
        start = '{"type":"testStart","test":{"id":0}}'
        for record in (
            '{"type":"testStart"}',
            '{"type":"testStart","test":null}',
            '{"type":"testStart","test":{"id":false}}',
            '{"type":"testStart","test":{"id":-1}}',
            '{"type":"testStart","test":{"id":0,"id":1}}',
            start,
        ):
            with self.subTest(record=record), self.assertRaises(counter.ProtocolError):
                counter.count_test_starts([
                    '{"type":"start"}', start, record, '{"type":"done","success":true}'
                ])

    def test_ambiguous_or_non_event_records_fail_closed(self):
        for record in ('null', '42', '{}', '{"type":1}', '{"type":"log","time":NaN}',
                       '{"type":"done","success":false,"success":true}'):
            with self.subTest(record=record), self.assertRaises(counter.ProtocolError):
                records = ['{"type":"start"}', record]
                if '"done"' not in record:
                    records.append('{"type":"done","success":true}')
                counter.count_test_starts(records)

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
        self.assertEqual(completed.returncode, 1)
        self.assertNotIn("Traceback", completed.stderr)
        self.assertIn("malformed Flutter machine JSON", completed.stderr)

    def test_invalid_encoding_and_missing_file_are_quiet_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-input"
            for data in (None, b"\xff"):
                if data:
                    path.write_bytes(data)
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/count-flutter-machine-tests.py"), str(path)],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn(path.name, result.stderr)


if __name__ == "__main__":
    unittest.main()
