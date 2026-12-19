"""Offline CLI checks for the signed baseline, replay plan and auth receipt."""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"
FLOOR = "update-manifest-v1.json"
OLD = (FIXTURES / "update-manifest-v1.3.210.json").read_bytes()
NEW = (FIXTURES / "update-manifest-v1.3.211.json").read_bytes()
PRIVATE = "private-fixture-data"


def load(script):
    spec = importlib.util.spec_from_file_location(
        script, ROOT / "scripts" / f"{script}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


baseline = load("contract-baseline")
replay = load("advance-replay-floor")
auth = load("auth-storage-verify")


def summary(capsys, check, ok):
    out, err = capsys.readouterr()
    assert not err
    assert PRIVATE not in out
    data = json.loads(out)
    assert set(data) == {"check", "ok", "counts", "findings"}
    assert data["check"] == check
    assert data["ok"] is ok
    assert all(type(n) is int and n >= 0 for n in data["counts"].values())
    assert isinstance(data["findings"], list)
    assert bool(data["findings"]) is not ok
    return data


@pytest.mark.parametrize("script", [baseline, replay, auth])
def test_bad_arguments_are_private(script, monkeypatch, capsys):
    argv = ["--json", "--" + PRIVATE, "--unexpected"]
    monkeypatch.setattr(sys, "argv", [script.__name__, *argv])
    code = script.main(argv) if script is replay else script.main()
    assert code == 2
    assert summary(capsys, script.__name__, False)["findings"] == ["invalid_arguments"]


def test_signed_baseline_default_and_json(monkeypatch, capsys):
    sha = json.loads((FIXTURES / FLOOR).read_bytes())["sourceCommit"]
    monkeypatch.setattr(sys, "argv", ["contract-baseline"])
    assert baseline.main() == 0
    assert capsys.readouterr() == (sha + "\n", "")
    monkeypatch.setattr(sys, "argv", ["contract-baseline", "--json"])
    assert baseline.main() == 0
    data = summary(capsys, "contract-baseline", True)
    assert data["counts"] == {"baselines": 1, "sources": 0}
    assert sha not in json.dumps(data)


@pytest.mark.parametrize(
    "raw",
    [None, b"[]", b"\xff", b'{"private-fixture-data":0,"private-fixture-data":1}'],
)
def test_bad_baseline(tmp_path, monkeypatch, capsys, raw):
    fixtures = tmp_path / "tests/fixtures"
    fixtures.mkdir(parents=True)
    if raw is not None:
        (fixtures / FLOOR).write_bytes(raw)
    monkeypatch.setattr(baseline, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["contract-baseline", "--json"])
    assert baseline.main() == 1
    data = summary(capsys, "contract-baseline", False)
    assert data["counts"]["baselines"] == 0
    assert data["findings"] == [
        "baseline_unreadable" if raw is None else "invalid_baseline"
    ]


@pytest.mark.parametrize(
    "value", [None, 7, "HEAD", "--help", "A" * 40, "f" * 40 + "\n"]
)
def test_invalid_revision_rejected_before_git(tmp_path, value):
    with pytest.raises(ValueError, match="exact source SHA"):
        baseline.validate_baseline(tmp_path, value)


def test_source_git_failure_is_private(tmp_path, monkeypatch, capfd):
    checkout = tmp_path / PRIVATE
    checkout.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(
        sys, "argv", ["contract-baseline", "--source", str(checkout), "--json"]
    )
    assert baseline.main() == 1
    data = summary(capfd, "contract-baseline", False)
    assert data["findings"] == ["source_validation_failed"]


@pytest.fixture
def floor(tmp_path, monkeypatch):
    path = tmp_path / FLOOR
    monkeypatch.setattr(replay, "FIXTURES", tmp_path)
    monkeypatch.setattr(replay, "FLOOR", path)
    return path


def test_replay_check_advance_and_noop(floor, tmp_path, capsys):
    candidate = tmp_path / PRIVATE
    candidate.write_bytes(NEW)
    floor.write_bytes(OLD)
    archive = tmp_path / "update-manifest-v1.3.210.json"
    for flags, planned, written in [(["--check"], 2, 0), ([], 2, 2), ([], 0, 0)]:
        assert replay.main(["--json", str(candidate), *flags]) == 0
        data = summary(capsys, "advance-replay-floor", True)
        assert data["counts"] == {
            "planned_writes": planned,
            "completed_writes": written,
        }
        if flags:
            assert floor.read_bytes() == OLD and not archive.exists()
        else:
            assert floor.read_bytes() == NEW and archive.read_bytes() == OLD


@pytest.mark.parametrize(
    "old,new,reason",
    [
        (None, NEW, "floor_unreadable"),
        (OLD, None, "manifest_unreadable"),
        (b"\xff", NEW, "invalid_floor"),
        (b"[]", b"[]", "invalid_floor"),
        (OLD, b"{", "manifest_rejected"),
        (NEW, OLD, "manifest_rejected"),
        (OLD, OLD + b"\n", "non_monotonic_version"),
    ],
)
def test_refused_replay_keeps_inputs(floor, tmp_path, capsys, old, new, reason):
    candidate = tmp_path / PRIVATE
    if old is not None:
        floor.write_bytes(old)
    if new is not None:
        candidate.write_bytes(new)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert replay.main([str(candidate), "--json"]) == 2
    data = summary(capsys, "advance-replay-floor", False)
    assert data["findings"] == [reason]
    assert data["counts"]["completed_writes"] == 0
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_replay_archive_must_be_independent(floor, tmp_path, capsys):
    candidate = tmp_path / PRIVATE
    candidate.write_bytes(NEW)
    floor.write_bytes(OLD)
    archive = tmp_path / "update-manifest-v1.3.210.json"
    archive.hardlink_to(floor)
    assert replay.main([str(candidate), "--json", "--check"]) == 2
    assert summary(capsys, "advance-replay-floor", False)["findings"] == [
        "archive_conflict"
    ]
    assert archive.read_bytes() == floor.read_bytes() == OLD


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file locks")
def test_busy_floor_keeps_both_files_unchanged(floor, tmp_path, capsys):
    import fcntl

    candidate = tmp_path / PRIVATE
    candidate.write_bytes(NEW)
    floor.write_bytes(OLD)
    with floor.open("r+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert replay.main([str(candidate), "--json"]) == 2
    data = summary(capsys, "advance-replay-floor", False)
    assert data["findings"] == ["write_failed"]
    assert data["counts"]["completed_writes"] == 0
    assert floor.read_bytes() == OLD
    assert not (tmp_path / "update-manifest-v1.3.210.json").exists()


@pytest.mark.parametrize("changed", ["floor", "archive", "reused_archive"])
def test_replay_does_not_clobber_concurrent_changes(
    floor, tmp_path, monkeypatch, capsys, changed
):
    candidate = tmp_path / PRIVATE
    candidate.write_bytes(NEW)
    floor.write_bytes(OLD)
    archive = tmp_path / "update-manifest-v1.3.210.json"
    newer = (FIXTURES / FLOOR).read_bytes()
    if changed != "archive":
        archive.write_bytes(OLD)
    plan = replay.plan

    def concurrent_plan(*args, **kwargs):
        writes = plan(*args, **kwargs)
        (floor if changed == "floor" else archive).write_bytes(newer)
        return writes

    monkeypatch.setattr(replay, "plan", concurrent_plan)
    assert replay.main([str(candidate), "--json"]) == 2
    data = summary(capsys, "advance-replay-floor", False)
    assert data["findings"] == [
        "floor_changed" if changed == "floor" else "archive_changed"
    ]
    assert data["counts"]["completed_writes"] == 0
    assert floor.read_bytes() == (newer if changed == "floor" else OLD)
    assert archive.read_bytes() == (OLD if changed == "floor" else newer)


@pytest.fixture
def auth_args(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    receipt = tmp_path / "receipt.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "auth-storage-verify",
            "--checkout",
            str(tmp_path),
            "--expected-source",
            "a" * 40,
            "--expected-builder",
            "b" * 40,
            "--receipt",
            str(receipt),
            "--json",
        ],
    )
    return receipt


def test_missing_runner_temp(auth_args, monkeypatch, capsys):
    monkeypatch.delenv("RUNNER_TEMP")
    assert auth.main() == 1
    assert summary(capsys, "auth-storage-verify", False)["findings"] == [
        "invalid_input"
    ]
    assert not auth_args.exists()


def test_missing_checkout_keeps_default_output_silent(
    auth_args, tmp_path, monkeypatch, capsys
):
    argv = sys.argv[:-1]
    argv[2] = str(tmp_path / PRIVATE)
    monkeypatch.setattr(sys, "argv", argv)
    assert auth.main() == 1
    assert capsys.readouterr() == ("", "")
    assert json.loads(auth_args.read_text())["stage"] == "identity"


def machine_log():
    events = [{"type": "suite", "suite": {"id": 1, "path": auth.TEST_PATHS[0]}}]
    for i, name in enumerate(auth.REQUIRED_CASES):
        events += [
            {"type": "testStart", "test": {"id": i, "suiteID": 1, "name": name}},
            {
                "type": "testDone",
                "testID": i,
                "result": "success",
                "skipped": False,
                "hidden": False,
            },
        ]
    events.append({"type": "done", "success": True})
    return b'{"type":"print","message":"private-fixture-data"}\n' + b"\n".join(
        json.dumps(event).encode() for event in events
    )


@pytest.mark.parametrize("fault", [None, "sdk", "missing_log", "bad_utf8", "bad_json"])
def test_auth_summary_and_receipt(auth_args, monkeypatch, capsys, fault):
    def capture(command, cwd, destination, *, env):
        if destination.name == "identity":
            destination.write_text(
                ("a" if cwd == auth_args.parent.resolve() else "b") * 40
            )
        elif destination.name == "sdk":
            destination.write_text(
                "[]" if fault == "sdk" else '{"frameworkVersion":"3.47.8"}'
            )
        elif destination.name == "machine" and fault != "missing_log":
            raw = machine_log()
            if fault == "bad_utf8":
                raw = raw.replace(b"private", b"\xff")
            if fault == "bad_json":
                raw = b"{\n" + raw
            destination.write_bytes(raw)
        return 0

    monkeypatch.setattr(auth, "capture", capture)
    assert auth.main() == int(fault is not None)
    data = summary(capsys, "auth-storage-verify", fault is None)
    receipt = json.loads(auth_args.read_text())
    assert receipt["status"] == ("failed" if fault else "passed")
    assert data["counts"] == receipt.get("counts", {})
    assert "source" not in data and "paths" not in data
    if fault:
        assert data["findings"] == [receipt["stage"] + "_failed"]
    else:
        assert data["counts"]["passed"] == len(auth.REQUIRED_CASES)
    assert not list(auth_args.parent.glob("auth-raw-*"))
