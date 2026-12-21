from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.test_release_remote_tag_behavior import shell_function

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "a" * 40
ARTIFACT = "yuelink-source-attestation-" + SOURCE
API_ERROR = 'error fetching artifacts: Get "https://api.github.com/artifacts?per_page=100": '
BLOB_ERROR = f'error downloading {ARTIFACT}: Get "https://blob.example/proof": '
GIT_ERROR = "fatal: unable to access 'https://github.com/onesyue/yuelink-ci.git/': "


class ReleaseDownloadRetryTests(unittest.TestCase):
    def invoke(self, errors: list[str], *, fetch: bool = False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proof = root / "proof"
            proof.mkdir(mode=0o700)
            (root / "errors").write_text(json.dumps(errors))
            stub = root / ("git" if fetch else "gh")
            stub.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys
from pathlib import Path
root = Path(os.environ["STUB_ROOT"])
args = sys.argv[1:]
if args == ["branch", "--show-current"]:
    print("master")
    sys.exit(0)
if args == ["status", "--porcelain"]:
    sys.exit(0)
if args in (["rev-parse", "HEAD"], ["rev-parse", "origin/master"]):
    print("same-commit")
    sys.exit(0)
log = root / "calls"
count = len(log.read_text().splitlines()) if log.exists() else 0
errors = json.loads((root / "errors").read_text())
with log.open("a") as stream:
    print(json.dumps(args), file=stream)
if args[:2] == ["run", "download"]:
    dest = Path(args[-1])
    assert dest.is_dir() and not any(dest.iterdir())
    name = "partial" if count < len(errors) else "source-attestation.json"
    (dest / name).write_text(name)
if count < len(errors):
    print(errors[count], file=sys.stderr)
    sys.exit(128 if args[0] == "fetch" else 1)
''')
            stub.chmod(0o755)
            # Record backoff without slowing the test or changing process polling.
            python = root / "python3"
            python.write_text(f"#!{sys.executable}\n" + r'''
import os, runpy, sys, time
from pathlib import Path
real_sleep = time.sleep
def sleep(seconds):
    if seconds < 1:
        return real_sleep(seconds)
    with (Path(os.environ["STUB_ROOT"]) / "sleeps").open("a") as stream:
        print(seconds, file=stream)
time.sleep = sleep
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
''')
            python.chmod(0o755)
            release = (ROOT / "release.sh").read_text()
            verifier = (ROOT / "scripts/verify-source-attestation.sh").read_text()
            if fetch:
                script_dir = ROOT
                body = shell_function(release, "gh_read") + shell_function(release, "verify_clean_master")
                call = "verify_clean_master"
            else:
                script_dir = ROOT / "scripts"
                body = shell_function(verifier, "gh_read") + shell_function(verifier, "download_attestation_proof")
                # Use the same environment as the release's verifier invocation.
                prefix = next(line.partition("bash scripts/verify-source-attestation.sh")[0]
                              for line in release.splitlines() if "bash scripts/verify-source-attestation.sh" in line)
                call = prefix + 'download_attestation_proof "$STUB_ROOT/proof"'
            result = subprocess.run(
                ["/bin/bash", "-c", "set -eu\n" + body + "\n" + call],
                cwd=root,
                env={"PATH": directory + os.pathsep + os.environ["PATH"],
                     "SCRIPT_DIR": str(script_dir), "STUB_ROOT": directory,
                     "REPOSITORY": "onesyue/yuelink-ci", "RUN_ID": "123", "SOURCE_COMMIT": SOURCE},
                text=True, capture_output=True, timeout=10,
            )
            args = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
            for argv in args:
                if fetch:
                    self.assertEqual(argv, ["fetch", "--prune", "--no-tags", "origin", "master"])
                else:
                    self.assertEqual(argv[:-1], ["run", "download", "123", "-R", "onesyue/yuelink-ci",
                                                "--name", ARTIFACT, "--dir"])
                    self.assertFalse(Path(argv[-1]).exists())
            if not fetch:
                self.assertEqual(len({argv[-1] for argv in args}), len(args))
                expected = [] if result.returncode else ["source-attestation.json"]
                self.assertEqual([p.name for p in proof.iterdir()], expected)
            sleep_log = root / "sleeps"
            sleeps = sleep_log.read_text().splitlines() if sleep_log.exists() else []
            return result, len(args), sleeps

    def test_both_eof_legs_retry_into_fresh_directories(self):
        for prefix in [API_ERROR, BLOB_ERROR]:
            with self.subTest(prefix=prefix):
                result, attempts, sleeps = self.invoke([prefix + "EOF"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((attempts, sleeps), (2, ["5"]))
                self.assertIn("transport retry 1/4: EOF", result.stderr)

    def test_artifact_client_and_content_errors_fail_immediately(self):
        for error in ["HTTP 403: Forbidden", "HTTP 404: Not Found", "error extracting zip archive: EOF"]:
            with self.subTest(error=error):
                result, attempts, sleeps = self.invoke([f"error downloading {ARTIFACT}: {error}"])
                self.assertEqual((result.returncode, attempts, sleeps), (1, 1, []))
                self.assertIn(error, result.stderr)

    def test_fetch_recovers_only_from_transport_faults(self):
        result, attempts, sleeps = self.invoke(
            [GIT_ERROR + "LibreSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com:443"], fetch=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((attempts, sleeps), (2, ["5"]))
        self.assertIn("transport retry 1/4: SSL_ERROR_SYSCALL", result.stderr)
        for fault, label in [
            ("Operation too slow. Less than 1024 bytes/sec transferred the last 20 seconds", "low-speed timeout"),
            ("Connection timed out after 15000 milliseconds", "connect timeout"),
        ]:
            with self.subTest(fault=fault):
                res, att, slp = self.invoke([GIT_ERROR + fault], fetch=True)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual((att, slp), (2, ["5"]))
                self.assertIn(f"transport retry 1/4: {label}", res.stderr)
        for error in ["SSL certificate problem: certificate has expired", "The requested URL returned error: 503"]:
            with self.subTest(error=error):
                result, attempts, sleeps = self.invoke([GIT_ERROR + error], fetch=True)
                self.assertEqual((result.returncode, attempts, sleeps), (128, 1, []))

    def test_four_transport_failures_return_the_last_error(self):
        last = f"error downloading {ARTIFACT}: HTTP 503: Service Unavailable"
        result, attempts, sleeps = self.invoke([API_ERROR + "net/http: TLS handshake timeout",
                                                BLOB_ERROR + "read tcp peer: read: connection reset by peer",
                                                API_ERROR + "dial tcp peer: i/o timeout",
                                                last + " (https://blob.example/proof?sig=test-value)"])
        self.assertEqual((result.returncode, attempts, sleeps), (1, 4, ["5", "10", "20"]))
        self.assertIn(last, result.stderr)
        self.assertNotIn("sig=test-value", result.stderr)

    def test_download_server_error_can_recover(self):
        result, attempts, sleeps = self.invoke(["error fetching artifacts: HTTP 502: Bad Gateway"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((attempts, sleeps), (2, ["5"]))
        self.assertIn("transport retry 1/4: HTTP 502", result.stderr)
