#!/usr/bin/env python3
"""Count Flutter testStart events, including starts later hidden or skipped.

Protocol errors still fail closed. A numeric floor belongs to the coverage
runner; this report does not fail the build because the count moved.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TypeGuard


class ProtocolError(ValueError):
    pass


class Counts:
    def __init__(self) -> None:
        self.tests_observed = 0
        self.unfinished = 0
        self.hidden = 0
        self.skip_reasons: Counter[str] = Counter()
        self.ignored_records = Counter(
            preamble=0, blank=0, vm_service=0, other_events=0
        )

    def summary(self) -> dict:
        return {
            "tests_observed": self.tests_observed,
            "skipped": sum(self.skip_reasons.values()),
            "skip_reasons": self.skip_reasons,
            "hidden": self.hidden,
            "unfinished": self.unfinished,
            "ignored_records": self.ignored_records,
        }


def _unique_fields(pairs: list) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ProtocolError("duplicate JSON field")
    return record


def _invalid_number(value: str) -> None:
    raise ProtocolError(f"invalid JSON number {value}")


def valid_id(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def machine_events(
    lines: Iterable[str], *, partial: bool = False, stats: Counts | None = None
) -> Iterator[dict]:
    """Validate a stream. Timeout evidence can lack framing, never a valid payload."""
    if stats is None:
        stats = Counts()
    started = done = False
    tests: dict[int, str] = {}
    finished: set[int] = set()
    for number, line in enumerate(lines, 1):
        stripped = line.strip(" \t\r\n")
        if not stripped:
            stats.ignored_records["blank"] += 1
            continue
        try:
            event = json.loads(
                stripped,
                object_pairs_hook=_unique_fields,
                parse_constant=_invalid_number,
            )
        except (ValueError, RecursionError) as error:
            # Tools may log text before the first machine event. A truncated
            # object must not disappear as preamble, even on a timeout.
            if (
                not started
                and not stripped.startswith(("{", "["))
                and isinstance(error, json.JSONDecodeError)
            ):
                stats.ignored_records["preamble"] += 1
                continue
            raise ProtocolError(
                f"malformed Flutter machine JSON at line {number}: {error}"
            ) from error
        if done:
            raise ProtocolError(f"record after Flutter protocol done at line {number}")
        if (
            not started
            and not partial
            and (not isinstance(event, dict) or event.get("type") != "start")
        ):
            raise ProtocolError(
                f"JSON record before Flutter protocol start at line {number}"
            )
        # VM service-extension events are arrays, not test records.
        if isinstance(event, list):
            stats.ignored_records["vm_service"] += 1
            continue
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("type"), str)
            or not event["type"]
        ):
            raise ProtocolError(f"invalid Flutter machine record at line {number}")
        kind = event["type"]
        if kind == "start" and started:
            raise ProtocolError(f"duplicate Flutter protocol start at line {number}")
        started = True
        if kind == "suite":
            suite = event.get("suite")
            if (
                not isinstance(suite, dict)
                or not valid_id(suite.get("id"))
                or not isinstance(suite.get("path"), str)
                or not suite["path"]
            ):
                raise ProtocolError(f"invalid suite at line {number}")
            stats.ignored_records["other_events"] += 1
        elif kind == "testStart":
            test = event.get("test")
            if (
                not isinstance(test, dict)
                or not valid_id(test.get("id"))
                or ("suiteID" in test and not valid_id(test["suiteID"]))
                or ("name" in test and not isinstance(test["name"], str))
            ):
                raise ProtocolError(f"invalid testStart at line {number}")
            identity = test["id"]
            if identity in tests:
                raise ProtocolError(f"duplicate testStart at line {number}")
            metadata = test.get("metadata")
            reason = metadata.get("skipReason") if isinstance(metadata, dict) else None
            tests[identity] = (
                reason if isinstance(reason, str) and reason else "unspecified"
            )
            stats.tests_observed += 1
            stats.unfinished += 1
        elif kind == "testDone":
            identity = event.get("testID")
            if (
                not valid_id(identity)
                or identity in finished
                or (
                    identity not in tests
                    and (not partial or event.get("result") == "success")
                )
                or event.get("result") not in ("success", "failure", "error")
                or any(
                    type(event.get(key, False)) is not bool
                    for key in ("hidden", "skipped")
                )
            ):
                raise ProtocolError(f"invalid or duplicate testDone at line {number}")
            finished.add(identity)
            if identity in tests:
                stats.unfinished -= 1
            stats.hidden += int(event.get("hidden", False))
            if event.get("skipped"):
                stats.skip_reasons[tests.get(identity, "unspecified")] += 1
        elif kind == "done":
            if type(event.get("success")) is not bool or (
                not partial and not event["success"]
            ):
                raise ProtocolError("Flutter protocol completed without success=true")
            done = True
        elif kind != "start":
            stats.ignored_records["other_events"] += 1
        yield event
    if not partial:
        if not started:
            raise ProtocolError("Flutter protocol start record is missing")
        if not done:
            raise ProtocolError("Flutter protocol done record is missing")


def count_test_starts(lines: Iterable[str], *, stats: Counts | None = None) -> int:
    return sum(
        event["type"] == "testStart" for event in machine_events(lines, stats=stats)
    )


def enforce_floor(count: int, minimum: int) -> None:
    if count < minimum:
        raise ProtocolError(
            f"reviewed Flutter test floor is {minimum}; observed {count}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument(
        "--json",
        action="store_true",
        help="report starts, terminal flags and ignored records",
    )
    parser.add_argument(
        "--minimum",
        type=int,
        default=None,
        help="Ignored. Older callers may still pass a floor; this report does not enforce one.",
    )
    args = parser.parse_args()
    stats = Counts()
    error = None
    try:
        with args.path.open("rb") as stream:
            count_test_starts((line.decode("utf-8") for line in stream), stats=stats)
    except (OSError, ValueError) as exc:
        error = str(exc)
    if args.json:
        result = {"ok": error is None, **stats.summary()}
        if error:
            result["error"] = error
        print(json.dumps(result))
    elif error:
        print(error, file=sys.stderr)
    else:
        print(f"Flutter tests observed: {stats.tests_observed}")
    return int(error is not None)


if __name__ == "__main__":
    raise SystemExit(main())
