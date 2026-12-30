"""Regression tests for EVO-199 checksum and release asset hardening."""

from __future__ import annotations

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
import zipfile
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_PKG_TESTS = _load("evo199_pkg_helpers", ROOT / "tests/test_packaging_icons.py")
make_ico_with_png_frames = _PKG_TESTS.make_ico_with_png_frames
make_png = _PKG_TESTS.make_png


INSTALL_FLUTTER = _load(
    "evo199_install_flutter_sdk",
    ROOT / ".github/actions/setup-flutter/install_flutter_sdk.py",
)
GITLEAKS = _load("evo199_gitleaks_scan", ROOT / "scripts/gitleaks_scan.py")
PACKAGING = _load("evo199_check_packaging_icons", ROOT / "scripts/check_packaging_icons.py")
STABLE_PREFLIGHT = _load("evo199_stable_preflight", ROOT / "scripts/stable_preflight.py")


def _make_ico_with_dib(width: int, height: int, *, dib_width: int, dib_height: int) -> bytes:
    header = struct.pack("<HHH", 0, 1, 1)
    dib = struct.pack("<IiiHHIIiiII", 40, dib_width, dib_height, 1, 32, 0, 0, 0, 0, 0, 0)
    offset = 6 + 16
    dim_w = 0 if width == 256 else width
    dim_h = 0 if height == 256 else height
    entry = struct.pack("<BBBBHHII", dim_w, dim_h, 0, 0, 1, 32, len(dib), offset)
    return header + entry + dib


