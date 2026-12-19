"""离线验证更新脚本的诊断、退出码与落盘内容。"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
FIXTURES = SCRIPTS.parent / "tests/fixtures"
ADVANCE = SCRIPTS / "advance-replay-floor.py"
APPLY = SCRIPTS / "apply-update-rollout.py"
VERIFY = SCRIPTS / "verify-update-manifest.py"
CURRENT = FIXTURES / "update-manifest-v1.json"
OLDER = FIXTURES / "update-manifest-v1.3.256.json"
SECRET = "private_fixture_marker"


def load_script(script):
    spec = importlib.util.spec_from_file_location(script.stem, script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cli_stdout(script, *args, code=0, fixtures=None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("YUELINK_UPDATE_")}
    if script == ADVANCE:
        assert fixtures is not None
        env["REPLAY_FLOOR_FIXTURES_DIR"] = str(fixtures)
    result = subprocess.run(
        [sys.executable, str(script), *map(str, args)],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == code, result.stderr
    assert SECRET not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert result.stderr == ""
    return result.stdout


def run_cli(script, *args, code=0, fixtures=None) -> dict:
    return diagnostic(cli_stdout(script, *args, code=code, fixtures=fixtures), code)


def diagnostic(output, code):
    report = json.loads(output)
    assert report["ok"] is (code == 0)
    assert output == json.dumps(report, sort_keys=True, ensure_ascii=False) + "\n"
    if code:
        assert report["error"]
    return report


def test_archive_names_use_canonical_numeric_versions(tmp_path):
    advance = load_script(ADVANCE)
    for version in ("1.2.10", "1.2.9", "02.0.0", "３.0.0", "4.0"):
        (tmp_path / f"update-manifest-v{version}.json").touch()
    assert advance.archived_versions(tmp_path) == [(1, 2, 9), (1, 2, 10)]


def test_floor_check_advance_and_noop(tmp_path):
    floor = tmp_path / CURRENT.name
    archive = tmp_path / OLDER.name
    floor.write_bytes(OLDER.read_bytes())
    versions = {
        "floor_version": json.loads(OLDER.read_bytes())["version"],
        "candidate_version": json.loads(CURRENT.read_bytes())["version"],
    }
    preview = run_cli(ADVANCE, "--check", CURRENT, "--json", fixtures=tmp_path)
    assert preview == dict(versions, ok=True, check=True, action="将更新")
    assert floor.read_bytes() == OLDER.read_bytes()
    assert not archive.exists()
    result = run_cli(ADVANCE, "--json", CURRENT, fixtures=tmp_path)
    assert result == dict(versions, ok=True, check=False, action="已更新")
    assert floor.read_bytes() == CURRENT.read_bytes()
    assert archive.read_bytes() == OLDER.read_bytes()
    noop = run_cli(ADVANCE, CURRENT, "--json", fixtures=tmp_path)
    assert noop["floor_version"] == noop["candidate_version"]
    assert noop["action"] == "无需更新"
    assert "no change" in cli_stdout(ADVANCE, CURRENT, fixtures=tmp_path)


def test_floor_rejects_replay_and_invalid_floor(tmp_path):
    floor = tmp_path / CURRENT.name
    floor.write_bytes(CURRENT.read_bytes())
    report = run_cli(ADVANCE, OLDER, "--json", code=2, fixtures=tmp_path)
    assert report["floor_version"] == json.loads(CURRENT.read_bytes())["version"]
    assert floor.read_bytes() == CURRENT.read_bytes()
    floor.write_bytes(b"null")
    failed = run_cli(ADVANCE, CURRENT, "--json", code=2, fixtures=tmp_path)
    assert "floor_version" not in failed
    assert floor.read_bytes() == b"null"
    assert list(tmp_path.iterdir()) == [floor]


@pytest.fixture
def candidate(tmp_path):
    path = tmp_path / "candidate.json"
    path.write_bytes(b'{ "version": "1.2.3" }\n')
    return path


def test_default_rollout_preserves_bytes_and_silence(candidate):
    raw = candidate.read_bytes()
    assert cli_stdout(APPLY, "--manifest", candidate) == ""
    report = run_cli(APPLY, "--manifest", candidate, "--json")
    assert report == {
        "ok": True,
        "changed": False,
        "version": "1.2.3",
        "percent": 100,
        "stage": "全量",
    }
    assert candidate.read_bytes() == raw


@pytest.mark.parametrize(
    ("percent", "stage"), [(0, "暂停"), (25, "灰度"), (100, "全量")]
)
def test_rollout_boundaries_and_wire_format(candidate, percent, stage):
    args = ("--manifest", candidate, "--salt", SECRET, "--percent", percent)
    report = run_cli(APPLY, "--json", *args)
    assert report == {
        "ok": True,
        "changed": True,
        "version": "1.2.3",
        "percent": percent,
        "stage": stage,
    }
    expected = {"version": "1.2.3", "rollout": {"salt": SECRET, "percent": percent}}
    encoded = json.dumps(expected, sort_keys=True, separators=(",", ":"))
    assert candidate.read_bytes() == (encoded + os.linesep).encode()
    assert run_cli(APPLY, *args, "--json") == dict(report, changed=False)


def test_explicit_verifier_without_adjacent_scripts(candidate, tmp_path):
    standalone = tmp_path / APPLY.name
    standalone.write_bytes(APPLY.read_bytes())
    report = run_cli(
        standalone, "--manifest", candidate, "--verifier", VERIFY, "--json"
    )
    assert report["percent"] == 100


def test_legacy_rollout_verifier_is_still_called(candidate, tmp_path):
    custom = tmp_path / "custom.py"
    custom.write_text(
        'def _validate_rollout_extension(manifest):\n    raise ValueError("拒绝候选")\n'
    )
    raw = candidate.read_bytes()
    run_cli(APPLY, "--manifest", candidate, "--verifier", custom, "--json", code=1)
    assert candidate.read_bytes() == raw


@pytest.mark.parametrize("value", ["-1", "101", "01", "1.2", "true", ""])
def test_invalid_rollout_arguments(candidate, value):
    raw = candidate.read_bytes()
    run_cli(
        APPLY,
        "--manifest",
        candidate,
        "--salt",
        SECRET,
        "--percent",
        value,
        "--json",
        code=1,
    )
    assert candidate.read_bytes() == raw


@pytest.mark.parametrize("value", [False, -1, 101, 1.5, "10", None])
def test_invalid_existing_percent_is_not_overwritten(candidate, value):
    raw = json.dumps(
        {"version": "1.2.3", "rollout": {"salt": SECRET, "percent": value}}
    ).encode()
    candidate.write_bytes(raw)
    run_cli(
        APPLY,
        "--manifest",
        candidate,
        "--salt",
        "new",
        "--percent",
        50,
        "--json",
        code=1,
    )
    assert candidate.read_bytes() == raw


@pytest.mark.parametrize(
    "version", ["1.2", "1.02.3", "１.2.3", "1.2.3\n", "v1.2.3", None, 1, []]
)
def test_bad_version_rejected_in_candidate_and_policy(candidate, version):
    raw = candidate.read_bytes()
    policy = candidate.with_name("policy.json")
    policy.write_text(
        json.dumps({"version": version, "force": "hard", "forceReason": "security"})
    )
    run_cli(APPLY, "--manifest", candidate, "--force-policy", policy, "--json", code=1)
    assert candidate.read_bytes() == raw
    invalid = json.dumps({"version": version}).encode()
    candidate.write_bytes(invalid)
    run_cli(APPLY, "--manifest", candidate, "--json", code=1)
    assert candidate.read_bytes() == invalid


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"[]",
        b"\xff",
        b'{"version":"1.2.3","x":NaN}',
        b'{"version":"1.2.3","x":Infinity}',
        b'{"version":"1.2.3","x":{"a":1,"a":2}}',
    ],
)
def test_invalid_json_is_refused_by_all_scripts(candidate, raw, tmp_path):
    candidate.write_bytes(raw)
    floor = tmp_path / CURRENT.name
    floor.write_bytes(CURRENT.read_bytes())
    run_cli(APPLY, "--manifest", candidate, "--json", code=1)
    run_cli(ADVANCE, "--json", candidate, code=2, fixtures=tmp_path)
    report = run_cli(VERIFY, "--json", candidate, code=2)
    assert report["checks"]["schema"] is False
    assert report["checks"]["signature"] is None
    assert candidate.read_bytes() == raw
    assert floor.read_bytes() == CURRENT.read_bytes()


def test_policy_rejects_duplicate_keys_and_non_string_fields(candidate, tmp_path):
    raw = candidate.read_bytes()
    policy = tmp_path / "policy.json"
    for fields in ['"force":"soft","force":"hard"', '"force":[]', '"force":{}']:
        policy.write_text('{"version":"1.2.3","forceReason":"security",' + fields + "}")
        run_cli(
            APPLY, "--manifest", candidate, "--force-policy", policy, "--json", code=1
        )
        assert candidate.read_bytes() == raw


def test_archive_diagnostics_and_default_output():
    report = run_cli(VERIFY, "--historical-archive", OLDER, "--json")
    manifest = json.loads(OLDER.read_bytes())
    assert report["version"] == manifest["version"]
    assert report["historical_archive"] is True
    assert report["platforms"] == sorted(manifest["platforms"])
    assert report["checks"] == {
        "schema": True,
        "signature": True,
        "policy": True,
        "expiry": None,
        "floor": None,
    }
    assert manifest["sig"] not in json.dumps(report)
    assert "policy=historical-archive" in cli_stdout(
        VERIFY, "--historical-archive", OLDER
    )


@pytest.mark.parametrize(
    ("source", "time_field", "failure"),
    [
        (CURRENT, "publishedAt", None),
        (CURRENT, "expiresAt", "expiry"),
        (OLDER, "publishedAt", "floor"),
    ],
)
def test_live_checks_use_fixture_clock(
    monkeypatch, capsys, source, time_field, failure
):
    verifier = load_script(VERIFY)
    instant = json.loads(source.read_bytes())[time_field]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(instant.replace("Z", "+00:00"))

    monkeypatch.setattr(verifier, "datetime", Clock)
    monkeypatch.setattr(sys, "argv", [str(VERIFY), "--json", str(source)])
    code = 2 if failure else 0
    assert verifier.main() == code
    result = capsys.readouterr()
    assert result.err == ""
    report = diagnostic(result.out, code)
    assert report["historical_archive"] is False
    assert report["checks"] == {
        "schema": True,
        "signature": True,
        "policy": True,
        "expiry": failure != "expiry",
        "floor": None if failure == "expiry" else failure != "floor",
    }


def test_diagnostics_never_echo_untrusted_input(tmp_path):
    path = tmp_path / SECRET
    run_cli(VERIFY, path, "--json", code=2)
    run_cli(ADVANCE, path, "--json", code=1, fixtures=tmp_path)
    run_cli(APPLY, "--manifest", path, "--json", code=1)
    manifest = json.loads(CURRENT.read_bytes())
    manifest["sig"] = SECRET
    path.write_text(json.dumps(manifest))
    report = run_cli(VERIFY, path, "--json", code=2)
    assert report["checks"]["signature"] is False
    assert report["checks"]["policy"] is None
    path.write_text(json.dumps({**manifest, SECRET: SECRET}))
    run_cli(VERIFY, path, "--json", code=2)
    run_cli(APPLY, "--json", "--unknown", SECRET, code=2)
    run_cli(ADVANCE, "--json", code=2, fixtures=tmp_path)
    run_cli(VERIFY, "--json", code=2)
