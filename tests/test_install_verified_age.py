"""Offline tests for the SHA-256-verified multi-platform age binary installer."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONSTANTS_SPEC = importlib.util.spec_from_file_location(
    "age_constants", ROOT / "scripts/constants.py"
)
assert CONSTANTS_SPEC and CONSTANTS_SPEC.loader
CONSTANTS = importlib.util.module_from_spec(CONSTANTS_SPEC)
CONSTANTS_SPEC.loader.exec_module(CONSTANTS)


class InstallVerifiedAgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.scripts = self.work / "scripts"
        self.scripts.mkdir()
        shutil.copyfile(ROOT / "scripts/install-verified-age.sh", self.scripts / "install-verified-age.sh")
        self.constants_copy = self.scripts / "constants.py"
        self.constants_copy.write_text(
            (ROOT / "scripts/constants.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        self.shims = self.work / "shims"
        self.shims.mkdir()
        (self.shims / "python3").symlink_to(sys.executable)
        self.download = self.work / "archive.bin"
        self.calls = self.work / "curl_calls.txt"
        curl_shim = self.shims / "curl"
        curl_shim.write_text(
            "#!/bin/bash\n"
            "set -eu\n"
            'printf "%s\\n" "$*" >> "$CURL_CALLS"\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  if [ "$1" = "--output" ]; then cp "$FAKE_ARCHIVE" "$2"; exit 0; fi\n'
            "  shift\n"
            "done\n"
            "exit 91\n",
            encoding="utf-8",
        )
        curl_shim.chmod(0o755)

    def _replace_hash(self, key: str, digest: str) -> None:
        text = (ROOT / "scripts/constants.py").read_text(encoding="utf-8")
        old = getattr(CONSTANTS, key)
        updated = text.replace(old, digest, 1)
        self.assertNotEqual(updated, text)
        self.constants_copy.write_text(updated, encoding="utf-8")

    def _build_archive(self, fmt: str, ext: str, reported_version: str = "v1.3.2") -> str:
        payload = f"#!/bin/sh\necho {reported_version}\n".encode()
        if fmt == "tar.gz":
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as bundle:
                for member_name in (f"age/age{ext}", f"age/age-keygen{ext}"):
                    info = tarfile.TarInfo(member_name)
                    info.size = len(payload)
                    info.mode = 0o755
                    bundle.addfile(info, io.BytesIO(payload))
            raw = buf.getvalue()
        else:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, mode="w") as bundle:
                for member_name in (f"age/age{ext}", f"age/age-keygen{ext}"):
                    bundle.writestr(member_name, payload)
            raw = buf.getvalue()
        self.download.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def _run(self, runner_os: str, runner_arch: str, dest: Path, github_path: Path | None = None):
        env = {
            "PATH": f"{self.shims}:/usr/bin:/bin",
            "RUNNER_OS": runner_os,
            "RUNNER_ARCH": runner_arch,
            "RUNNER_TEMP": str(self.work),
            "FAKE_ARCHIVE": str(self.download),
            "CURL_CALLS": str(self.calls),
        }
        if github_path is not None:
            env["GITHUB_PATH"] = str(github_path)
        return subprocess.run(
            ["/bin/bash", str(self.scripts / "install-verified-age.sh"), str(dest)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def test_recorded_upstream_pins_are_64_hex_for_all_platforms(self) -> None:
        self.assertEqual(CONSTANTS.AGE_VERSION, "v1.3.2")
        keys = (
            "AGE_LINUX_AMD64_SHA256",
            "AGE_LINUX_ARM64_SHA256",
            "AGE_DARWIN_AMD64_SHA256",
            "AGE_DARWIN_ARM64_SHA256",
            "AGE_WINDOWS_AMD64_SHA256",
            "AGE_WINDOWS_ARM64_SHA256",
        )
        digests = [getattr(CONSTANTS, key) for key in keys]
        self.assertEqual(len(set(digests)), len(keys))
        for digest in digests:
            self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_all_supported_platforms_verify_and_extract_both_tools(self) -> None:
        cases = (
            ("Linux", "X64", "tar.gz", "", "AGE_LINUX_AMD64_SHA256", "age-v1.3.2-linux-amd64.tar.gz"),
            ("Linux", "ARM64", "tar.gz", "", "AGE_LINUX_ARM64_SHA256", "age-v1.3.2-linux-arm64.tar.gz"),
            ("macOS", "X64", "tar.gz", "", "AGE_DARWIN_AMD64_SHA256", "age-v1.3.2-darwin-amd64.tar.gz"),
            ("macOS", "ARM64", "tar.gz", "", "AGE_DARWIN_ARM64_SHA256", "age-v1.3.2-darwin-arm64.tar.gz"),
            ("Windows", "X64", "zip", ".exe", "AGE_WINDOWS_AMD64_SHA256", "age-v1.3.2-windows-amd64.zip"),
        )
        for runner_os, runner_arch, fmt, ext, key, expected_asset in cases:
            with self.subTest(os=runner_os, arch=runner_arch):
                self.calls.unlink(missing_ok=True)
                digest = self._build_archive(fmt, ext)
                self._replace_hash(key, digest)
                dest = self.work / f"dest-{runner_os}-{runner_arch}"
                gh_path = self.work / f"ghpath-{runner_os}-{runner_arch}"
                result = self._run(runner_os, runner_arch, dest, gh_path)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((dest / f"age{ext}").is_file())
                self.assertTrue((dest / f"age-keygen{ext}").is_file())
                self.assertTrue(os.access(dest / f"age{ext}", os.X_OK))
                self.assertTrue(os.access(dest / f"age-keygen{ext}", os.X_OK))
                self.assertIn(expected_asset, self.calls.read_text(encoding="utf-8"))
                self.assertEqual(
                    Path(gh_path.read_text(encoding="utf-8").strip()).resolve(),
                    dest.resolve(),
                )

    def test_checksum_mismatch_fails_closed_before_extraction(self) -> None:
        self._build_archive("tar.gz", "")
        self._replace_hash("AGE_LINUX_AMD64_SHA256", "0" * 64)
        dest = self.work / "dest-bad-hash"
        gh_path = self.work / "ghpath-bad"
        result = self._run("Linux", "X64", dest, gh_path)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertFalse((dest / "age").exists())
        self.assertFalse((dest / "age-keygen").exists())
        self.assertFalse(gh_path.exists())

    def test_wrong_binary_version_or_unsupported_platform_fails_closed(self) -> None:
        digest = self._build_archive("tar.gz", "", reported_version="v0.0.0")
        self._replace_hash("AGE_LINUX_AMD64_SHA256", digest)
        dest = self.work / "dest-bad-ver"
        bad_ver = self._run("Linux", "X64", dest)
        self.assertNotEqual(bad_ver.returncode, 0)
        self.assertIn("unexpected version", bad_ver.stderr)

        self.calls.unlink(missing_ok=True)
        bad_os = self._run("Plan9", "X64", self.work / "dest-plan9")
        self.assertNotEqual(bad_os.returncode, 0)
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
