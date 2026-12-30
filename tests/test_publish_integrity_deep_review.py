"""Regression tests for EVO-187 publish, checksum, and artifact integrity fixes."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import warnings
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from scripts import fetch_windows_desktop as win_packages
from scripts import release_candidate as candidate

SOURCE = "a" * 40
BUILDER = "b" * 40
TAG_OBJECT = "c" * 40
CHALLENGE = "d" * 64
RUN_ID = "32512971575"


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ADVANCE_FLOOR = _load_script("advance_replay_floor_evo187", "scripts/advance-replay-floor.py")
BRAND = _load_script("brand_literals_evo187", "scripts/brand_literals.py")
CONSTANTS = _load_script("constants_evo187", "scripts/constants.py")
VERIFIER = _load_script("verify_update_manifest_evo187", "scripts/verify-update-manifest.py")


class R2LockAttestationHardeningTests(unittest.TestCase):
    def _fixture(self, *, candidate_obj: dict | None = None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        cand = candidate_obj or {
            "schemaVersion": 1,
            "version": "1.3.14",
            "channel": "stable",
            "sourceCommit": SOURCE,
            "platforms": {f"platform-{i}": {} for i in range(9)},
        }
        cand_bytes = json.dumps(cand, separators=(",", ":")).encode()
        digest = hashlib.sha256(cand_bytes).hexdigest()
        curl_log = root / "curl.log"

        curl = bin_dir / "curl"
        curl.write_text(
            f"#!{sys.executable}\n"
            + r"""
import os, pathlib, sys
args = sys.argv[1:]
with open(os.environ["FAKE_CURL_LOG"], "a") as fh:
    fh.write(" ".join(args) + "\n")
kind = "lock" if "api.cloudflare.com" in args[-1] else "candidate"
if kind == "lock":
    assert "--config" in args
    cfg = pathlib.Path(args[args.index("--config") + 1])
    assert cfg.is_file() and (cfg.stat().st_mode & 0o777) == 0o600
    assert os.environ["CLOUDFLARE_R2_CONFIG_TOKEN"] in cfg.read_text()
    assert not any(os.environ["CLOUDFLARE_R2_CONFIG_TOKEN"] in a for a in args)
