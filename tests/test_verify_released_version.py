"""Read-only post-release checks against local fixtures.

The success path signs an ephemeral manifest, serves tiny payload files from a
temporary directory, and never calls the live opener. Mutations delete or alter
one input and must fail closed.
"""

from __future__ import annotations

import copy
import hashlib
import http.server
import importlib.util
import io
import json
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "update-manifest-v1.json"
SCRIPT = ROOT / "scripts" / "verify-released-version.py"
CONSTANTS_PATH = ROOT / "scripts" / "constants.py"

LOCAL_FAKE_BIND_HOST = "127.0.0.1"
TEST_NET_UNTRUSTED_HOST = "198.51.100.10"
TEST_NET_REDIRECT_HOST = "203.0.113.20"
SYNTHETIC_HEADER_SECRET = "synthetic-test-secret-do-not-print"
FAST_OVERALL_TIMEOUT_SECONDS = 0.35
FAST_REQUEST_TIMEOUT_SECONDS = 0.20
SLOW_STALL_SECONDS = 1.50
TRICKLE_CHUNK_DELAY_SECONDS = 0.05
TRICKLE_CHUNK_COUNT = 12
SHORT_PROGRESS_INTERVAL_SECONDS = 0.02
LIVE_TEST_TIMEOUT_SECONDS = 10.0


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses consult sys.modules during class creation.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


released = _load("verify_released_version_under_test", SCRIPT)
verifier = released.manifest_verifier
closure = released.closure


def _openssl(args: list[str]) -> None:
    subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _public_key(priv: Path, directory: Path) -> str:
    import base64

    der = directory / "pub.der"
    _openssl(
        ["openssl", "pkey", "-in", str(priv), "-pubout", "-outform", "DER", "-out", str(der)]
    )
    raw = der.read_bytes()
    if not raw.startswith(verifier.ED25519_SPKI_PREFIX):
        raise AssertionError("ephemeral key is not Ed25519")
    public = raw[len(verifier.ED25519_SPKI_PREFIX) :]
    if len(public) != 32:
        raise AssertionError("ephemeral public key length")
    return base64.b64encode(public).decode("ascii")


def _sign(priv: Path, payload: dict, directory: Path) -> bytes:
    import base64

    unsigned = dict(payload)
    unsigned.pop("sig", None)
    signed_bytes = verifier.SIGNATURE_DOMAIN + verifier._canonical_json(unsigned).encode("utf-8")
    message = directory / "msg.bin"
    signature = directory / "sig.bin"
    message.write_bytes(signed_bytes)
    _openssl(
        [
            "openssl",
            "pkeyutl",
            "-sign",
            "-inkey",
            str(priv),
            "-rawin",
            "-in",
            str(message),
            "-out",
            str(signature),
        ]
    )
    wire = base64.b64encode(signature.read_bytes()).decode("ascii")
    return json.dumps({**unsigned, "sig": f"ed25519:{wire}"}, ensure_ascii=False).encode("utf-8")


class ReleasedVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = FIXTURE.read_bytes()
        self.manifest = json.loads(self.raw)
        self.version = self.manifest["version"]

    def _page(self) -> bytes:
        body = b"<!doctype html>\n" + b"y" * 1200
        self.assertGreaterEqual(len(body), verifier._LIMITS["MIN_BODY_BYTES"])
        self.assertLessEqual(len(body), verifier._LIMITS["MAX_BODY_BYTES"])
        return body

    def _write_payloads(self, root: Path, version: str) -> tuple[dict[str, str], bytes]:
        prefix = f"YueLink-{version}-"
        names = [prefix + suffix for suffix in verifier.EXPECTED_PLATFORM_ARTIFACTS.values()]
        names.extend(
            f"{prefix}{platform}-{suffix}"
            for platform in ("android", "ios", "linux", "macos", "windows")
            for suffix in ("INSTALL-NOTICE.txt", "RELEASE.json")
        )
        self.assertEqual(len(names), released.PAYLOAD_COUNT)
        entries: dict[str, str] = {}
        for name in names:
            body = f"bytes:{name}\n".encode()
            (root / name).write_bytes(body)
            entries[name] = hashlib.sha256(body).hexdigest()
            (root / f"{name}.http").write_text(f"200 {len(body)}\n", encoding="ascii")
        sums = "".join(f"{entries[name]}  {name}\n" for name in sorted(entries)).encode()
        sums_name = f"{prefix}SHA256SUMS"
        (root / sums_name).write_bytes(sums)
        (root / f"{sums_name}.http").write_text(f"200 {len(sums)}\n", encoding="ascii")
        page = self._page()
        (root / "download.html").write_bytes(page)
        (root / "download.html.http").write_text(f"200 {len(page)}\n", encoding="ascii")
        return entries, sums

    def _retarget(self, payload: dict, version: str, *, published_at: str | None = None) -> dict:
        cloned = copy.deepcopy(payload)
        old = cloned["version"]
        cloned["version"] = version
        if published_at is not None:
            cloned["publishedAt"] = published_at
        for asset in cloned["platforms"].values():
            asset["url"] = (
                asset["url"]
                .replace(f"/v{old}/", f"/v{version}/")
                .replace(f"YueLink-{old}-", f"YueLink-{version}-")
            )
        return cloned

    def _bind_digests(self, payload: dict, entries: dict[str, str], sums: bytes) -> dict:
        bound = copy.deepcopy(payload)
        prefix = f"YueLink-{bound['version']}-"
        for asset in bound["platforms"].values():
            asset["sha256"] = entries[asset["url"].rsplit("/", 1)[-1]]
        digest = hashlib.sha256(sums).hexdigest()
        bound["sha256SumsSha256"] = digest
        bound["promotionEvidence"]["sha256SumsSha256"] = digest
        self.assertTrue(all(name.startswith(prefix) for name in entries))
        return bound

    def _earlier(self, iso: str) -> str:
        parsed = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
        return (parsed - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _materialize(self, directory: Path) -> dict[str, Path | str]:
        priv = directory / "priv.pem"
        _openssl(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(priv)])
        public = _public_key(priv, directory)
        artifacts = directory / "artifacts"
        artifacts.mkdir()
        entries, sums = self._write_payloads(artifacts, self.version)
        release_payload = self._bind_digests(self.manifest, entries, sums)
        previous_payload = self._retarget(
            release_payload,
            "1.3.284",
            published_at=self._earlier(release_payload["publishedAt"]),
        )
        release_raw = _sign(priv, release_payload, directory)
        previous_raw = _sign(priv, previous_payload, directory / "previous-sign")
        (directory / "previous-sign").mkdir(exist_ok=True)
        fixtures = directory / "fixtures"
        fixtures.mkdir()
        archive = fixtures / "update-manifest-v1.3.284.json"
        archive.write_bytes(previous_raw)
        manifest = directory / "update.json"
        floor = directory / "floor.json"
        previous = directory / "previous.json"
        manifest.write_bytes(release_raw)
        floor.write_bytes(release_raw)
        previous.write_bytes(previous_raw)
        return {
            "public": public,
            "artifacts": artifacts,
            "fixtures": fixtures,
            "manifest": manifest,
            "floor": floor,
            "previous": previous,
            "release_raw": release_raw,
            "previous_raw": previous_raw,
        }

    def _run_local(self, made: dict, argv: list[str] | None = None):
        args = argv or [
            "--version",
            f"v{self.version}",
            "--manifest",
            str(made["manifest"]),
            "--artifact-root",
            str(made["artifacts"]),
            "--floor",
            str(made["floor"]),
            "--previous-floor",
            str(made["previous"]),
        ]
        with mock.patch.object(verifier, "CURRENT_PUBLIC_KEY_B64", made["public"]):
            return released.verify_released_version(
                version=args[args.index("--version") + 1],
                manifest_raw=Path(args[args.index("--manifest") + 1]).read_bytes(),
                floor_raw=Path(args[args.index("--floor") + 1]).read_bytes(),
                previous_raw=Path(args[args.index("--previous-floor") + 1]).read_bytes(),
                fetch=released.LocalReleaseStore(Path(args[args.index("--artifact-root") + 1])),
                fixtures=made["fixtures"],
            )

    def test_local_fixture_matches_version_floor_and_artifacts(self) -> None:
        with self._temporary() as made:
            with mock.patch.object(closure, "_open", side_effect=AssertionError("network")):
                signed = self._run_local(made)
        self.assertEqual(signed.manifest["version"], self.version)
        self.assertEqual(len(signed.manifest["platforms"]), 9)
        self.assertEqual(signed.floor_version, self.version)
        self.assertEqual(signed.previous_version, "1.3.284")
        self.assertEqual(signed.archive_version, "1.3.284")

    def test_missing_checksum_anchor_fails_closed(self) -> None:
        with self._temporary() as made:
            manifest = json.loads(Path(made["manifest"]).read_bytes())
            manifest.pop("sha256SumsSha256", None)
            store = released.LocalReleaseStore(Path(made["artifacts"]))
            with self.assertRaises(released.ReleaseVerificationError) as caught:
                released.check_assets(manifest, store)
            self.assertEqual(caught.exception.code, "missing_artifact")

    def test_real_signed_floor_accepts_current_release(self) -> None:
        signed = released.verify_signatures(
            version=self.version,
            manifest_raw=self.raw,
            floor_raw=self.raw,
            previous_raw=self.raw,
        )
        self.assertEqual(signed.manifest["version"], self.version)
        self.assertLess(tuple(int(part) for part in signed.archive_version.split(".")), (1, 3, 285))
        source = (SCRIPT).read_text(encoding="utf-8")
        self.assertNotIn("REPLAY_FLOOR_FIXTURES_DIR", source)
        self.assertNotIn("--fixtures", source)

    def test_real_manifest_without_artifacts_fails_closed_offline(self) -> None:
        with self._temporary_dir() as directory:
            errors = io.StringIO()
            with (
                mock.patch.object(closure, "_open", side_effect=AssertionError("network")),
                redirect_stderr(errors),
            ):
                code = released.main(
                    [
                        "--version",
                        self.version,
                        "--manifest",
                        str(FIXTURE),
                        "--artifact-root",
                        directory,
                        "--floor",
                        str(FIXTURE),
                        "--previous-floor",
                        str(FIXTURE),
                    ]
                )
        self.assertEqual(code, 1)
        self.assertEqual(errors.getvalue().strip(), "FAIL: missing_artifact")

    def test_mutations_fail_closed(self) -> None:
        mutations = (
            "delete-payload",
            "flip-byte",
            "status-404",
            "short-page",
            "declared-length",
            "delete-page",
            "older-floor",
            "wrong-version",
            "tamper-signature",
            "replay-manifest",
        )
        for name in mutations:
            with self.subTest(name=name):
                with self._temporary() as made:
                    code, line = self._mutate(made, name)
                self.assertEqual(code, 1, line)
                self.assertNotIn("OK version=", line)
                self.assertTrue(line.startswith("FAIL:"), line)

    def test_origin_floor_regression_uses_the_archived_root(self) -> None:
        archive = released.floor_tool.newest_archive().read_bytes()
        with self.assertRaises(released.ReleaseVerificationError) as caught:
            released.verify_signatures(
                version=self.version,
                manifest_raw=self.raw,
                floor_raw=archive,
                previous_raw=self.raw,
            )
        self.assertEqual(caught.exception.code, "floor_regressed")

    def test_older_signed_root_is_below_the_floor(self) -> None:
        archive = released.floor_tool.newest_archive().read_bytes()
        with self.assertRaisesRegex(verifier.ManifestError, "below the reviewed minimum"):
            released.verify_signatures(
                version=json.loads(archive)["version"],
                manifest_raw=archive,
                floor_raw=self.raw,
                previous_raw=archive,
            )

    def test_cli_rejects_mixed_live_and_offline_inputs(self) -> None:
        with redirect_stderr(io.StringIO()):
            self.assertEqual(released.main(["--version", self.version]), 2)
            self.assertEqual(
                released.main(
                    ["--version", self.version, "--live", "--manifest", str(FIXTURE)]
                ),
                2,
            )
            self.assertEqual(released.main(["--live"]), 2)

    def test_live_opener_rejects_non_200_and_off_host_redirects(self) -> None:
        url = released.feed_url()
        host = verifier.ASSET_HOST
        with mock.patch.object(
            closure,
            "_open",
            side_effect=urllib.error.HTTPError(url, 404, "missing", hdrs=None, fp=io.BytesIO(b"")),
        ) as opener:
            with self.assertRaises(released.ReleaseVerificationError) as missing:
                released.live_observe(url, expected_host=host, max_bytes=100, keep_body=True)
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(missing.exception.code, "http_status")

        body = b"{}"
        response = _FakeResponse(body, url="https://example.invalid/update.json")
        with mock.patch.object(closure, "_open", return_value=response):
            with self.assertRaises(released.ReleaseVerificationError) as redirected:
                released.live_observe(url, expected_host=host, max_bytes=100, keep_body=True)
        self.assertEqual(redirected.exception.code, "untrusted_url")

        short = _FakeResponse(b"abcd", length=2)
        with mock.patch.object(closure, "_open", return_value=short):
            observed = released.live_observe(
                url, expected_host=host, max_bytes=100, keep_body=True
            )
        with self.assertRaises(released.ReleaseVerificationError) as mismatch:
            released._accept(
                observed,
                expected_sha=None,
                require_length=True,
                min_size=1,
                max_size=100,
            )
        self.assertEqual(mismatch.exception.code, "size_mismatch")

    def test_fast_transport_errors_retry_and_timeouts_do_not(self) -> None:
        url = released.feed_url()
        host = verifier.ASSET_HOST
        dns = urllib.error.URLError(socket.gaierror(8, "dns"))
        with mock.patch.object(released.time, "sleep") as sleeper:
            with mock.patch.object(
                closure,
                "_open",
                side_effect=[dns, dns, _FakeResponse(b"{}")],
            ) as opener:
                observed = released.live_observe(
                    url, expected_host=host, max_bytes=100, keep_body=True
                )
        self.assertEqual(opener.call_count, 3)
        self.assertEqual(sleeper.call_count, 2)
        self.assertEqual(observed.status, 200)
        self.assertEqual(observed.size, 2)

        with mock.patch.object(released.time, "sleep") as sleeper:
            with mock.patch.object(
                closure,
                "_open",
                side_effect=urllib.error.URLError(TimeoutError("slow")),
            ) as opener:
                with self.assertRaises(released.ReleaseVerificationError) as timed_out:
                    released.live_observe(url, expected_host=host, max_bytes=100, keep_body=True)
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(sleeper.call_count, 0)
        self.assertEqual(timed_out.exception.code, "request_timeout")

        with mock.patch.object(released.time, "sleep") as sleeper:
            with mock.patch.object(closure, "_open", side_effect=dns) as opener:
                with self.assertRaises(released.ReleaseVerificationError) as exhausted:
                    released.live_observe(url, expected_host=host, max_bytes=100, keep_body=True)
        self.assertEqual(opener.call_count, released.OPEN_ATTEMPTS)
        self.assertEqual(sleeper.call_count, released.OPEN_ATTEMPTS - 1)
        self.assertEqual(exhausted.exception.code, "verification_failed")

        # When the overall deadline leaves no room for retry backoff, fail immediately with overall_timeout.
        with mock.patch.object(released.time, "sleep") as sleeper:
            with mock.patch.object(closure, "_open", side_effect=dns) as opener:
                with self.assertRaises(released.ReleaseVerificationError) as expired:
                    released.live_observe(
                        url,
                        expected_host=host,
                        max_bytes=100,
                        keep_body=True,
                        overall_deadline=time.monotonic() + 0.25,
                    )
        self.assertEqual(opener.call_count, 1)
        self.assertEqual(sleeper.call_count, 0)
        self.assertEqual(expired.exception.code, "overall_timeout")

    def test_untrusted_download_url_does_not_read_a_fixture(self) -> None:
        with self._temporary() as made:
            store = released.LocalReleaseStore(made["artifacts"])
            payload = json.loads(made["release_raw"])
            payload["releaseUrl"] = f"https://{TEST_NET_UNTRUSTED_HOST}/download.html"
            with self.assertRaises(released.ReleaseVerificationError) as caught:
                released.check_assets(payload, store)
        self.assertEqual(caught.exception.code, "untrusted_url")

    def test_untrusted_test_net_redirect_is_rejected(self) -> None:
        url = released.feed_url()
        host = verifier.ASSET_HOST
        response = _FakeResponse(b"{}", url=f"https://{TEST_NET_REDIRECT_HOST}/update.json")
        with mock.patch.object(closure, "_open", return_value=response):
            with self.assertRaises(released.ReleaseVerificationError) as redirected:
                released.live_observe(url, expected_host=host, max_bytes=100, keep_body=True)
        self.assertEqual(redirected.exception.code, "untrusted_url")

    def test_named_timeout_and_budget_constants_come_from_constants_module(self) -> None:
        constants = _load("constants_for_released_test", CONSTANTS_PATH)
        self.assertEqual(
            released.TOTAL_TIMEOUT_SECONDS,
            constants.RELEASE_VERIFY_TOTAL_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            released.METADATA_REQUEST_TIMEOUT_SECONDS,
            constants.RELEASE_VERIFY_METADATA_REQUEST_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            released.ARTIFACT_REQUEST_TIMEOUT_SECONDS,
            constants.RELEASE_VERIFY_ARTIFACT_REQUEST_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            released.OPEN_ATTEMPTS,
            constants.RELEASE_VERIFY_OPEN_ATTEMPTS,
        )
        self.assertEqual(
            released.RETRY_DELAY_SECONDS,
            constants.RELEASE_VERIFY_RETRY_DELAY_SECONDS,
        )
        self.assertEqual(
            released.READ_CHUNK_BYTES,
            constants.RELEASE_VERIFY_READ_CHUNK_BYTES,
        )
        self.assertEqual(
            released.PROGRESS_INTERVAL_SECONDS,
            constants.RELEASE_VERIFY_PROGRESS_INTERVAL_SECONDS,
        )
        self.assertEqual(
            released.GIT_TIMEOUT_SECONDS,
            constants.RELEASE_VERIFY_GIT_TIMEOUT_SECONDS,
        )
        self.assertEqual(released.TIMEOUT_EXIT_CODE, constants.TIMEOUT_EXIT_CODE)
        self.assertGreater(released.TOTAL_TIMEOUT_SECONDS, 0)
        self.assertGreater(released.METADATA_REQUEST_TIMEOUT_SECONDS, 0)
        self.assertGreater(released.ARTIFACT_REQUEST_TIMEOUT_SECONDS, 0)
        self.assertGreater(released.READ_CHUNK_BYTES, 0)

    def test_cli_rejects_invalid_quick_platform_and_timeout_arguments(self) -> None:
        base_live = ["--version", self.version, "--live"]
        invalid_cases = [
            [*base_live, "--platform", "macos-universal"],
            [*base_live, "--quick", "--platform", "unknown-platform"],
            [*base_live, "--timeout", "0"],
            [*base_live, "--timeout", "-5"],
            [*base_live, "--timeout", "nan"],
            [*base_live, "--timeout", "inf"],
            [*base_live, "--timeout", "abc"],
            [*base_live, "--timeout", "10", "--timeout", "20"],
            [*base_live, "--request-timeout", "0"],
            [*base_live, "--request-timeout", "inf"],
            [*base_live, "--request-timeout", "5", "--request-timeout", "6"],
            [
                "--version",
                self.version,
                "--manifest",
                str(FIXTURE),
                "--artifact-root",
                str(ROOT),
                "--timeout",
                "10",
            ],
            [
                "--version",
                self.version,
                "--manifest",
                str(FIXTURE),
                "--artifact-root",
                str(ROOT),
                "--request-timeout",
                "10",
            ],
        ]
        for argv in invalid_cases:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                self.assertEqual(released.main(argv), 2)

    def _materialize_fresh_live(self, directory: Path) -> dict[str, Path | str]:
        made = self._materialize(directory)
        priv = directory / "priv.pem"
        now = datetime.now(timezone.utc)
        published_at = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        expires_at = (now + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        prev_published = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        prev_expires = (now + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        release_payload = json.loads(Path(made["manifest"]).read_bytes())
        release_payload["publishedAt"] = published_at
        release_payload["expiresAt"] = expires_at
        previous_payload = json.loads(Path(made["previous"]).read_bytes())
        previous_payload["publishedAt"] = prev_published
        previous_payload["expiresAt"] = prev_expires
        release_raw = _sign(priv, release_payload, directory / "fresh-sign")
        previous_raw = _sign(priv, previous_payload, directory / "fresh-prev-sign")
        Path(made["manifest"]).write_bytes(release_raw)
        Path(made["floor"]).write_bytes(release_raw)
        Path(made["previous"]).write_bytes(previous_raw)
        (Path(made["fixtures"]) / "update-manifest-v1.3.284.json").write_bytes(previous_raw)
        made["release_raw"] = release_raw
        made["previous_raw"] = previous_raw
        return made

    def _run_live_cli(
        self,
        made: dict,
        server: "_LocalReleaseServer",
        extra_args: list[str] | None = None,
    ) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        argv = [
            "--version",
            f"v{self.version}",
            "--live",
            "--floor",
            str(made["floor"]),
            "--previous-floor",
            str(made["previous"]),
            *(extra_args or []),
        ]
        with (
            mock.patch.object(verifier, "CURRENT_PUBLIC_KEY_B64", made["public"]),
            mock.patch.object(released, "FIXTURES", made["fixtures"]),
            mock.patch.object(closure, "_open", side_effect=server.open_url),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = released.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_live_full_verification_against_local_fake_server(self) -> None:
        with self._temporary_live() as made:
            with _LocalReleaseServer(made) as server:
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    ["--timeout", str(LIVE_TEST_TIMEOUT_SECONDS)],
                )
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertTrue(stdout.startswith(f"OK version={self.version} "), stdout)
        self.assertIn(f"payloads={released.PAYLOAD_COUNT} ", stdout)
        self.assertEqual(len(server.requested_paths), 3 + released.PAYLOAD_COUNT)

    def test_live_overall_timeout_on_stalled_fake_server_exits_nonzero_with_clear_code(
        self,
    ) -> None:
        target = f"YueLink-{self.version}-macos-universal.dmg"
        with self._temporary_live() as made:
            with _LocalReleaseServer(
                made,
                stall_on={target: SLOW_STALL_SECONDS},
            ) as server:
                started = time.monotonic()
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    [
                        "--timeout",
                        str(FAST_OVERALL_TIMEOUT_SECONDS),
                        "--request-timeout",
                        str(SLOW_STALL_SECONDS * 2),
                        "--progress",
                    ],
                )
                elapsed = time.monotonic() - started
        self.assertEqual(code, released.TIMEOUT_EXIT_CODE)
        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, "")
        lines = [line for line in stderr.splitlines() if line.strip()]
        self.assertEqual(lines[-1], "FAIL: overall_timeout")
        self.assertTrue(
            any(f"PROGRESS artifact={target} bytes=" in line and not line.endswith(" done") for line in lines),
            lines,
        )
        self.assertLess(elapsed, SLOW_STALL_SECONDS)

    def test_live_cumulative_overall_timeout_stops_across_multiple_slow_artifacts(
        self,
    ) -> None:
        prefix = f"YueLink-{self.version}-"
        trickled = {
            prefix + suffix: (3, TRICKLE_CHUNK_DELAY_SECONDS)
            for suffix in verifier.EXPECTED_PLATFORM_ARTIFACTS.values()
        }
        with self._temporary_live() as made:
            with _LocalReleaseServer(made, trickle_on=trickled) as server:
                started = time.monotonic()
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    [
                        "--timeout",
                        str(FAST_OVERALL_TIMEOUT_SECONDS),
                        "--request-timeout",
                        str(LIVE_TEST_TIMEOUT_SECONDS),
                    ],
                )
                elapsed = time.monotonic() - started
        self.assertEqual(code, released.TIMEOUT_EXIT_CODE)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr.strip(), "FAIL: overall_timeout")
        self.assertLess(len(server.requested_paths), 3 + released.PAYLOAD_COUNT)
        self.assertLess(elapsed, SLOW_STALL_SECONDS)

    def test_live_per_request_timeout_on_slow_trickle_fake_server(self) -> None:
        target = f"YueLink-{self.version}-macos-universal.dmg"
        with self._temporary_live() as made:
            with _LocalReleaseServer(
                made,
                trickle_on={target: (TRICKLE_CHUNK_COUNT, TRICKLE_CHUNK_DELAY_SECONDS)},
            ) as server:
                started = time.monotonic()
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    [
                        "--timeout",
                        str(LIVE_TEST_TIMEOUT_SECONDS),
                        "--request-timeout",
                        str(FAST_REQUEST_TIMEOUT_SECONDS),
                    ],
                )
                elapsed = time.monotonic() - started
        self.assertEqual(code, released.TIMEOUT_EXIT_CODE)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr.strip(), "FAIL: request_timeout")
        self.assertLess(elapsed, TRICKLE_CHUNK_COUNT * TRICKLE_CHUNK_DELAY_SECONDS)

    def test_live_progress_outputs_artifact_names_and_bytes_to_stderr_without_secrets(
        self,
    ) -> None:
        target = f"YueLink-{self.version}-macos-universal.dmg"
        with self._temporary_live() as made:
            with (
                _LocalReleaseServer(
                    made,
                    trickle_on={target: (4, SHORT_PROGRESS_INTERVAL_SECONDS * 1.5)},
                    extra_headers={"X-Synthetic-Secret": SYNTHETIC_HEADER_SECRET},
                ) as server,
                mock.patch.object(
                    released,
                    "PROGRESS_INTERVAL_SECONDS",
                    SHORT_PROGRESS_INTERVAL_SECONDS,
                ),
            ):
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    [
                        "--timeout",
                        str(LIVE_TEST_TIMEOUT_SECONDS),
                        "--progress",
                    ],
                )
        self.assertEqual(code, 0, stderr)
        self.assertTrue(stdout.startswith(f"OK version={self.version} "), stdout)
        self.assertNotIn("PROGRESS", stdout)
        lines = [line for line in stderr.splitlines() if line.strip()]
        self.assertTrue(all(line.startswith("PROGRESS artifact=") for line in lines), lines)
        self.assertTrue(any("artifact=update.json bytes=" in line and line.endswith(" done") for line in lines))
        self.assertTrue(any("artifact=download.html bytes=" in line and line.endswith(" done") for line in lines))
        self.assertTrue(
            any(f"artifact=YueLink-{self.version}-SHA256SUMS bytes=" in line and line.endswith(" done") for line in lines)
        )
        self.assertTrue(
            any(f"artifact={target} bytes=" in line and not line.endswith(" done") for line in lines),
            lines,
        )
        self.assertTrue(
            any(f"artifact={target} bytes=" in line and line.endswith(" done") for line in lines),
            lines,
        )
        for forbidden in (
            SYNTHETIC_HEADER_SECRET,
            "https://",
            "http://",
            verifier.ASSET_HOST,
            LOCAL_FAKE_BIND_HOST,
            "ed25519:",
        ):
            self.assertNotIn(forbidden, stderr)

    def test_live_quick_mode_checks_selected_platforms_and_never_prints_full_ok(self) -> None:
        with self._temporary_live() as made:
            with _LocalReleaseServer(made) as default_server:
                code, stdout, stderr = self._run_live_cli(
                    made,
                    default_server,
                    ["--timeout", str(LIVE_TEST_TIMEOUT_SECONDS), "--quick"],
                )
            self.assertEqual(code, 0, stderr)
            self.assertEqual(stderr, "")
            self.assertTrue(stdout.startswith("QUICK-OK partial=true "), stdout)
            self.assertNotIn("OK version=", stdout)
            self.assertIn(
                f"selected_platforms={','.join(released.DEFAULT_QUICK_PLATFORMS)} ",
                stdout,
            )
            self.assertIn(
                f"checked_payloads={len(released.DEFAULT_QUICK_PLATFORMS)}/{released.PAYLOAD_COUNT} ",
                stdout,
            )
            self.assertEqual(
                len(default_server.requested_paths),
                3 + len(released.DEFAULT_QUICK_PLATFORMS),
            )

            with _LocalReleaseServer(made) as custom_server:
                code, stdout, stderr = self._run_live_cli(
                    made,
                    custom_server,
                    [
                        "--timeout",
                        str(LIVE_TEST_TIMEOUT_SECONDS),
                        "--quick",
                        "--platform",
                        "linux-amd64-appimage",
                        "--platform",
                        "ios",
                    ],
                )
            self.assertEqual(code, 0, stderr)
            self.assertTrue(stdout.startswith("QUICK-OK partial=true "), stdout)
            self.assertNotIn("OK version=", stdout)
            self.assertIn("selected_platforms=ios,linux-amd64-appimage ", stdout)
            self.assertIn(f"checked_payloads=2/{released.PAYLOAD_COUNT} ", stdout)
            self.assertEqual(len(custom_server.requested_paths), 5)

            all_platform_args = ["--timeout", str(LIVE_TEST_TIMEOUT_SECONDS), "--quick"]
            for key in sorted(verifier.EXPECTED_PLATFORM_ARTIFACTS):
                all_platform_args.extend(["--platform", key])
            with _LocalReleaseServer(made) as all_platforms_server:
                code, stdout, stderr = self._run_live_cli(
                    made,
                    all_platforms_server,
                    all_platform_args,
                )
            self.assertEqual(code, 0, stderr)
            self.assertTrue(stdout.startswith("QUICK-OK partial=true "), stdout)
            self.assertNotIn("OK version=", stdout)
            self.assertIn(f"checked_payloads=9/{released.PAYLOAD_COUNT} ", stdout)

    def test_quick_mode_still_fails_closed_on_tampered_selected_artifact_or_metadata(
        self,
    ) -> None:
        with self._temporary_live() as made:
            # Tamper the selected platform artifact body.
            target = next(Path(made["artifacts"]).glob("YueLink-*-ios.ipa"))
            tampered = target.read_bytes() + b"tampered"
            target.write_bytes(tampered)
            target.with_name(target.name + ".http").write_text(
                f"200 {len(tampered)}\n", encoding="ascii"
            )
            with _LocalReleaseServer(made) as server:
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    ["--timeout", str(LIVE_TEST_TIMEOUT_SECONDS), "--quick", "--platform", "ios"],
                )
            self.assertEqual(code, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr.strip(), "FAIL: checksum_mismatch")

        with self._temporary_live() as made:
            # Delete download page.
            (Path(made["artifacts"]) / "download.html").unlink()
            with _LocalReleaseServer(made) as server:
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    ["--timeout", str(LIVE_TEST_TIMEOUT_SECONDS), "--quick", "--platform", "ios"],
                )
            self.assertEqual(code, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr.strip(), "FAIL: http_status")

        with self._temporary_live() as made:
            # Regress the floor.
            Path(made["floor"]).write_bytes(made["previous_raw"])
            with _LocalReleaseServer(made) as server:
                code, stdout, stderr = self._run_live_cli(
                    made,
                    server,
                    ["--timeout", str(LIVE_TEST_TIMEOUT_SECONDS), "--quick", "--platform", "ios"],
                )
            self.assertEqual(code, 1)
            self.assertEqual(stdout, "")
            self.assertEqual(stderr.strip(), "FAIL: floor_regressed")

    def _mutate(self, made: dict, name: str) -> tuple[int, str]:
        errors = io.StringIO()
        if name == "delete-payload":
            next(Path(made["artifacts"]).glob("YueLink-*-ios.ipa")).unlink()
        elif name == "flip-byte":
            path = next(Path(made["artifacts"]).glob("YueLink-*-ios.ipa"))
            body = path.read_bytes() + b"x"
            path.write_bytes(body)
            path.with_name(path.name + ".http").write_text(f"200 {len(body)}\n", encoding="ascii")
        elif name == "status-404":
            path = next(Path(made["artifacts"]).glob("YueLink-*-ios.ipa.http"))
            size = path.read_text(encoding="ascii").split()[1]
            path.write_text(f"404 {size}\n", encoding="ascii")
        elif name == "short-page":
            page = Path(made["artifacts"]) / "download.html"
            page.write_bytes(b"short")
            page.with_name("download.html.http").write_text("200 5\n", encoding="ascii")
        elif name == "declared-length":
            path = next(Path(made["artifacts"]).glob("YueLink-*-ios.ipa.http"))
            path.write_text("200 999999\n", encoding="ascii")
        elif name == "delete-page":
            (Path(made["artifacts"]) / "download.html").unlink()
        elif name == "older-floor":
            made["floor"].write_bytes(made["previous_raw"])
        elif name == "wrong-version":
            return self._invoke(made, errors, version="9.9.9")
        elif name == "tamper-signature":
            raw = bytearray(made["manifest"].read_bytes())
            raw[-3] ^= 0x01
            made["manifest"].write_bytes(raw)
        elif name == "replay-manifest":
            made["manifest"].write_bytes(made["previous_raw"])
        else:
            raise AssertionError(name)
        return self._invoke(made, errors, version=f"v{self.version}")

    def _invoke(self, made: dict, errors: io.StringIO, *, version: str) -> tuple[int, str]:
        with (
            mock.patch.object(verifier, "CURRENT_PUBLIC_KEY_B64", made["public"]),
            mock.patch.object(closure, "_open", side_effect=AssertionError("network")),
            redirect_stderr(errors),
            redirect_stdout(io.StringIO()),
        ):
            try:
                released.verify_released_version(
                    version=version,
                    manifest_raw=made["manifest"].read_bytes(),
                    floor_raw=made["floor"].read_bytes(),
                    previous_raw=made["previous"].read_bytes(),
                    fetch=released.LocalReleaseStore(made["artifacts"]),
                    fixtures=made["fixtures"],
                )
                code = 0
            except released.ReleaseVerificationError as exc:
                print(f"FAIL: {exc.code}", file=errors)
                code = 1
            except verifier.ManifestError as exc:
                print(f"FAIL: {exc}", file=errors)
                code = 1
        return code, errors.getvalue().strip()

    def test_floor_checks_reject_generation_compatibility_and_misnamed_archive_regressions(
        self,
    ) -> None:
        base = json.loads(self.raw)
        # floor_did_not_regress must reject generation rollback/omission and compatibility removal.
        prev_gen = {**copy.deepcopy(base), "generation": 5}
        for bad_floor in (
            {**copy.deepcopy(base), "generation": 4},
            copy.deepcopy(base),
        ):
            with self.subTest(floor_gen=bad_floor.get("generation")):
                with self.assertRaises(released.ReleaseVerificationError) as caught:
                    released.floor_did_not_regress(bad_floor, prev_gen)
                self.assertEqual(caught.exception.code, "floor_regressed")

        stripped_compat = copy.deepcopy(base)
        stripped_compat.pop("compatibility", None)
        with self.assertRaises(released.ReleaseVerificationError) as caught:
            released.floor_did_not_regress(stripped_compat, base)
        self.assertEqual(caught.exception.code, "floor_regressed")

        # Misnamed archive (filename claims 1.3.285 while signed version is 1.3.284) must fail closed.
        with self._temporary() as made:
            fixtures = Path(made["fixtures"])
            misnamed = fixtures / "update-manifest-v1.3.285.json"
            misnamed.write_bytes(Path(made["previous"]).read_bytes())
            with mock.patch.object(verifier, "CURRENT_PUBLIC_KEY_B64", made["public"]):
                with self.assertRaises(released.ReleaseVerificationError) as caught:
                    released.floor_ahead_of_archives(
                        json.loads(Path(made["floor"]).read_bytes()),
                        fixtures,
                    )
                self.assertEqual(caught.exception.code, "floor_regressed")

    def _temporary(self):
        return _Materialized(self)

    def _temporary_live(self):
        return _Materialized(self, fresh_live=True)

    def _temporary_dir(self):
        import tempfile

        return tempfile.TemporaryDirectory()


