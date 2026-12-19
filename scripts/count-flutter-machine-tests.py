#!/usr/bin/env python3
"""Count Flutter machine-protocol testStart events and print the count.

Protocol errors still fail closed. A numeric floor belongs to the coverage
runner; this report does not fail the build because the count moved.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from pathlib import Path


class ProtocolError(ValueError):
    def __init__(self, message: str, *, line: int | None = None, code: str = "FLUTTER-PROTOCOL"):
        super().__init__(message)
        self.line = line
        self.code = code


def _reject_constant(value: str) -> None:
    # Python's JSON decoder otherwise accepts NaN and infinities.
    raise ValueError(f"invalid JSON number {value}")


def count_test_starts(lines: Iterable[str | bytes]) -> int:
    count = 0
    started = False
    done = False
    for line_number, line in enumerate(lines, start=1):
        if isinstance(line, bytes):
            try:
                line = line.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ProtocolError(
                    f"malformed Flutter machine JSON at line {line_number}: invalid UTF-8",
                    line=line_number,
                    code="FLUTTER-MACHINE-JSON",
                ) from error
        stripped = line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped, parse_constant=_reject_constant)
        except (ValueError, RecursionError) as error:
            # Flutter tooling may print dependency/build-hook status before the
            # machine protocol starts. Once the authenticated protocol stream
            # begins, any non-JSON line is corruption and must fail closed.
            if not started and not stripped.startswith("{"):
                continue
            reason = error.msg if isinstance(error, json.JSONDecodeError) else str(error)
            raise ProtocolError(
                f"malformed Flutter machine JSON at line {line_number}: {reason}",
                line=line_number,
                code="FLUTTER-MACHINE-JSON",
            ) from error
        if not started:
            if not isinstance(event, dict) or event.get("type") != "start":
                raise ProtocolError(
                    f"JSON record before Flutter protocol start at line {line_number}",
                    line=line_number,
                )
            started = True
            continue
        if done:
            raise ProtocolError(
                f"record after Flutter protocol done at line {line_number}", line=line_number
            )
        # Flutter also emits valid JSON arrays for VM service-extension events.
        # They are protocol records, but not testStart records.
        if isinstance(event, list):
            continue
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("type"), str)
            or not event["type"].strip()
        ):
            raise ProtocolError(
                f"invalid Flutter machine event at line {line_number}: expected an event type",
                line=line_number,
                code="FLUTTER-MACHINE-EVENT",
            )
        event_type = event["type"]
        if event_type == "start":
            raise ProtocolError(
                f"duplicate Flutter protocol start at line {line_number}", line=line_number
            )
        if event_type == "testStart":
            if "test" in event and not isinstance(event["test"], dict):
                raise ProtocolError(
                    f"invalid Flutter machine event at line {line_number}: expected a test object",
                    line=line_number,
                    code="FLUTTER-MACHINE-EVENT",
                )
            count += 1
        elif event_type == "done":
            if event.get("success") is not True:
                raise ProtocolError(
                    "Flutter protocol completed without success=true", line=line_number
                )
            done = True
    if not started:
        raise ProtocolError("Flutter protocol start record is missing")
    if not done:
        raise ProtocolError("Flutter protocol done record is missing")
    return count


def enforce_floor(count: int, minimum: int) -> None:
    if count < minimum:
        raise ProtocolError(f"reviewed Flutter test floor is {minimum}; observed {count}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--json", action="store_true", help="Print a JSON diagnostic report")
    parser.add_argument(
        "--minimum",
        type=int,
        default=None,
        help="Ignored. Older callers may still pass a floor; this report does not enforce one.",
    )
    args = parser.parse_args()
    details: dict[str, int | None] = {"count": None}
    violations = []
    try:
        with args.path.open("rb") as stream:
            details["count"] = count_test_starts(stream)
    except ProtocolError as exc:
        if exc.line is not None:
            details["line"] = exc.line
        violations.append({"code": exc.code, "hint": str(exc)})
    except OSError as exc:
        violations.append({"code": "FLUTTER-MACHINE-READ", "hint": str(exc)})

    if args.json:
        report = {
            "check": "flutter_machine_tests",
            "ok": not violations,
            "details": details,
            "violations": violations,
        }
        print(json.dumps(report, sort_keys=True))
    elif violations:
        print(violations[0]["hint"], file=sys.stderr)
    else:
        print(f"Flutter tests observed: {details['count']}")
    return int(bool(violations))


if __name__ == "__main__":
    raise SystemExit(main())