class FlutterSdkInstallerHardeningTests(unittest.TestCase):
    def test_safe_identity_token_rejects_traversal_and_separators(self) -> None:
        for bad in ("", ".", "..", "../escape", "Linux/x", "Win\\x", "Linux\x00", "Linux X64"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                INSTALL_FLUTTER._safe_identity_token(bad, "runner OS")
        self.assertEqual(INSTALL_FLUTTER._safe_identity_token("Linux", "runner OS"), "Linux")
        self.assertEqual(INSTALL_FLUTTER._safe_identity_token("ARM64", "runner arch"), "ARM64")

    def test_main_rejects_traversal_runner_identity_before_touching_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim"
            victim.mkdir()
            (victim / "keep.txt").write_text("safe", encoding="utf-8")
            env = {
                "YUE_FLUTTER_VERSION": "3.47.8",
                "YUE_FLUTTER_RUNNER_OS": "../../victim",
                "YUE_FLUTTER_RUNNER_ARCH": "X64",
                "YUE_FLUTTER_TOOL_CACHE": str(root / "cache"),
            }
            with mock.patch.dict(os.environ, env, clear=False):
                with self.assertRaises(SystemExit):
                    INSTALL_FLUTTER.main()
            self.assertTrue((victim / "keep.txt").is_file())

    def test_safe_member_and_link_reject_drive_relative_and_control_chars(self) -> None:
        for unsafe in ("C:escape", "D:nested/file", "flutter/\x00bin", "flutter/\nbin"):
            with self.subTest(unsafe=unsafe):
                self.assertFalse(INSTALL_FLUTTER._safe_member(unsafe))
                self.assertFalse(
                    INSTALL_FLUTTER._safe_tar_link("flutter/bin/a", unsafe, hard_link=False)
                )

    def test_inspect_archive_zip_validates_symlinks_reparse_and_special_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # Legitimate internal relative symlink is allowed.
            ok_zip = base / "ok.zip"
            with zipfile.ZipFile(ok_zip, "w") as zf:
                info = zipfile.ZipInfo("flutter/bin/link")
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, "../lib/target")
            INSTALL_FLUTTER.inspect_archive(ok_zip)

            # Escaping relative symlink, absolute symlink, reparse point, and FIFO are rejected.
            cases = [
                ("escaping-symlink", (stat.S_IFLNK | 0o777) << 16, b"../../../etc/passwd"),
                ("absolute-symlink", (stat.S_IFLNK | 0o777) << 16, b"/etc/passwd"),
                ("reparse-point", 0x400, b"data"),
                ("fifo-special", (stat.S_IFIFO | 0o644) << 16, b""),
            ]
            for label, attr, payload in cases:
                with self.subTest(label=label):
                    bad_zip = base / f"{label}.zip"
                    with zipfile.ZipFile(bad_zip, "w") as zf:
                        info = zipfile.ZipInfo("flutter/bin/item")
                        info.external_attr = attr
                        zf.writestr(info, payload)
                    with self.assertRaises(SystemExit):
                        INSTALL_FLUTTER.inspect_archive(bad_zip)

    def test_download_enforces_size_cap_status_and_removes_partial_file(self) -> None:
        url = "https://example.test/sdk.zip"
        good_digest = hashlib.sha256(b"payload").hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "sdk.zip"

            # Mismatch removes partial destination.
            with mock.patch.object(INSTALL_FLUTTER.urllib.request, "urlopen") as urlopen:
                resp = urlopen.return_value.__enter__.return_value
                resp.geturl.return_value = url
                resp.status = 200
                resp.read.side_effect = [b"wrong", b""]
                with self.assertRaises(SystemExit):
                    INSTALL_FLUTTER.download(url, dest, good_digest)
            self.assertFalse(dest.exists())

            # Non-200 HTTP status is rejected.
            with mock.patch.object(INSTALL_FLUTTER.urllib.request, "urlopen") as urlopen:
                resp = urlopen.return_value.__enter__.return_value
                resp.geturl.return_value = url
                resp.status = 206
                resp.read.side_effect = [b"payload", b""]
                with self.assertRaises(SystemExit):
                    INSTALL_FLUTTER.download(url, dest, good_digest)
            self.assertFalse(dest.exists())

            # Oversized stream is aborted and unlinked.
            with (
                mock.patch.object(INSTALL_FLUTTER, "SDK_DOWNLOAD_MAX_BYTES", 4),
                mock.patch.object(INSTALL_FLUTTER.urllib.request, "urlopen") as urlopen,
            ):
                resp = urlopen.return_value.__enter__.return_value
                resp.geturl.return_value = url
                resp.status = 200
                resp.read.side_effect = [b"12345", b""]
                with self.assertRaises(SystemExit):
                    INSTALL_FLUTTER.download(url, dest, good_digest)
            self.assertFalse(dest.exists())

            # Symlinked destination is rejected.
            outside = Path(tmp) / "outside"
            outside.write_text("keep", encoding="utf-8")
            dest.symlink_to(outside)
            with self.assertRaises(SystemExit):
                INSTALL_FLUTTER.download(url, dest, good_digest)
            self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def test_valid_cached_sdk_rejects_symlinks_duplicate_keys_and_oversize(self) -> None:
        expected = INSTALL_FLUTTER.receipt("3.47.8", "Linux", "X64", "a" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "sdk"
            (target / "bin").mkdir(parents=True)
            (target / "bin/flutter").write_text("ok", encoding="utf-8")
            receipt_path = target / INSTALL_FLUTTER.RECEIPT_NAME
            receipt_path.write_text(json.dumps(expected), encoding="utf-8")
            self.assertTrue(INSTALL_FLUTTER.valid_cached_sdk(target, expected, "Linux"))

            # Duplicate JSON key in receipt fails closed.
            receipt_path.write_text(
                '{"schema":"yue-flutter-sdk-v1","schema":"yue-flutter-sdk-v1"}',
                encoding="utf-8",
            )
            self.assertFalse(INSTALL_FLUTTER.valid_cached_sdk(target, expected, "Linux"))

            # Symlinked receipt fails closed.
            real_receipt = root / "real.json"
            real_receipt.write_text(json.dumps(expected), encoding="utf-8")
            receipt_path.unlink()
            receipt_path.symlink_to(real_receipt)
            self.assertFalse(INSTALL_FLUTTER.valid_cached_sdk(target, expected, "Linux"))

            # Symlinked target directory fails closed.
            link_target = root / "sdk-link"
            link_target.symlink_to(target)
            receipt_path.unlink()
            receipt_path.write_text(json.dumps(expected), encoding="utf-8")
            self.assertFalse(INSTALL_FLUTTER.valid_cached_sdk(link_target, expected, "Linux"))


class GitleaksChecksumAndExtractionTests(unittest.TestCase):
    def _make_tar_gz(self, path: Path, members: list[tuple[str, bytes, int]]) -> str:
        with tarfile.open(path, "w:gz") as bundle:
            for name, content, kind in members:
                info = tarfile.TarInfo(name=name)
                if kind == tarfile.SYMTYPE:
                    info.type = tarfile.SYMTYPE
                    info.linkname = content.decode("utf-8")
                    bundle.addfile(info)
                else:
                    info.type = kind
                    info.size = len(content)
                    bundle.addfile(info, io.BytesIO(content))
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_install_rejects_duplicate_symlink_and_empty_gitleaks_members(self) -> None:
        cases = [
            ("valid-dot-slash", [("./gitleaks", b"#!/bin/sh\n", tarfile.REGTYPE)], True),
            (
                "duplicate-members",
                [("gitleaks", b"one", tarfile.REGTYPE), ("./gitleaks", b"two", tarfile.REGTYPE)],
                False,
            ),
            ("symlink-member", [("gitleaks", b"/bin/sh", tarfile.SYMTYPE)], False),
            ("empty-member", [("gitleaks", b"", tarfile.REGTYPE)], False),
        ]
        for label, members, should_pass in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                archive_name = f"gitleaks_{GITLEAKS._LIMITS['GITLEAKS_VERSION']}_linux_x64.tar.gz"
                archive_path = work / archive_name
                digest = self._make_tar_gz(archive_path, members)
                patched_limits = {
                    **GITLEAKS._LIMITS,
                    "GITLEAKS_LINUX_X64_SHA256": digest,
                }
                with (
                    mock.patch.object(GITLEAKS, "_LIMITS", patched_limits),
                    mock.patch.object(GITLEAKS, "_download", return_value=None),
                ):
                    if should_pass:
                        binary = GITLEAKS._install(work)
                        self.assertTrue(binary.is_file())
                        self.assertEqual(binary.read_bytes(), b"#!/bin/sh\n")
                    else:
                        with self.assertRaises(GITLEAKS.GateError):
                            GITLEAKS._install(work)

    def test_download_passes_hardened_curl_flags_and_rejects_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "archive.tar.gz"
            observed_argv: list[str] = []

            def fake_run(argv, cwd, timeout):
                observed_argv.extend(argv)
                dest.write_bytes(b"ok")
                return subprocess.CompletedProcess(argv, 0, "", "")

            with mock.patch.object(GITLEAKS, "_run", side_effect=fake_run):
                GITLEAKS._download("https://example.test/gitleaks.tar.gz", dest)
            self.assertIn("--disable", observed_argv)
            self.assertIn("--max-filesize", observed_argv)
            self.assertEqual(observed_argv[-2:], ["--", "https://example.test/gitleaks.tar.gz"])

            # Symlink destination is refused before invoking curl.
            link = Path(tmp) / "link.tar.gz"
            link.symlink_to(dest)
            with self.assertRaises(GITLEAKS.GateError):
                GITLEAKS._download("https://example.test/gitleaks.tar.gz", link)

    def test_event_payload_and_config_reject_symlinks_duplicate_keys_and_nan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.json"
            real.write_text('{"before":"' + "a" * 40 + '"}', encoding="utf-8")
            link = root / "event.json"
            link.symlink_to(real)
            with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(link)}):
                with self.assertRaises(GITLEAKS.EventError):
                    GITLEAKS._event_payload()

            for bad in (
                '{"before":"' + "a" * 40 + '","before":"' + "b" * 40 + '"}',
                '{"before":NaN}',
            ):
                real.write_text(bad, encoding="utf-8")
                with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(real)}):
                    with self.assertRaises(GITLEAKS.EventError):
                        GITLEAKS._event_payload()

            # Symlinked .gitleaks.toml fails closed.
            cfg = root / "cfg.toml"
            cfg.write_text('title = "fixture"\n', encoding="utf-8")
            (root / ".gitleaks.toml").symlink_to(cfg)
            with self.assertRaises(GITLEAKS.GateError):
                GITLEAKS.scan(["true"], root)