class _Materialized:
    def __init__(self, test: ReleasedVersionTests, *, fresh_live: bool = False) -> None:
        self.test = test
        self.fresh_live = fresh_live
        self.directory = None
        self.made = None

    def __enter__(self):
        import tempfile

        self.directory = tempfile.TemporaryDirectory()
        path = Path(self.directory.name)
        (path / "previous-sign").mkdir()
        if self.fresh_live:
            (path / "fresh-sign").mkdir()
            (path / "fresh-prev-sign").mkdir()
            self.made = self.test._materialize_fresh_live(path)
        else:
            self.made = self.test._materialize(path)
        return self.made

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.directory is not None:
            self.directory.cleanup()


class _ReviewedResponseWrapper:
    """Delegate all HTTPResponse operations while preserving the reviewed HTTPS URL."""

    def __init__(self, response, reviewed_url: str) -> None:
        self._response = response
        self._reviewed_url = reviewed_url

    def geturl(self) -> str:
        return self._reviewed_url

    def __getattr__(self, name: str):
        return getattr(self._response, name)

    def __enter__(self):
        self._response.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return bool(self._response.__exit__(exc_type, exc, tb))


class _LocalReleaseServer:
    """Local loopback HTTP server for bounded live-verifier tests."""

    def __init__(
        self,
        made: dict,
        *,
        stall_on: dict[str, float] | None = None,
        trickle_on: dict[str, tuple[int, float]] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.made = made
        self.stall_on = stall_on or {}
        self.trickle_on = trickle_on or {}
        self.extra_headers = extra_headers or {}
        self.requested_paths: list[str] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _body_for_name(self, name: str) -> tuple[int, bytes] | None:
        if name == "update.json":
            return 200, Path(self.made["manifest"]).read_bytes()
        body_path = Path(self.made["artifacts"]) / name
        status_path = Path(self.made["artifacts"]) / f"{name}.http"
        if not body_path.is_file() or not status_path.is_file():
            return None
        status = int(status_path.read_text(encoding="ascii").strip().split()[0])
        return status, body_path.read_bytes()

    def __enter__(self) -> "_LocalReleaseServer":
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                name = self.path.rsplit("/", 1)[-1]
                with owner._lock:
                    owner.requested_paths.append(self.path)
                found = owner._body_for_name(name)
                if found is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status, body = found
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                for header_name, header_value in owner.extra_headers.items():
                    self.send_header(header_name, header_value)
                self.end_headers()
                try:
                    if name in owner.stall_on:
                        half = max(1, len(body) // 2)
                        self.wfile.write(body[:half])
                        self.wfile.flush()
                        owner._stop.wait(owner.stall_on[name])
                        if not owner._stop.is_set():
                            self.wfile.write(body[half:])
                            self.wfile.flush()
                        return
                    if name in owner.trickle_on:
                        chunks, delay = owner.trickle_on[name]
                        step = max(1, len(body) // max(1, chunks))
                        offset = 0
                        while offset < len(body) and not owner._stop.is_set():
                            piece = body[offset : offset + step]
                            self.wfile.write(piece)
                            self.wfile.flush()
                            offset += len(piece)
                            if offset < len(body):
                                owner._stop.wait(delay)
                        return
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        self._server = http.server.ThreadingHTTPServer((LOCAL_FAKE_BIND_HOST, 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def open_url(self, url: str, *, timeout: float | None = None):
        assert self._server is not None
        parsed = urllib.parse.urlsplit(url)
        port = self._server.server_address[1]
        local_url = f"http://{LOCAL_FAKE_BIND_HOST}:{port}{parsed.path}"
        req = urllib.request.Request(local_url, headers={"User-Agent": closure._UA})
        effective_timeout = (
            released.ARTIFACT_REQUEST_TIMEOUT_SECONDS if timeout is None else timeout
        )
        response = urllib.request.urlopen(req, timeout=effective_timeout)
        return _ReviewedResponseWrapper(response, url)

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)


class _FakeResponse:
    def __init__(self, body: bytes, *, url: str | None = None, length: int | None = None, status: int = 200):
        self._body = body
        self._offset = 0
        self.status = status
        self._url = url or released.feed_url()
        self.headers = {"Content-Length": str(len(body) if length is None else length)}

    def geturl(self) -> str:
        return self._url

    def read(self, size: int) -> bytes:
        chunk = self._body[self._offset : self._offset + size]
        self._offset += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


if __name__ == "__main__":
    unittest.main()
