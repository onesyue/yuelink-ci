#!/usr/bin/env python3
"""Run discovered unittest policy modules under tests/ in parallel subprocesses."""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
from constants import POLICY_SHARD_SIZE, POLICY_SHARD_THRESHOLD  # noqa: E402

RAN_TESTS_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)
_UNITTEST_BASE = "Test" + "Case"


def discovered_modules(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(path.stem for path in directory.glob("test_*.py") if path.is_file())


def _python_command() -> str:
    return shutil.which("python3") or sys.executable


def _is_direct_testcase_base(base: ast.expr) -> bool:
    return (isinstance(base, ast.Name) and base.id == _UNITTEST_BASE) or (
        isinstance(base, ast.Attribute) and base.attr == _UNITTEST_BASE
    )


def _shardable_targets(path: Path, *, split_from: int = POLICY_SHARD_THRESHOLD) -> list[str] | None:
    """Return dotted unittest targets if a large module has no module/class fixtures."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    targets: list[str] = []
    testcase_classes: set[str] = set()
    other_classes: list[ast.ClassDef] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in ("setUpModule", "tearDownModule", "load_tests"):
                return None
        elif isinstance(node, ast.ClassDef):
            direct_bases = [_is_direct_testcase_base(base) for base in node.bases]
            if any(direct_bases):
                # Multiple bases (mixins) may inherit test_* methods or class fixtures.
                if len(node.bases) != 1:
                    return None
                testcase_classes.add(node.name)
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if child.name in ("setUpClass", "tearDownClass"):
                            return None
                        if child.name.startswith("test_"):
                            targets.append(f"{path.stem}.{node.name}.{child.name}")
            else:
                other_classes.append(node)
    for node in other_classes:
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if child.name in ("setUpClass", "tearDownClass") or child.name.startswith("test_"):
                    return None
        for base in node.bases:
            if isinstance(base, ast.Name) and base.id in testcase_classes:
                return None
            if isinstance(base, ast.Attribute) and base.attr in testcase_classes:
                return None
    if len(targets) < split_from:
        return None
    return targets


def _run_unit(
    python_exe: str,
    directory: Path,
    cwd: Path,
    module_name: str,
    dotted_targets: list[str] | None,
) -> tuple[str, int, str, int | None, float]:
    started = time.monotonic()
    env = None
    if dotted_targets is None:
        command = [
            python_exe,
            "-m",
            "unittest",
            "discover",
            "-s",
            str(directory),
            "-p",
            f"{module_name}.py",
            "-v",
        ]
    else:
        existing_py = os.environ.get("PYTHONPATH", "")
        dir_str = str(directory)
        env = {
            **os.environ,
            "PYTHONPATH": f"{dir_str}{os.pathsep}{existing_py}" if existing_py else dir_str,
        }
        command = [python_exe, "-m", "unittest", "-v", *dotted_targets]
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        return module_name, 1, str(exc), 0, time.monotonic() - started
    output = result.stdout + result.stderr
    match = RAN_TESTS_RE.search(output)
    ran_count = int(match.group(1)) if match is not None else None
    code = result.returncode
    if code == 0 and ran_count == 0:
        code = 1
        output = (output.rstrip("\n") + f"\n{module_name}: unittest executed 0 tests\n").lstrip("\n")
    return module_name, code, output, ran_count, time.monotonic() - started


def run_policy_tests(
    directory: Path,
    *,
    cwd: Path | None = None,
    workers: int | None = None,
    python_exe: str | None = None,
    shard_from: int = POLICY_SHARD_THRESHOLD,
    shard_size: int = POLICY_SHARD_SIZE,
) -> int:
    directory = directory.resolve()
    cwd = (cwd or directory.parent).resolve()
    names = discovered_modules(directory)
    if not names:
        print("policy discovery found no test modules", file=sys.stderr)
        return 1

    units: list[tuple[str, list[str] | None]] = []
    for name in names:
        targets = _shardable_targets(directory / f"{name}.py", split_from=shard_from)
        if targets is None:
            units.append((name, None))
        else:
            for idx in range(0, len(targets), max(1, shard_size)):
                units.append((name, targets[idx : idx + max(1, shard_size)]))

    if workers is None:
        workers = os.cpu_count() or 1
    workers = max(1, min(int(workers), len(units)))
    runner_python = python_exe or _python_command()

    per_module: dict[str, list[tuple[int, str, int | None, float]]] = {name: [] for name in names}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_run_unit, runner_python, directory, cwd, mod_name, chunk)
            for mod_name, chunk in units
        ]
        for future in as_completed(futures):
            mod_name, code, output, ran_count, elapsed = future.result()
            per_module[mod_name].append((code, output, ran_count, elapsed))

    failures = 0
    total_cases = 0
    saw_counts = False
    for name in names:
        parts = per_module[name]
        mod_code = 0
        mod_outputs: list[str] = []
        mod_cases = 0
        mod_saw_count = False
        mod_max_elapsed = 0.0
        for code, output, ran_count, elapsed in parts:
            mod_max_elapsed = max(mod_max_elapsed, elapsed)
            if ran_count is not None:
                mod_saw_count = True
                saw_counts = True
                mod_cases += ran_count
                total_cases += ran_count
            if code != 0:
                if mod_code == 0:
                    mod_code = code
                if output:
                    mod_outputs.append(output)
        if mod_code == 0 and mod_saw_count and mod_cases == 0:
            mod_code = 1
            mod_outputs.append(f"{name}: unittest executed 0 tests\n")
        if mod_code == 0:
            suffix = f" ({mod_cases} tests, {mod_max_elapsed:.2f}s)" if mod_saw_count else ""
            print(f"ok {name}{suffix}", flush=True)
            continue
        failures += 1
        print(f"FAIL {name} exit={mod_code} ({mod_max_elapsed:.2f}s)", flush=True)
        combined = "\n".join(out.rstrip("\n") for out in mod_outputs if out).strip("\n")
        if combined:
            print(combined, flush=True)

    if saw_counts and total_cases == 0:
        print("policy tests executed 0 test cases", file=sys.stderr)
        return 1
    if failures:
        print(f"policy tests failed: {failures} of {len(names)} modules", file=sys.stderr)
        return 1
    summary = f", {total_cases} tests" if saw_counts else ""
    print(f"policy tests ok: {len(names)} modules{summary}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests-dir", type=Path, default=ROOT / "tests")
    parser.add_argument("--workers", type=int, default=None)
    args = parser.parse_args(argv)
    return run_policy_tests(args.tests_dir, cwd=ROOT, workers=args.workers)


if __name__ == "__main__":
    raise SystemExit(main())
