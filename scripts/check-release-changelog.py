#!/usr/bin/env python3
"""Require one release heading in the committed CHANGELOG.md on stdin."""

import re
import sys
from collections.abc import Iterable

from constants import STABLE_TAG_PATTERN


def heading_count(lines: Iterable[str], tag: str) -> int:
    heading = re.compile(r"## " + re.escape(tag) + r"(?=[ \t]|$)")
    fence = ""
    comment = False
    count = 0
    for line in lines:
        line = line.rstrip("\r\n")
        if fence:
            closing = line.strip(" \t")
            if line.startswith((" " * 4, "\t")):
                continue
            if closing.startswith(fence) and not closing.strip(fence[0]):
                fence = ""
            continue
        if not comment:
            opening = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if opening:
                fence = opening[1]
                continue
            if heading.match(line):
                count += 1
        # Comments may span lines or start after visible text.
        for marker in re.findall(r"<!--|-->", line):
            comment = marker == "<!--"
    return count


def main() -> int:
    if len(sys.argv) != 2 or not re.fullmatch(STABLE_TAG_PATTERN, sys.argv[1]):
        print(
            "usage: check-release-changelog.py vX.Y.Z < CHANGELOG.md", file=sys.stderr
        )
        return 2
    tag = sys.argv[1]
    try:
        count = heading_count((line.decode("utf-8") for line in sys.stdin.buffer), tag)
    except UnicodeDecodeError:
        print("::error::CHANGELOG.md must be UTF-8", file=sys.stderr)
        return 1
    if count != 1:
        print(
            f"::error::CHANGELOG.md requires exactly one ## {tag} entry",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
