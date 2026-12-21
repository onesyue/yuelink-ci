"""Judge dial measurements and compare regression margins offline."""

import argparse
import json
import math
import os
import re
import runpy
import subprocess
import sys
from collections import Counter
from contextlib import redirect_stderr
from decimal import Decimal
from io import StringIO
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
MATRIX = Path(__file__).resolve().with_name("dial_platform_matrix.yml")

ROUNDS = 5
SAMPLES_PER_ROUND = 20
MEASURED_SAMPLES = ROUNDS * SAMPLES_PER_ROUND
MIN_SUCCESS_RATE = _LIMITS["DIAL_MIN_SUCCESS_RATE"]
MIN_SUCCESSES = math.ceil(MIN_SUCCESS_RATE * MEASURED_SAMPLES)
SUCCESS_SLACK_SAMPLES = 1
LATENCY_GROWTH_FACTOR = 1.30
LATENCY_SLACK_MS = 100
NATIVE_LATENCY_REASON = "candidate p95 slower than baseline by more than 30 percent"
NATIVE_VERDICT_FAILURE = "dialgate: dial gate failed"
TABLE_HEADER = "| platform | protocol | baseline success | candidate success (minimum) | baseline median ms | candidate median ms (limit) | pass |"
TABLE_DIVIDER = "|---|---|---:|---:|---:|---:|:---:|"


def valid_latency(value):
    try:
        return type(value) in (float, int) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def latency_limit(baseline):
    if baseline is None:
        return None
    if not valid_latency(baseline):
        raise ValueError("基准延迟无效")
    if baseline == 0:
        return None
    # Round the decimal limit once, so equality passes and the next float fails.
    ms = Decimal(str(baseline))
    limit = float(max(ms * Decimal(str(LATENCY_GROWTH_FACTOR)), ms + LATENCY_SLACK_MS))
    if not math.isfinite(limit):
        raise ValueError("延迟上限超出数值范围")
    return limit


def valid_counts(row, role):
    total = row.get(role + "_samples", MEASURED_SAMPLES)
    ok = row.get(role + "_ok")
    return (type(total) is int and total == MEASURED_SAMPLES
            and type(ok) is int and 0 <= ok <= total)


def threshold_result(row):
    for role in ("baseline", "candidate"):
        ms = row.get(role + "_median_ms")
        if not valid_counts(row, role):
            return "invalid_input"
        if not (valid_latency(ms) if row[role + "_ok"] else ms is None):
            return "invalid_input"
    successful = row["candidate_ok"]
    if successful < MIN_SUCCESSES:
        return "success_rate_failed"
    if successful + SUCCESS_SLACK_SAMPLES < row["baseline_ok"]:
        return "success_drop_failed"
    limit = latency_limit(row["baseline_median_ms"])
    candidate = row["candidate_median_ms"]
    if candidate is not None and (limit is None or candidate <= limit):
        return "passed"
    return "latency_failed"


def within_thresholds(row):
    return threshold_result(row) == "passed"


def format_row(platform, row, passed):
    def rate(role):
        if role + "_samples" not in row or not valid_counts(row, role):
            return "n/a"
        successes = row[role + "_ok"]
        samples = row[role + "_samples"]
        return f"{successes / samples:.2f} ({successes}/{samples})"

    def ms(value):
        return "n/a" if value is None else f"{value:.1f}"

    baseline = row["baseline_median_ms"]
    limit = latency_limit(baseline)
    limit_label = "no relative limit" if limit is None else f"≤{limit:.1f} ms"
    return (f"| {platform} | {row['protocol']} | {rate('baseline')} | {rate('candidate')} "
            f"(≥{MIN_SUCCESS_RATE:.2f}, baseline −{SUCCESS_SLACK_SAMPLES} sample) | "
            f"{ms(baseline)} | {ms(row['candidate_median_ms'])} ({limit_label}, "
            f"×{LATENCY_GROWTH_FACTOR:.2f} or +{LATENCY_SLACK_MS} ms) | {'pass' if passed else 'FAIL'} |")


