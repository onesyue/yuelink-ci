"""Offline checks for the two diagnostic entry points."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from .runner import coverage_rows, recoverable, timeout_classification

ROOT = Path(__file__).resolve().parents[2]
COVERAGE = ROOT / "scripts/run-flutter-coverage.py"
POLICY = ROOT / "scripts/lib/client_support_policy.py"
GOLDEN = ROOT / "tests/fixtures/client-support-policy-golden.json"


def diagnostic(cwd, script, *args, expected=0, env=None):
    result = subprocess.run(
        [sys.executable, script, "--json", *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        timeout=40,
        check=False,
    )
    assert result.returncode == expected, (result.stdout, result.stderr)
    data = json.loads(result.stdout)
    assert data["ok"] is (expected == 0)
    if expected:
        assert data["error"]
        assert "Traceback" not in result.stderr
    return data


def test_lcov_counts_distinct_lines_across_records(tmp_path):
    trace = tmp_path / "lcov.info"
    trace.write_text(
        "TN:\nSF:lib/a.dart\nFN:1,foo\nFNDA:2,foo\nBRDA:1,0,1,-\n"
        "DA:1,0\nDA:2,0\nLF:2\nLH:0\nend_of_record\n"
        "SF:lib/a.dart\nDA:1,5,checksum\nend_of_record\n"
        "SF:lib/b.dart\nDA:1,1\nend_of_record\n"
    )
    data = diagnostic(tmp_path, COVERAGE, "--lcov", trace)
    assert data == {"ok": True, "lines_found": 3, "lines_hit": 2, "line_percent": 66.67}
    assert not (tmp_path / "coverage").exists()


@pytest.mark.parametrize(
    "text", ["", " \n", "SF:lib/a.dart\nLF:0\nLH:0\nend_of_record\n"]
)
def test_no_lines_is_not_a_percentage(tmp_path, text):
    trace = tmp_path / "lcov.info"
    trace.write_text(text)
    assert coverage_rows(trace, tmp_path) == set()
    data = diagnostic(tmp_path, COVERAGE, "--lcov", trace, expected=1)
    assert data["lines_found"] == data["lines_hit"] == 0
    assert data["line_percent"] is None


@pytest.mark.parametrize(
    "record",
    [
        "DA:0,1",
        "DA:1",
        "DA:x,1",
        "DA:2,-1",
        "DA:1,-",
        "DA:1,2,3,4",
        "DA:1, 1",
        "BRDA:1,0",
        "BRDA:1,2,3,-2",
        "FNDA:1,",
        "FNDA:bad,name",
        "LF:x",
        "LF:0",
        "LH:0",
        "LF:1\nLF:1",
        "garbage",
        "SF:lib/b.dart",
    ],
)
def test_bad_record_cannot_hide_among_valid_lines(tmp_path, record):
    trace = tmp_path / "lcov.info"
    trace.write_text(f"SF:lib/a.dart\nDA:1,1\n{record}\nend_of_record\n")
    with pytest.raises(ValueError, match="LCOV"):
        coverage_rows(trace, tmp_path)


@pytest.mark.parametrize(
    "raw",
    [
        b"DA:1,1\n",
        b"SF:lib/a.dart\nDA:1,1\n",
        b"end_of_record\n",
        b"\xff",
        b"SF:lib/../other.dart\nDA:1,1\nend_of_record\n",
    ],
)
def test_lcov_errors_are_json(tmp_path, raw):
    trace = tmp_path / "lcov.info"
    trace.write_bytes(raw)
    diagnostic(tmp_path, COVERAGE, "--lcov", trace, expected=1)


def test_workspace_comparison_deduplicates_and_handles_missing_packages(tmp_path):
    baseline = tmp_path / "before.info"
    baseline.write_text(
        "SF:lib/root.dart\nDA:1,0\nend_of_record\n"
        "SF:packages/client/lib/src/a.dart\nDA:1,1\nDA:2,0\nDA:3,0\nend_of_record\n"
        "SF:packages/removed/lib/a.dart\nDA:1,0\nend_of_record"
    )
    trace = tmp_path / "now.info"
    trace.write_text(
        "SF:lib/root.dart\nDA:1,1\nend_of_record\n"
        "SF:packages/client/lib/src/a.dart\nDA:1,0\nDA:2,1\nDA:3,0\nend_of_record\n"
        "SF:packages/client/lib/src/a.dart\nDA:1,2\nend_of_record\n"
        "SF:packages/new/lib/a.dart\nDA:1,1\nend_of_record"
    )
    data = diagnostic(tmp_path, COVERAGE, "--lcov", trace, "--baseline-lcov", baseline)
    assert data["lines_found"] == 5
    packages = data["packages"]
    assert packages["."]["delta_pp"] == 100
    client = packages["client"]
    assert client["baseline"]["line_percent"] == 33.33
    assert client["current"]["line_percent"] == 66.67
    assert client["delta_pp"] == 33.33
    assert client["lines_hit_delta"] == 1
    assert client["lines_found_delta"] == 0
    assert packages["new"]["delta_pp"] is None
    assert packages["removed"]["delta_pp"] is None
    assert packages["removed"]["lines_found_delta"] == -1
    # Multi-package input must not weaken the application gate.
    with pytest.raises(ValueError):
        coverage_rows(trace, tmp_path)


@pytest.mark.parametrize(
    "raw", ["", "SF:packages/../lib/a.dart", "SF:other/a.dart", "FN:bad"]
)
def test_invalid_baseline_does_not_run_workers(tmp_path, raw):
    baseline = tmp_path / "bad.info"
    baseline.write_text(raw)
    diagnostic(tmp_path, COVERAGE, "--baseline-lcov", baseline, expected=1)
    assert not (tmp_path / "coverage").exists()


@pytest.mark.parametrize(
    "bad",
    [
        "SF:lib/a.dart\x00",
        "SF:lib/folder/",
        "FN:bad",
        "FNA:1",
        "FNL:x,1",
        "DA:1,0\x0bDA:2,1",
    ],
)
def test_invalid_lcov_metadata_cannot_hide_in_a_valid_record(tmp_path, bad):
    path = tmp_path / "bad.info"
    lines = ["SF:lib/a.dart", "DA:1,1", "end_of_record"]
    if bad.startswith("SF:"):
        lines[0] = bad
    else:
        lines.insert(1, bad)
    path.write_text("\n".join(lines))
    with pytest.raises(ValueError, match="LCOV"):
        coverage_rows(path, tmp_path)


@pytest.mark.parametrize(
    "bad",
    [
        b'{"type":',
        b'{"type":"suite","suite":[]}',
        b'{"type":"testStart","test":null}',
        b'{"type":"testDone","testID":[]}',
        b'{"type":"done","success":0}',
        b"not-json",
        b"\xff",
    ],
)
def test_corrupt_timeout_does_not_admit_a_retry(tmp_path, bad):
    report = tmp_path / "attempt.jsonl"
    report.write_bytes(b'{"type":"start"}\n' + bad)
    reason = timeout_classification(report)
    assert reason == "malformed_report"
    assert not recoverable(124, reason)


@pytest.mark.parametrize(
    ("actual", "builder", "error"),
    [
        ("a" * 40, "a" * 40, None),
        ("b" * 40, "a" * 40, "checkout_mismatch"),
        ("invalid", "invalid", "invalid_builder"),
    ],
)
def test_checkout_check_is_standalone(tmp_path, actual, builder, error):
    tool = tmp_path / "coverage_tools.py"
    tool.write_bytes((ROOT / "scripts/coverage_tools.py").read_bytes())
    data = diagnostic(tmp_path, tool, actual, builder, expected=int(bool(error)))
    assert data.get("error") == error
    plain = subprocess.run(
        [sys.executable, tool, actual, builder],
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert plain.returncode == int(bool(error))
    assert plain.stdout.startswith(
        ("NOT-READY" if error else "READY") + " coverage_sha "
    )


@pytest.fixture
def gate(monkeypatch):
    # Reuse the repository's bounded Git worktree and fake Flutter executables.
    monkeypatch.syspath_prepend(str(ROOT))
    from tests.test_flutter_coverage_runner import CoverageRunnerTests

    fixture = CoverageRunnerTests()
    try:
        fixture.setUp()
        env = dict(
            os.environ,
            PATH=str(fixture.bin) + os.pathsep + os.environ["PATH"],
            FIXTURE_GROUPED_PLAN_SHA256=fixture.grouped_digest,
            FIXTURE_RESOURCES=json.dumps(
                {
                    "capacity_status": "UNKNOWN",
                    "effective_cpus": None,
                    "available_memory_bytes": None,
                }
            ),
            ALLOW_ORDINARY_CACHE="1",
        )
        yield fixture, env
    finally:
        fixture.doCleanups()


@pytest.mark.parametrize("empty", [False, True])
def test_json_gate_keeps_child_output_off_stdout(gate, empty):
    fixture, env = gate
    env.update(
        COVERAGE_JOB_SHARD=f"0/{len(fixture.plan['groups'])}",
        FIXTURE_GROUPS="1",
        ALL_EMPTY_COVERAGE="1" if empty else "",
    )
    data = diagnostic(fixture.root, fixture.entry, env=env)
    assert data["shard"] == env["COVERAGE_JOB_SHARD"]
    assert data["groups"] == data["files"] == 1
    assert data["inventory_groups"] == len(fixture.plan["groups"])
    assert data["inventory_files"] == len(fixture.plan["files"])
    assert data["tests_observed"] == 5
    assert data["lines_found"] == data["lines_hit"] == (0 if empty else 1)
    assert data["line_percent"] == (None if empty else 100)


@pytest.mark.parametrize("failure", ["FAIL_GROUP", "MERGE_FAILURE", "MISSING_DONE"])
def test_failed_run_never_publishes_shard_and_reports_valid_groups(gate, failure):
    fixture, env = gate
    count = len(fixture.plan["groups"]) - 1
    env.update(COVERAGE_JOB_SHARD=f"0/{count}", FIXTURE_GROUPS="2", SKIP_ONE="1")
    env[failure] = str(count)
    data = diagnostic(fixture.root, fixture.entry, env=env, expected=1)
    assert (
        data["groups_completed"]
        == {"FAIL_GROUP": 1, "MERGE_FAILURE": 2, "MISSING_DONE": 0}[failure]
    )
    assert data["tests_observed"] == sum(
        len(fixture.plan["groups"][i]) * 5
        for i in [0, count][: data["groups_completed"]]
    )
    assert data["visible_skips"] == (0 if failure == "MISSING_DONE" else 1)
    if failure == "FAIL_GROUP":
        assert data["failed_attempts"][str(count)]["timed_out"] is False
    out = fixture.root / "coverage/source-gate"
    assert not (out / "shard.json").exists()
    assert json.loads((out / "execution.json").read_text())["status"] == "INCOMPLETE"


@pytest.mark.parametrize("raw", ["", "  \n", "SF:lib/a.dart\nDA:1,1\n"])
def test_zero_exit_with_bad_merge_is_not_a_joinable_shard(gate, raw):
    fixture, env = gate
    env.update(
        COVERAGE_JOB_SHARD=f"0/{len(fixture.plan['groups'])}", FIXTURE_GROUPS="1"
    )
    fixture.executable(
        "lcov",
        f"from pathlib import Path\nPath('coverage/lcov.info').write_text({raw!r})\n",
    )
    data = diagnostic(fixture.root, fixture.entry, env=env, expected=1)
    assert data["groups_completed"] == 1
    assert not (fixture.root / "coverage/source-gate/shard.json").exists()


def test_split_source_only_shard_stays_empty(gate):
    fixture, env = gate
    groups = fixture.prepare_timeout_groups()
    index = groups.index(["test/timeout/a_test.dart", "test/timeout/b_test.dart"])
    env.update(
        COVERAGE_JOB_SHARD=f"{index}/{len(groups)}",
        SPLIT_TIMEOUT="once",
        ALL_EMPTY_COVERAGE="1",
        FIXTURE_GROUPS="1",
    )
    data = diagnostic(fixture.root, fixture.entry, env=env)
    assert data["groups_completed"] == 1
    assert data["tests_observed"] == 10
    assert data["line_percent"] is None
    assert (fixture.root / "coverage/lcov.info").read_bytes() == b""


@pytest.mark.parametrize("retry_code", [0, 124, 7])
def test_timeout_classification_survives_retry(gate, retry_code):
    fixture, env = gate
    groups = fixture.prepare_timeout_groups()
    target = "test/services/rotating_log_file_test.dart"
    index = groups.index([target])
    env.update(
        COVERAGE_JOB_SHARD=f"{index}/{len(groups)}",
        FIXTURE_GROUPS="1",
        SINGLE_FAULT=target,
        SINGLE_FAULT_TIMES="2" if retry_code == 124 else "1",
        FAIL_GROUP=f"{index}.retry" if retry_code == 7 else "",
        BEFORE_TIMEOUT="",
    )
    baseline = fixture.root / "before.info"
    baseline.write_text("SF:lib/a.dart\nDA:1,0\nend_of_record\n")
    data = diagnostic(
        fixture.root,
        fixture.entry,
        "--baseline-lcov",
        baseline,
        env=env,
        expected=int(bool(retry_code)),
    )
    attempts = data["failed_attempts"]
    assert len(attempts) == 1 + bool(retry_code)
    assert attempts[str(index)]["classification"] == "no_recorded_failure"
    assert attempts[str(index)]["timed_out"] is True
    if retry_code:
        assert attempts[f"{index}.retry"]["exit_code"] == retry_code
        assert ("infra-timeout" in data["error"]) == (retry_code == 124)
        assert data["groups_completed"] == data["tests_observed"] == 0
    else:
        assert data["groups_completed"] == 1
        assert data["tests_observed"] == 5
        assert data["packages"]["."]["delta_pp"] == 100


def test_policy_source_and_manifest_diagnostics(tmp_path):
    source = diagnostic(tmp_path, POLICY, "--published-at", "2026-10-15T00:00:00Z")
    assert source["enforcement"] == "observe"
    data = diagnostic(tmp_path, POLICY, GOLDEN, "--floor", "0.10.0")
    assert data["floor"] == "0.10.0"
    assert data["policyRevision"] == data["releases"] == data["certifications"] == 1
    assert data["products"] == ["sing-box"]
    result = subprocess.run(
        [sys.executable, POLICY], cwd=tmp_path, capture_output=True, check=True
    )
    assert result.stdout == result.stderr == b""


@pytest.mark.parametrize(
    "floor",
    [
        "",
        "00.1.2",
        "1.01.2",
        "1.2.03",
        "1.2",
        "v1.2.3",
        "1.2.3+1",
        "1.2.3-rc",
        "-1.2.3",
        "1.2.3\n",
        "１.2.3",
    ],
)
def test_invalid_stable_floor(tmp_path, floor):
    data = diagnostic(tmp_path, POLICY, GOLDEN, f"--floor={floor}", expected=1)
    assert "stable X.Y.Z" in data["error"]


def test_invalid_release_version_reaches_policy_validator(tmp_path):
    document = json.loads(GOLDEN.read_text())
    document["compatibility"]["releases"][0]["version"] = "01.2.3"
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(document))
    data = diagnostic(tmp_path, POLICY, path, expected=1)
    assert "stable X.Y.Z" in data["error"]
