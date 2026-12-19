"""Judge validated dial measurements using the median successful latency."""

import json
import math
import os
from pathlib import Path
import runpy
import statistics
import subprocess
import sys

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))

ROUNDS = 5
SAMPLES_PER_ROUND = 20
MEASURED_SAMPLES = ROUNDS * SAMPLES_PER_ROUND
MIN_SUCCESS_RATE = _LIMITS["DIAL_MIN_SUCCESS_RATE"]
SUCCESS_SLACK_SAMPLES = 1
LATENCY_GROWTH_FACTOR = 1.30
LATENCY_SLACK_MS = 100
NATIVE_LATENCY_REASON = "candidate p95 slower than baseline by more than 30 percent"
NATIVE_VERDICT_FAILURE = "dialgate: dial gate failed"
TABLE_HEADER = "| platform | protocol | baseline success | candidate success (minimum) | baseline median ms | candidate median ms (limit) | pass |"
TABLE_DIVIDER = "|---|---|---:|---:|---:|---:|:---:|"


def latency_limit(baseline):
    if baseline is None or baseline == 0:
        return None
    return max(baseline * LATENCY_GROWTH_FACTOR, baseline + LATENCY_SLACK_MS)


def _valid_latency(value):
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def threshold_deltas(row):
    """Signed candidate minus applicable threshold. Missing limits stay null."""
    for role in ("baseline", "candidate"):
        count = row[role + "_ok"]
        median = row[role + "_median_ms"]
        if type(count) is not int or not 0 <= count <= MEASURED_SAMPLES:
            raise ValueError("成功样本数无效")
        if (median is None and count) or (median is not None and not _valid_latency(median)):
            raise ValueError("延迟中位数无效")
    minimum = max(math.ceil(MIN_SUCCESS_RATE * MEASURED_SAMPLES),
                  row["baseline_ok"] - SUCCESS_SLACK_SAMPLES)
    limit = latency_limit(row["baseline_median_ms"])
    if limit is not None and not math.isfinite(limit):
        raise ValueError("延迟上限无效")
    candidate = row["candidate_median_ms"]
    # A large integer may round onto the float limit during subtraction.
    if type(candidate) is int and isinstance(limit, float) and limit.is_integer():
        limit = int(limit)
    return {
        "minimum_ok": minimum,
        "success_delta": row["candidate_ok"] - minimum,
        "latency_limit_ms": limit,
        "latency_delta_ms": None if limit is None or candidate is None else candidate - limit,
    }


def within_thresholds(row):
    try:
        delta = threshold_deltas(row)
    except (KeyError, TypeError, ValueError):
        return False
    limit = delta["latency_limit_ms"]
    return (delta["success_delta"] >= 0 and row["candidate_median_ms"] is not None
            and (limit is None or row["candidate_median_ms"] <= limit))


def format_row(platform, row, passed):
    def rate(role):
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


def measured_median(report, row, role):
    observations = report["proxies"][row["protocol"]]["observations"]
    if not isinstance(observations, list) or any(
        not isinstance(o, dict) or type(o.get("warmup")) is not bool
        or (not o["warmup"] and type(o.get("ok")) is not bool) for o in observations
    ):
        raise ValueError("拨测样本标记无效")
    samples = [o for o in observations if o["warmup"] is False]
    successes = [o["latency_ms"] for o in samples if o["ok"] is True]
    if len(samples) != MEASURED_SAMPLES or len(successes) != row[role + "_ok"]:
        raise ValueError("拨测样本不完整")
    if not all(_valid_latency(ms) for ms in successes):
        raise ValueError("invalid measured latency")
    if not successes:
        return None
    median = statistics.median(successes)
    if not _valid_latency(median):
        raise ValueError("延迟中位数无效")
    return median


def _read_json(path):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("拨测证据字段重复")
        return result

    def reject_constant(_):
        raise ValueError("拨测证据含非标准数值")

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique,
                      parse_constant=reject_constant)


