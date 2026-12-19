"""Offline CLI checks for cache, Ubuntu mirror and source attestation diagnostics."""

import importlib
import json
import subprocess
from unittest.mock import Mock

import pytest
import release_cache_plan as cache
import source_attestation_dispatch as attest

mirror = importlib.import_module("select-ubuntu-https-mirror")
SOURCE = "a" * 40
BUILDER = "b" * 40
COMMITS = ["--source-sha", SOURCE, "--builder-sha", BUILDER]
PRIVATE = "private-test-value"
AZURE = "https://azure.archive.ubuntu.com/ubuntu"
ARCHIVE = "https://archive.ubuntu.com/ubuntu"


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    run = Mock(side_effect=AssertionError("禁止调用外部命令"))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GH_TOKEN", PRIVATE)
    monkeypatch.setattr(mirror, "MIRROR_LIST_PATH", tmp_path / "mirrors")
    yield run
    assert not (tmp_path / "output").exists()


def diagnostic(capsys):
    out, err = capsys.readouterr()
    assert not err
    assert PRIVATE not in out
    return json.loads(out)


def test_cache_plan_uses_native_matrix(capsys):
    assert (
        cache.main(["--json", "plan", "--source-sha", SOURCE, "--platform", "linux"])
        == 0
    )
    plan = diagnostic(capsys)
    assert plan["source_sha"] == SOURCE
    assert plan["matrix"] == [{"platform": "linux", "os": "ubuntu-24.04"}]
    assert set(plan["toolchain"]) == {"go_version", "flutter_version", "xcode", "ndk"}


def test_cache_keys_match_workflow_outputs(monkeypatch, tmp_path, capsys):
    for key, value in {
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
        "RUNNER_TEMP": PRIVATE,
        "CORE_SHA": SOURCE,
        "CORE_INPUTS_SHA": BUILDER,
        "CORE_ARCH_SCOPE": "all",
        "GITHUB_SHA": BUILDER,
        "LINUX_MEDIA_INPUTS_SHA": SOURCE,
    }.items():
        monkeypatch.setenv(key, value)
    args = ["keys", "--platform", "linux", "--workspace", str(tmp_path)]
    assert cache.main([*args, "--json"]) == 0
    plan = diagnostic(capsys)
    assert set(plan["keys"]) == {"gocore", "gomod", "gocache", "pub", "linux_media"}
    assert set(plan["restore_keys"]) == {"gomod", "gocache"}
    monkeypatch.delenv("GITHUB_OUTPUT")
    assert cache.main(args) == 0
    wire = capsys.readouterr().out
    for name, key in plan["keys"].items():
        assert f"{name}_key<<EOF_" in wire and f"\n{key}\n" in wire
    for values in plan["restore_keys"].values():
        assert "\n".join(values) in wire
    with monkeypatch.context() as context:
        context.setenv("RUNNER_ARCH", PRIVATE)
        assert cache.main([*args, "--json"]) == 1
        assert diagnostic(capsys)["error"]
    unsafe = {"pub": {"key": "public", "restore-keys": f"https://user:{PRIVATE}@host/"}}
    monkeypatch.setattr(cache, "cache_plan", lambda *args: unsafe)
    assert cache.main([*args, "--json"]) == 1
    assert diagnostic(capsys)["error"]


def test_bad_pin_is_not_printed(monkeypatch, capsys):
    monkeypatch.setattr(cache, "toolchain", lambda text: {"go_version": PRIVATE})
    assert cache.main(["plan", "--source-sha", SOURCE, "--json"]) == 1
    assert diagnostic(capsys)["error"]


@pytest.mark.parametrize("script", [cache, attest])
def test_bad_arguments_do_not_echo_input(script, capsys):
    with pytest.raises(SystemExit) as exc:
        script.main([PRIVATE, "--json"])
    assert exc.value.code == 2
    assert diagnostic(capsys)["error"]


def test_bad_title_is_not_printed(capsys):
    assert cache.main(["plan", "--json", "--title", PRIVATE]) == 1
    assert diagnostic(capsys)["error"]


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b" \n# comment only\n",
        b"\xff\n",
        b"\x00http://archive.ubuntu.com/ubuntu\n",
        b"http://-bad.archive.ubuntu.com/ubuntu\nhttp://a..archive.ubuntu.com/ubuntu\n",
        b"http://archive.ubuntu.com/ubuntu/extra\nhttps://archive.ubuntu.com/ubuntu//\n",
        b"https://archive.ubuntu.com/ubuntu/?token=private-test-value\n",
        b"http://user:private-test-value@archive.ubuntu.com/ubuntu\n",
        b"ftp://archive.ubuntu.com/ubuntu\nhttps://archive.ubuntu.com:bad/ubuntu\n",
    ],
)
def test_invalid_lists_never_probe_or_write(data, capsys, offline):
    path = mirror.MIRROR_LIST_PATH
    path.write_bytes(data)
    assert mirror.configure(path) is None
    assert mirror.rotate(path) is False
    for flags in ([], ["--rotate"]):
        assert mirror.main(["--json", *flags]) == 0
        result = diagnostic(capsys)
        assert not result["matched"] and result["selected"] is None
        assert result["ranking"] == []
    offline.assert_not_called()
    assert path.read_bytes() == data


