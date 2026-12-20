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
SPEC = importlib.util.spec_from_file_location(
    "count_flutter_machine_tests", ROOT / "scripts/count-flutter-machine-tests.py"
)
assert SPEC and SPEC.loader
counter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(counter)


class FlutterMachineCountTests(unittest.TestCase):
    def diagnostic(self, *args, code):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/count-flutter-machine-tests.py"), "--json", *args],
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-value", result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["ok"], code == 0)
        self.assertEqual(report["exit_code"], code)
        return report

    def test_json_counts_complete_stream_including_zero(self):
        report = self.diagnostic(FIXTURE, "--minimum", "999", code=0)
        self.assertEqual(report["tests_observed"], 2)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text('{"type":"start"}\n{"type":"done","success":true}\n')
            self.assertEqual(self.diagnostic(path, code=0)["tests_observed"], 0)

    def test_json_errors_do_not_return_partial_counts_or_untrusted_input(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-value"
            self.assertTrue(self.diagnostic(path, code=1)["error"])
            self.assertTrue(self.diagnostic(path, "--minimum", "private-value", code=2)["error"])
            for raw in (b"", b"\xff", b'{"type":"start"}\n{"type":"testStart"}\nprivate-value'):
                path.write_bytes(raw)
                report = self.diagnostic(path, code=1)
                self.assertTrue(report["error"])
                self.assertIsNone(report["tests_observed"])

    def test_malformed_records_cannot_hide_in_a_successful_stream(self):
        for record in (
            'null', '1', '"text"', '{}', '{"type":false}', '{"type":" "}',
            '{"type":"testStart","type":"other"}', '{"type":"other","time":NaN}',
            '{"type":"other","time":1e999}', '{"type":"testStart","test":null}',
            '[' * 2000,
        ):
            with self.subTest(record=record[:50]), self.assertRaisesRegex(
                counter.ProtocolError, "line 2"
            ):
                counter.count_test_starts(['{"type":"start"}', record, '{"type":"done","success":true}'])

    def test_partial_json_preamble_cannot_hide_events(self):
        for preamble in ('[{"event":', '[null', '{"type":"start"', '\ufeff{"type":"start"}'):
            with self.subTest(preamble=preamble), self.assertRaisesRegex(counter.ProtocolError, "line 1"):
                counter.count_test_starts([preamble, '{"type":"start"}', '{"type":"done","success":true}'])

    def test_array_events_must_have_an_extension_event_name(self):
        for entry in ([], [None], [{}], [{"type": "testStart"}], [{"event": " "}],
                      [{"event": "ok"}, 1], [{"event": "ok", "params": []}],
                      [{"event": "ok", "type": "done"}]):
            with self.subTest(entry=entry), self.assertRaisesRegex(counter.ProtocolError, "line 2"):
                counter.count_test_starts(
                    ['{"type":"start"}', json.dumps(entry), '{"type":"done","success":true}']
                )

    def test_only_unique_nonnegative_integer_test_ids_are_counted(self):
        start = '{"type":"start"}'
        first = '{"type":"testStart","test":{"id":0}}'
        done = '{"type":"done","success":true}'
        for record in (
            '{"type":"testStart"}', '{"type":" testStart"}', '{"type":"testStart","test":{}}',
            *(json.dumps({"type": "testStart", "test": {"id": ident}})
              for ident in (None, True, False, -1, 1.0, "1", [], {}, 0)),
        ):
            with self.subTest(record=record), self.assertRaisesRegex(counter.ProtocolError, "line 3"):
                counter.count_test_starts([start, first, record, done])
        self.assertEqual(counter.count_test_starts(iter([start, first, done])), 1)

    def test_json_duplicate_test_never_exposes_a_partial_count(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-value"
            record = '{"type":"testStart","test":{"id":42,"name":"private-value"}}\n'
            path.write_text('{"type":"start"}\n' + record * 2 + '{"type":"done","success":true}')
            report = self.diagnostic(path, code=1)
            self.assertIsNone(report["tests_observed"])
            self.assertIn("line 3", report["error"])
            self.assertIsNone(self.diagnostic(path, "--json", code=2)["tests_observed"])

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
