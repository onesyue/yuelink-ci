"""Offline contracts for the read wrapper's classification, schedule and output."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, call, patch

SPEC = importlib.util.spec_from_file_location(
    "gh_read_retry", Path(__file__).resolve().parents[1] / "scripts/gh-read-retry.py"
)
assert SPEC and SPEC.loader
reads = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reads)

API = ["gh", "api", "repos/onesyue/yuelink-ci/actions/runs"]
FETCH = ["git", "fetch", "--prune", "--no-tags", "origin", "master"]
EOF = b'Get "https://api.example/read": EOF\n'
SUCCESS = (0, b"HTTP/2 200\nX-Private: secret\n\nsecret", b"secret")


class GitHubReadTests(unittest.TestCase):
    def setUp(self):
        self.elapsed = 0
        self.clock = Mock()
        self.clock.monotonic.side_effect = lambda: self.elapsed
        self.clock.time.return_value = 1769817600  # 2026-01-31 UTC
        self.clock.sleep.side_effect = self.advance
        self.execute = Mock()
        self.enterContext(patch.object(reads, "time", self.clock))
        self.enterContext(patch.object(reads, "execute", self.execute))

    def advance(self, seconds):
        self.elapsed += seconds

    def summary(self, argv, expected):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = reads.main(["--json", *argv])
        self.assertEqual(code, expected)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("secret", out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["check"], "gh_read_retry")
        self.assertEqual(report["exit_code"], expected)
        self.assertEqual(report["ok"], expected == 0)
        return report

    def test_transport_backoff_and_success_summary_hide_raw_output(self):
        self.execute.side_effect = [(1, b"secret", EOF)] * 2 + [SUCCESS]
        report = self.summary(API, 0)
        self.assertEqual((report["attempts"], report["wait_seconds"]), (3, 3))
        self.assertEqual(self.execute.call_args_list, [call(API + ["--include"], 60)] * 3)
        self.assertEqual(self.clock.sleep.call_args_list, [call(1), call(2)])

    def test_unapproved_commands_never_run(self):
        for args in ([], [*API, "--method", "POST"], ["gh", "secret", "set", "secret"]):
            with self.subTest(args=args):
                self.assertEqual(self.summary(args, 2)["attempts"], 0)
        self.execute.assert_not_called()

    def test_asset_redirect_redacts_query_and_preserves_binary_payload(self):
        asset = ["gh", "api", "repos/onesyue/yuelink-ci/releases/assets/123",
                 "-H", "Accept: application/octet-stream"]
        body = b"\x00\xff\r\n\r\n"
        self.execute.side_effect = [
            (1, b"partial", b'Get "https://blob.example/file?name=archive(1).zip&sig=secret": EOF\n'),
            (0, b"HTTP/2 200\n\n" + body, b""),
        ]
        out, err = io.BytesIO(), io.BytesIO()
        with redirect_stdout(io.TextIOWrapper(out)), redirect_stderr(io.TextIOWrapper(err)):
            self.assertEqual(reads.main(asset), 0)
            self.assertEqual(out.getvalue(), body)
            self.assertNotIn(b"secret", err.getvalue())
            self.assertIn(b"?[redacted]", err.getvalue())
        self.clock.sleep.assert_called_once_with(1)

    def test_bad_http_or_conflicting_diagnostics_do_not_fall_back_to_eof(self):
        for code, body, error in (
            (0, b"HTTP/2 403\n\nsecret", b""),
            (0, b"HTTP/2 200\nsecret", b""),
            (1, b"HTTP/.. 503\nRetry-After: 1\n\n", EOF),
            (1, b"HTTP/2 403\nRetry-After: 1\n\n", EOF),
            (1, b"HTTP/2 503\n\nRetry-After: 1\n", b"HTTP 503"),
            (1, b"HTTP/2 503\nRetry-After: 1\n\n", b"gh: bad credentials (HTTP 503)"),
            (1, b"secret", b"signature mismatch\n" + EOF),
        ):
            with self.subTest(body=body, error=error):
                self.execute.return_value = (code, body, error)
                self.assertEqual(self.summary(API, 1)["attempts"], 1)
        self.clock.sleep.assert_not_called()

    def test_only_single_unambiguous_server_wait_is_accepted(self):
        for value in (
            b"", b"1.2", b"-1", b"1\nretry-after: 2", b"1\r\n Retry-After: 2",
            b"1\nRetry-After : 2", b"1\nX: a\rRetry-After: 2", b"1\x0b",
            b"Sat, 31 Jan 2026 00:00:09 GMT junk", b"Sun, 31 Jan 2026 00:00:09 GMT",
            b"Sat, 31 Jan 2026 00:00:09 PST", b"\xff" * 29,
        ):
            with self.subTest(value=value):
                self.assertIsNone(reads.retry_after(503, b"Retry-After: " + value, b""))

    def test_server_wait_never_shortens_backoff(self):
        self.execute.side_effect = [
            (1, b"HTTP/2 429\r\nRetry-After: Sat, 31 Jan 2026 00:00:09 GMT\r\n\r\n", b""),
            (1, b"HTTP/2 503\nRetry-After: 0\n\n", b"HTTP 503"),
            SUCCESS,
        ]
        with patch.object(reads, "TOTAL_SECONDS", 15):
            self.assertEqual(self.summary(API, 0)["wait_seconds"], 11)
        self.assertEqual(self.clock.sleep.call_args_list, [call(9), call(2)])
        self.assertEqual([item.args[1] for item in self.execute.call_args_list], [15, 6, 4])

    def test_wait_must_fit_strictly_inside_deadline(self):
        for value in (b"150", b"9" * 5000):
            self.execute.return_value = (1, b"HTTP/2 429\nRetry-After: " + value + b"\n\n", b"")
            self.assertEqual(self.summary(API, 124)["attempts"], 1)
        self.clock.sleep.assert_not_called()

    def test_late_success_cannot_escape_deadline(self):
        def delayed(*args):
            self.advance(reads.TOTAL_SECONDS)
            return SUCCESS

        self.execute.side_effect = delayed
        self.assertEqual(self.summary(API, 124)["attempts"], 1)
        self.clock.sleep.assert_not_called()

    def test_fetch_exhaustion_preserves_exit_code_and_schedule(self):
        self.execute.return_value = (128, b"secret", b"Recv failure: Connection reset by peer")
        self.assertEqual(self.summary(FETCH, 128)["attempts"], 4)
        self.assertEqual(self.clock.sleep.call_args_list, [call(5), call(10), call(20)])

    def test_terminal_exit_codes_override_transport_messages(self):
        with tempfile.TemporaryDirectory() as target:
            download = ["gh", "run", "download", "123", "-R", reads.REPOSITORY,
                        "--name", "yuelink-source-attestation-" + "a" * 40, "--dir", target]
            with patch.dict(os.environ, YUELINK_RELEASE_TRANSPORT_RETRY="1"):
                for argv in (API, FETCH, download):
                    for code in (2, 4, 124, 125, -9):
                        with self.subTest(command=argv[:2], code=code):
                            self.execute.return_value = (code, b"secret", EOF if argv == API else b"EOF")
                            report = self.summary(argv, code if code > 0 else 1)
                            self.assertEqual(report["attempts"], 1)
        self.clock.sleep.assert_not_called()

    def test_download_server_status_cannot_mask_permanent_failure(self):
        for message in (
            b"HTTP 501: Not Implemented", b"HTTP 505", b"HTTP 503: signature mismatch",
            b"HTTP 502: HTTP/2 403", b"HTTP 503: permission denied", b"HTTP 500: malformed JSON",
            b"HTTP 504\nEOF", b"read tcp bad certificate: i/o timeout",
        ):
            with self.subTest(message=message):
                self.assertIsNone(reads.release_transport_class(message, download=True))

    def test_release_matrix_provenance_verification_is_approved_and_strict(self):
        builder = "b" * 40
        valid = [
            "gh", "attestation", "verify", "/tmp/YueLink-1.3.275-linux-amd64.AppImage",
            "--repo", reads.REPOSITORY,
            "--cert-oidc-issuer", reads._LIMITS["ACTIONS_OIDC_ISSUER"],
            "--predicate-type", reads._LIMITS["SLSA_PROVENANCE_PREDICATE"],
            "--signer-workflow", f"{reads.REPOSITORY}/.github/workflows/build-matrix.yml",
            "--source-ref", "refs/tags/v1.3.275",
            "--source-digest", builder,
            "--signer-digest", builder,
            "--deny-self-hosted-runners",
        ]
        self.assertIsNone(reads.validate(valid))
        for mutated in (
            valid[:13] + ["refs/heads/master"] + valid[14:],
            valid[:13] + ["refs/tags/v1.3.275-pre"] + valid[14:],
            valid[:11] + ["other/repo/.github/workflows/build-matrix.yml"] + valid[12:],
            valid[:15] + ["c" * 40] + valid[16:],
            valid[:-1],
        ):
            with self.subTest(mutated=mutated), self.assertRaises(ValueError):
                reads.validate(mutated)
        self.assertEqual(reads.release_transport_class(b"HTTP 503: Busy", download=True), "HTTP 503")