@pytest.mark.parametrize(
    ("codes", "selected", "reachable"),
    [
        ([0], AZURE, [True, None]),
        ([1, 0], ARCHIVE, [False, True]),
        ([1, 1], None, [False, False]),
    ],
)
def test_mirror_ranking_is_bounded_and_read_only(
    codes, selected, reachable, offline, capsys
):
    data = f"http://security.ubuntu.com/ubuntu priority:2\nhttps://{PRIVATE}@example.org/\n"
    mirror.MIRROR_LIST_PATH.write_text(data)
    offline.side_effect = [subprocess.CompletedProcess([], code) for code in codes]
    assert mirror.main(["--json"]) == 0
    plan = diagnostic(capsys)
    assert plan["selected"] == selected
    assert [row["url"] for row in plan["ranking"]] == [AZURE, ARCHIVE]
    assert [row["reachable"] for row in plan["ranking"]] == reachable
    assert [call.args[0][-1] for call in offline.call_args_list] == [
        base + "/dists/noble/InRelease" for base in [AZURE, ARCHIVE][: len(codes)]
    ]
    assert mirror.MIRROR_LIST_PATH.read_text() == data


def test_rotate_ignores_commented_and_malformed_current_host(offline, capsys):
    path = mirror.MIRROR_LIST_PATH
    prefix = f"# {AZURE}\r\n{AZURE}/?token={PRIVATE}\r\n"
    path.write_bytes(f"{prefix}  {ARCHIVE}/ priority:1\r\n".encode())
    offline.side_effect = [subprocess.CompletedProcess([], 0)] * 3
    assert mirror.main(["--rotate", "--json"]) == 0
    plan = diagnostic(capsys)
    assert plan["current"] == "archive.ubuntu.com" and plan["selected"] == AZURE
    assert offline.call_count == 1
    assert mirror.rotate(path)
    assert (
        offline.call_args.kwargs["input"]
        == f"{prefix}  {AZURE}/ priority:1\r\n".encode()
    )


@pytest.mark.parametrize(
    ("command", "verified", "active", "action", "code"),
    [
        ("ensure", "31", True, "reuse", 0),
        ("ensure", "", True, "join", 0),
        ("ensure", "", False, "dispatch", 0),
        ("find-green", "", False, "none", 1),
        ("find-green", "31", False, "reuse", 0),
        ("check-existing", "31", False, "reuse", 0),
        ("check-existing", "", False, "none", 0),
    ],
)
def test_attestation_decisions_are_read_only(
    command,
    verified,
    active,
    action,
    code,
    monkeypatch,
    capsys,
    offline,
):
    runs = [{"id": 32, "status": "queued", "other": PRIVATE}] if active else []
    runs.append({"id": 31, "status": "completed", "conclusion": "success"})
    monkeypatch.setattr(attest, "active_workflow_id", lambda: "1")
    lookup = Mock(return_value=runs)
    monkeypatch.setattr(attest, "list_matching_runs", lookup)
    monkeypatch.setattr(
        attest, "verify_candidate_green_run", Mock(return_value=bool(verified))
    )
    extra = (
        ["--exclude-run-id", "10"]
        if command == "check-existing"
        else ["--tag", "v1.2.3"]
    )
    assert attest.main([command, *COMMITS, *extra, "--json"]) == code
    plan = diagnostic(capsys)
    assert plan["dry_run"] and plan["action"] == action
    assert plan["run_id"] == (verified or ("32" if active else None))
    assert plan["source_sha"] == SOURCE and plan["builder_sha"] == BUILDER
    if command == "check-existing":
        assert lookup.call_args.kwargs["exclude_run_id"] == "10"
    offline.assert_not_called()


@pytest.mark.parametrize("response", ["[]", "null", PRIVATE])
def test_bad_workflow_metadata_is_sanitized(response, monkeypatch, capsys):
    monkeypatch.setattr(attest, "_gh_read", lambda *args: response)
    assert attest.main(["--json", "ensure", *COMMITS]) == 1
    assert diagnostic(capsys)["error"]


def test_invalid_runs_never_reach_dispatch(monkeypatch, capsys, offline):
    monkeypatch.setattr(attest, "active_workflow_id", lambda: "1")
    monkeypatch.setattr(attest, "_gh_read", lambda *args: "null")
    assert attest.main(["ensure", "--json", *COMMITS]) == 1
    assert diagnostic(capsys)["error"]
    monkeypatch.setattr(
        attest, "list_matching_runs", lambda *args: [{"status": [PRIVATE]}]
    )
    assert attest.main(["ensure", "--json", *COMMITS]) == 1
    assert diagnostic(capsys)["error"]
    offline.assert_not_called()


@pytest.mark.parametrize(
    ("command", "code"), [("ensure", 2), ("find-green", 2), ("check-existing", 0)]
)
def test_invalid_commits_keep_command_exit_codes(command, code, capsys, offline):
    assert (
        attest.main(
            [command, "--json", "--source-sha", PRIVATE, "--builder-sha", BUILDER]
        )
        == code
    )
    assert diagnostic(capsys)["error"]
    offline.assert_not_called()


def test_attestation_errors_keep_codes_without_secrets(monkeypatch, capsys):
    assert attest.main(["ensure", "--json", *COMMITS, "--tag", PRIVATE]) == 2
    assert diagnostic(capsys)["error"]
    failure = attest.AttestationDispatchError(PRIVATE)
    monkeypatch.setattr(attest, "_gh_read", Mock(side_effect=failure))
    assert attest.main(["ensure", "--json", *COMMITS]) == 1
    assert diagnostic(capsys)["error"]
