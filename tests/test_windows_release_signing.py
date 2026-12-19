"""Exercise the Windows release workflow with offline compiler and signer stubs."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which("pwsh")
VERSION = "1.2.3"
INSTALLER = f"YueLink-{VERSION}-windows-amd64-setup.exe"
BINARIES = ("yuelink.exe", "yuelink-service-helper.exe", "yuelink-mihomo.exe")

TOOLS = r"""
function iscc {
    $outputDir = 'windows'
    foreach ($argument in $args) {
        if ($argument.StartsWith('/O')) { $outputDir = $argument.Substring(2) }
    }
    if ($env:FIXTURE_EMIT_INSTALLER -eq '1') {
        Set-Content -LiteralPath (Join-Path $outputDir $env:FIXTURE_INSTALLER) -Value 'new installer'
    }
    $global:LASTEXITCODE = [int]$env:FIXTURE_COMPILER_EXIT
}
function signtool {
    Add-Content -LiteralPath 'signature-targets.txt' -Value $args[-1]
    $global:LASTEXITCODE = 0
}
function Get-AuthenticodeSignature {
    param([Parameter(Position=0)][Alias('LiteralPath')][string]$Path)
    Add-Content -LiteralPath 'signature-targets.txt' -Value $Path
    [pscustomobject]@{ Status = $env:FIXTURE_SIGNATURE_STATUS }
}
"""


@unittest.skipUnless(PWSH, "PowerShell is required to run Windows workflow steps")
class WindowsReleaseSigningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = yaml.safe_load((ROOT / ".github/workflows/build-matrix.yml").read_text())
        cls.steps = {step["name"]: step["run"] for step in workflow["jobs"]["build"]["steps"]
                     if "name" in step and "run" in step}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        (self.root / "windows").mkdir()
        release = self.root / "build/windows/x64/runner/Release"
        release.mkdir(parents=True)
        for binary in BINARIES:
            (release / binary).write_text("fixture")
        self.cert = self.root / "fixture.pfx"
        self.cert.touch()
        self.run_temp = self.root / "runner temp"
        self.run_temp.mkdir()

    def run_step(self, name, mode="unsigned", **overrides):
        assert PWSH is not None
        script = self.root / "step.ps1"
        script.write_text("$ErrorActionPreference = 'Stop'\n" + TOOLS + self.steps[name]
                          + "\nif (Test-Path variable:\\LASTEXITCODE) { exit $LASTEXITCODE }\n")
        env = dict(os.environ, APP_VERSION=VERSION, RUNNER_TEMP=str(self.run_temp),
                   WINDOWS_SIGNING_MODE=mode, WINDOWS_CERT_PATH=str(self.cert),
                   WINDOWS_CERT_PASSWORD="fixture", FIXTURE_INSTALLER=INSTALLER,
                   FIXTURE_EMIT_INSTALLER="1", FIXTURE_COMPILER_EXIT="0",
                   FIXTURE_SIGNATURE_STATUS="NotSigned")
        env.update(overrides)
        return subprocess.run([PWSH, "-NoProfile", "-File", str(script)], cwd=self.root,
                              env=env, capture_output=True, text=True, timeout=20)

    def test_compiler_failure_stops_before_signing_or_packaging(self):
        result = self.run_step("Build Windows installer + portable zip", "authenticode",
                               FIXTURE_COMPILER_EXIT="2")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(list(self.dist.iterdir()), [])
        self.assertFalse((self.root / "signature-targets.txt").exists())

    def test_missing_installer_does_not_package_other_windows_output(self):
        (self.root / "windows" / INSTALLER).write_text("stale installer")
        result = self.run_step("Build Windows installer + portable zip", FIXTURE_EMIT_INSTALLER="0")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("installer missing", result.stderr)
        self.assertEqual(list(self.dist.iterdir()), [])

    def test_packages_only_the_fresh_installer(self):
        (self.root / "windows" / "YueLink-1.2.2-windows-amd64-setup.exe").touch()
        result = self.run_step("Build Windows installer + portable zip", "authenticode")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({p.name for p in self.dist.iterdir()},
                         {INSTALLER, f"YueLink-{VERSION}-windows-amd64-portable.zip"})
        self.assertEqual((self.dist / INSTALLER).read_text().strip(), "new installer")
        targets = (self.root / "signature-targets.txt").read_text().splitlines()
        self.assertEqual(len(targets), 2)
        self.assertTrue(all(Path(target).name == INSTALLER for target in targets), targets)

    def test_signed_packaging_requires_certificate(self):
        self.cert.unlink()
        result = self.run_step("Build Windows installer + portable zip", "authenticode")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("certificate file is missing", result.stderr)
        self.assertEqual(list(self.dist.iterdir()), [])

    def test_verification_requires_current_version_installer(self):
        (self.dist / "YueLink-1.2.2-windows-amd64-setup.exe").touch()
        result = self.run_step("Verify actual Windows signing state")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(INSTALLER, result.stderr)

    def test_verification_checks_installer_and_requires_known_mode(self):
        (self.dist / INSTALLER).touch()
        for mode, status, valid in (("authenticode", "Valid", True),
                                    ("unsigned", "NotSigned", True),
                                    ("authenticode", "NotSigned", False),
                                    ("", "NotSigned", False)):
            with self.subTest(mode=mode, status=status):
                log = self.root / "signature-targets.txt"
                log.unlink(missing_ok=True)
                result = self.run_step("Verify actual Windows signing state", mode,
                                       FIXTURE_SIGNATURE_STATUS=status)
                self.assertEqual(result.returncode == 0, valid, result.stdout + result.stderr)
                if valid:
                    self.assertEqual(len(log.read_text().splitlines()), 4)
                    self.assertIn(INSTALLER, log.read_text())