output = pathlib.Path(args[args.index("--output") + 1])
body = os.environ["FAKE_LOCK_JSON" if kind == "lock" else "FAKE_CANDIDATE_JSON"]
output.write_text(body)
effective = os.environ.get("FAKE_LOCK_EFFECTIVE", args[-1]) if kind == "lock" else args[-1]
print("200 " + effective, end="")
""",
            encoding="utf-8",
        )
        curl.chmod(0o755)

        py_clock = bin_dir / "python3"
        py_clock.write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
        py_clock.chmod(0o755)

        gh = bin_dir / "gh"
        gh.write_text(
            "#!/bin/sh\nset -eu\n"
            'case "$*" in\n'
            '  *actions/workflows/build.yml*) printf "%s" "$FAKE_WORKFLOW_JSON" ;;\n'
            '  *actions/runs/*) printf "%s" "$FAKE_RUN_JSON" ;;\n'
            "  *) exit 97 ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        gh.chmod(0o755)

        lock = {
            "success": True,
            "errors": [],
            "result": {
                "rules": [
                    {
                        "id": "yuelink-release-versioned-indefinite",
                        "enabled": True,
                        "prefix": "v",
                        "condition": {"type": "Indefinite"},
                    }
                ]
            },
        }
        workflow = {
            "id": 123,
            "name": "Build YueLink",
            "path": ".github/workflows/build.yml",
            "state": "active",
        }
        run = {
            "id": int(RUN_ID),
            "workflow_id": 123,
            "name": "Build YueLink",
            "path": ".github/workflows/build.yml",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "head_branch": "v1.3.14",
            "head_sha": BUILDER,
            "repository": {"full_name": "onesyue/yuelink-ci"},
        }
        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GH_TOKEN": "fake-gh-token",
            "CLOUDFLARE_R2_CONFIG_TOKEN": "super-secret-r2-token",
            "GITHUB_REPOSITORY": "onesyue/yuelink-ci",
            "GITHUB_SHA": BUILDER,
            "GITHUB_REF": "refs/heads/master",
            "GITHUB_RUN_ID": "987654",
            "GITHUB_RUN_ATTEMPT": "1",
            "RUNNER_TEMP": str(root),
            "FAKE_CURL_LOG": str(curl_log),
            "FAKE_CANDIDATE_JSON": cand_bytes.decode(),
            "FAKE_LOCK_JSON": json.dumps(lock),
            "FAKE_WORKFLOW_JSON": json.dumps(workflow),
            "FAKE_RUN_JSON": json.dumps(run),
        }
        return root, digest, env, curl_log

    def _run(self, root: Path, version: str, digest: str, env: dict[str, str]):
        output = root / "proof.json"
        res = subprocess.run(
            [
                "bash",
                str(ROOT / "scripts/create-r2-lock-attestation.sh"),
                version,
                SOURCE,
                digest,
                BUILDER,
                RUN_ID,
                CHALLENGE,
                str(output),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return res, output

    def test_token_never_in_curl_argv_and_valid_run_succeeds(self) -> None:
        root, digest, env, curl_log = self._fixture()
        res, output = self._run(root, "1.3.14", digest, env)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(output.is_file())
        self.assertNotIn("super-secret-r2-token", curl_log.read_text())
        self.assertIn("--disable", curl_log.read_text())
        self.assertIn("--config", curl_log.read_text())

    def test_rejects_leading_zero_version_and_malformed_token(self) -> None:
        root, digest, env, curl_log = self._fixture()
        res, output = self._run(root, "01.3.14", digest, env)
        self.assertEqual(res.returncode, 2)
        self.assertFalse(output.exists())
        self.assertFalse(curl_log.exists())

        for bad_token in ('bad"quote', "bad\\slash", "bad\nline", "bad space"):
            with self.subTest(bad_token=bad_token):
                root2, digest2, env2, _ = self._fixture()
                env2["CLOUDFLARE_R2_CONFIG_TOKEN"] = bad_token
                res2, output2 = self._run(root2, "1.3.14", digest2, env2)
                self.assertEqual(res2.returncode, 2)
                self.assertFalse(output2.exists())

    def test_rejects_signed_candidate_and_multi_doc_json_streams(self) -> None:
        signed = {
            "schemaVersion": 1,
            "version": "1.3.14",
            "channel": "stable",
            "sourceCommit": SOURCE,
            "sig": "ed25519:AAAA",
            "platforms": {f"platform-{i}": {} for i in range(9)},
        }
        root, digest, env, _ = self._fixture(candidate_obj=signed)
        res, output = self._run(root, "1.3.14", digest, env)
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(output.exists())

        for env_key in (
            "FAKE_CANDIDATE_JSON",
            "FAKE_WORKFLOW_JSON",
            "FAKE_RUN_JSON",
            "FAKE_LOCK_JSON",
        ):
            with self.subTest(env_key=env_key):
                root2, digest2, env2, _ = self._fixture()
                env2[env_key] = '{"forged":true}\n' + env2[env_key]
                if env_key == "FAKE_CANDIDATE_JSON":
                    digest2 = hashlib.sha256(env2[env_key].encode()).hexdigest()
                res2, output2 = self._run(root2, "1.3.14", digest2, env2)
                self.assertNotEqual(res2.returncode, 0)
                self.assertFalse(output2.exists())

    def test_rejects_redirected_or_empty_lock_response(self) -> None:
        root, digest, env, _ = self._fixture()
        env["FAKE_LOCK_EFFECTIVE"] = "https://evil.example/lock"
        res, output = self._run(root, "1.3.14", digest, env)
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(output.exists())

        root2, digest2, env2, _ = self._fixture()
        env2["FAKE_LOCK_JSON"] = ""
        res2, output2 = self._run(root2, "1.3.14", digest2, env2)
        self.assertNotEqual(res2.returncode, 0)
        self.assertFalse(output2.exists())


class InstallVerifiedAgeHardeningTests(unittest.TestCase):
    def _setup_work(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        work = Path(temp.name)
        scripts = work / "scripts"
        scripts.mkdir()
        shutil.copyfile(ROOT / "scripts/install-verified-age.sh", scripts / "install-verified-age.sh")
        shutil.copyfile(ROOT / "scripts/constants.py", scripts / "constants.py")
        shims = work / "shims"
        shims.mkdir()
        (shims / "python3").symlink_to(sys.executable)
        download = work / "archive.bin"
        calls = work / "curl.log"
        curl = shims / "curl"
        curl.write_text(
            "#!/bin/bash\nset -eu\n"
            'printf "%s\\n" "$*" >> "$CURL_CALLS"\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = "--output" ]; then cp "$FAKE_ARCHIVE" "$2"; exit 0; fi\n'
            "  shift\n"
            "done\nexit 91\n",
            encoding="utf-8",
        )
        curl.chmod(0o755)
        return work, scripts, shims, download, calls

    def _pin_hash(self, scripts: Path, key: str, digest: str) -> None:
        const_path = scripts / "constants.py"
        text = const_path.read_text(encoding="utf-8")
        old = getattr(CONSTANTS, key)
        const_path.write_text(text.replace(old, digest, 1), encoding="utf-8")

    def _run(self, work: Path, scripts: Path, shims: Path, download: Path, calls: Path,
             runner_os: str, dest: Path):
        env = {
            "PATH": f"{shims}:/usr/bin:/bin",
            "RUNNER_OS": runner_os,
            "RUNNER_ARCH": "X64",
            "RUNNER_TEMP": str(work),
            "FAKE_ARCHIVE": str(download),
            "CURL_CALLS": str(calls),
        }
        return subprocess.run(
            ["/bin/bash", str(scripts / "install-verified-age.sh"), str(dest)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def test_rejects_duplicate_tar_and_zip_members_and_reparse_zip(self) -> None:
        payload = b"#!/bin/sh\necho v1.3.2\n"
        # Duplicate tar member
        work, scripts, shims, download, calls = self._setup_work()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name in ("age/age", "age/age", "age/age-keygen"):
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mode = 0o755
                tf.addfile(info, io.BytesIO(payload))
        raw = buf.getvalue()
        download.write_bytes(raw)
        self._pin_hash(scripts, "AGE_LINUX_AMD64_SHA256", hashlib.sha256(raw).hexdigest())
        res = self._run(work, scripts, shims, download, calls, "Linux", work / "out-tar")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("duplicate tar member", res.stderr)
        self.assertIn("--disable", calls.read_text())
        self.assertIn("--max-filesize", calls.read_text())

        # Duplicate zip member
        work2, scripts2, shims2, download2, calls2 = self._setup_work()
        buf2 = io.BytesIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(buf2, mode="w") as zf:
                zf.writestr("age/age.exe", payload)
                zf.writestr("age/age.exe", b"tampered")
                zf.writestr("age/age-keygen.exe", payload)
        raw2 = buf2.getvalue()
        download2.write_bytes(raw2)
        self._pin_hash(scripts2, "AGE_WINDOWS_AMD64_SHA256", hashlib.sha256(raw2).hexdigest())
        res2 = self._run(work2, scripts2, shims2, download2, calls2, "Windows", work2 / "out-zip")
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("duplicate zip member", res2.stderr)

        # Windows reparse point in zip
        work3, scripts3, shims3, download3, calls3 = self._setup_work()
        buf3 = io.BytesIO()
        with zipfile.ZipFile(buf3, mode="w") as zf:
            zi = zipfile.ZipInfo("age/age.exe")
            zi.external_attr = 0x400
            zf.writestr(zi, payload)
            zf.writestr("age/age-keygen.exe", payload)
        raw3 = buf3.getvalue()
        download3.write_bytes(raw3)
        self._pin_hash(scripts3, "AGE_WINDOWS_AMD64_SHA256", hashlib.sha256(raw3).hexdigest())
        res3 = self._run(work3, scripts3, shims3, download3, calls3, "Windows", work3 / "out-rp")
        self.assertNotEqual(res3.returncode, 0)
        self.assertIn("non-regular zip member", res3.stderr)

    def test_rejects_symlink_destination_dir_and_target_binary(self) -> None:
        payload = b"#!/bin/sh\necho v1.3.2\n"
        work, scripts, shims, download, calls = self._setup_work()
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name in ("age/age", "age/age-keygen"):
                info = tarfile.TarInfo(name)
                info.size = len(payload)
                info.mode = 0o755
                tf.addfile(info, io.BytesIO(payload))
        raw = buf.getvalue()
        download.write_bytes(raw)
        self._pin_hash(scripts, "AGE_LINUX_AMD64_SHA256", hashlib.sha256(raw).hexdigest())

        real_dir = work / "real"
        real_dir.mkdir()
        link_dir = work / "link-dest"
        link_dir.symlink_to(real_dir)
        res = self._run(work, scripts, shims, download, calls, "Linux", link_dir)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("symlinked destination", res.stderr)

        victim = work / "victim"
        victim.write_text("untouched")
        dest_dir = work / "dest-with-link"
        dest_dir.mkdir()
        (dest_dir / "age").symlink_to(victim)
        res2 = self._run(work, scripts, shims, download, calls, "Linux", dest_dir)
        self.assertNotEqual(res2.returncode, 0)
        self.assertIn("symlinked destination binary", res2.stderr)
        self.assertEqual(victim.read_text(), "untouched")


class WindowsDesktopHardeningTests(unittest.TestCase):
    def test_rejects_non_regular_unix_modes_and_nonempty_dir_entries(self) -> None:
        for mode in (stat.S_IFIFO, stat.S_IFCHR, stat.S_IFBLK, stat.S_IFSOCK):
            info = zipfile.ZipInfo("yuelink.exe")
            info.external_attr = mode << 16
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                win_packages.checked_name(info)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            archive = base / "media.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                for name in sorted(win_packages.REQUIRED):
                    zf.writestr(name, b"ok")
                zf.writestr("data\\", b"not-a-real-dir")
            with self.assertRaisesRegex(ValueError, "directory entry"):
                win_packages.extract_verified(archive, base / "out")
            self.assertFalse((base / "out").exists())

    def test_handles_empty_backslash_dir_and_rejects_streaming_size_lie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            good = base / "good.zip"
            with zipfile.ZipFile(good, "w") as zf:
                zf.writestr("data\\", b"")
                for name in sorted(win_packages.REQUIRED):
                    zf.writestr(name, b"payload")
            win_packages.extract_verified(good, base / "ok-out", quiet=True)
            self.assertTrue((base / "ok-out" / "data" / "app.so").is_file())

            # Forge a zip whose central directory inflates file_size (1000 vs actual 2 bytes,
            # valid CRC32 for the 2-byte stream): Python's zipfile accepts it silently, so
            # extract_verified's exact byte accounting must reject it and leave no target dir.
            forged = base / "forged.zip"
            with zipfile.ZipFile(forged, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for name in sorted(win_packages.REQUIRED):
                    zf.writestr(name, b"ok")
            raw = bytearray(forged.read_bytes())
            cd_sig = b"PK\x01\x02"
            pos = 0
            patched = False
            while True:
                idx = raw.find(cd_sig, pos)
                if idx < 0:
                    break
                name_len = struct.unpack_from("<H", raw, idx + 28)[0]
                fname = bytes(raw[idx + 46 : idx + 46 + name_len])
                if fname == b"yuelink.exe":
                    struct.pack_into("<I", raw, idx + 24, 1000)
                    patched = True
                    break
                pos = idx + 4
            self.assertTrue(patched)
            forged.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "payload size mismatch"):
                win_packages.extract_verified(forged, base / "bad-out", quiet=True)
            self.assertFalse((base / "bad-out").exists())

            # Also verify a mid-extraction cumulative cap breach leaves no partial target tree.
            with (
                patch.dict(win_packages.LIMITS, {"DESKTOP_PACKAGE_MAX_BYTES": 1}),
                self.assertRaisesRegex(ValueError, "payload size"),
            ):
                win_packages.extract_verified(good, base / "cap-out", quiet=True)
            self.assertFalse((base / "cap-out").exists())

    def test_fetch_rejects_off_host_redirect_and_symlink_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "file.bin"
            dest.write_bytes(b"data")
            bad_proc = subprocess.CompletedProcess(
                ["curl.exe"], 0, stdout="https://evil.example/file.bin", stderr=""
            )
            with patch.object(win_packages.subprocess, "run", return_value=bad_proc):
                with self.assertRaisesRegex(ValueError, "reviewed CDN origin"):
                    win_packages.fetch(f"https://{BRAND.ASSET_HOST}/file.bin", dest, 1024)

            victim = base / "victim"
            victim.write_bytes(b"keep")
            link = base / "link.bin"
            link.symlink_to(victim)
            with self.assertRaisesRegex(ValueError, "unsafe Windows media"):
                win_packages.fetch(f"https://{BRAND.ASSET_HOST}/file.bin", link, 1024)

    def test_packages_rejects_symlink_floor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            real = work / "real.json"
            real.write_bytes(b"manifest")
            link = work / "floor-link"
            link.symlink_to(real)
            policy = {"MINIMUM_MANIFEST": link, "verify": Mock(return_value={})}
            with (
                patch.object(
                    win_packages.runpy,
                    "run_path",
                    side_effect=[{"URL_UPDATE_MANIFEST": "m"}, policy],
                ),
                patch.object(
                    win_packages,
                    "fetch",
                    side_effect=lambda url, path, cap: path.write_bytes(b"manifest"),
                ),
                self.assertRaisesRegex(ValueError, "missing or unsafe"),
            ):
                win_packages._packages(work, "portable", quiet=True)


class ReplayFloorAndCandidateHardeningTests(unittest.TestCase):
    def test_advance_floor_rejects_corrupt_or_misnamed_older_archive(self) -> None:
        fix = ROOT / "tests/fixtures"
        v210 = (fix / "update-manifest-v1.3.210.json").read_bytes()
        v211 = (fix / "update-manifest-v1.3.211.json").read_bytes()
        current = (fix / "update-manifest-v1.json").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "update-manifest-v1.3.210.json").write_bytes(v210)
            # An older-named archive carrying corrupt bytes must fail even though v1.3.210 is newer by filename.
            (root / "update-manifest-v1.0.0.json").write_bytes(b"{")
            with self.assertRaises(ADVANCE_FLOOR.Refusal) as caught:
                ADVANCE_FLOOR.plan(current, floor_raw=v211, fixtures=root)
            self.assertEqual(caught.exception.issue, "invalid_archive")

            # An older-named archive carrying a newer signed manifest (v1.3.211) must also fail.
            (root / "update-manifest-v1.0.0.json").write_bytes(v211)
            with self.assertRaises(ADVANCE_FLOOR.Refusal) as caught2:
                ADVANCE_FLOOR.plan(current, floor_raw=v211, fixtures=root)
            self.assertEqual(caught2.exception.issue, "invalid_archive")

    def test_apply_plan_rechecks_archives_under_lock(self) -> None:
        fix = ROOT / "tests/fixtures"
        v210 = (fix / "update-manifest-v1.3.210.json").read_bytes()
        v211 = (fix / "update-manifest-v1.3.211.json").read_bytes()
        current = (fix / "update-manifest-v1.json").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            floor = root / ADVANCE_FLOOR.FLOOR.name
            floor.write_bytes(v211)
            (root / "update-manifest-v1.3.210.json").write_bytes(v210)
            writes = ADVANCE_FLOOR.plan(current, floor_raw=v211, fixtures=root)
            # Tamper with an existing archive after plan() but before apply_plan().
            (root / "update-manifest-v1.3.210.json").write_bytes(b"{corrupt")
            with (
                patch.object(ADVANCE_FLOOR, "FIXTURES", root),
                patch.object(ADVANCE_FLOOR, "FLOOR", floor),
                self.assertRaises(ADVANCE_FLOOR.Refusal),
            ):
                ADVANCE_FLOOR.apply_plan(writes, v211)
            self.assertEqual(floor.read_bytes(), v211)

    def test_release_candidate_rejects_expired_live_root_and_off_host_redirect(self) -> None:
        # Build a signed manifest newer than current floor but already expired.
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            priv = td / "key.pem"
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(priv)],
                check=True,
                capture_output=True,
            )
            pub_der = subprocess.check_output(
                ["openssl", "pkey", "-in", str(priv), "-pubout", "-outform", "DER"]
            )
            pub_b64 = base64.b64encode(pub_der[-32:]).decode()

            now = datetime.now(timezone.utc).replace(microsecond=0)
            published = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            expired = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            body = {
                "schemaVersion": 1,
                "keyId": VERIFIER.CURRENT_KEY_ID,
                "version": "9.9.9",
                "channel": "stable",
                "publishedAt": published,
                "expiresAt": expired,
                "releaseUrl": VERIFIER.RELEASE_URL,
                "notes": "Expired live root",
                "platforms": {
                    k: {
                        "url": f"https://{VERIFIER.ASSET_HOST}/v9.9.9/YueLink-9.9.9-{v}",
                        "sha256": "a" * 64,
                    }
                    for k, v in VERIFIER.EXPECTED_PLATFORM_ARTIFACTS.items()
                },
            }
            payload_file = td / "payload"
            payload_file.write_bytes(
                b"yueto:update-manifest:v1\n"
                + json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            )
            sig = subprocess.check_output(
                ["openssl", "pkeyutl", "-sign", "-inkey", str(priv), "-rawin", "-in", str(payload_file)]
            )
            expired_raw = json.dumps({**body, "sig": "ed25519:" + base64.b64encode(sig).decode()}).encode()

            floor_raw = (ROOT / "tests/fixtures/update-manifest-v1.json").read_bytes()

            def fake_verify(raw, *, valid_at=None):
                with patch.object(VERIFIER, "CURRENT_PUBLIC_KEY_B64", pub_b64):
                    m = VERIFIER._verify_signed_manifest(raw)
                    VERIFIER._validate_manifest_policy(m, now=valid_at)
                    if valid_at is not None:
                        VERIFIER._enforce_live_expiry(m, valid_at)
                    return m

            with (
                patch.object(candidate, "read_live_manifest", return_value=expired_raw),
                patch.object(candidate.runpy, "run_path", return_value={"verify": fake_verify}),
                self.assertRaisesRegex(ValueError, "expired"),
            ):
                candidate.live_tag()

            # Off-host redirect in read_live_manifest
            bad_curl = subprocess.CompletedProcess(
                ["curl"], 0, stdout="https://evil.example/update.json", stderr=""
            )
            with patch.object(candidate.subprocess, "run", return_value=bad_curl):
                with self.assertRaisesRegex(ValueError, "reviewed CDN origin"):
                    candidate.read_live_manifest()

            # Symlinked abandoned_tags.json
            real_abandoned = td / "abandoned.json"
            real_abandoned.write_text('{"schema":1,"abandoned":[]}')
            link_abandoned = td / "abandoned-link.json"
            link_abandoned.symlink_to(real_abandoned)
            with self.assertRaisesRegex(ValueError, "invalid abandoned"):
                candidate.abandoned_tags(link_abandoned)

            # Pagination cap in pages()
            full_page = {"jobs": [{"id": i} for i in range(candidate.PAGE_SIZE)]}
            with (
                patch.object(candidate, "github", return_value=full_page),
                self.assertRaisesRegex(candidate.ReceiptError, "pagination exhausted"),
            ):
                list(candidate.pages("runs/1/attempts/1/jobs", "jobs"))


class TagAndSourceVersionHardeningTests(unittest.TestCase):
    def test_resolve_release_tag_rejects_mismatched_ref_and_multidoc_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text(
                "#!/bin/sh\nset -eu\n"
                'case "$*" in\n'
                '  *git/ref/tags/*) printf "%s" "$FAKE_REF_JSON" ;;\n'
                '  *git/tags/*) printf "%s" "$FAKE_TAG_JSON" ;;\n'
                "  *) exit 97 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            gh.chmod(0o755)
            good_tag = json.dumps(
                {
                    "tag": "v1.3.14",
                    "object": {"type": "commit", "sha": BUILDER},
                    "message": f"ATTESTED_SOURCE_COMMIT={SOURCE}\nSOURCE_ATTESTATION_RUN_ID=99\n",
                    "verification": {"verified": True, "reason": "valid"},
                }
            )
            base_env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "FAKE_REF_JSON": json.dumps(
                    {"ref": "refs/tags/v1.3.14", "object": {"type": "tag", "sha": TAG_OBJECT}}
                ),
                "FAKE_TAG_JSON": good_tag,
            }
            ok = subprocess.run(
                ["bash", str(ROOT / "scripts/resolve-release-tag.sh"), "v1.3.14", BUILDER],
                env=base_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)

            # Mismatched .ref in git/ref/tags response
            bad_ref = {
                **base_env,
                "FAKE_REF_JSON": json.dumps(
                    {"ref": "refs/tags/v1.3.99", "object": {"type": "tag", "sha": TAG_OBJECT}}
                ),
            }
            res_ref = subprocess.run(
                ["bash", str(ROOT / "scripts/resolve-release-tag.sh"), "v1.3.14", BUILDER],
                env=bad_ref,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_ref.returncode, 0)

            # Multi-document JSON stream in tag object response
            bad_multi = {**base_env, "FAKE_TAG_JSON": '{"forged":true}\n' + good_tag}
            for args in (["v1.3.14", BUILDER], ["v1.3.14"]):
                with self.subTest(args=args):
                    res_multi = subprocess.run(
                        ["bash", str(ROOT / "scripts/resolve-release-tag.sh"), *args],
                        env=bad_multi,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(res_multi.returncode, 0)

    def test_verify_source_version_rejects_git_symlink_pubspec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "src"
            repo.mkdir()
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.invalid",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.invalid",
            }
            subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
            # Commit pubspec.yaml as a git symlink (mode 120000) whose target text looks like a valid version!
            (repo / "pubspec.yaml").symlink_to("version: 1.3.14+1")
            (repo / "CHANGELOG.md").write_text("## v1.3.14\n- ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "pubspec.yaml", "CHANGELOG.md"], env=env, check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "symlink pubspec"],
                env=env,
                check=True,
            )
            sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            subprocess.run(
                ["git", "-C", str(repo), "-c", "tag.gpgSign=false", "tag", "-a", "v1.3.14", "-m", "tag"],
                env=env,
                check=True,
            )

            # Intercept git verify-tag via shim so we test read_source_file's ls-tree blob check directly.
            shims = root / "shims"
            shims.mkdir()
            real_git = shutil.which("git")
            assert real_git
            git_shim = shims / "git"
            git_shim.write_text(
                f"#!/bin/sh\n"
                f'for arg in "$@"; do\n'
                f'  if [ "$arg" = "verify-tag" ]; then exit 0; fi\n'
                f"done\n"
                f'exec "{real_git}" "$@"\n',
                encoding="utf-8",
            )
            git_shim.chmod(0o755)
            res = subprocess.run(
                ["bash", str(ROOT / "scripts/verify-source-version.sh"), "--json", str(repo), "v1.3.14", sha],
                env={**os.environ, "PATH": f"{shims}:{os.environ['PATH']}"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            report = json.loads(res.stdout)
            self.assertEqual(report["stage"], "pubspec_read")
            self.assertFalse(report["ok"])


class PublishWorkflowHardeningTests(unittest.TestCase):
    def test_publish_workflow_hardens_builder_checkout_checksums_and_receipt(self) -> None:
        workflow = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8"))
        steps = {step["name"]: step for step in workflow["jobs"]["release"]["steps"] if "name" in step}

        recheck = steps["Recheck release admission before publication"]
        self.assertEqual(recheck["env"]["WORKFLOW_SHA"], "${{ github.workflow_sha }}")
        self.assertIn('git -C .release-builder rev-parse HEAD', recheck["run"])
        self.assertIn('[ "$BUILDER" = "$WORKFLOW_SHA" ]', recheck["run"])

        sums = steps["Generate .sha256 sidecars + consolidated SHA256SUMS"]["run"]
        self.assertIn("set -euo pipefail", sums)
        self.assertIn("LC_ALL=C", sums)
        self.assertIn('[[ "$digest" =~ ^[0-9a-f]{64}$ ]]', sums)
        self.assertIn('[ -L "$f" ]', sums)
        self.assertIn('[ -L "$s" ]', sums)

        notes = steps["Generate release notes"]["run"]
        self.assertIn("set -euo pipefail", notes)

        promote = steps["Sign root manifest and promote (in-pipeline)"]["run"]
        self.assertIn("receipt_path.is_symlink()", promote)
        self.assertIn("object_pairs_hook=unique_object", promote)


if __name__ == "__main__":
    unittest.main()
