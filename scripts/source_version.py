"""Read the single stable X.Y.Z+N declaration used by source attestation."""

import re
import sys

from constants import STABLE_VERSION_PATTERN

# Count other spellings of the top-level key too, so an invalid second
# declaration can't disappear when filtering for valid versions.
DECLARATION = re.compile(r"""(?:version|'version'|"version")[ \t]*:""")
VERSION = re.compile(
    rf"version:[ \t]+({STABLE_VERSION_PATTERN}\+(?:0|[1-9][0-9]*))[ \t]*"
)


def parse_pubspec(data: bytes) -> str:
    try:
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError("pubspec.yaml must be UTF-8") from exc
    if "\0" in text or "\r" in text:
        raise ValueError("pubspec.yaml contains invalid control characters")
    declaration = None
    after_version = False
    for line in text.split("\n"):
        if not line.strip(" \t") or line.lstrip(" \t").startswith("#"):
            continue
        # YAML folds an indented continuation into the preceding plain scalar.
        if after_version and line.startswith((" ", "\t")):
            raise ValueError("pubspec.yaml version must fit on one line")
        after_version = DECLARATION.match(line) is not None
        if after_version:
            if declaration is not None:
                raise ValueError("pubspec.yaml has multiple version declarations")
            declaration = line
    if declaration is None:
        raise ValueError("pubspec.yaml has no version declaration")
    match = VERSION.fullmatch(declaration)
    if not match:
        raise ValueError(
            "pubspec.yaml requires a stable X.Y.Z+N version without leading zeros"
        )
    return match[1]


if __name__ == "__main__":
    try:
        print(parse_pubspec(sys.stdin.buffer.read()))
    except ValueError as error:
        sys.exit(f"::error::{error}")
