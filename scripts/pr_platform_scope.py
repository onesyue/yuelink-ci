#!/usr/bin/env python3
"""Decide which dial platforms a pull request still has to run.

Release and dispatch runs always run every platform. A pull request reruns a
platform only when that platform's dial inputs changed relative to the base
commit: its matrix row, the steps that apply to it, workflow-wide settings,
the shared dial header, the baseline job, and the script bytes those steps
name. Unchanged platforms are omitted so the pull request does not repeat a
dial whose inputs match the base. A comparison that cannot be proved reruns
every platform.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import runpy
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath

DIAL_PLATFORMS = ("windows", "macos", "linux", "android")
CALLER = ".github/workflows/build.yml"
SCOPE_SCRIPT = "scripts/pr_platform_scope.py"
MATRIX_FILE = "scripts/dial_platform_matrix.yml"
Reader = Callable[[str], bytes | None]


class ScopeError(RuntimeError):
    pass


def _job(workflow: str, name: str) -> str:
    match = re.search(
        rf"(?ms)^  {re.escape(name)}:\n(.*?)(?=^  [A-Za-z0-9_]+:\n|\Z)",
        workflow,
    )
    if match is None:
        raise ScopeError(f"missing job {name}")
    return match.group(1)


def _matrix_rows(text: str) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    rows: dict[str, str] = {}
    records: dict[str, dict[str, object]] = {}
    current: str | None = None
    buf: list[str] = []
    record: dict[str, object] = {}

    def flush() -> None:
        if current is not None:
            if len(record) == 1:
                raise ScopeError("拨测平台缺少配置字段")
            rows[current] = "".join(buf)
            records[current] = record

    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        line = raw + "\n"
        row = re.fullmatch(r"- name: (\w+)", raw)
        if row:
            flush()
            current = row.group(1)
            if current in rows:
                raise ScopeError("拨测平台重复")
            buf = [line]
            record = {"name": current}
            continue
        field = re.fullmatch(r"  ([A-Za-z0-9_]+): (\S.*)", raw)
        if current is None or not field or field.group(1) in record:
            raise ScopeError("拨测矩阵字段无效或重复")
        key, value = field.groups()
        try:
            record[key] = int(value) if value.isdecimal() else value
        except ValueError as exc:
            raise ScopeError("拨测矩阵数值无效") from exc
        buf.append(line)
    flush()
    if set(rows) != set(DIAL_PLATFORMS):
        raise ScopeError("拨测平台集合不完整或包含未知平台")
    return rows, records


def _steps(job: str) -> list[str]:
    marker = "\n    steps:\n"
    index = job.find(marker)
    if index < 0:
        raise ScopeError("job has no steps")
    parts = re.split(r"(?m)^      - ", job[index + len(marker):])[1:]
    if not parts:
        raise ScopeError("job steps are empty")
    return ["      - " + part for part in parts]


def _condition(step: str) -> str | None:
    match = re.search(r"(?m)^        if:[ \t]*(.+)$", step)
    if match is None:
        return None
    following = step[match.end():].splitlines()
    next_line = next((line for line in following if line.strip() and not line.lstrip().startswith("#")), "")
    if next_line.startswith(" " * 9):
        return None  # A continuation can change the meaning of the first line.
    return match.group(1).strip()


def _step_applies(step: str, platform: str) -> bool:
    condition = _condition(step)
    if condition is None:
        return True
    # Only a complete positive equality proves exclusion. In particular,
    # negation and disjunction may apply to platforms absent from the text.
    match = re.fullmatch(r"(?:always\(\)\s*&&\s*)?matrix\.(name|kind)\s*==\s*'(\w+)'", condition)
    if match and match[2] in DIAL_PLATFORMS and (match[1] == "name" or match[2] == "android"):
        return platform == match[2]
    return True


def _paths(blob: str) -> tuple[str, ...]:
    found = re.findall(
        r"(?:scripts|\.github/workflows)/[A-Za-z0-9_./-]+\.(?:py|sh|yml)",
        blob,
    )
    paths = {PurePosixPath(path) for path in found}
    if any(".." in path.parts for path in paths):
        raise ScopeError("工作流引用路径不能包含上级目录")
    return tuple(sorted({path.as_posix() for path in paths} | {CALLER, SCOPE_SCRIPT}))


def _digest(text: str, reader: Reader) -> str:
    chunk = [text.encode()]
    for path in _paths(text):
        data = reader(path)
        if data is None:
            raise ScopeError(f"missing {path}")
        chunk.append(path.encode() + b"\0" + data)
    return hashlib.sha256(b"\n".join(chunk)).hexdigest()


def _load_matrix(reader: Reader) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    raw = reader(MATRIX_FILE)
    if raw is None:
        raise ScopeError(f"missing {MATRIX_FILE}")
    try:
        return _matrix_rows(raw.decode())
    except UnicodeDecodeError as exc:
        raise ScopeError("拨测矩阵必须使用 UTF-8 编码") from exc


def unit_digests(workflow: str, reader: Reader) -> dict[str, str]:
    # Top-level settings may appear on either side of the jobs mapping.
    section = re.search(
        r"(?ms)^jobs:[ \t]*(?:#[^\n]*)?\n(.*?)(?=^[^\s#]|\Z)", workflow
    )
    if section is None:
        raise ScopeError("missing jobs mapping")
    jobs = section.group(1)
    settings = workflow[:section.start()] + workflow[section.end():]
    dial = _job(jobs, "dial_gate")
    rows, _records = _load_matrix(reader)
    steps_at = dial.find("\n    steps:\n")
    if steps_at < 0:
        raise ScopeError("job has no steps")
    shared = settings + "\n" + dial[:steps_at] + "\n" + _job(jobs, "baseline_binding")
    shared += "\n" + _job(jobs, "platform_scope")
    steps = _steps(dial)
    digests: dict[str, str] = {}
    for platform in DIAL_PLATFORMS:
        applied = "".join(step for step in steps if _step_applies(step, platform))
        digests[platform] = _digest(shared + "\n" + rows[platform] + applied, reader)
    digests["ios"] = _digest(_job(jobs, "ios_unsigned_compile") + shared, reader)
    digests["auth"] = _digest(_job(jobs, "linux_auth_storage") + shared, reader)
    return digests


def _all(digests: Mapping[str, str], rows: list[dict[str, object]]) -> dict[str, object]:
    return {
        "names": list(DIAL_PLATFORMS),
        "skipped": [],
        "ios": True,
        "auth": True,
        "rows": rows,
        "digests": dict(digests),
    }


def decide(
    event: str,
    head_workflow: str,
    head_reader: Reader,
    base_workflow: str | None = None,
    base_reader: Reader | None = None,
) -> dict[str, object]:
    """Return the platforms to run. Unproved comparisons run every platform."""
    head = unit_digests(head_workflow, head_reader)
    _texts, records = _load_matrix(head_reader)
    every = [records[name] for name in DIAL_PLATFORMS]
    if event != "pull_request" or base_workflow is None or base_reader is None:
        return _all(head, every)
    try:
        base = unit_digests(base_workflow, base_reader)
    except (ScopeError, OSError):
        return _all(head, every)
    names = [platform for platform in DIAL_PLATFORMS if head[platform] != base[platform]]
    return {
        "names": names,
        "skipped": [platform for platform in DIAL_PLATFORMS if platform not in names],
        "ios": head["ios"] != base["ios"],
        "auth": head["auth"] != base["auth"],
        "rows": [records[name] for name in names],
        "digests": head,
    }


def _git_show(rev: str, path: str) -> bytes | None:
    if rev in ("", "HEAD"):
        file = Path(path)
        return file.read_bytes() if file.is_file() else None
    proc = subprocess.run(
        ["git", "show", f"{rev}:{path}"],
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


def diagnostic_report(scope, gates: list[Path], ledger: Path | None) -> tuple[str, str]:
    """Use only trusted sibling scripts, never programs from the input artifacts."""
    def helper(filename: str, function: str):
        return runpy.run_path(str(Path(__file__).resolve().with_name(filename)))[function]

    rows = helper("dial_thresholds.py", "diagnostic_rows")(gates, DIAL_PLATFORMS)
    freeze = helper("antifreeze_lint.py", "diagnostic_counts")(Path.cwd())
    compat = helper("check-mihomo-upgrade-compat.py", "diagnostic_counts")(ledger)
    report = {
        "schema": 1,
        "scope": {key: scope[key] for key in ("names", "skipped", "ios", "auth")},
        "dial": rows,
        "antifreeze": freeze,
        "compat": compat,
    }
    success = min(row["success_delta"] for row in rows)
    latencies = [row["latency_delta_ms"] for row in rows if row["latency_delta_ms"] is not None]
    latency = f"{max(latencies):+.2f} 毫秒" if latencies else "无可比值"
    grown = freeze["grown"] if freeze["grown"] is not None else "无祖先基线"
    commits = compat["ledger"]["commit_order"] if compat["ledger"] is not None else "未提供"
    summary = (
        f"运行 {','.join(scope['names']) or '无'}，跳过 {','.join(scope['skipped']) or '无'}，"
        f"iOS 编译{'运行' if scope['ios'] else '跳过'}，鉴权{'运行' if scope['auth'] else '跳过'}"
        f" | 拨测 {len(rows)} 项，成功数减下限最小值 {success:+d}，延迟减上限最大值 {latency}"
        f" | 防冻结命中 {freeze['hits']}，新增 {freeze['added']}，过期 {freeze['stale']}，增长 {grown}"
        f" | 兼容性基线补丁 {compat['floor_patches']}，账本提交 {commits}（仅结构检查）"
    )
    return json.dumps(report, sort_keys=True, separators=(",", ":"), allow_nan=False), summary


def emit(scope: Mapping[str, object], destination: Path | None) -> None:

    names = scope["names"]
    payload = {
        "names": names,
        "skipped": scope["skipped"],
        "ios": bool(scope["ios"]),
        "auth": bool(scope["auth"]),
    }
    if destination is not None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(payload, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
    lines = [
        "names=" + json.dumps(names, separators=(",", ":")),
        "ios=" + ("true" if payload["ios"] else "false"),
        "auth=" + ("true" if payload["auth"] else "false"),
        "rows=" + json.dumps(scope["rows"], separators=(",", ":")),
    ]
    text = "\n".join(lines) + "\n"
    github = os.environ.get("GITHUB_OUTPUT")
    if github:
        with open(github, "a", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--base", default="")
    parser.add_argument("--workflow", type=Path, required=True)
    output = parser.add_mutually_exclusive_group(required=True)
    output.add_argument("--json", type=Path)
    output.add_argument("--diagnose", action="store_true",
                        help="只读诊断，标准输出为 JSON，标准错误为摘要，不写入工作流输出")
    parser.add_argument("--dial-gate", type=Path, action="append",
                        help="已计算中位数的 gate.json，每个平台提供一次，差值为候选值减阈值")
    parser.add_argument("--compat-ledger", type=Path, help="可选的兼容性账本，仅检查本地结构")
    args = parser.parse_args(argv)
    if args.diagnose and not args.dial_gate:
        parser.error("只读诊断需要至少一个 --dial-gate")
    if not args.diagnose and (args.dial_gate or args.compat_ledger):
        parser.error("--dial-gate 和 --compat-ledger 仅用于 --diagnose")
    head_reader: Reader = lambda path: _git_show("HEAD", path)
    base_workflow = None
    base_reader = None
    if args.event == "pull_request":
        if not re.fullmatch(r"[0-9a-f]{40}", args.base):
            print("::error::pull request base is not 40 lowercase hex", file=sys.stderr)
            return 1
        try:
            absolute = Path(os.path.abspath(args.workflow))
            if absolute != args.workflow.resolve():
                raise ValueError("工作流路径含符号链接")
            relative = absolute.relative_to(Path.cwd())
            shown = _git_show(args.base, relative.as_posix())
            base_workflow = None if shown is None else shown.decode()
            base_reader = lambda path, rev=args.base: _git_show(rev, path)
        except (OSError, ValueError):
            # An unreadable base can never justify skipping a platform.
            base_workflow = None
    try:
        workflow = args.workflow.read_text(encoding="utf-8")
        scope = decide(args.event, workflow, head_reader, base_workflow, base_reader)
    except (OSError, ScopeError, UnicodeError):
        print("::error::无法读取或输出拨测范围，请检查工作流、矩阵和文件路径", file=sys.stderr)
        return 1
    if args.diagnose:
        try:
            payload, summary = diagnostic_report(scope, args.dial_gate, args.compat_ledger)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, OverflowError):
            print("无法生成诊断，请检查拨测证据、防冻结基线和兼容性账本", file=sys.stderr)
            return 1
        print(payload)
        print(summary, file=sys.stderr)
    else:
        try:
            emit(scope, args.json)
        except OSError:
            print("::error::无法写入拨测范围", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
