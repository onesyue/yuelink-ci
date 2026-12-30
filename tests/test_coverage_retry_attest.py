"""Offline regression checks for GitHub reads, coverage joins and receipt handling."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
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
    with patch.object(sys, "path", [str(SCRIPTS), *sys.path]), patch.dict(sys.modules, {name: module}):
        spec.loader.exec_module(module)
    return module


def manifest(index: int) -> dict[str, Any]:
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


class _BinaryTextStream:
    def __init__(self) -> None:
        self.buffer = io.BytesIO()

    def write(self, text: str) -> int:
        data = text.encode("utf-8")
        self.buffer.write(data)
        return len(text)

    def flush(self) -> None:
        pass


@contextlib.contextmanager
def _capture_binary_stdio():
    out = _BinaryTextStream()
    err = _BinaryTextStream()
    with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
        yield out.buffer, err.buffer


class GhReadRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)
        self.reads = load("gh-read-retry")
        temp_patch = patch.object(self.reads.tempfile, "tempdir", str(self.tmp_path))
        temp_patch.start()
        self.addCleanup(temp_patch.stop)
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        self.reads.time = SimpleNamespace(
            monotonic=lambda: elapsed,
            time=lambda: NOW.timestamp() + elapsed,
            sleep=Mock(side_effect=advance),
        )
        self.reads.execute = Mock()

    def test_transport_backoff_discards_partial_output(self) -> None:
        self.reads.execute.side_effect = [(1, b"partial", EOF_ERROR)] * 2 + [(0, b"body", b"")]
        with _capture_binary_stdio() as (out, _err):
            self.assertEqual(self.reads.run(API), 0)
        self.assertEqual([call.args[0] for call in self.reads.time.sleep.call_args_list], [1, 2])
        self.assertEqual(out.getvalue(), b"body")

    def test_api_headers_are_private_and_wait_respects_backoff(self) -> None:
        for value, wait in (
            ("7", 7),
            ("0", 1),
            ("Sat, 31 Jan 2026 00:00:09 GMT", 9),
            ("Fri, 30 Jan 2026 12:00:00 GMT", 1),
        ):
            with self.subTest(value=value):
                self.setUp()
                failed = f"HTTP/2.0 429 Too Many Requests\nrEtRy-AfTeR: {value}\r\n\r\npartial".encode()
                body = b"\x00binary\r\n\r\n"
                self.reads.execute.side_effect = [
                    (1, failed, b"gh: rate limit exceeded (HTTP 429)\n"),
                    (0, b"HTTP/1.1 200 OK\nX-Private: hidden\n\r\n" + body, b""),
                ]
                with _capture_binary_stdio() as (out, err):
                    self.assertEqual(self.reads.run(API), 0)
                self.assertTrue(
                    all(call.args[0] == API + ["--include"] for call in self.reads.execute.call_args_list)
                )
                self.reads.time.sleep.assert_called_once_with(wait)
                self.assertEqual(out.getvalue(), body)
                self.assertNotIn(b"hidden", err.getvalue())

    def test_wait_consumes_deadline_and_clips_next_attempt(self) -> None:
        self.reads.TOTAL_SECONDS = 12
        self.reads.execute.return_value = (1, b"HTTP/2 503\nRetry-After: 7\n\n", b"HTTP 503")
        with _capture_binary_stdio():
            self.assertEqual(self.reads.run(API), self.reads.TIMEOUT_EXIT_CODE)
        self.assertEqual([call.args[1] for call in self.reads.execute.call_args_list], [12, 5])
        self.reads.time.sleep.assert_called_once_with(7)

    def test_oversized_wait_never_sleeps_or_replays(self) -> None:
        self.reads.execute.return_value = (1, b"HTTP/2 429\nRetry-After: " + b"9" * 5000 + b"\n\n", b"")
        with _capture_binary_stdio():
            self.assertEqual(self.reads.run(API), self.reads.TIMEOUT_EXIT_CODE)
        self.reads.time.sleep.assert_not_called()
        self.reads.execute.assert_called_once()

    def test_http_retry_stops_at_attempt_cap_and_ignores_body_headers(self) -> None:
        self.reads.execute.return_value = (1, b"HTTP/2 503\nRetry-After: 1\n\npartial", b"HTTP 503")
        with _capture_binary_stdio() as (out, _err):
            self.assertEqual(self.reads.run(API + ["--jq", ".id"]), 1)
        self.assertEqual([call.args[0] for call in self.reads.time.sleep.call_args_list], [1, 2])
        self.assertEqual(self.reads.execute.call_count, self.reads.ATTEMPTS)
        self.assertEqual(out.getvalue(), b"")
        self.reads.execute.reset_mock()
        self.reads.execute.return_value = (1, b"HTTP/2 503\n\nRetry-After: 1\n", b"HTTP 503")
        with _capture_binary_stdio():
            self.assertEqual(self.reads.run(API), 1)
        self.reads.execute.assert_called_once()

    def test_http_metadata_cannot_authorize_a_verifier_retry(self) -> None:
        digest = "a" * 40
        argv = [
            "gh",
            "attestation",
            "verify",
            "sample",
            "--repo",
            self.reads.REPOSITORY,
            "--signer-workflow",
            self.reads.REPOSITORY + "/.github/workflows/source-attestation.yml",
            "--source-ref",
            "refs/heads/master",
            "--source-digest",
            digest,
            "--signer-digest",
            digest,
            "--deny-self-hosted-runners",
        ]
        self.reads.execute.return_value = (1, b"HTTP/2 503\nRetry-After: 1\n\n", b"HTTP 503")
        with _capture_binary_stdio():
            self.assertEqual(self.reads.run(argv), 1)
        self.reads.execute.assert_called_once_with(argv, self.reads.ATTEMPT_SECONDS)
        self.reads.time.sleep.assert_not_called()

    def test_untrusted_or_terminal_failure_never_replays(self) -> None:
        for status, header, error, code in (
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
        ):
            with self.subTest(status=status, header=header, code=code):
                self.setUp()
                self.reads.execute.return_value = (
                    code,
                    f"HTTP/2 {status}\nRetry-After: {header}\n\n".encode(),
                    error,
                )
                with _capture_binary_stdio():
                    self.assertEqual(self.reads.run(API), code if code > 0 else 1)
                self.reads.execute.assert_called_once()
                self.reads.time.sleep.assert_not_called()

    def test_transport_exhaustion_and_refused_write(self) -> None:
        self.reads.execute.return_value = (1, b"partial", EOF_ERROR)
        with _capture_binary_stdio() as (out, _err):
            self.assertEqual(self.reads.run(API), 1)
        self.assertEqual(self.reads.execute.call_count, self.reads.ATTEMPTS)
        self.assertFalse(out.getvalue())
        with self.assertRaises(ValueError):
            self.reads.run(API + ["--method", "POST"])
        self.assertEqual(self.reads.execute.call_count, self.reads.ATTEMPTS)


class CoverageJoinAndAttestTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def _make_join(self):
        sub = tempfile.TemporaryDirectory()
        self.addCleanup(sub.cleanup)
        work = Path(sub.name)
        prev_cwd = os.getcwd()
        os.chdir(work)
        self.addCleanup(os.chdir, prev_cwd)
        stitch = load("stitch-coverage-shards")
        runner = stitch.load_runner(SCRIPTS)
        runner.partition = lambda root: GROUPS
        runner.execution_plan = lambda root, inventory: (None, GROUPS, None, None)
        runner.MINIMUM_TESTS = 5
        stitch.load_runner = lambda here: runner
        root = work / "input"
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
        return stitch, paths, work / "coverage"

    def test_bad_manifests_fail_explicitly(self) -> None:
        for changes in (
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
        ):
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                load("stitch-coverage-shards").planned_observation([manifest(0), manifest(1) | changes], GROUPS)

    def test_duplicate_or_misassigned_shard_cannot_hide_behind_correct_union(self) -> None:
        stitch = load("stitch-coverage-shards")
        with self.assertRaisesRegex(SystemExit, "重复"):
            stitch.planned_observation([manifest(0), manifest(0)], GROUPS)
        with self.assertRaises(SystemExit):
            stitch.planned_observation([manifest(0) | {"shard": 1}, manifest(1) | {"shard": 0}], GROUPS)
        with self.assertRaisesRegex(SystemExit, "missing a shard"):
            stitch.planned_observation([manifest(0) | {"count": 10**18}], GROUPS)

    def test_merge_order_and_summary_ignore_directory_names(self) -> None:
        stitch, paths, output = self._make_join()
        stitch.main()
        command = stitch.subprocess.run.call_args.args[0]
        self.assertEqual(
            command[1:-2],
            [arg for path in paths for arg in ("--add-tracefile", str(path / "lcov.info"))],
        )
        summary = (output / "shard-summary.json").read_bytes()
        self.assertEqual(
            json.loads(summary),
            {
                "shards": [0, 1],
                "observed": 5,
                "groups": 2,
                "files": 2,
                "lines": 3,
                "hit": 2,
            },
        )
        paths[0].rename(paths[0].with_name("0"))
        stitch.main()
        self.assertEqual((output / "shard-summary.json").read_bytes(), summary)
        self.assertEqual((output / "lcov.info").read_text(), MERGED_TRACE)

    def test_source_only_shard_may_have_empty_trace_but_corpus_cannot(self) -> None:
        stitch, paths, _ = self._make_join()
        (paths[0] / "lcov.info").write_text("")
        stitch.main()
        self.assertEqual(stitch.subprocess.run.call_args.args[0].count("--add-tracefile"), 1)
        (paths[1] / "lcov.info").write_text("")
        with self.assertRaises(SystemExit):
            stitch.main()
        stitch.subprocess.run.assert_called_once()

    def test_malformed_trace_never_reaches_merge(self) -> None:
        for bad in (
            b"garbage",
            b"\xff",
            b"SF:lib/a.dart\nDA:1,1\n",
            b"DA:1,1\nend_of_record\n",
            b"SF:lib/a.dart\nDA:1,-1\nend_of_record\n",
            b"SF:lib/a.dart\nDA:x,1\nend_of_record\n",
            b"SF:lib/../a.dart\nDA:1,1\nend_of_record\n",
            b"SF:lib/a.dart\nend_of_record\n",
        ):
            with self.subTest(bad=bad):
                stitch, paths, _ = self._make_join()
                (paths[0] / "lcov.info").write_bytes(bad)
                with self.assertRaises(SystemExit):
                    stitch.main()
                stitch.subprocess.run.assert_not_called()

    def test_incomplete_input_never_reaches_merge(self) -> None:
        for fault in ("missing", "orphan", "bad-json", "duplicate-key", "below-floor"):
            with self.subTest(fault=fault):
                stitch, paths, _ = self._make_join()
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
                with self.assertRaises(SystemExit):
                    stitch.main()
                stitch.subprocess.run.assert_not_called()

    def test_malformed_or_incomplete_merge_result_is_not_published(self) -> None:
        for result in ("invalid", TRACE, MERGED_TRACE.replace("DA:2,1", "DA:2,0")):
            with self.subTest(result=result[:20]):
                stitch, _, output = self._make_join()
                stitch.subprocess.run.side_effect = lambda command, r=result, **kw: Path(command[-1]).write_text(r)
                with self.assertRaises(SystemExit):
                    stitch.main()
                self.assertFalse((output / "lcov.info").exists())
                self.assertFalse((output / "shard-summary.json").exists())

    def test_merge_failure_does_not_publish_partial_output(self) -> None:
        stitch, _, output = self._make_join()
        stitch.subprocess.run.side_effect = subprocess.CalledProcessError(1, "lcov")
        with self.assertRaisesRegex(SystemExit, "合并覆盖率文件失败"):
            stitch.main()
        self.assertFalse((output / "lcov.info").exists())
        self.assertFalse((output / "shard-summary.json").exists())

    def test_ambiguous_live_receipt_across_pages_fails_without_output(self) -> None:
        for idx, expired in enumerate((None, 0, "false", False)):
            with self.subTest(expired=expired):
                selector = load("select-source-reuse-artifact")
                flutter = {"id": 1, "name": "source-reuse-flutter-9-1", "expired": False}
                service = {"id": 2, "name": "source-reuse-service-9-1", "expired": False}
                pages = self.tmp_path / f"pages-{idx}"
                pages.write_text(
                    json.dumps(
                        [
                            {"total_count": 3, "artifacts": [flutter, service]},
                            {
                                "total_count": 3,
                                "artifacts": [flutter | {"id": 3, "expired": expired}],
                            },
                        ]
                    )
                )
                output = self.tmp_path / f"out-{idx}"
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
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
                        ),
                        1,
                    )
                self.assertFalse(output.exists())

    def test_shifted_page_cannot_mask_a_missing_artifact(self) -> None:
        selector = load("select-source-reuse-artifact")
        with self.assertRaises(selector.SelectionError):
            selector.flatten_pages([{"total_count": 2, "artifacts": [{"id": 7}]}] * 2)
        with self.assertRaises(selector.SelectionError):
            selector.flatten_pages([{"total_count": True, "artifacts": [{"id": 1}]}])

    def test_artifact_read_failure_is_controlled(self) -> None:
        for idx, failure in enumerate((subprocess.TimeoutExpired("gh", 1), UnicodeError())):
            with self.subTest(failure=type(failure).__name__):
                selector = load("select-source-reuse-artifact")
                selector.fetch_pages = Mock(side_effect=failure)
                output = self.tmp_path / f"read-out-{idx}"
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(
                        selector.main(
                            ["--run-id", "9", "--current-attempt", "1", "--github-output", str(output)]
                        ),
                        1,
                    )
                self.assertIn("::error::", err.getvalue())
                self.assertFalse(output.exists())

    def test_retention_cutoff_is_inclusive_in_utc(self) -> None:
        retention = load("actions-retention")
        for seconds, keep in ((-1, False), (0, True), (1, True)):
            with self.subTest(seconds=seconds):
                def at_cutoff(days, s=seconds):
                    instant = NOW - timedelta(days=days) + timedelta(seconds=s)
                    return instant.astimezone(timezone(timedelta(hours=8))).isoformat()

                run = {"status": "completed", "created_at": at_cutoff(retention.RUN_RETENTION_DAYS)}
                cache = {"last_accessed_at": at_cutoff(retention.CACHE_RETENTION_DAYS)}
                self.assertIs(bool(retention.run_keep_reason(run, NOW, retention.Keep())), keep)
                self.assertIs(bool(retention.artifact_keep_reason(run, NOW, retention.Keep(), set())), keep)
                self.assertIs(bool(retention.cache_keep_reason(cache, NOW)), keep)

    def test_invalid_newer_timestamp_protects_old_record(self) -> None:
        retention = load("actions-retention")
        item = {"status": "completed", "created_at": "2025-01-01T00:00:00Z", "updated_at": "invalid"}
        self.assertEqual(retention.run_keep_reason(item, NOW, retention.Keep()), "no-timestamp")
        self.assertEqual(retention.artifact_keep_reason(item, NOW, retention.Keep(), set()), "no-timestamp")

    def test_malformed_retention_listing_stops_before_deletion(self) -> None:
        for body in (b"{", b"{}", b"null", b'{"workflow_runs":[null]}'):
            with self.subTest(body=body):
                retention = load("actions-retention")
                transport = Mock(return_value=(200, {}, body))
                env = {"GITHUB_REPOSITORY": "sample/project", "GITHUB_TOKEN": "synthetic"}
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(
                        retention.main([], env=env, transport=transport, sleep=lambda _: None, now=NOW),
                        1,
                    )
                transport.assert_called_once()
                self.assertEqual(transport.call_args.args[0], "GET")

    def test_retention_exit_codes_with_no_live_api_or_sleep(self) -> None:
        retention = load("actions-retention")
        retention.__doc__ = None  # Python -OO removes module docstrings.
        sleep = Mock()
        transport = Mock()
        env = {"GITHUB_REPOSITORY": "sample/project", "GITHUB_TOKEN": "synthetic"}
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(retention.main([], env={}, transport=transport, sleep=sleep, now=NOW), 2)
            transport.assert_not_called()
            transport.return_value = (429, {"Retry-After": str(retention.WAIT_CEILING_SECONDS + 1)}, b"{}")
            self.assertEqual(retention.main([], env=env, transport=transport, sleep=sleep, now=NOW), 3)
            sleep.assert_called_once_with(retention.READ_PAUSE)
            transport.return_value = (200, {}, b'{"workflow_runs":[],"artifacts":[],"actions_caches":[]}')
            self.assertEqual(retention.main([], env=env, transport=transport, sleep=sleep, now=NOW), 0)


if __name__ == "__main__":
    unittest.main()
