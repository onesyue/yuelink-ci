"""Read-only post-release checks against local fixtures.

The success path signs an ephemeral manifest, serves tiny payload files from a
temporary directory, and never calls the live opener. Mutations delete or alter
one input and must fail closed.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import socket
import subprocess
import sys
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "update-manifest-v1.json"
SCRIPT = ROOT / "scripts" / "verify-released-version.py"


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
        self.assertEqual(timed_out.exception.code, "verification_failed")

        with mock.patch.object(released.time, "sleep") as sleeper:
            with mock.patch.object(closure, "_open", side_effect=dns) as opener:
                with self.assertRaises(released.ReleaseVerificationError) as exhausted:
                    released.live_observe(url, expected_host=host, max_bytes=100, keep_body=True)
        self.assertEqual(opener.call_count, released.OPEN_ATTEMPTS)
        self.assertEqual(sleeper.call_count, released.OPEN_ATTEMPTS - 1)
        self.assertEqual(exhausted.exception.code, "verification_failed")

    def test_untrusted_download_url_does_not_read_a_fixture(self) -> None:
        with self._temporary() as made:
            store = released.LocalReleaseStore(made["artifacts"])
            payload = json.loads(made["release_raw"])
            payload["releaseUrl"] = "https://example.invalid/download.html"
            with self.assertRaises(released.ReleaseVerificationError) as caught:
                released.check_assets(payload, store)
        self.assertEqual(caught.exception.code, "untrusted_url")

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

    def _temporary(self):
        return _Materialized(self)

    def _temporary_dir(self):
        import tempfile

        return tempfile.TemporaryDirectory()


class _Materialized:
    def __init__(self, test: ReleasedVersionTests) -> None:
        self.test = test
        self.directory = None
        self.made = None

    def __enter__(self):
        import tempfile

        self.directory = tempfile.TemporaryDirectory()
        path = Path(self.directory.name)
        (path / "previous-sign").mkdir()
        self.made = self.test._materialize(path)
        return self.made

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.directory is not None:
            self.directory.cleanup()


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
