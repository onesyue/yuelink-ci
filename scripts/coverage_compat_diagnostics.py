#!/usr/bin/env python3
"""离线比较两份 Flutter coverage-union.json、mihomo 账本和已核验的合同基线。

仅比较现有证据，不执行 Git、签名校验或发布门禁。退出码 0 表示未发现异常，
1 表示覆盖率下降、无行数据、兼容性问题或基线偏移，2 表示输入无效。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

FINDINGS = {
    "gitlink_mismatch": "子模块提交与账本不符",
    "invalid_ledger": "当前账本未通过结构检查",
    "invalid_previous_ledger": "上次账本未通过结构检查",
    "invalid_transition": "升级前后账本不一致",
}


def line_counts(path: Path) -> tuple[int, int]:
    """The runner emits one False row per counter and another True row on a hit."""
    rows = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise TypeError("覆盖率记录必须是数组")
    counters = set()
    hits = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != 4:
            raise ValueError("覆盖率记录格式无效")
        source, kind, key, hit = row
        if (
            not isinstance(source, str)
            or not source.startswith("lib/")
            or any(part in ("", ".", "..") for part in source.split("/"))
            or kind not in ("DA", "BRDA", "FNDA")
            or not isinstance(key, str)
            or not key
            or type(hit) is not bool
            or (kind == "DA" and not re.fullmatch("[1-9][0-9]*", key))
        ):
            raise ValueError("覆盖率计数器无效")
        identity = (source, kind, key)
        target = hits if hit else counters
        if identity in target:
            raise ValueError("覆盖率记录重复")
        target.add(identity)
    if not hits <= counters:
        raise ValueError("覆盖率命中记录缺少对应计数器")
    return sum(kind == "DA" for _, kind, _ in hits), sum(
        kind == "DA" for _, kind, _ in counters
    )


def coverage_delta(before: Path, after: Path) -> dict:
    old, total = line_counts(before)
    new, current = line_counts(after)
    # Compare the exact ratios, even when the displayed change rounds to zero.
    difference = new * total - old * current
    denominator = total * current
    return {
        "before": {"covered": old, "lines": total},
        "after": {"covered": new, "lines": current},
        "delta_pp": round(100 * difference / denominator, 4) if denominator else None,
        "decreased": difference < 0 if denominator else None,
    }


def compat_summary(path: Path, previous: Path | None, gitlink: str | None) -> dict:
    # Load only the adjacent checker. Never call its history or network paths.
    script = Path(__file__).resolve().with_name("check-mihomo-upgrade-compat.py")
    spec = importlib.util.spec_from_file_location("mihomo_compat", script)
    if not spec or not spec.loader:
        raise ValueError("无法加载兼容性检查器")
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    ledger = checker.load_ledger(path)
    prior = checker.load_ledger(previous) if previous is not None else None
    findings = []
    for item, code in ((ledger, "invalid_ledger"), (prior, "invalid_previous_ledger")):
        if item is not None:
            try:
                checker.inspect(item)
            except checker.CompatError:
                findings.append(code)
    transition_checked = prior is not None and not findings
    gitlink_checked = gitlink is not None and "invalid_ledger" not in findings
    if transition_checked:
        try:
            checker.validate_transition(ledger, prior)
        except checker.CompatError:
            findings.append("invalid_transition")
    if gitlink_checked and gitlink != ledger["fork"]["pinned_head"]:
        findings.append("gitlink_mismatch")
    return {
        "scope": "ledger_only",
        "findings": sorted(findings),
        "gitlink_checked": gitlink_checked,
        "transition_checked": transition_checked,
    }


def summarize(args: argparse.Namespace) -> dict:
    for sha in (args.expected_baseline, args.actual_baseline, args.gitlink):
        if sha is not None and not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("提交标识无效")
    return {
        "schema": 1,
        "coverage": coverage_delta(args.before, args.after),
        "compat": compat_summary(args.ledger, args.previous_ledger, args.gitlink),
        "baseline": {"drift": args.expected_baseline != args.actual_baseline},
    }


def render(summary: dict) -> str:
    coverage = summary["coverage"]
    before, after = coverage["before"], coverage["after"]
    delta = coverage["delta_pp"]
    change = "行数据不足，无法比较" if delta is None else f"{delta:+.4f} 个百分点"
    findings = "、".join(FINDINGS[code] for code in summary["compat"]["findings"])
    baseline = "发生偏移" if summary["baseline"]["drift"] else "一致"
    return (
        f"行覆盖率 {before['covered']}/{before['lines']} → {after['covered']}/{after['lines']}，{change}\n"
        f"mihomo 账本{findings or '未发现问题'}（未核验提交历史及补丁）\n"
        f"合同基线{baseline}"
    )


class DiagnosticParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "参数无效，请使用 --help 查看用法\n")


def main(argv: list[str] | None = None) -> int:
    parser = DiagnosticParser(
        description=__doc__, allow_abbrev=False, add_help=False, usage=argparse.SUPPRESS
    )
    required = parser.add_argument_group("必填参数")
    required.add_argument(
        "--before",
        type=Path,
        required=True,
        metavar="文件",
        help="上次的 coverage-union.json",
    )
    required.add_argument(
        "--after",
        type=Path,
        required=True,
        metavar="文件",
        help="本次的 coverage-union.json",
    )
    required.add_argument(
        "--ledger", type=Path, required=True, metavar="文件", help="当前 mihomo 账本"
    )
    required.add_argument(
        "--expected-baseline",
        required=True,
        metavar="SHA",
        help="已核验的预期基线提交标识",
    )
    required.add_argument(
        "--actual-baseline", required=True, metavar="SHA", help="实际使用的基线提交标识"
    )
    optional = parser.add_argument_group("可选参数")
    optional.add_argument(
        "--previous-ledger",
        type=Path,
        metavar="文件",
        help="上次的 mihomo 账本，用于检查升级变更",
    )
    optional.add_argument(
        "--gitlink", metavar="SHA", help="源码记录的 mihomo 完整提交标识"
    )
    optional.add_argument("--json", action="store_true", help="输出固定字段的 JSON")
    optional.add_argument("-h", "--help", action="help", help="显示使用说明")
    args = parser.parse_args(argv)
    try:
        summary = summarize(args)
    except (OSError, TypeError, ValueError, RecursionError):
        print(
            "无法读取诊断数据，请检查覆盖率记录、账本格式和完整提交标识",
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(summary, sort_keys=True, ensure_ascii=False)
        if args.json
        else render(summary)
    )
    return int(
        summary["coverage"]["decreased"] is not False
        or bool(summary["compat"]["findings"])
        or summary["baseline"]["drift"]
    )


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())
