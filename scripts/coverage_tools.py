"""Require an exact coverage-tools checkout of the release builder."""

import re
import sys


def coverage_tools_ready(actual: str, builder: str) -> bool:
    if not isinstance(builder, str) or not re.fullmatch(r"[0-9a-f]{40}", builder) or actual != builder:
        print("NOT-READY coverage_sha coverage tools differ from the exact builder")
        return False
    print(f"READY coverage_sha coverage tools match builder {builder}")
    return True


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print("请提供覆盖率工具和构建器的两个完整提交标识", file=sys.stderr)
        sys.exit(2)
    actual, builder = sys.argv[1:]
    sys.exit(0 if coverage_tools_ready(actual, builder) else 1)
