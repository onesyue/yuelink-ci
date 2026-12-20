"""Require an exact coverage-tools checkout of the release builder."""

import re
import sys


def coverage_tools_ready(actual: str, builder: str, *, json_output: bool = False) -> bool:
    ready = bool(re.fullmatch(r"[0-9a-f]{40}", builder)) and actual == builder
    if json_output:
        import json

        print(json.dumps({"check": "coverage_sha", "ok": ready, "exit_code": int(not ready)}))
    elif not ready:
        print("NOT-READY coverage_sha coverage tools differ from the exact builder")
    else:
        print(f"READY coverage_sha coverage tools match builder {builder}")
    return ready


if __name__ == "__main__":
    args = sys.argv[1:]
    json_output = "--json" in args
    if json_output:
        args.remove("--json")
        if len(args) != 2 or "--json" in args:
            print('{"check": "coverage_sha", "ok": false, "exit_code": 2, "error": "invalid arguments"}')
            sys.exit(2)
    actual, builder = args
    sys.exit(0 if coverage_tools_ready(actual, builder, json_output=json_output) else 1)
