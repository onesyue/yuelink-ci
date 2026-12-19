"""Offline CLI contracts for dependency scans and dial evidence."""

import hashlib
import json
import runpy
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
DIAL = runpy.run_path(str(SCRIPTS / "dial_thresholds.py"))
BASELINE = runpy.run_path(str(SCRIPTS.parent / "tests/test_select_dial_baseline.py"))
PRIVATE = "private.example.invalid"


def finding(score):
    package = {"ecosystem": "Pub", "name": PRIVATE, "version": "1.2.3"}
    affected = {
        "package": package,
        "ranges": [{"type": "SEMVER", "events": [{"fixed": "1.2.4"}]}],
    }
    return {
        "package": package,
        "groups": [{"ids": ["A"], "max_severity": score}],
        "vulnerabilities": [{"id": "A", "affected": [affected]}],
    }


@pytest.fixture
def scan(tmp_path, monkeypatch, capsys):
    core = tmp_path / "core"
    core.mkdir()
    (core / "go.sum").write_text("example.test/mod v1.2.3 h1:abc\n")
    lockfile = tmp_path / "pubspec.lock"
    lockfile.write_text('packages:\n  example:\n    version: "1.2.3"\n')
    script = str(SCRIPTS / "scan-lockfiles.py")

    def invoke(*, pub=None, go=None, tidy_error=None, structured=True):
        def run(args, **kwargs):
            if args[0] == "go":
                if args[1:3] == ["mod", "tidy"]:
                    if tidy_error:
                        raise tidy_error
                    out = ""
                elif args[1:3] == ["mod", "edit"]:
                    out = json.dumps({"Require": [{"Path": PRIVATE}]})
                else:
                    assert args[1] == "list"
                    out = f"{PRIVATE}\tv1.2.3\n"
                return subprocess.CompletedProcess(args, 0, out)
            assert args[1:3] == ["scan", "source"]
            result = pub if args[3].startswith("--lockfile=") else go
            rc, out = result or (0, '{"results":[]}')
            return subprocess.CompletedProcess(args, rc, out, PRIVATE)

        monkeypatch.setattr(subprocess, "run", run)
        args = ["--json"] if structured else []
        monkeypatch.setattr(sys, "argv", [script, *args, "osv-scanner", str(tmp_path)])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(script, run_name="__main__")
        stdout, stderr = capsys.readouterr()
        assert PRIVATE not in stdout + stderr
        if not structured:
            return exc.value.code, stdout
        assert stderr == ""
        result = json.loads(stdout)
        assert result["exit_code"] == exc.value.code
        return result

    return invoke


def test_scan_default_and_structured_findings(scan):
    pub = (1, json.dumps({"results": [{"packages": [finding("9"), finding("4")]}]}))
    code, text = scan(pub=pub, structured=False)
    assert code == 1
    assert text.startswith(
        "- `pubspec.lock` (OSV exit 1): CRITICAL 1, HIGH 0, MEDIUM 1"
    )
    assert text.count("blocking 1") == 1
    result = scan(pub=pub)
    assert (result["exit_code"], result["status"]) == (1, "blocked")
    first, second = result["scans"]
    assert first["counts"]["CRITICAL"] == first["counts"]["MEDIUM"] == 1
    assert first["blocking"] == 1 and second["blocking"] == 0
    assert scan()["exit_code"] == 0
    medium = (1, json.dumps({"results": [{"packages": [finding("4")]}]}))
    assert scan(go=medium)["exit_code"] == 0


@pytest.mark.parametrize("diff", ["diff current/go.sum tidy/go.sum", ""])
def test_scan_distinguishes_tidy_drift_from_tool_failure(scan, diff):
    error = subprocess.CalledProcessError(
        1, ["go", "mod", "tidy", "-diff"], output=diff + "\n" + PRIVATE
    )
    result = scan(tidy_error=error)
    assert result["exit_code"] == 2
    assert result["drift"] == (["core/go.sum"] if diff else [])
    assert result["status"] == ("drift" if diff else "unverified")
    assert result["scans"] == []