def read_gate(path):
    gate = _read_json(path)
    if not isinstance(gate, dict) or not isinstance(gate.get("platform"), str) or not gate["platform"].strip():
        raise ValueError("拨测平台无效")
    if type(gate.get("pass")) is not bool or not isinstance(gate.get("rows"), list) or not gate["rows"]:
        raise ValueError("拨测结果无效")
    protocols = set()
    for row in gate["rows"]:
        if not isinstance(row, dict) or type(row.get("pass")) is not bool:
            raise ValueError("协议判定无效")
        protocol = row.get("protocol")
        if not isinstance(protocol, str) or not protocol.strip() or protocol in protocols:
            raise ValueError("拨测协议为空或重复")
        protocols.add(protocol)
        for role in ("baseline", "candidate"):
            samples = row.get(role + "_samples")
            count = row.get(role + "_ok")
            if type(samples) is not int or samples != MEASURED_SAMPLES or type(count) is not int or not 0 <= count <= samples:
                raise ValueError("拨测样本计数无效")
    if gate["pass"] != all(row["pass"] for row in gate["rows"]):
        raise ValueError("platform verdict differs from protocol verdicts")
    return gate


def diagnostic_rows(paths, platforms):
    """Read already judged gate.json files without re-running the comparator."""
    seen = set()
    rows = []
    for path in paths:
        gate = read_gate(path)
        platform = gate["platform"]
        if platform not in platforms or platform in seen:
            raise ValueError("未知或重复的拨测平台")
        seen.add(platform)
        for row in gate["rows"]:
            protocol = row["protocol"]
            # Only report public identifiers from the release workflow.
            if protocol not in ("vless-reality-tfo", "vless-reality", "vless-ws-tls", "hysteria2"):
                raise ValueError("未知的拨测协议")
            rows.append({"platform": platform, "protocol": protocol, **threshold_deltas(row)})
    return sorted(rows, key=lambda item: (item["platform"], item["protocol"]))


def judge(directory, native_status):
    gate_path = directory / "gate.json"
    gate = read_gate(gate_path)
    if gate["pass"] is not (native_status == 0):
        raise ValueError("native status differs from its validated dial verdict")
    reports = {role: _read_json(directory / (role + ".json"))
               for role in ("baseline", "candidate")}
    for row in gate["rows"]:
        rounds = row["rounds"]
        if not isinstance(rounds, list) or len(rounds) != ROUNDS or any(
            not isinstance(r, dict) or type(r.get("success_pass")) is not bool for r in rounds
        ):
            raise ValueError("拨测轮次无效")
        for role, report in reports.items():
            row[role + "_median_ms"] = measured_median(report, row, role)
        # The native comparator validated identity, every (round,index) pair
        # and the reported totals before writing gate.json. Preserve any
        # non-latency refusal, including future native checks.
        native_ok = row["pass"] is True or row.get("reason") == NATIVE_LATENCY_REASON
        rounds_ok = all(r["success_pass"] for r in rounds)
        row["pass"] = native_ok and rounds_ok and within_thresholds(row)
        if row.get("reason") == NATIVE_LATENCY_REASON:
            del row["reason"]
        if not row["pass"] and not row.get("reason"):
            row["reason"] = "candidate failed dial success or median latency threshold"
    gate["pass"] = all(row["pass"] for row in gate["rows"])
    gate_path.write_text(json.dumps(gate, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    lines = [TABLE_HEADER, TABLE_DIVIDER]
    lines.extend(format_row(gate["platform"], row, row["pass"]) for row in gate["rows"])
    table = "\n".join(lines) + "\n"
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure:
        reconfigure(encoding="utf-8", errors="replace")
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


def main(command):
    if not command or not command[0].strip() or not os.environ.get("DIALGATE_OUT", "").strip():
        print("请提供拨测命令及 DIALGATE_OUT 输出目录", file=sys.stderr)
        return 2
    directory = Path(os.environ["DIALGATE_OUT"])
    if (directory / "gate.json").exists():
        sys.exit("dial verdict already exists before measurement")
    # Let the native comparator validate the raw reports. A threshold refusal
    # is its only nonzero result that produces a validated verdict.
    env = os.environ.copy()
    env.pop("GITHUB_STEP_SUMMARY", None)
    try:
        process = subprocess.Popen(resolve_command(command), env=env, stderr=subprocess.PIPE,
                                   text=True, errors="replace")
    except OSError:
        print("无法启动拨测命令", file=sys.stderr)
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
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        print("拨测证据无效或无法读写", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