class PackagingIconAndPreflightHardeningTests(unittest.TestCase):
    def test_source_path_rejects_intermediate_directory_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real_assets"
            real_dir.mkdir()
            (real_dir / "icon.png").write_bytes(make_png(32, 32))
            (root / "assets").symlink_to(real_dir)
            with self.assertRaisesRegex(PACKAGING.PackagingIconError, "PACKAGING-ICON-SYMLINK"):
                PACKAGING._source_path(root, "assets/icon.png")

    def test_ico_frame_sizes_and_dib_dimensions_are_verified(self) -> None:
        # Matching DIB header (biHeight == 2 * dim_h) succeeds.
        good_dib = _make_ico_with_dib(32, 32, dib_width=32, dib_height=64)
        frames = PACKAGING._parse_ico_frames(good_dib, "good.ico")
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][:2], (32, 32))

        # Mismatched DIB dimensions fail closed.
        bad_dib = _make_ico_with_dib(32, 32, dib_width=16, dib_height=64)
        with self.assertRaisesRegex(PACKAGING.PackagingIconError, "ICO DIB frame 0 dimensions disagree"):
            PACKAGING._parse_ico_frames(bad_dib, "bad.ico")

        # Declared manifest sizes mismatch actual ICO frames.
        ico_bytes = make_ico_with_png_frames((16, 32))
        entry = {"path": "icon.ico", "variant": "squircle", "sizes": [16, 32, 256]}
        with self.assertRaisesRegex(PACKAGING.PackagingIconError, "ICO sizes differ from manifest"):
            PACKAGING._verify_ico_sizes(PACKAGING._parse_ico_frames(ico_bytes, "icon.ico"), entry, "icon.ico")

    def test_stable_preflight_rejects_symlink_and_duplicate_catalog_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            iconset = root / "macos/Runner/Assets.xcassets/AppIcon.appiconset"
            iconset.mkdir(parents=True)
            (root / "assets").mkdir()
            (root / "assets/icon.png").write_bytes(make_png(1024, 1024))
            real_contents = root / "contents.json"
            real_contents.write_text('{"images":[]}', encoding="utf-8")
            (iconset / "Contents.json").symlink_to(real_contents)
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with self.assertRaisesRegex(ValueError, "missing or symlinked"):
                    STABLE_PREFLIGHT.check_packaging_assets()

                (iconset / "Contents.json").unlink()
                (iconset / "Contents.json").write_text(
                    '{"images":[],"images":[{"filename":"app_icon_16.png"}]}',
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                    STABLE_PREFLIGHT.check_packaging_assets()
            finally:
                os.chdir(old_cwd)


class WorkflowAndWindowsAssetChecksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        matrix = yaml.safe_load((ROOT / ".github/workflows/build-matrix.yml").read_text(encoding="utf-8"))
        cls.matrix_steps = {
            step["name"]: step["run"]
            for step in matrix["jobs"]["build"]["steps"]
            if "name" in step and "run" in step
        }
        cls.osv = yaml.safe_load((ROOT / ".github/workflows/osv-scan.yml").read_text(encoding="utf-8"))
        cls.osv_steps = {
            step["name"]: step["run"]
            for step in cls.osv["jobs"]["scan"]["steps"]
            if "name" in step and "run" in step
        }

    def test_osv_scan_workflow_hardens_curl_staging_and_tools_pin(self) -> None:
        install = self.osv_steps["Install pinned OSV Scanner"]
        for marker in (
            "umask 077",
            'mktemp -d "${RUNNER_TEMP:?}/osv-scanner.XXXXXXXX"',
            "--disable",
            "--proto '=https' --proto-redir '=https' --tlsv1.2",
            "--connect-timeout 10 --max-time 120",
            "--max-filesize 134217728",
            'sha256sum --check --strict',
            'install -m 0755 "$staged" "$binary"',
            '[ ! -L "$binary" ]',
        ):
            self.assertIn(marker, install)
        self.assertLess(
            install.index("sha256sum --check --strict"),
            install.index('install -m 0755 "$staged" "$binary"'),
        )
        scan = self.osv_steps["Scan and enforce dependency policy"]
        self.assertIn('[ "$(git -C tools rev-parse HEAD)" = "$GITHUB_SHA" ]', scan)

    def test_build_matrix_android_apk_checks_enforce_exact_four_apk_inventory(self) -> None:
        version = "1.2.3"
        expected_names = [
            f"YueLink-{version}-android-arm64-v8a.apk",
            f"YueLink-{version}-android-armeabi-v7a.apk",
            f"YueLink-{version}-android-universal.apk",
            f"YueLink-{version}-android-x86_64.apk",
        ]
        sign_script = self.matrix_steps["Verify APK signature is the pinned release key"]
        media_script = self.matrix_steps["Verify packaged Android media and 16 KB alignment"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            dist.mkdir()
            sdk = root / "sdk"
            bt = sdk / "build-tools/35.0.0"
            bt.mkdir(parents=True)
            apksigner = bt / "apksigner"
            apksigner.write_text(
                "#!/usr/bin/env bash\n"
                "echo 'Signer #1 certificate SHA-256 digest: 2b117c57ef715f3adb7aa4226a8d23de9a6607eff9f0d3f4df2dbdaa069148cc'\n",
                encoding="utf-8",
            )
            apksigner.chmod(0o755)
            for name in expected_names:
                (dist / name).write_bytes(b"apk-data")

            def run_sign() -> int:
                return subprocess.run(
                    ["bash", "-c", sign_script],
                    cwd=root,
                    env={**os.environ, "APP_VERSION": version, "ANDROID_SDK_ROOT": str(sdk)},
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).returncode

            def run_media() -> int:
                stub = 'python3() { return 0; }\n' + media_script
                return subprocess.run(
                    ["bash", "-c", stub],
                    cwd=root,
                    env={**os.environ, "APP_VERSION": version, "RUNNER_TEMP": tmp},
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).returncode

            self.assertEqual(run_sign(), 0)
            self.assertEqual(run_media(), 0)

            # Dropping one ABI APK fails both checks.
            dropped = dist / expected_names[0]
            dropped.unlink()
            self.assertNotEqual(run_sign(), 0)
            self.assertNotEqual(run_media(), 0)

            # Replacing with an empty APK fails both checks.
            dropped.write_bytes(b"")
            self.assertNotEqual(run_sign(), 0)
            self.assertNotEqual(run_media(), 0)

            # Replacing with a symlink fails both checks.
            dropped.unlink()
            outside = root / "outside.apk"
            outside.write_bytes(b"apk-data")
            dropped.symlink_to(outside)
            self.assertNotEqual(run_sign(), 0)
            self.assertNotEqual(run_media(), 0)

            # Extra stray file in dist/ fails both checks.
            dropped.unlink()
            dropped.write_bytes(b"apk-data")
            stray = dist / "extra.apk"
            stray.write_bytes(b"stray")
            self.assertNotEqual(run_sign(), 0)
            self.assertNotEqual(run_media(), 0)

    def test_build_matrix_ios_step_enforces_exact_current_nonempty_ipa(self) -> None:
        version = "1.2.3"
        script = self.matrix_steps["Verify packaged iOS native delegation"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            dist.mkdir()
            ipa = dist / f"YueLink-{version}-ios.ipa"

            def run_ios() -> int:
                return subprocess.run(
                    ["bash", "-c", "python3() { return 0; }\n" + script],
                    cwd=root,
                    env={**os.environ, "APP_VERSION": version, "RUNNER_TEMP": tmp},
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).returncode

            ipa.write_bytes(b"ipa-data")
            self.assertEqual(run_ios(), 0)

            ipa.write_bytes(b"")
            self.assertNotEqual(run_ios(), 0)

            ipa.unlink()
            (dist / "YueLink-1.2.2-ios.ipa").write_bytes(b"stale")
            self.assertNotEqual(run_ios(), 0)

    def test_build_matrix_windows_signing_vcredist_and_tool_downloads_hardened(self) -> None:
        sign = self.matrix_steps["Sign Windows binaries"]
        self.assertNotIn("Where-Object { Test-Path $_ }", sign)
        self.assertIn("Windows signing target missing", sign)
        self.assertIn("ReparsePoint", sign)

        vcredist = self.matrix_steps["Download VC++ 2015-2022 Redistributable (bundled into installer)"]
        self.assertNotIn("Invoke-WebRequest", vcredist)
        for marker in (
            "curl.exe --disable --fail --silent --show-error --location",
            "--proto '=https' --proto-redir '=https' --tlsv1.2",
            "--max-filesize 67108864",
            "Move-Item -LiteralPath $staged -Destination $vcRedist",
            "ReparsePoint",
        ):
            self.assertIn(marker, vcredist)
        self.assertLess(
            vcredist.index("$stagedHash -cne $expected"),
            vcredist.index("Move-Item -LiteralPath $staged -Destination $vcRedist"),
        )

        dmg = self.matrix_steps["Package macOS .dmg"]
        self.assertIn("set -euo pipefail", dmg)
        self.assertIn("--disable --fail", dmg)
        self.assertIn("--max-filesize 16777216", dmg)
        self.assertIn('[ -s "dist/$DMG_NAME" ] && [ ! -L "dist/$DMG_NAME" ]', dmg)

        linux = self.matrix_steps["Bundle service binaries + create AppImage"]
        self.assertIn("set -euo pipefail", linux)
        self.assertEqual(linux.count("--disable --fail"), 2)
        self.assertEqual(linux.count("--max-filesize 67108864"), 2)
        self.assertIn('[ -f "$OUTPUT" ] && [ -s "$OUTPUT" ] && [ ! -L "$OUTPUT" ]', linux)

        symbols = self.matrix_steps["Encrypt and retain Flutter split symbols"]
        self.assertIn('[ ! -L .age-installer ] && [ "$(git -C .age-installer rev-parse HEAD)" = "$AGE_INSTALLER_SHA" ]', symbols)

    @unittest.skipUnless(PWSH, "PowerShell is required to exercise Sign Windows binaries")
    def test_windows_signing_fails_when_required_binary_is_missing(self) -> None:
        assert PWSH is not None
        sign = self.matrix_steps["Sign Windows binaries"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            release = root / "build/windows/x64/runner/Release"
            release.mkdir(parents=True)
            (release / "yuelink.exe").write_text("exe", encoding="utf-8")
            # Intentionally omit yuelink-service-helper.exe and yuelink-mihomo.exe.
            script = root / "run.ps1"
            script.write_text(
                "$ErrorActionPreference = 'Stop'\n"
                "function signtool { $global:LASTEXITCODE = 0 }\n"
                + sign,
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "RUNNER_TEMP": tmp,
                "GITHUB_ENV": str(root / "github_env"),
                "WINDOWS_CERT_BASE64": "Zml4dHVyZQ==",
                "WINDOWS_CERT_PASSWORD": "fixture",
            }
            proc = subprocess.run(
                [PWSH, "-NoProfile", "-File", str(script)],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Windows signing target missing", proc.stderr)

    def test_windows_desktop_assert_payload_rejects_symlinks_empty_and_extra_portable_files(self) -> None:
        ps1 = (ROOT / "scripts/check-windows-desktop.ps1").read_text(encoding="utf-8")
        for marker in (
            "Payload directory must be a real directory",
            "Installed payload must not contain symlinks or reparse points",
            "Empty portable reference tree",
            "Portable reference tree must not contain symlinks or reparse points",
            "Portable tree contains unexpected extra files",
            "Get-FileHash -LiteralPath $installed -Algorithm SHA256",
            "Setup source must be a regular file",
        ):
            self.assertIn(marker, ps1)


if __name__ == "__main__":
    unittest.main()
