#!/usr/bin/env python3
"""Run only the reviewed auth/storage tests; export no raw test diagnostics."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import runpy
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))

TEST_PATHS = (
    "test/modules/auth_sync_subscription_test.dart",
    "test/modules/auth_init_safety_test.dart",
    "test/modules/auth_dispose_guard_test.dart",
    "test/modules/auth_account_profiles_test.dart",
    "test/modules/auth_logout_revoke_test.dart",
    "test/core/storage",
    "test/modules/auth_login_fast_path_test.dart",
    "test/modules/auth_post_connect_resync_test.dart",
)
MAC_ONLY = "test/core/storage/secure_storage_macos_keychain_test.dart"
MAC_SKIP_CASES = {
    (
        "test/core/storage/auth_token_service_emby_subject_test.dart",
        "macOS secure-store commit failure propagates and rolls memory back",
    ),
    (
        "test/core/storage/auth_token_service_emby_subject_test.dart",
        "macOS unreadable secure store fails logout closed without overwriting",
    ),
}
REQUIRED_CASES = (
    "secure host read timeout releases sync and ignores late completion",
    "obsolete secure read cannot install failure or resume sync",
)


def exact_sha(value: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("identity")
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate field")
    return data


def _finite_number(raw: str) -> float:
    number = float(raw)
    if not math.isfinite(number):
        raise ValueError("non-finite number")
    return number


def _strict_json(raw: bytes):
    return json.loads(
        raw.decode("utf-8"), object_pairs_hook=_unique_object,
        parse_float=_finite_number, parse_constant=_finite_number,
    )


def _valid_id(value: object) -> bool:
    return type(value) is int and value >= 0


def summarize(log: Path, source: Path, exit_code: int) -> dict:
    """Consume test_core JSON events; names/messages/paths never pass through."""
    with log.open("rb") as stream:
        return _summarize_lines(stream, source, exit_code)


def _summarize_lines(lines: Iterable[bytes], source: Path, exit_code: int) -> dict:
    suites: dict[int, str | None] = {}
    tests: dict[int, dict] = {}
    completed: set[int] = set()
    required: set[str] = set()
    counts = {"passed": 0, "failed": 0, "skipped": 0, "allowed_platform_skipped": 0}
    failure_ids: list[str] = []
    started = False
    done = False
    malformed = False
    diagnostics = dict.fromkeys(
        (
            "non_json_lines",
            "invalid_events",
            "invalid_event_arrays",
            "events_after_done",
            "duplicate_starts",
            "duplicate_completions",
            "completion_without_start",
            "unknown_suites",
            "unsuccessful_done",
            "missing_completions",
            "hidden_completions",
            "started_process_events",
        ),
        0,
    )
    for line in lines:
        if not line.strip(b" \t\r\n"):
            continue
        try:
            try:
                event = _strict_json(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                diagnostics["non_json_lines"] += 1
                malformed = True
                continue
            if done:
                diagnostics["events_after_done"] += 1
                raise ValueError("events after done")
            if isinstance(event, list):
                # Flutter3.47.8 event_printer.dart emits exactly this auxiliary
                # one-element event array alongside test_core0.6.18 JSON.
                # Never retain or print vmServiceUri, even on malformed input.
                valid = (
                    len(event) == 1
                    and isinstance(event[0], dict)
                    and set(event[0]) == {"event", "params"}
                    and event[0]["event"] == "test.startedProcess"
                    and isinstance(event[0]["params"], dict)
                    and set(event[0]["params"]) == {"vmServiceUri"}
                    and (
                        event[0]["params"]["vmServiceUri"] is None
                        or isinstance(event[0]["params"]["vmServiceUri"], str)
                    )
                )
                if not valid:
                    diagnostics["invalid_event_arrays"] += 1
                    raise ValueError("invalid auxiliary event")
                diagnostics["started_process_events"] += 1
                continue
            kind = event["type"]
            if not isinstance(kind, str) or not kind or kind != kind.strip():
                raise ValueError("invalid event type")
            if kind == "start":
                if started or suites or tests:
                    raise ValueError("duplicate or late start")
                started = True
            elif kind == "error":
                # A later successful testDone must not erase a reported error.
                raise ValueError("test error")
            elif kind == "suite":
                suite = event["suite"]
                if not _valid_id(suite["id"]) or suite["id"] in suites:
                    raise ValueError("invalid suite")
                path = Path(suite["path"])
                relative = (
                    str(path.resolve().relative_to(source.resolve()))
                    if path.is_absolute()
                    else str(path)
                )
                known = (
                    relative in TEST_PATHS
                    or relative == MAC_ONLY
                    or (
                        relative.startswith("test/core/storage/")
                        and ".." not in Path(relative).parts
                    )
                )
                suites[suite["id"]] = relative if known else None
            elif kind == "testStart":
                test = event["test"]
                if (not _valid_id(test["id"]) or not _valid_id(test["suiteID"])
                        or not isinstance(test["name"], str)):
                    raise ValueError("invalid test")
                if test["id"] in tests:
                    diagnostics["duplicate_starts"] += 1
                    raise ValueError("duplicate test")
                tests[test["id"]] = test
            elif kind == "testDone":
                ident = event["testID"]
                if not _valid_id(ident):
                    raise ValueError("invalid completion id")
                if ident not in tests:
                    diagnostics["completion_without_start"] += 1
                    raise ValueError("unknown completion")
                test = tests[ident]
                if ident in completed:
                    diagnostics["duplicate_completions"] += 1
                    raise ValueError("duplicate completion")
                if (
                    type(event["skipped"]) is not bool
                    or type(event["hidden"]) is not bool
                ):
                    raise ValueError("invalid completion")
                if event["hidden"]:
                    diagnostics["hidden_completions"] += 1
                completed.add(ident)
                result = event["result"]
                if result not in ("success", "failure", "error"):
                    raise ValueError("invalid result")
                path = suites.get(test["suiteID"])
                if result != "success":
                    counts["failed"] += 1
                    failure_ids.append(
                        hashlib.sha256(str(test["name"]).encode()).hexdigest()
                    )
                elif event["skipped"]:
                    counts["skipped"] += 1
                    if path == MAC_ONLY or (path, test["name"]) in MAC_SKIP_CASES:
                        counts["allowed_platform_skipped"] += 1
                elif not event["hidden"]:
                    if path is None:
                        diagnostics["unknown_suites"] += 1
                        raise ValueError("unknown suite")
                    counts["passed"] += 1
                    if path == TEST_PATHS[0] and test["name"] in REQUIRED_CASES:
                        required.add(test["name"])
            elif kind == "done":
                done = True
                if event.get("success") is not True:
                    diagnostics["unsuccessful_done"] += 1
                    malformed = True
            # Other protocol events contain arbitrary diagnostics; discard them.
        except (ValueError, TypeError, KeyError, OSError, RuntimeError):
            diagnostics["invalid_events"] += 1
            malformed = True
    diagnostics["missing_completions"] = len(set(tests) - completed)
    passed = (
        exit_code == 0
        and done
        and not malformed
        and completed == set(tests)
        and counts["passed"] > 0
        and counts["failed"] == 0
        and counts["skipped"] == counts["allowed_platform_skipped"]
        and required == set(REQUIRED_CASES)
    )
    return {
        "status": "passed" if passed else "failed",
        "counts": counts,
        "protocol_diagnostics": diagnostics,
        "allowed_case_skip_count": len(MAC_SKIP_CASES),
        "machine_complete": done and completed == set(tests) and not malformed,
        "required_regressions_passed": len(required),
        "failure_name_sha256": sorted(set(failure_ids)),
        "platform_exclusions": [MAC_ONLY],
    }


def capture(
    command: list[str], cwd: Path, destination: Path, *, env: dict, timeout: int = _LIMITS["AUTH_STORAGE_COMMAND_TIMEOUT_SECONDS"]
) -> int:
    with destination.open("wb") as output:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        ).returncode


def verify(args: argparse.Namespace) -> int:
    source_sha, builder_sha = (
        exact_sha(args.expected_source),
        exact_sha(args.expected_builder),
    )
    source, builder = args.checkout.resolve(), Path(__file__).resolve().parents[1]
    runner_temp = os.environ.get("RUNNER_TEMP", "")
    if not runner_temp.strip():
        raise ValueError("runner temp")
    temp = Path(runner_temp).resolve()
    output = args.receipt.resolve()
    if not output.is_relative_to(temp) or output.exists():
        raise ValueError("receipt location")
    output.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "status": "failed",
        "source": source_sha,
        "builder": builder_sha,
        "sdk": "3.47.8",
        "timezone": "UTC",
        "concurrency": 1,
        "paths": list(TEST_PATHS),
        "stage": "identity",
        "exit_code": None,
    }
    result = 1
    env = dict(os.environ, TZ="UTC")

    def run_stage(stage: str, command: list[str], cwd: Path, destination: Path) -> int:
        # A timeout or spawn failure has no exit code. Do not reuse the last one.
        receipt.update(stage=stage, exit_code=None)
        code = capture(command, cwd, destination, env=env)
        receipt["exit_code"] = code
        return code

    try:
        with tempfile.TemporaryDirectory(prefix="auth-raw-", dir=temp) as directory:
            raw = Path(directory)
            for checkout, expected in ((source, source_sha), (builder, builder_sha)):
                code = run_stage(
                    "identity", ["git", "rev-parse", "HEAD"], checkout, raw / "identity"
                )
                if code != 0 or (raw / "identity").read_text().strip() != expected:
                    raise ValueError("identity")
                if (
                    run_stage(
                        "identity",
                        ["git", "diff", "--quiet", "HEAD", "--"],
                        checkout,
                        raw / "clean",
                    )
                    != 0
                ):
                    raise ValueError("dirty tracked source")
            if run_stage("sdk", ["flutter", "--version", "--machine"], source, raw / "sdk") != 0:
                raise ValueError("sdk")
            sdk = _strict_json((raw / "sdk").read_bytes())
            if not isinstance(sdk, dict) or sdk.get("frameworkVersion") != receipt["sdk"]:
                raise ValueError("sdk")
            if run_stage(
                "dependencies",
                ["flutter", "pub", "get", "--enforce-lockfile"],
                source,
                raw / "pub",
            ) != 0:
                raise ValueError("dependencies")
            if run_stage("translations", ["dart", "run", "slang"], source, raw / "slang") != 0:
                raise ValueError("translations")
            code = run_stage(
                "tests",
                [
                    "flutter",
                    "test",
                    "--no-pub",
                    "--concurrency=1",
                    "--machine",
                    *TEST_PATHS,
                ],
                source,
                raw / "machine",
            )
            receipt.update(summarize(raw / "machine", source, code))
            result = 0 if receipt["status"] == "passed" else 1
    except subprocess.TimeoutExpired:
        receipt["outcome"] = "timeout"
    except KeyboardInterrupt:
        receipt["outcome"] = "cancelled"
    except (OSError, ValueError, TypeError, RuntimeError):
        receipt["outcome"] = "verification_failed"
    finally:
        if "outcome" in receipt:
            receipt["status"] = "failed"
            result = 1
        output.write_text(json.dumps(receipt, indent=2) + "\n")
    if getattr(args, "json", False):
        _diagnostic(result, receipt.get("outcome", "tests_failed"), receipt)
    return result


def _diagnostic(code: int, issue: str, receipt: dict | None = None) -> None:
    # Never serialize the full receipt, raw process output or arguments.
    receipt = receipt or {}
    print(json.dumps({
        "check": "auth_storage_verify", "ok": code == 0, "exit_code": code,
        "stage": receipt.get("stage", "arguments" if code == 2 else "setup"),
        "issues": [issue] if code else [],
        "counts": receipt.get("counts", {}),
        "protocol_diagnostics": receipt.get("protocol_diagnostics", {}),
        "required_regressions_passed": receipt.get("required_regressions_passed", 0),
    }, sort_keys=True))


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse can include arbitrary argument values in its error text.
        raise argparse.ArgumentError(None, "invalid arguments")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--expected-source", required=True)
    parser.add_argument("--expected-builder", required=True)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--json", action="store_true", help="Print a redacted verification summary")
    try:
        if argv.count("--json") > 1:
            parser.error("duplicate option")
        return verify(parser.parse_args(argv))
    except argparse.ArgumentError:
        if "--json" in argv:
            _diagnostic(2, "invalid_arguments")
        else:
            parser.print_usage(sys.stderr)
            print(f"{parser.prog}: error: invalid arguments", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError):
        if "--json" in argv:
            _diagnostic(1, "invalid_verification_input")
        return 1  # Never emit exception text, paths, configuration or environment.


if __name__ == "__main__":
    raise SystemExit(main())
