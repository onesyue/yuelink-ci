"""Judge validated dial measurements using the median successful latency."""

import json
import math
import os
import runpy
import statistics
import subprocess
import sys
from pathlib import Path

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


def valid_latency(value):
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max


def latency_limit(baseline):
    # A measured zero still has the absolute slack. Only no successes omit the limit.
    if baseline is None:
        return None
    if not valid_latency(baseline):
        raise ValueError("基线延迟无效")
    return max(baseline * LATENCY_GROWTH_FACTOR, baseline + LATENCY_SLACK_MS)


def within_thresholds(row):
    for role in ("baseline", "candidate"):
        count = row.get(role + "_ok")
        samples = row.get(role + "_samples", MEASURED_SAMPLES)
        if type(samples) is not int or samples != MEASURED_SAMPLES:
            return False
        if type(count) is not int or not 0 <= count <= samples:
            return False
        key = role + "_median_ms"
        if key not in row or (row[key] is None) != (count == 0):
            return False
        if count and not valid_latency(row[key]):
            return False
    successful = row["candidate_ok"]
    if successful / MEASURED_SAMPLES < MIN_SUCCESS_RATE:
        return False
    if successful + SUCCESS_SLACK_SAMPLES < row["baseline_ok"]:
        return False
    limit = latency_limit(row["baseline_median_ms"])
    candidate = row["candidate_median_ms"]
    return limit is None or (math.isfinite(limit) and candidate <= limit)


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
    samples = [o for o in observations if o["warmup"] is False]
    successes = [o["latency_ms"] for o in samples if o["ok"] is True]
    total = row[role + "_samples"]
    if (
        type(total) is not int
        or total != MEASURED_SAMPLES
        or len(samples) != total
        or len(successes) != row[role + "_ok"]
    ):
        raise ValueError("拨号样本数量不符")
    if not all(valid_latency(ms) for ms in successes):
        raise ValueError("invalid measured latency")
    return statistics.median(successes) if successes else None


def judge(directory, native_status):
    gate_path = directory / "gate.json"
    gate = json.loads(gate_path.read_text(encoding="utf-8"))
    platform = gate.get("platform")
    if not isinstance(platform, str) or not platform.strip():
        raise ValueError("缺少拨号平台")
    if gate["pass"] is not (native_status == 0) or not gate["rows"]:
        raise ValueError("native status differs from its validated dial verdict")
    if gate["pass"] != all(row["pass"] is True for row in gate["rows"]):
        raise ValueError("platform verdict differs from protocol verdicts")
    reports = {
        role: json.loads((directory / (role + ".json")).read_text(encoding="utf-8"))
        for role in ("baseline", "candidate")
    }
    for row in gate["rows"]:
        for role, report in reports.items():
            row[role + "_median_ms"] = measured_median(report, row, role)
        # The native comparator validated identity, every (round,index) pair
        # and the reported totals before writing gate.json. Preserve any
        # non-latency refusal, including future native checks.
        native_ok = row["pass"] is True or row.get("reason") == NATIVE_LATENCY_REASON
        rounds_ok = len(row["rounds"]) == ROUNDS and all(
            r["success_pass"] is True for r in row["rounds"]
        )
        row["pass"] = native_ok and rounds_ok and within_thresholds(row)
        if row.get("reason") == NATIVE_LATENCY_REASON:
            del row["reason"]
        if not row["pass"] and not row.get("reason"):
            row["reason"] = "candidate failed dial success or median latency threshold"
    gate["pass"] = all(row["pass"] for row in gate["rows"])
    lines = [TABLE_HEADER, TABLE_DIVIDER]
    lines.extend(format_row(platform, row, row["pass"]) for row in gate["rows"])
    table = "\n".join(lines) + "\n"
    gate_path.write_text(
        json.dumps(gate, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    if reconfigure := getattr(sys.stdout, "reconfigure", None):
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
    directory = Path(os.environ["DIALGATE_OUT"])
    if (directory / "gate.json").exists():
        sys.exit("dial verdict already exists before measurement")
    # Let the native comparator validate the raw reports. A threshold refusal
    # is its only nonzero result that produces a validated verdict.
    env = os.environ.copy()
    env.pop("GITHUB_STEP_SUMMARY", None)
    with subprocess.Popen(resolve_command(command), env=env, stderr=subprocess.PIPE, text=True,
                          errors="replace") as process:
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
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        sys.exit("拨号证据无效或无法读写")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