def percentile(values, p):
    """Linearly interpolate successful latencies at rank (n - 1) * p / 100."""
    if type(p) not in (int, float) or not 0 <= p <= 100:
        raise ValueError("百分位必须在 0 到 100 之间")
    if not values:
        return None
    if any(not valid_latency(ms) for ms in values):
        raise ValueError("延迟采样无效")
    ordered = sorted(values)
    rank = Decimal(str(p)) * (len(ordered) - 1) / 100
    index = int(rank)
    left = ordered[index]
    if rank == index:
        return left
    right = ordered[index + 1]
    # Keep the gate's native range check for the even-sample median.
    if p == 50 and not math.isfinite((left + right) / 2):
        raise ValueError("延迟中位数超出数值范围")
    fraction = rank - index
    return float(Decimal(str(left)) * (1 - fraction) + Decimal(str(right)) * fraction)


def measured_median(report, row, role):
    observations = report["proxies"][row["protocol"]]["observations"]
    if not isinstance(observations, list) or any(
        not isinstance(o, dict) or type(o.get("warmup")) is not bool
        or (not o["warmup"] and type(o.get("ok")) is not bool) for o in observations
    ):
        raise ValueError("拨号采样标记无效")
    samples = [o for o in observations if o["warmup"] is False]
    successes = [o.get("latency_ms") for o in samples if o["ok"] is True]
    if len(samples) != MEASURED_SAMPLES or len(successes) != row[role + "_ok"]:
        raise ValueError(f"incomplete {role} samples for {row['protocol']}")
    return percentile(successes, 50)


def read_evidence(path):
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("拨号证据包含重复字段")
        return obj

    def finite_number(raw):
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("拨号证据包含非有限数值")
        return value

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                      parse_float=finite_number, parse_constant=finite_number)


def read_measurements(directory, *, exact_protocols=False):
    gate = read_evidence(directory / "gate.json")
    if (not isinstance(gate, dict) or not isinstance(gate.get("platform"), str)
            or not gate["platform"].strip() or not isinstance(gate.get("rows"), list)
            or not gate["rows"] or type(gate.get("pass")) is not bool):
        raise ValueError("拨号判定无效")
    protocols = set()
    for row in gate["rows"]:
        if (not isinstance(row, dict) or type(row.get("pass")) is not bool
                or not isinstance(row.get("protocol"), str) or not row["protocol"].strip()
                or row["protocol"] in protocols or not isinstance(row.get("rounds"), list)
                or any(not isinstance(r, dict) or type(r.get("success_pass")) is not bool
                       for r in row["rounds"])):
            raise ValueError("拨号协议或轮次无效")
        protocols.add(row["protocol"])
        for role in ("baseline", "candidate"):
            if role + "_samples" not in row or not valid_counts(row, role):
                raise ValueError("拨号采样总数无效")
    if gate["pass"] != all(row["pass"] is True for row in gate["rows"]):
        raise ValueError("platform verdict differs from protocol verdicts")
    reports = {role: read_evidence(directory / (role + ".json"))
               for role in ("baseline", "candidate")}
    if exact_protocols and any(not isinstance(report["proxies"], dict)
                               or protocols != report["proxies"].keys() for report in reports.values()):
        raise ValueError("拨号证据协议不符")
    for row in gate["rows"]:
        for role, report in reports.items():
            row[role + "_median_ms"] = measured_median(report, row, role)
    return gate


def rounds_pass(row):
    return len(row["rounds"]) == ROUNDS and all(r["success_pass"] is True for r in row["rounds"])


