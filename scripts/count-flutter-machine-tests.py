#!/usr/bin/env python3
"""Count Flutter machine-protocol testStart events and summarize testDone.

The coverage floor uses every start, including hidden and skipped tests.
JSON partitions starts into visible passes, visible skips, hidden tests and
starts without a terminal record. Only the coverage runner enforces a floor.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Iterable
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path


class ProtocolError(ValueError):
    pass


def _unique_object(pairs):
    event = dict(pairs)
    if len(event) != len(pairs):
        raise ValueError("duplicate field")
    return event


def _finite_number(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _test_id(value: object, event_type: str, line_number: int) -> int:
    if type(value) is not int or value < 0:
        raise ProtocolError(f"invalid Flutter {event_type} ID at line {line_number}")
    return value


def _tool_preamble(line: str) -> bool:
    # A BOM-prefixed fragment is a truncated record, not tooling status.
    if line.startswith("\ufeff"):
        return False
    if line.startswith("["):
        # Flutter verbose status can begin with a timing prefix such as
        # "[ +15 ms] ". A truncated JSON service event must still fail.
        prefix, _, message = line[1:].partition("] ")
        return bool(message and prefix.strip() and not prefix.lstrip().startswith(("{", "[", '"')))
    return not line.startswith(("{", '"'))


def summarize_tests(lines: Iterable[str]) -> dict[str, int]:
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object, parse_float=_finite_number,
                               parse_constant=_finite_number)
    starts: set[int] = set()
    finished: set[int] = set()
    hidden = skipped = 0
    started = False
    done = False
    for line_number, line in enumerate(lines, start=1):
        stripped = line.strip(" \t\r\n")
        if not stripped:
            continue
        try:
            event = decoder.decode(stripped)
        except (ValueError, RecursionError) as error:
            # Flutter tooling may print dependency/build-hook status before the
            # machine protocol starts. Once the authenticated protocol stream
            # begins, any non-JSON line is corruption and must fail closed.
            if not started and isinstance(error, json.JSONDecodeError) and _tool_preamble(stripped):
                continue
            raise ProtocolError(f"malformed Flutter machine JSON at line {line_number}") from None
        if not started:
            if not isinstance(event, dict) or event.get("type") != "start":
                raise ProtocolError(
                    f"JSON record before Flutter protocol start at line {line_number}"
                )
            started = True
            continue
        if done:
            raise ProtocolError(
                f"record after Flutter protocol done at line {line_number}"
            )
        # Flutter also emits valid JSON arrays for VM service-extension events.
        # They are protocol records, but not testStart records.
        if isinstance(event, list):
            if not event or not all(
                isinstance(item, dict)
                and isinstance(item.get("event"), str) and item["event"].strip()
                and isinstance(item.get("params", {}), dict)
                and "type" not in item
                for item in event
            ):
                raise ProtocolError(f"invalid Flutter service event at line {line_number}")
            continue
        event_type = event.get("type") if isinstance(event, dict) else None
        if not isinstance(event_type, str) or not event_type or event_type != event_type.strip():
            raise ProtocolError(f"invalid Flutter machine event at line {line_number}")
        if event_type == "start":
            raise ProtocolError(f"duplicate Flutter protocol start at line {line_number}")
        if event_type == "testStart":
            test = event.get("test")
            if not isinstance(test, dict):
                raise ProtocolError(f"invalid Flutter testStart at line {line_number}")
            identity = _test_id(test.get("id"), event_type, line_number)
            if identity in starts:
                raise ProtocolError(f"duplicate Flutter testStart at line {line_number}")
            starts.add(identity)
        elif event_type == "testDone":
            identity = _test_id(event.get("testID"), event_type, line_number)
            if identity not in starts or identity in finished:
                raise ProtocolError(f"unmatched or duplicate Flutter testDone at line {line_number}")
            if event.get("result") != "success":
                raise ProtocolError(f"Flutter testDone without result=success at line {line_number}")
            is_hidden = event.get("hidden", False)
            is_skipped = event.get("skipped", False)
            if type(is_hidden) is not bool or type(is_skipped) is not bool:
                raise ProtocolError(f"invalid Flutter testDone flags at line {line_number}")
            finished.add(identity)
            if is_hidden:
                hidden += 1
            elif is_skipped:
                skipped += 1
        elif event_type == "error":
            raise ProtocolError(f"Flutter machine error event at line {line_number}")
        elif event_type == "done":
            if event.get("success") is not True:
                raise ProtocolError("Flutter protocol completed without success=true")
            done = True
    if not started:
        raise ProtocolError("Flutter protocol start record is missing")
    if not done:
        raise ProtocolError("Flutter protocol done record is missing")
    # Older reports can have a successful done without a testDone for every
    # start. Keep the raw count, but never infer a passing test from a start.
    return {
        "tests_observed": len(starts),
        "tests_passed": len(finished) - hidden - skipped,
        "tests_skipped": skipped,
        "tests_hidden": hidden,
        "tests_unfinished": len(starts) - len(finished),
    }


def count_test_starts(lines: Iterable[str]) -> int:
    return summarize_tests(lines)["tests_observed"]


def enforce_floor(count: int, minimum: int) -> None:
    if count < minimum:
        raise ProtocolError(
            f"reviewed Flutter test floor is {minimum}; observed {count}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("path", type=Path)
    parser.add_argument("--json", action="store_true", help="print one JSON diagnostic on stdout")
    parser.add_argument(
        "--minimum",
        type=int,
        default=None,
        help="Ignored. Older callers may still pass a floor; this report does not enforce one.",
    )
    if "--json" in sys.argv[1:]:
        if sys.argv[1:].count("--json") > 1:
            return _diagnostic(2, error="invalid arguments")
        try:
            with redirect_stderr(StringIO()):
                args = parser.parse_args()
        except SystemExit as exc:
            if exc.code != 2:
                raise
            return _diagnostic(2, error="invalid arguments")
    else:
        args = parser.parse_args()
    try:
        with args.path.open(encoding="utf-8") as stream:
            counts = summarize_tests(stream)
    except (ProtocolError, OSError, UnicodeError) as exc:
        message = str(exc) if isinstance(exc, ProtocolError) else "cannot read Flutter machine report"
        if args.json:
            return _diagnostic(1, error=message)
        print(message, file=sys.stderr)
        return 1
    if args.json:
        return _diagnostic(0, counts=counts)
    print(f"Flutter tests observed: {counts['tests_observed']}")
    return 0


def _diagnostic(code: int, *, counts: dict[str, int] | None = None, error: str | None = None) -> int:
    report = {"check": "flutter_machine_tests", "ok": code == 0, "exit_code": code,
              **(counts if counts is not None else {"tests_observed": None})}
    if error:
        report["error"] = error
    print(json.dumps(report))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
