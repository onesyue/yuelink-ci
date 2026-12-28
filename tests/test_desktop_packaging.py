"""Exercise the desktop steps from the release matrix without signing or running a package."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts import stable_preflight

ROOT = Path(__file__).resolve().parents[1]
APPLE_SIGNING = ("APPLE_CERTIFICATE_BASE64", "APPLE_CERTIFICATE_PASSWORD", "APPLE_SIGNING_IDENTITY")
APPLE_NOTARY = ("APPLE_ID", "APPLE_PASSWORD", "APPLE_TEAM_ID")
WINDOWS_SIGNING = ("WINDOWS_CERT_BASE64", "WINDOWS_CERT_PASSWORD")
VERSION = "1.2.3"


class DesktopPackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        matrix = yaml.safe_load((ROOT / ".github/workflows/build-matrix.yml").read_text())
        cls.steps = {step["name"]: step["run"] for step in matrix["jobs"]["build"]["steps"]
                     if "name" in step and "run" in step}

    def test_incomplete_signing_stops_before_source_gate(self):
        env = {"RELEASE_TAG": f"v{VERSION}", "GITHUB_REF": f"refs/tags/v{VERSION}"}
        for group in (WINDOWS_SIGNING, APPLE_SIGNING, APPLE_NOTARY):
            for missing in group:
                values = dict.fromkeys(group, "configured")
                del values[missing]
                if group == APPLE_NOTARY:
                    values.update(dict.fromkeys(APPLE_SIGNING, "configured"))
                with (self.subTest(missing=missing), patch.dict(os.environ, env | values, clear=True),
                      patch.object(stable_preflight.subprocess, "run") as run):
                    with self.assertRaisesRegex(ValueError, "signing|notarization"):
                        stable_preflight.main()
                    run.assert_not_called()

    def test_macos_modes_and_preflight_agree(self):
        script = self.steps["Resolve actual macOS signing and notarization mode"]
        signing: dict[str, str] = {name: "configured" for name in APPLE_SIGNING}
        notary: dict[str, str] = {name: "configured" for name in APPLE_NOTARY}
        cases: list[tuple[dict[str, str], str | None]] = [
            ({}, "ad-hoc-not-notarized"),
            (signing, "developer-id-not-notarized"),
            (signing | notary, "developer-id-notarized"),
            (notary, None),
            (signing | {"APPLE_ID": "configured"}, None),
            ({"APPLE_SIGNING_IDENTITY": "configured"}, None),
            (signing | {"APPLE_SIGNING_IDENTITY": "-"}, None),
            (signing | {"APPLE_CERTIFICATE_PASSWORD": " \t"}, None),
            (signing | notary | {"APPLE_TEAM_ID": " "}, None),
        ]
        for values, mode in cases:
            with self.subTest(values=values), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "github_env"
                result = subprocess.run(
                    ["/bin/bash", "-c", script], cwd=tmp, capture_output=True, text=True,
                    env={**values, "GITHUB_ENV": str(output)}, timeout=10,
                )
                if mode is None:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(output.exists())
                    self.assertNotIn("configured", result.stdout + result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(f"MAC_SIGNING_MODE={mode}", output.read_text().splitlines())
                with patch.dict(os.environ, values | dict.fromkeys(WINDOWS_SIGNING, "configured"), clear=True):
                    if mode is None:
                        with self.assertRaises(ValueError):
                            stable_preflight.check_desktop_signing()
                    else:
                        stable_preflight.check_desktop_signing()

    def test_probe_requires_exact_current_desktop_packages(self):
        script = self.steps["Exercise native core from packaged desktop artifact"]
        packages = {
            "macos": ("macos-universal.dmg",),
            "linux": ("linux-amd64.AppImage",),
            "windows": ("windows-amd64-portable.zip", "windows-amd64-setup.exe"),
        }
        for platform, suffixes in packages.items():
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                dist = root / "dist"
                dist.mkdir()
                probe = root / "probe"
                files = [dist / f"YueLink-{VERSION}-{suffix}" for suffix in suffixes]
                for path in files:
                    path.write_bytes(b"package")

                def check(accepted):
                    probe.unlink(missing_ok=True)
                    result = subprocess.run(
                        ["/bin/bash", "-c", 'python3() { printf "%s\\n" "$3" > probe; }\n' + script],
                        cwd=root, capture_output=True, text=True, timeout=10,
                        env={"APP_VERSION": VERSION, "CORE_PROBE_PLATFORM": platform, "RUNNER_TEMP": tmp},
                    )
                    self.assertEqual(result.returncode == 0, accepted, result.stdout + result.stderr)
                    self.assertEqual(probe.exists(), accepted)
                    if accepted:
                        self.assertEqual(probe.read_text().strip(), f"dist/{files[0].name}")

                check(True)
                for path in files:
                    wrong_case = path.with_name(path.name.lower())
                    path.rename(wrong_case)
                    check(False)
                    wrong_case.rename(path)
                    stale = path.with_name(path.name.replace(VERSION, "1.2.2"))
                    path.rename(stale)
                    check(False)
                    path.write_bytes(b"current")
                    check(False)
                    stale.unlink()
                    path.write_bytes(b"")
                    check(False)
                    path.unlink()
                    path.symlink_to(Path("../target"))
                    (root / "target").write_bytes(b"linked")
                    check(False)
                    path.unlink()
                    path.write_bytes(b"current")

    def test_appimagetool_uses_immutable_versioned_release_and_checksum(self):
        script = self.steps["Bundle service binaries + create AppImage"]
        self.assertNotIn("/releases/download/continuous/", script)
        self.assertNotIn("-o /usr/local/bin/appimagetool", script)
        self.assertNotIn("-o /tmp/linuxdeploy", script)
        self.assertIn('mktemp -d "${RUNNER_TEMP:?}/appimage-tools.XXXXXXXX"', script)
        self.assertIn("umask 077", script)
        self.assertIn("--retry 4 --retry-all-errors", script)
        self.assertIn("--proto '=https' --proto-redir '=https' --tlsv1.2", script)
        self.assertIn(
            "https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage",
            script,
        )
        self.assertIn(
            '"ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0"',
            script,
        )
        self.assertIn("sha256sum --check --strict", script)
        self.assertLess(
            script.index("ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0"),
            script.index('sudo install -m 0755 "$APPIMAGE_TOOLS_STAGE/appimagetool" /usr/local/bin/appimagetool'),
        )
        self.assertLess(
            script.index("c20cd71e3a4e3b80c3483cef793cda3f4e990aca14014d23c544ca3ce1270b4d"),
            script.index('install -m 0755 "$APPIMAGE_TOOLS_STAGE/linuxdeploy.download" "$LINUXDEPLOY_BIN"'),
        )

        dmg_script = self.steps["Package macOS .dmg"]
        self.assertNotIn("-o /tmp/create-dmg.tar.gz", dmg_script)
        self.assertIn('mktemp -d "${RUNNER_TEMP:?}/create-dmg.XXXXXXXX"', dmg_script)
        self.assertIn("umask 077", dmg_script)
        self.assertIn("--retry 4 --retry-all-errors", dmg_script)
        self.assertIn("--proto '=https' --proto-redir '=https' --tlsv1.2", dmg_script)
        self.assertIn("shasum -a 256 --check --strict", dmg_script)
        self.assertLess(
            dmg_script.index("shasum -a 256 --check --strict"),
            dmg_script.index('tar -xzf "$CREATE_DMG_STAGE/create-dmg.tar.gz"'),
        )
        self.assertLess(
            dmg_script.index('tar -xzf "$CREATE_DMG_STAGE/create-dmg.tar.gz"'),
            dmg_script.index('chmod +x "$CREATE_DMG"'),
        )