def evaluate(directory, native_status):
    gate = read_measurements(directory)
    if native_status not in (0, 1) or gate["pass"] is not (native_status == 0):
        raise ValueError("native status differs from its validated dial verdict")
    counts = Counter()
    for row in gate["rows"]:
        # The native comparator validated identity, every (round,index) pair
        # and the reported totals before writing gate.json. Preserve any
        # non-latency refusal, including future native checks.
        native_ok = row["pass"] is True or row.get("reason") == NATIVE_LATENCY_REASON
        if not native_ok:
            result = "native_refused"
        elif not rounds_pass(row):
            result = "round_failed"
        else:
            result = threshold_result(row)
        counts[result] += 1
        row["pass"] = result == "passed"
        if row.get("reason") == NATIVE_LATENCY_REASON:
            del row["reason"]
        if not row["pass"] and not row.get("reason"):
            row["reason"] = "candidate failed dial success or median latency threshold"
    gate["pass"] = all(row["pass"] for row in gate["rows"])
    return gate, counts


def utf8_stdout():
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8", errors="replace")


def judge(directory, native_status):
    gate, _ = evaluate(directory, native_status)
    lines = [TABLE_HEADER, TABLE_DIVIDER]
    lines.extend(format_row(gate["platform"], row, row["pass"]) for row in gate["rows"])
    table = "\n".join(lines) + "\n"
    (directory / "gate.json").write_text(json.dumps(gate, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    utf8_stdout()
    print(table, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(table)
    return gate["pass"]


def resolve_command(command):
    if os.name == "nt" and command and command[0] == "bash":
        roots = [
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            os.environ.get("ProgramW6432", r"C:\Program Files"),
        ]
        for base in dict.fromkeys(roots):
            for rel in (("Git", "bin", "bash.exe"), ("Git", "usr", "bin", "bash.exe")):
                candidate = Path(base).joinpath(*rel)
                if candidate.is_file():
                    return [str(candidate), *command[1:]]
    return list(command)


def matrix_platforms():
    """Read the repository's flat, unquoted matrix in declaration order."""
    platforms = {}
    name = None
    for line in MATRIX.read_text(encoding="utf-8").splitlines():
        if line.startswith("-"):
            match = re.fullmatch(r"- name: ([\w-]+)", line, re.ASCII)
            if not match or match[1] in platforms:
                raise ValueError("拨号矩阵名称无效或重复")
            name = match[1]
            platforms[name] = None
        elif line.startswith("  platform:"):
            match = re.fullmatch(r"  platform: ([\w-]+)", line, re.ASCII)
            if name is None or not match or platforms[name] is not None:
                raise ValueError("拨号矩阵平台无效或重复")
            platforms[name] = match[1]
    if not platforms or None in platforms.values() or len(set(platforms.values())) != len(platforms):
        raise ValueError("拨号矩阵平台缺失或重复")
    return platforms


def simulate(pair, p):
    """Each null is a failed attempt, never a missing denominator."""
    row = {}
    for role in ("baseline", "candidate"):
        samples = pair[role]
        if not isinstance(samples, list) or len(samples) != MEASURED_SAMPLES:
            raise ValueError("拨号采样总数无效")
        successes = [ms for ms in samples if ms is not None]
        row[role + "_ok"] = len(successes)
        row[role + "_median_ms"] = percentile(successes, p)
    return row


def difference(after, before):
    if after is None or before is None:
        return None
    return float(Decimal(str(after)) - Decimal(str(before)))


def regression_diff(platform, row):
    baseline, candidate = row["baseline_median_ms"], row["candidate_median_ms"]
    limit = latency_limit(baseline)
    minimum = max(MIN_SUCCESSES, row["baseline_ok"] - SUCCESS_SLACK_SAMPLES)
    result = threshold_result(row)
    # An offline comparison must never turn a recorded refusal into a pass.
    if "rounds" in row and not rounds_pass(row):
        result = "round_failed"
    elif result == "passed" and row.get("pass") is False:
        result = "native_refused"
    return {
        "platform": platform, "protocol": row.get("protocol"), "result": result,
        "baseline_ok": row["baseline_ok"], "candidate_ok": row["candidate_ok"],
        "success_delta": row["candidate_ok"] - row["baseline_ok"],
        "success_minimum": minimum, "success_margin": row["candidate_ok"] - minimum,
        "baseline_ms": baseline, "candidate_ms": candidate,
        "latency_delta_ms": difference(candidate, baseline),
        "latency_limit_ms": limit, "latency_margin_ms": difference(limit, candidate),
    }


def matrix_diff(directory, sample_path, p):
    platforms = matrix_platforms()
    samples = {}
    if sample_path is not None:
        samples = read_evidence(sample_path)
        if not isinstance(samples, dict) or samples.keys() - set(platforms.values()):
            raise ValueError("模拟样本平台无效")
    elif directory is None:
        # A reproducible example exactly on both inclusive boundaries.
        pair = {"baseline": [100] * MEASURED_SAMPLES,
                "candidate": [200] * (MEASURED_SAMPLES - 1) + [None]}
        samples = dict.fromkeys(platforms.values(), pair)
    rows = []
    for name, platform in platforms.items():
        try:
            if directory is None:
                measurements = [simulate(samples[platform], p)]
            else:
                gate = read_measurements(directory / ("dial-gate-" + name), exact_protocols=True)
                if gate["platform"] != platform:
                    raise ValueError("拨号证据平台不符")
                measurements = sorted(gate["rows"], key=lambda r: r["protocol"])
                if any(not re.fullmatch(r"[a-zA-Z0-9_.-]+", r["protocol"]) for r in measurements):
                    raise ValueError("拨号协议名无效")
            rows.extend([regression_diff(platform, row) for row in measurements])
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            rows.append({"platform": platform, "result": "invalid_input"})
    return rows


RESULT_LABELS = {
    "passed": "通过", "success_rate_failed": "成功率不足", "success_drop_failed": "成功数下降",
    "latency_failed": "延迟超限", "native_refused": "原判定未通过", "round_failed": "轮次未通过",
    "invalid_input": "输入无效",
}


def diff_table(rows, p):
    def show(value):
        return "—" if value is None else str(value).removesuffix(".0")

    print(f"每组 {MEASURED_SAMPLES} 次，延迟取 P{show(p)}（毫秒）。差值为候选减基准，负余量表示越界。")
    print("| 平台 | 协议 | 成功数 基准→候选 | 差值 | 最少 | 余量 | 延迟 基准→候选 | 差值 | 上限 | 余量 | 判定 |")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for row in rows:
        cells = [row["platform"], row.get("protocol") or "—"]
        for metric, fields in (("ok", ("success_delta", "success_minimum", "success_margin")),
                               ("ms", ("latency_delta_ms", "latency_limit_ms", "latency_margin_ms"))):
            cells.append("→".join(show(row.get(role + "_" + metric)) for role in ("baseline", "candidate")))
            cells.extend(show(row.get(field)) for field in fields)
        cells.append(RESULT_LABELS[row["result"]])
        print("| " + " | ".join(cells) + " |")


def compare(command):
    utf8_stdout()
    parser = argparse.ArgumentParser(description="只读比较各平台拨号回归余量", allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    # Older argparse versions distinguish a bare option from absence by identity.
    mode.add_argument("--simulate", nargs="?", const=True, type=Path, metavar="FILE",
                      help="默认模拟临界值。可传入按平台分组的 JSON，每组 baseline 和 candidate "
                           f"各含 {MEASURED_SAMPLES} 个延迟值（毫秒），失败记为 null")
    mode.add_argument("--diff", type=Path, metavar="DIR", help="读取各 dial-gate-平台 目录下的三份拨号证据")
    parser.add_argument("--percentile", type=float, metavar="P", help="仅模拟时可用，范围 0 到 100，默认 50")
    parser.add_argument("--json", action="store_true", help="输出 JSON，默认输出表格")
    try:
        with redirect_stderr(StringIO()):
            args = parser.parse_args(command)
            if args.percentile is not None and (args.diff is not None or not 0 <= args.percentile <= 100):
                parser.error("百分位参数无效")
    except SystemExit as exc:
        if exc.code != 2:
            raise
        if "--json" in command:
            print(json.dumps({"check": "dial_thresholds", "error": "invalid_arguments", "exit_code": 2}))
        else:
            print("参数无效，请使用 --simulate --help 查看用法", file=sys.stderr)
        return 2
    p = 50 if args.percentile is None else args.percentile
    try:
        rows = matrix_diff(args.diff, None if args.simulate is True else args.simulate, p)
        code = int(any(row["result"] != "passed" for row in rows))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        rows, code = [], 1
    if args.json:
        report = {"check": "dial_thresholds", "mode": "diff" if args.diff else "simulate",
                  "percentile": p, "rows": rows, "exit_code": code}
        if not rows:
            report["error"] = "invalid_input"
        print(json.dumps(report, allow_nan=False, sort_keys=True))
    elif rows:
        diff_table(rows, p)
    else:
        print("拨号矩阵或模拟样本无效", file=sys.stderr)
    return code


def summarize(command):
    parser = argparse.ArgumentParser(description="只读检查本地拨号证据，不运行拨号命令",
                                     epilog="跨平台比较请使用 --simulate --help 或 --diff --help。", allow_abbrev=False)
    parser.add_argument("--summary-json", "--json", type=Path, required=True, metavar="DIR",
                        help="包含 gate.json、baseline.json、candidate.json 的目录")
    parser.add_argument("--native-status", type=int, choices=(0, 1), default=0,
                        help="原生退出码，默认 0。退出码为 1 时还需提供 native.stderr")
    if any(arg.partition("=")[0] == "--json" for arg in command):
        try:
            # argparse may echo untrusted argument values on errors.
            with redirect_stderr(StringIO()):
                args = parser.parse_args(command)
        except SystemExit as exc:
            if exc.code != 2:
                raise
            print(json.dumps({"check": "dial_thresholds", "counts": {"invalid_arguments": 1}, "exit_code": 2}))
            return 2
    else:
        args = parser.parse_args(command)
    try:
        if args.native_status == 1:
            last_error = ""
            with (args.summary_json / "native.stderr").open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    last_error = line.rstrip()
            if last_error != NATIVE_VERDICT_FAILURE:
                raise ValueError("原生判定失败标记缺失")
        gate, counts = evaluate(args.summary_json, args.native_status)
        code = int(not gate["pass"])
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        code, counts = 1, {"invalid_input": 1}
    print(json.dumps({"check": "dial_thresholds", "counts": counts, "exit_code": code}, sort_keys=True))
    return code


def main(command):
    if command and (command[0].partition("=")[0] in ("--simulate", "--diff", "--percentile")
                    or command[0] == "--json" and len(command) > 1
                    and command[1].partition("=")[0] in ("--simulate", "--diff", "--percentile")):
        return compare(command)
    if command and command[0].partition("=")[0] in ("--summary-json", "--json", "--native-status", "-h", "--help"):
        return summarize(command)
    if not command or not os.environ.get("DIALGATE_OUT"):
        print("缺少拨号命令或 DIALGATE_OUT 目录", file=sys.stderr)
        return 2
    directory = Path(os.environ["DIALGATE_OUT"])
    if (directory / "gate.json").exists():
        sys.exit("dial verdict already exists before measurement")
    # Let the native comparator validate the raw reports. A threshold refusal
    # is its only nonzero result that produces a validated verdict.
    env = os.environ.copy()
    env.pop("GITHUB_STEP_SUMMARY", None)
    try:
        process = subprocess.Popen(resolve_command(command), env=env, stderr=subprocess.PIPE, text=True,
                                   errors="replace")
    except OSError:
        print("无法启动拨号命令", file=sys.stderr)
        return 1
    with process:
        last_error = ""
        assert process.stderr is not None
        for line in process.stderr:
            sys.stderr.write(line)
            last_error = line.rstrip()
        rc = process.wait()
    if rc and (rc != 1 or last_error != NATIVE_VERDICT_FAILURE):
        return rc
    try:
        return 0 if judge(directory, rc) else 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        sys.exit("拨号证据无效或不可读")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
