#!/usr/bin/env python3
"""Run YueLink's generated panel-client drift check when the source provides it.

``tool/openapi/check_drift.py`` compares the pinned YueBoard OpenAPI slice with
``lib/infrastructure/datasources/panel/generated/panel_client.g.dart``. Older
source trees have no ``tool/openapi`` directory and skip this gate. A path that
exists but is not a complete real directory fails closed.

Usage:
    python3 scripts/check_openapi_panel_drift.py <yuelink-repo-root>
"""

from __future__ import annotations

import runpy
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
OPENAPI_DRIFT_TIMEOUT_SECONDS = _LIMITS["OPENAPI_DRIFT_TIMEOUT_SECONDS"]
TIMEOUT_EXIT_CODE = _LIMITS["TIMEOUT_EXIT_CODE"]

# RFC 5737 TEST-NET-1. Synthetic fixtures cite this host. The gate never dials it.
TEST_NET_1_HOST = "192.0.2.10"

OPENAPI_TOOL_DIR = Path("tool") / "openapi"
DRIFT_SCRIPT_NAME = "check_drift.py"
GENERATOR_SCRIPT_NAME = "generate_panel_client.py"
SLICE_FILE_NAME = "slice.json"
SOURCE_FILE_NAME = "source.json"
PIN_FILE_NAME = "yueboard-api.v1.json"
REQUIRED_TOOL_FILES = (
    DRIFT_SCRIPT_NAME,
    GENERATOR_SCRIPT_NAME,
    SLICE_FILE_NAME,
    SOURCE_FILE_NAME,
    PIN_FILE_NAME,
)
GENERATED_PANEL_CLIENT = (
    Path("lib")
    / "infrastructure"
    / "datasources"
    / "panel"
    / "generated"
    / "panel_client.g.dart"
)

STATUS_SKIP = "skip"
STATUS_FAIL = "fail"
STATUS_RUN = "run"

SKIP_MESSAGE = "SKIP openapi panel drift: tool/openapi is absent"
FAIL_PREFIX = "FAIL openapi panel drift:"
PARTIAL_DIRECTORY = f"{FAIL_PREFIX} tool/openapi is partial: must be a real directory"

Runner = Callable[[Path], int]


def _real_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def classify(root: Path) -> tuple[str, str]:
    """Return ``(status, detail)`` for a YueLink source root."""
    tool = root / OPENAPI_TOOL_DIR
    if tool.is_symlink() or (tool.exists() and not tool.is_dir()):
        return STATUS_FAIL, PARTIAL_DIRECTORY
    if not tool.exists():
        return STATUS_SKIP, SKIP_MESSAGE
    incomplete: list[str] = []
    for name in REQUIRED_TOOL_FILES:
        candidate = tool / name
        if not _real_file(candidate):
            incomplete.append(f"{OPENAPI_TOOL_DIR.as_posix()}/{name}")
    generated = root / GENERATED_PANEL_CLIENT
    if not _real_file(generated):
        incomplete.append(GENERATED_PANEL_CLIENT.as_posix())
    if incomplete:
        listed = ", ".join(incomplete)
        return STATUS_FAIL, f"{FAIL_PREFIX} tool/openapi is partial: {listed}"
    return STATUS_RUN, ""


def check_root(root: Path, runner: Runner | None = None) -> int:
    """Skip, fail, or execute the source tree's drift checker."""
    status, detail = classify(root)
    if status == STATUS_SKIP:
        print(detail)
        return 0
    if status == STATUS_FAIL:
        print(detail, file=sys.stderr)
        return 1
    script = root / OPENAPI_TOOL_DIR / DRIFT_SCRIPT_NAME
    if runner is not None:
        return runner(script)
    try:
        completed = subprocess.run(
            [sys.executable, str(script)],
            cwd=root,
            check=False,
            timeout=OPENAPI_DRIFT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        print(f"{FAIL_PREFIX} {DRIFT_SCRIPT_NAME} exceeded the deadline", file=sys.stderr)
        return TIMEOUT_EXIT_CODE
    except OSError as exc:
        print(f"{FAIL_PREFIX} could not run {DRIFT_SCRIPT_NAME}: {exc}", file=sys.stderr)
        return 1
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] in ("-h", "--help"):
        print("usage: check_openapi_panel_drift.py <yuelink-repo-root>", file=sys.stderr)
        return 2
    root = Path(args[0])
    if not root.is_dir():
        print(f"{FAIL_PREFIX} source root is not a directory", file=sys.stderr)
        return 2
    return check_root(root)


if __name__ == "__main__":
    raise SystemExit(main())