@pytest.mark.parametrize(
    "data",
    [
        None,
        b"",
        b"\xff",
        b"packages: []",
        b"bad: [",
        b"packages: {example: []}",
        b"packages:\n  example: null",
    ],
)
def test_malformed_pub_lock_never_passes(scan, tmp_path, data):
    lock = tmp_path / "pubspec.lock"
    if data is None:
        lock.unlink()
    else:
        lock.write_bytes(data)
    result = scan()
    assert result["exit_code"] == 2 and result["input"] == "pubspec.lock"
    assert scan(structured=False)[0] == 2


@pytest.mark.parametrize("without_yaml", [False, True])
def test_generated_pub_lock_with_comments(scan, tmp_path, monkeypatch, without_yaml):
    if without_yaml:
        monkeypatch.setitem(sys.modules, "yaml", None)
    lock = tmp_path / "pubspec.lock"
    lock.write_text('packages:\n  # example\n  example:\n    version: "1.2.3"\n')
    assert scan()["exit_code"] == 0
    lock.write_text("packages:\n  example: null\n")
    assert scan()["exit_code"] == 2


@pytest.mark.parametrize("data", [None, b"  \n", b"\xff", b"invalid"])
def test_missing_or_malformed_go_sum(scan, tmp_path, data):
    checksums = tmp_path / "core/go.sum"
    if data is None:
        checksums.unlink()
    else:
        checksums.write_bytes(data)
    result = scan()
    assert result["exit_code"] == 2 and result["input"] == "core/go.mod + go.sum"
    assert result["scans"] == []


@pytest.mark.parametrize(
    "response",
    [
        (2, PRIVATE),
        (0, PRIVATE),
        (0, '{"results":{}}'),
        (1, '{"results":[]}'),
        (1, '{"results":[{"packages":[null]}]}'),
        (1, json.dumps({"results": [{"packages": [finding("NaN")]}]})),
    ],
)
def test_unverified_scan_preserves_completed_input(scan, response):
    result = scan(go=response)
    assert result["exit_code"] == 2 and result["status"] == "unverified"
    assert result["input"] == "core/go.mod + go.sum"
    assert [item["lockfile"] for item in result["scans"]] == ["pubspec.lock"]


@pytest.fixture
def selector(tmp_path, monkeypatch, capsys):
    mod = BASELINE["mod"]
    api = BASELINE["FakeGitHub"]()
    receipt = tmp_path / "receipt.json"
    output = tmp_path / "output"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return BASELINE["CUTOFF"]

    monkeypatch.setattr(mod, "datetime", Clock)
    monkeypatch.setattr(mod, "GitHub", lambda: api)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("BASELINE_CALLER_EVENT", "push")
    monkeypatch.setenv("BASELINE_CALLER_REF", "refs/tags/v2.0.0")

    def invoke(*, structured=True):
        args = ["--json"] if structured else []
        monkeypatch.setattr(sys, "argv", ["select", "--receipt", str(receipt), *args])
        code = mod.main()
        stdout, stderr = capsys.readouterr()
        assert PRIVATE not in stdout + stderr
        if not structured:
            return code, stdout
        assert stderr == ""
        result = json.loads(stdout)
        assert result["exit_code"] == code
        return result

    return api, invoke, receipt, output


@pytest.mark.parametrize("reverse", [False, True])
def test_selector_explains_both_ties_and_preserves_receipt(selector, reverse):
    api, invoke, receipt, output = selector
    api.releases.extend(
        [
            dict(api.release, id=6, tag_name="v1.2.3"),
            dict(api.release, id=8, tag_name="v2.0.0"),
            dict(api.release, id=9, published_at="2026-11-14T00:00:00Z"),
        ]
    )
    api.runs.append(dict(api.run, id=455, conclusion="failure"))
    api.release["body"] = PRIVATE
    if reverse:
        api.releases.reverse()
        api.runs.reverse()
    result = invoke()
    assert result["exit_code"] == 0
    assert result["excluded_candidate_tag"] == "v2.0.0"
    for key, expected_id in (("release", 7), ("build", 456)):
        choice = result[key]
        assert choice["id"] == expected_id
        assert choice["eligible"] == choice["tied"] == 2
        assert choice["reason"] == "时间相同，选择编号最大的记录"
    encoded = receipt.read_bytes()
    assert json.loads(encoded) == BASELINE["mod"].select(
        api, BASELINE["CUTOFF"], event_name="push", ref="refs/tags/v2.0.0"
    )
    digest = hashlib.sha256(encoded).hexdigest()
    assert output.read_text() == (
        f"baseline_source={api.binding['source']}\nbaseline_receipt_sha256={digest}\n"
    )
    assert result["receipt_sha256"] == digest


