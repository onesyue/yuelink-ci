"""Offline regression checks for GitHub reads, coverage joins and receipt handling."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

SCRIPTS = Path(__file__).resolve().parent
API = ["gh", "api", "repos/onesyue/yuelink-ci/actions/runs"]
EOF_ERROR = b'Get "https://api.example/read": EOF\n'
TRACE = "TN:\nSF:lib/a.dart\nDA:1,1\nDA:2,0\nend_of_record\n"
OTHER_TRACE = "TN:\nSF:lib/a.dart\nDA:2,1\nDA:3,0\nend_of_record\n"
MERGED_TRACE = "TN:\nSF:lib/a.dart\nDA:1,1\nDA:2,1\nDA:3,0\nend_of_record\n"
NOW = datetime(2026, 1, 31, tzinfo=timezone.utc)


def load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # The retention script imports constants via sys.path.
    with patch.object(sys, "path", sys.path.copy()), patch.dict(sys.modules, {name: module}):
        spec.loader.exec_module(module)
    return module


@pytest.fixture
def reads(monkeypatch, tmp_path):
    helper = load("gh-read-retry")
    monkeypatch.setattr(helper.tempfile, "tempdir", str(tmp_path))
    elapsed = 0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    helper.time = SimpleNamespace(
        monotonic=lambda: elapsed,
        time=lambda: NOW.timestamp() + elapsed,
        sleep=Mock(side_effect=advance),
    )
    helper.execute = Mock()
    return helper


def test_transport_backoff_discards_partial_output(reads, capsysbinary):
    reads.execute.side_effect = [(1, b"partial", EOF_ERROR)] * 2 + [(0, b"body", b"")]
    assert reads.run(API) == 0
    assert [call.args[0] for call in reads.time.sleep.call_args_list] == [1, 2]
    assert capsysbinary.readouterr().out == b"body"


@pytest.mark.parametrize(
    ("value", "wait"),
    [("7", 7), ("0", 1), ("Sat, 31 Jan 2026 00:00:09 GMT", 9), ("Fri, 30 Jan 2026 12:00:00 GMT", 1)],
)
def test_api_headers_are_private_and_wait_respects_backoff(reads, capsysbinary, value, wait):
    failed = f"HTTP/2.0 429 Too Many Requests\nrEtRy-AfTeR: {value}\r\n\r\npartial".encode()
    body = b"\x00binary\r\n\r\n"
    reads.execute.side_effect = [
        (1, failed, b"gh: rate limit exceeded (HTTP 429)\n"),
        (0, b"HTTP/1.1 200 OK\nX-Private: hidden\n\r\n" + body, b""),
    ]
    assert reads.run(API) == 0
    assert all(call.args[0] == API + ["--include"] for call in reads.execute.call_args_list)
    reads.time.sleep.assert_called_once_with(wait)
    captured = capsysbinary.readouterr()
    assert captured.out == body
    assert b"hidden" not in captured.err


def test_wait_consumes_deadline_and_clips_next_attempt(reads):
    reads.TOTAL_SECONDS = 12
    reads.execute.return_value = (1, b"HTTP/2 503\nRetry-After: 7\n\n", b"HTTP 503")
    assert reads.run(API) == reads.TIMEOUT_EXIT_CODE
    assert [call.args[1] for call in reads.execute.call_args_list] == [12, 5]
    reads.time.sleep.assert_called_once_with(7)


def test_oversized_wait_never_sleeps_or_replays(reads):
    reads.execute.return_value = (1, b"HTTP/2 429\nRetry-After: " + b"9" * 5000 + b"\n\n", b"")
    assert reads.run(API) == reads.TIMEOUT_EXIT_CODE
    reads.time.sleep.assert_not_called()
    reads.execute.assert_called_once()


def test_http_retry_stops_at_attempt_cap_and_ignores_body_headers(reads, capsysbinary):
    reads.execute.return_value = (1, b"HTTP/2 503\nRetry-After: 1\n\npartial", b"HTTP 503")
    assert reads.run(API + ["--jq", ".id"]) == 1
    assert [call.args[0] for call in reads.time.sleep.call_args_list] == [1, 2]
    assert reads.execute.call_count == reads.ATTEMPTS
    assert capsysbinary.readouterr().out == b""
    reads.execute.reset_mock()
    reads.execute.return_value = (1, b"HTTP/2 503\n\nRetry-After: 1\n", b"HTTP 503")
    assert reads.run(API) == 1
    reads.execute.assert_called_once()


def test_http_metadata_cannot_authorize_a_verifier_retry(reads):
    digest = "a" * 40
    argv = [
        "gh",
        "attestation",
        "verify",
        "sample",
        "--repo",
        reads.REPOSITORY,
        "--signer-workflow",
        reads.REPOSITORY + "/.github/workflows/source-attestation.yml",
        "--source-ref",
        "refs/heads/master",
        "--source-digest",
        digest,
        "--signer-digest",
        digest,
        "--deny-self-hosted-runners",
    ]
    reads.execute.return_value = (1, b"HTTP/2 503\nRetry-After: 1\n\n", b"HTTP 503")
    assert reads.run(argv) == 1
    reads.execute.assert_called_once_with(argv, reads.ATTEMPT_SECONDS)
    reads.time.sleep.assert_not_called()


@pytest.mark.parametrize(
    ("status", "header", "error", "code"),
    [
        (401, "1", b"HTTP 401", 1),
        (403, "1", b"HTTP 403", 1),
        (404, "1", b"HTTP 404", 1),
        (503, "-2", b"HTTP 503", 1),
        (503, "2\nRetry-After: 3", b"HTTP 503", 1),
        (503, "invalid", b"HTTP 503", 1),
        (503, "1", b"signature mismatch\nHTTP 503", 1),
        (503, "1", b"gh: signature mismatch (HTTP 503)", 1),
        (503, "1", b"gh: HTTP 403 forbidden (HTTP 503)", 1),
        (429, "1", b"HTTP 429", 125),
        (429, "1", b"HTTP 429", 124),
        (429, "1", b"HTTP 429", -9),
    ],
)
def test_untrusted_or_terminal_failure_never_replays(reads, status, header, error, code):
    reads.execute.return_value = (code, f"HTTP/2 {status}\nRetry-After: {header}\n\n".encode(), error)
    assert reads.run(API) == (code if code > 0 else 1)
    reads.execute.assert_called_once()
    reads.time.sleep.assert_not_called()


def test_transport_exhaustion_and_refused_write(reads, capsysbinary):
    reads.execute.return_value = (1, b"partial", EOF_ERROR)
    assert reads.run(API) == 1
    assert reads.execute.call_count == reads.ATTEMPTS
    assert not capsysbinary.readouterr().out
    with pytest.raises(ValueError):
        reads.run(API + ["--method", "POST"])
    assert reads.execute.call_count == reads.ATTEMPTS


def manifest(index):
    return {
        "schema": 1,
        "count": 2,
        "shard": index,
        "indexes": [index],
        "files": [f"test/{index}.dart"],
        "observed": index + 2,
        "source_sha": "a" * 40,
    }


GROUPS = [manifest(i)["files"] for i in range(2)]


@pytest.mark.parametrize(
    "changes",
    [
        {"shard": True},
        {"shard": []},
        {"shard": 2},
        {"count": {}},
        {"count": 2.0},
        {"observed": False},
        {"observed": 0},
        {"observed": -1},
        {"files": []},
        {"files": [None]},
        {"indexes": [True]},
        {"indexes": [[]]},
        {"indexes": []},
        {"schema": True},
        {"source_sha": "b" * 40},
    ],
)
def test_bad_manifests_fail_explicitly(changes):
    with pytest.raises(SystemExit):
        load("stitch-coverage-shards").planned_observation([manifest(0), manifest(1) | changes], GROUPS)


def test_duplicate_or_misassigned_shard_cannot_hide_behind_correct_union():
    stitch = load("stitch-coverage-shards")
    with pytest.raises(SystemExit, match="重复"):
        stitch.planned_observation([manifest(0), manifest(0)], GROUPS)
    with pytest.raises(SystemExit):
        stitch.planned_observation([manifest(0) | {"shard": 1}, manifest(1) | {"shard": 0}], GROUPS)
    with pytest.raises(SystemExit, match="missing a shard"):
        stitch.planned_observation([manifest(0) | {"count": 10**18}], GROUPS)


@pytest.fixture
def join(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stitch = load("stitch-coverage-shards")
    runner = stitch.load_runner(SCRIPTS)
    runner.partition = lambda root: GROUPS
    runner.execution_plan = lambda root, inventory: (None, GROUPS, None, None)
    runner.MINIMUM_TESTS = 5
    stitch.load_runner = lambda here: runner
    root = tmp_path / "input"
    paths = [root / "z", root / "a"]
    for index, directory in enumerate(paths):
        directory.mkdir(parents=True)
        (directory / "shard.json").write_text(json.dumps(manifest(index)))
        (directory / "lcov.info").write_text(TRACE if index == 0 else OTHER_TRACE)

    def merge(command, *, check):
        assert command[0] == "lcov" and check
        Path(command[-1]).write_text(
            MERGED_TRACE if command.count("--add-tracefile") == 2 else OTHER_TRACE
        )

    stitch.subprocess = SimpleNamespace(
        run=Mock(side_effect=merge), CalledProcessError=subprocess.CalledProcessError
    )
    stitch.sys = SimpleNamespace(argv=["stitch-coverage-shards.py", str(root)])
    return stitch, paths, tmp_path / "coverage"


def test_merge_order_and_summary_ignore_directory_names(join):
    stitch, paths, output = join
    stitch.main()
    command = stitch.subprocess.run.call_args.args[0]
    assert command[1:-2] == [
        arg for path in paths for arg in ("--add-tracefile", str(path / "lcov.info"))
    ]
    summary = (output / "shard-summary.json").read_bytes()
    assert json.loads(summary) == {
        "shards": [0, 1],
        "observed": 5,
        "groups": 2,
        "files": 2,
        "lines": 3,
        "hit": 2,
    }
    paths[0].rename(paths[0].with_name("0"))
    stitch.main()
    assert (output / "shard-summary.json").read_bytes() == summary
    assert (output / "lcov.info").read_text() == MERGED_TRACE


def test_source_only_shard_may_have_empty_trace_but_corpus_cannot(join):
    stitch, paths, _ = join
    (paths[0] / "lcov.info").write_text("")
    stitch.main()
    assert stitch.subprocess.run.call_args.args[0].count("--add-tracefile") == 1
    (paths[1] / "lcov.info").write_text("")
    with pytest.raises(SystemExit):
        stitch.main()
    stitch.subprocess.run.assert_called_once()


@pytest.mark.parametrize(
    "bad",
    [
        b"garbage",
        b"\xff",
        b"SF:lib/a.dart\nDA:1,1\n",
        b"DA:1,1\nend_of_record\n",
        b"SF:lib/a.dart\nDA:1,-1\nend_of_record\n",
        b"SF:lib/a.dart\nDA:x,1\nend_of_record\n",
        b"SF:lib/../a.dart\nDA:1,1\nend_of_record\n",
        b"SF:lib/a.dart\nend_of_record\n",
    ],
)
def test_malformed_trace_never_reaches_merge(join, bad):
    stitch, paths, _ = join
    (paths[0] / "lcov.info").write_bytes(bad)
    with pytest.raises(SystemExit):
        stitch.main()
    stitch.subprocess.run.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "orphan", "bad-json", "duplicate-key", "below-floor"])
def test_incomplete_input_never_reaches_merge(join, fault):
    stitch, paths, _ = join
    if fault == "missing":
        (paths[0] / "lcov.info").unlink()
    elif fault == "orphan":
        extra = paths[0].with_name("extra")
        extra.mkdir()
        (extra / "lcov.info").write_text(TRACE)
    elif fault == "bad-json":
        (paths[0] / "shard.json").write_text("{")
    elif fault == "duplicate-key":
        (paths[0] / "shard.json").write_text('{"shard":1,' + json.dumps(manifest(0))[1:])
    else:
        (paths[0] / "shard.json").write_text(json.dumps(manifest(0) | {"observed": 1}))
    with pytest.raises(SystemExit):
        stitch.main()
    stitch.subprocess.run.assert_not_called()


@pytest.mark.parametrize("result", ["invalid", TRACE, MERGED_TRACE.replace("DA:2,1", "DA:2,0")])
def test_malformed_or_incomplete_merge_result_is_not_published(join, result):
    stitch, _, output = join
    stitch.subprocess.run.side_effect = lambda command, **kw: Path(command[-1]).write_text(result)
    with pytest.raises(SystemExit):
        stitch.main()
    assert not (output / "lcov.info").exists()
    assert not (output / "shard-summary.json").exists()


def test_merge_failure_does_not_publish_partial_output(join):
    stitch, _, output = join
    stitch.subprocess.run.side_effect = subprocess.CalledProcessError(1, "lcov")
    with pytest.raises(SystemExit, match="合并覆盖率文件失败"):
        stitch.main()
    assert not (output / "lcov.info").exists()
    assert not (output / "shard-summary.json").exists()


@pytest.mark.parametrize("expired", [None, 0, "false", False])
def test_ambiguous_live_receipt_across_pages_fails_without_output(tmp_path, expired):
    selector = load("select-source-reuse-artifact")
    flutter = {"name": "source-reuse-flutter-9-1", "expired": False}
    service = {"name": "source-reuse-service-9-1", "expired": False}
    pages = tmp_path / "pages"
    pages.write_text(
        json.dumps(
            [
                {"total_count": 3, "artifacts": [flutter, service]},
                {"total_count": 3, "artifacts": [flutter | {"expired": expired}]},
            ]
        )
    )
    output = tmp_path / "out"
    assert (
        selector.main(
            [
                "--run-id",
                "9",
                "--current-attempt",
                "1",
                "--pages",
                str(pages),
                "--github-output",
                str(output),
            ]
        )
        == 1
    )
    assert not output.exists()


def test_shifted_page_cannot_mask_a_missing_artifact():
    selector = load("select-source-reuse-artifact")
    with pytest.raises(selector.SelectionError):
        selector.flatten_pages([{"total_count": 2, "artifacts": [{"id": 7}]}] * 2)
    with pytest.raises(selector.SelectionError):
        selector.flatten_pages([{"total_count": True, "artifacts": [{"id": 1}]}])


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("gh", 1), UnicodeError()])
def test_artifact_read_failure_is_controlled(failure, tmp_path, capsys):
    selector = load("select-source-reuse-artifact")
    selector.fetch_pages = Mock(side_effect=failure)
    output = tmp_path / "out"
    assert (
        selector.main(["--run-id", "9", "--current-attempt", "1", "--github-output", str(output)]) == 1
    )
    assert "::error::" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(("seconds", "keep"), [(-1, False), (0, True), (1, True)])
def test_retention_cutoff_is_inclusive_in_utc(seconds, keep):
    retention = load("actions-retention")

    def at_cutoff(days):
        instant = NOW - timedelta(days=days) + timedelta(seconds=seconds)
        return instant.astimezone(timezone(timedelta(hours=8))).isoformat()

    run = {"status": "completed", "created_at": at_cutoff(retention.RUN_RETENTION_DAYS)}
    cache = {"last_accessed_at": at_cutoff(retention.CACHE_RETENTION_DAYS)}
    assert bool(retention.run_keep_reason(run, NOW, retention.Keep())) is keep
    assert bool(retention.artifact_keep_reason(run, NOW, retention.Keep(), set())) is keep
    assert bool(retention.cache_keep_reason(cache, NOW)) is keep


def test_invalid_newer_timestamp_protects_old_record():
    retention = load("actions-retention")
    item = {"status": "completed", "created_at": "2025-01-01T00:00:00Z", "updated_at": "invalid"}
    assert retention.run_keep_reason(item, NOW, retention.Keep()) == "no-timestamp"
    assert retention.artifact_keep_reason(item, NOW, retention.Keep(), set()) == "no-timestamp"


@pytest.mark.parametrize("body", [b"{", b"{}", b"null", b'{"workflow_runs":[null]}'])
def test_malformed_retention_listing_stops_before_deletion(body):
    retention = load("actions-retention")
    transport = Mock(return_value=(200, {}, body))
    env = {"GITHUB_REPOSITORY": "sample/project", "GITHUB_TOKEN": "synthetic"}
    assert retention.main([], env=env, transport=transport, sleep=lambda _: None, now=NOW) == 1
    transport.assert_called_once()
    assert transport.call_args.args[0] == "GET"


def test_retention_exit_codes_with_no_live_api_or_sleep():
    retention = load("actions-retention")
    retention.__doc__ = None  # Python -OO removes module docstrings.
    sleep = Mock()
    transport = Mock()
    env = {"GITHUB_REPOSITORY": "sample/project", "GITHUB_TOKEN": "synthetic"}
    assert retention.main([], env={}, transport=transport, sleep=sleep, now=NOW) == 2
    transport.assert_not_called()
    transport.return_value = (429, {"Retry-After": str(retention.WAIT_CEILING_SECONDS + 1)}, b"{}")
    assert retention.main([], env=env, transport=transport, sleep=sleep, now=NOW) == 3
    sleep.assert_called_once_with(retention.READ_PAUSE)
    transport.return_value = (200, {}, b'{"workflow_runs":[],"artifacts":[],"actions_caches":[]}')
    assert retention.main([], env=env, transport=transport, sleep=sleep, now=NOW) == 0
