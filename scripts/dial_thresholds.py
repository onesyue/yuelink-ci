"""Judge validated dial measurements using the median successful latency.

Use --json [DIR] to explain saved gate.json, baseline.json and candidate.json
without launching a measurement or updating files. DIR defaults to DIALGATE_OUT.
"""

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
THRESHOLD_REASON = "candidate failed dial success or median latency threshold"
TABLE_HEADER = "| platform | protocol | baseline success | candidate success (minimum) | baseline median ms | candidate median ms (limit) | pass |"
TABLE_DIVIDER = "|---|---|---:|---:|---:|---:|:---:|"


def latency_limit(baseline):
    if baseline is None or baseline == 0:
        return None
    return max(baseline * LATENCY_GROWTH_FACTOR, baseline + LATENCY_SLACK_MS)


def explain_thresholds(row):
    """Explain the absolute and relative limits for a measured protocol row."""
    fields = ("baseline_ok", "candidate_ok", "baseline_median_ms", "candidate_median_ms")
    missing = [key for key in fields if key not in row]
    if missing:
        return {"pass": False, "error": "missing " + ", ".join(missing)}
    for role in ("baseline", "candidate"):
        count = row[role + "_ok"]
        median = row[role + "_median_ms"]
        if type(count) is not int or not 0 <= count <= MEASURED_SAMPLES:
            return {"pass": False, "error": f"invalid {role}_ok"}
        if (median is None) != (count == 0) or (median is not None and not valid_latency(median)):
            return {"pass": False, "error": f"invalid {role}_median_ms"}

    successful, base_ok = row["candidate_ok"], row["baseline_ok"]
    baseline, candidate = row["baseline_median_ms"], row["candidate_median_ms"]
    limit = latency_limit(baseline)
    if limit is not None and not math.isfinite(limit):
        return {"pass": False, "error": "invalid latency limit"}
    reasons = []
    if successful / MEASURED_SAMPLES < MIN_SUCCESS_RATE:
        reasons.append("minimum_success_rate")
    if successful + SUCCESS_SLACK_SAMPLES < base_ok:
        reasons.append("success_regression")
    if candidate is None:
        reasons.append("no_successful_latency")
    elif limit is not None and candidate > limit:
        reasons.append("median_latency")
    return {
        "pass": not reasons, "reasons": reasons,
        "baseline_ok": base_ok, "candidate_ok": successful, "success_delta": successful - base_ok,
        "minimum_ok": max(math.ceil(MIN_SUCCESS_RATE * MEASURED_SAMPLES), base_ok - SUCCESS_SLACK_SAMPLES),
        "baseline_median_ms": baseline, "candidate_median_ms": candidate, "latency_limit_ms": limit,
        "median_delta_ms": None if candidate is None or baseline is None else candidate - baseline,
    }


def within_thresholds(row):
    return explain_thresholds(row)["pass"]


def valid_latency(value):
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def format_row(platform, row, passed):
    error = explain_thresholds(row).get("error")
    if error:
        return f"| {platform} | {row['protocol']} | {error} | | | | FAIL |"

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
        type(o["warmup"]) is not bool or type(o["ok"]) is not bool for o in observations
    ):
        raise ValueError(f"invalid {role} observations")
    samples = [o for o in observations if o["warmup"] is False]
    successes = [o["latency_ms"] for o in samples if o["ok"] is True]
    if len(samples) != MEASURED_SAMPLES or len(successes) != row[role + "_ok"]:
        raise ValueError(f"incomplete {role} samples for {row['protocol']}")
    if not all(map(valid_latency, successes)):
        raise ValueError("invalid measured latency")
    return statistics.median(successes) if successes else None


def read_report(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON key")
        return obj

    def number(raw):
        value = float(raw)
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        return value

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique,
                      parse_float=number, parse_constant=number)


def evaluate(directory, native_status=None):
    gate = read_report(directory / "gate.json")
    if (not isinstance(gate["platform"], str) or type(gate["pass"]) is not bool
            or not isinstance(gate["rows"], list) or not gate["rows"]):
        raise ValueError("invalid dial gate")
    if native_status is not None and gate["pass"] is not (native_status == 0):
        raise ValueError("native status differs from its validated dial verdict")
    if any(type(row["pass"]) is not bool for row in gate["rows"]):
        raise ValueError("invalid protocol verdict")
    if gate["pass"] != all(row["pass"] is True for row in gate["rows"]):
        raise ValueError("platform verdict differs from protocol verdicts")
    reports = {role: read_report(directory / f"{role}.json") for role in ("baseline", "candidate")}
    explanations = []
    for row in gate["rows"]:
        if not isinstance(row["protocol"], str) or not isinstance(row["rounds"], list):
            raise TypeError("invalid protocol or rounds")
        for role, report in reports.items():
            if type(row[role + "_samples"]) is not int or row[role + "_samples"] != MEASURED_SAMPLES:
                raise ValueError(f"invalid {role}_samples")
            row[role + "_median_ms"] = measured_median(report, row, role)
        # The native comparator validated identity, every (round,index) pair
        # and the reported totals before writing gate.json. Preserve any
        # non-latency refusal, including future native checks.
        native_ok = row["pass"] is True or row.get("reason") == NATIVE_LATENCY_REASON
        rounds_ok = len(row["rounds"]) == ROUNDS and all(r["success_pass"] is True for r in row["rounds"])
        explanation = explain_thresholds(row)
        if "error" in explanation:
            raise ValueError(explanation["error"])
        if not rounds_ok:
            explanation["reasons"].append("round_success")
        if not native_ok:
            # Saved CI artifacts can already contain this script's verdict.
            if native_status is None and row.get("reason") == THRESHOLD_REASON:
                if not explanation["reasons"]:
                    raise ValueError("saved threshold verdict differs from measurements")
            else:
                explanation["reasons"].append("native_refusal")
        row["pass"] = explanation["pass"] = not explanation["reasons"]
        explanations.append({"protocol": row["protocol"], **explanation})
        if row.get("reason") == NATIVE_LATENCY_REASON:
            del row["reason"]
        if not row["pass"] and not row.get("reason"):
            row["reason"] = THRESHOLD_REASON
    gate["pass"] = all(row["pass"] for row in gate["rows"])
    return gate, explanations


def judge(directory, native_status):
    gate, _ = evaluate(directory, native_status)
    lines = [TABLE_HEADER, TABLE_DIVIDER]
    lines.extend(format_row(gate["platform"], row, row["pass"]) for row in gate["rows"])
    table = "\n".join(lines) + "\n"
    (directory / "gate.json").write_text(json.dumps(gate, indent=2, allow_nan=False) + "\n", encoding="utf-8")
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


EVIDENCE_ERRORS = (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError)


def main(command):
    if command[:1] == ["--json"]:
        try:
            if len(command) > 2:
                raise ValueError("expected --json [DIR]")
            directory = Path(command[1] if len(command) == 2 else os.environ["DIALGATE_OUT"])
            gate, rows = evaluate(directory)
        except EVIDENCE_ERRORS as exc:
            print(json.dumps({"status": "invalid", "error": str(exc)}))
            return 1
        print(json.dumps({"status": "passed" if gate["pass"] else "failed",
                          "platform": gate["platform"], "rows": rows}, allow_nan=False))
        return int(not gate["pass"])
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
    except EVIDENCE_ERRORS as exc:
        sys.exit(f"invalid dial evidence: {exc}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