def test_selector_default_text(selector):
    api, invoke, receipt, _ = selector
    code, stdout = invoke(structured=False)
    assert code == 0 and receipt.is_file()
    assert stdout.startswith(f"Verified dial baseline: {api.binding['tag']} source=")


@pytest.mark.parametrize(
    "failure,stage",
    [
        ("empty", "release"),
        ("invalid", "release"),
        ("failed", "build"),
        ("attestation", "attestation"),
    ],
)
def test_selector_failure_explains_stage_without_fallback(selector, failure, stage):
    api, invoke, receipt, output = selector
    if failure == "empty":
        api.releases.clear()
    elif failure == "invalid":
        api.pages_override["releases?per_page=100&page=1"] = [PRIVATE]
    elif failure == "failed":
        api.runs.append(dict(api.run, id=457, conclusion="failure", name=PRIVATE))
    else:
        api.attest_error = True
    result = invoke()
    assert result["exit_code"] == 1 and result["reason"]
    assert result["stage"] == stage
    assert not receipt.exists() and not output.exists()
    if failure == "failed":
        assert result["build"]["id"] == 457
        assert not any("/attempts/" in call for call in api.calls)


def test_selector_existing_receipt_is_preserved(selector):
    _, invoke, receipt, output = selector
    receipt.write_text(PRIVATE)
    result = invoke()
    assert result["exit_code"] == 1 and result["stage"] == "receipt"
    assert receipt.read_text() == PRIVATE and not output.exists()


@pytest.mark.parametrize("script", ["scan-lockfiles.py", "select-dial-baseline.py"])
def test_cli_usage_errors_are_structured(script):
    run = subprocess.run(
        [sys.executable, str(SCRIPTS / script), "--json", PRIVATE],
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 2 and run.stderr == ""
    assert json.loads(run.stdout)["exit_code"] == 2
    assert PRIVATE not in run.stdout


def test_threshold_zero_and_inclusive_boundaries():
    row = {
        "baseline_ok": 100,
        "candidate_ok": 99,
        "baseline_median_ms": 0,
        "candidate_median_ms": 100,
    }
    assert DIAL["within_thresholds"](row)
    assert not DIAL["within_thresholds"](dict(row, candidate_median_ms=100.001))
    assert not DIAL["within_thresholds"](dict(row, candidate_ok=98))
    row = {
        "baseline_ok": 0,
        "baseline_median_ms": None,
        "candidate_ok": 95,
        "candidate_median_ms": 999,
    }
    assert DIAL["within_thresholds"](row)
    assert not DIAL["within_thresholds"](dict(row, candidate_ok=94))


@pytest.mark.parametrize(
    "field",
    ["candidate_ok", "baseline_ok", "candidate_median_ms", "baseline_median_ms"],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -1, True, None])
def test_threshold_invalid_values_fail_closed(field, value):
    row = {
        "baseline_ok": 100,
        "candidate_ok": 100,
        "baseline_median_ms": 20,
        "candidate_median_ms": 10,
    }
    row[field] = value
    assert not DIAL["within_thresholds"](row)


@pytest.mark.parametrize(
    "invalid",
    [{}, {"platform": None}, {"platform": " "}, {"platform": "linux", "samples": 0}],
)
def test_invalid_gate_is_not_rewritten(tmp_path, invalid):
    row = {"protocol": "example", "pass": True, "rounds": [{"success_pass": True}] * 5}
    observations = [{"warmup": False, "ok": True, "latency_ms": 1}] * 100
    for role in ("baseline", "candidate"):
        row[role + "_ok"] = 100
        row[role + "_samples"] = invalid.get("samples", 100)
        (tmp_path / (role + ".json")).write_text(
            json.dumps({"proxies": {"example": {"observations": observations}}})
        )
    gate = tmp_path / "gate.json"
    original = json.dumps({"pass": True, "rows": [row], **invalid})
    gate.write_text(original)
    with pytest.raises(ValueError):
        DIAL["judge"](tmp_path, 0)
    assert gate.read_text() == original
