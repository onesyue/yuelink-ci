"""Require an exact coverage-tools checkout of the release builder."""

import argparse
import json
import re
import sys


def coverage_tools_ready(
    actual: str, builder: str, *, json_output: bool = False
) -> bool:
    valid = re.fullmatch(r"[0-9a-f]{40}", builder) is not None
    ready = valid and actual == builder
    if json_output:
        result: dict = {"ok": ready}
        if not ready:
            result["error"] = "checkout_mismatch" if valid else "invalid_builder"
        print(json.dumps(result))
    elif ready:
        print(f"READY coverage_sha coverage tools match builder {builder}")
    else:
        print("NOT-READY coverage_sha coverage tools differ from the exact builder")
    return ready


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("actual")
    parser.add_argument("builder")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    sys.exit(
        0
        if coverage_tools_ready(args.actual, args.builder, json_output=args.json)
        else 1
    )
