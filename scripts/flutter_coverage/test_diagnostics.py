"""Offline checks for the two diagnostic entry points."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from .runner import coverage_rows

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


@pytest.mark.parametrize("empty", [False, True])
def test_json_gate_keeps_child_output_off_stdout(monkeypatch, empty):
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
    finally:
        fixture.doCleanups()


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
