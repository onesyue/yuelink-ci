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
    pass


def _unique_fields(pairs):
    event = dict(pairs)
    if len(event) != len(pairs):
        raise ProtocolError("记录中存在重复字段")
    return event


def _invalid_number(_):
    raise ProtocolError("记录中存在无效数字")


def count_test_starts(lines: Iterable[str]) -> int:
    test_ids: set[int] = set()
    started = False
    done = False
    for line_number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
        except json.JSONDecodeError as error:
            # Flutter tooling may print dependency/build-hook status before the
            # machine protocol starts. Once the authenticated protocol stream
            # begins, any non-JSON line is corruption and must fail closed.
            if not started:
                continue
            raise ProtocolError(
                f"malformed Flutter machine JSON at line {line_number}: {error.msg}"
            ) from error
        except (ValueError, RecursionError) as error:
            raise ProtocolError(f"第 {line_number} 行的 Flutter 记录无效") from error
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
            continue
        if not isinstance(event, dict):
            raise ProtocolError(f"第 {line_number} 行不是 Flutter 事件")
        event_type = event.get("type")
        if not isinstance(event_type, str) or not event_type.strip():
            raise ProtocolError(f"第 {line_number} 行缺少有效的事件类型")
        if event_type == "start":
            raise ProtocolError(f"duplicate Flutter protocol start at line {line_number}")
        if event_type == "testStart":
            test = event.get("test")
            identity = test.get("id") if isinstance(test, dict) else None
            if type(identity) is not int or identity < 0 or identity in test_ids:
                raise ProtocolError(f"第 {line_number} 行的测试编号无效或重复")
            test_ids.add(identity)
        elif event_type == "done":
            if event.get("success") is not True:
                raise ProtocolError("Flutter protocol completed without success=true")
            done = True
    if not started:
        raise ProtocolError("Flutter protocol start record is missing")
    if not done:
        raise ProtocolError("Flutter protocol done record is missing")
    return len(test_ids)


def enforce_floor(count: int, minimum: int) -> None:
    if type(count) is not int or type(minimum) is not int or min(count, minimum) < 0:
        raise ProtocolError("用例数和下限必须是非负整数")
    if count < minimum:
        raise ProtocolError(
            f"reviewed Flutter test floor is {minimum}; observed {count}"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument(
        "--minimum",
        type=int,
        default=None,
        help="Ignored. Older callers may still pass a floor; this report does not enforce one.",
    )
    args = parser.parse_args()
    try:
        with args.path.open(encoding="utf-8") as stream:
            count = count_test_starts(stream)
    except ProtocolError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, UnicodeError):
        print("无法读取 Flutter 测试记录，请检查文件及其编码", file=sys.stderr)
        return 1
    print(f"Flutter tests observed: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
