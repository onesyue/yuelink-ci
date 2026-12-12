"""Negative controls for the manual Windows package checks."""

from __future__ import annotations

import hashlib
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts import fetch_windows_desktop as packages

ROOT = Path(__file__).resolve().parents[1]


class WindowsPackageTests(unittest.TestCase):
    def test_windows_aliases_traversal_and_streams_are_rejected(self):
        for path in [
            "../app.exe",
            r"file\..\app.exe",
            "/a",
            r"C:\a",
            r"\\host\path",
            "data/a:b",
            "app.exe.",
            "data /app.so",
            "aux.txt",
            "a//b",
            "app|name",
            "A/<",
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                packages.checked_name(zipfile.ZipInfo(path))

    def test_directory_separator_and_spaces_in_valid_names(self):
        self.assertEqual(
            packages.checked_name(zipfile.ZipInfo(r"data\valid file.so")),
            ("data", "valid file.so"),
        )

    def test_zip_links_and_windows_reparse_points_are_rejected(self):
        for mode in [stat.S_IFLNK << 16, 0x400]:
            link = zipfile.ZipInfo("YueLink.exe")
            link.external_attr = mode
            with self.assertRaises(ValueError):
                packages.checked_name(link)

    def test_inspect_whole_tree_before_extracting(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            archive = base / "media.zip"
            for invalid in ("YueLink.exe", "data/../escape", "data/app.so/child"):
                with self.subTest(invalid=invalid):
                    with zipfile.ZipFile(archive, "w") as output:
                        output.writestr("yuelink.exe", "application")
                        output.writestr("data/app.so", "AOT")
                        output.writestr(invalid, "ambiguous")
                    with self.assertRaises(ValueError):
                        packages.extract_verified(archive, base / "app")
                    self.assertFalse((base / "app").exists())

    def test_missing_payload_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            archive = base / "empty.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr("yuelink.exe", "binary")
            with self.assertRaises(ValueError):
                packages.extract_verified(archive, base / "app")

    def test_download_fails_on_digest_mismatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "fixture"
            path.write_bytes(b"mismatch")
            with patch.object(packages, "fetch"), self.assertRaises(ValueError):
                packages.artifact(
                    {
                        "url": "offline",
                        "sha256": hashlib.sha256(b"expected").hexdigest(),
                    },
                    path,
                )

    def test_manual_matrix_is_read_only_and_uses_separate_vms(self):
        workflow = yaml.load(
            (ROOT / ".github/workflows/policy-ci.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        if not isinstance(workflow, dict):
            self.fail("expected workflow mapping")
        option = workflow["on"]["workflow_dispatch"]["inputs"]["windows_desktop"]
        self.assertEqual((option["type"], option["default"]), ("boolean", "false"))
        job = workflow["jobs"]["windows_desktop"]
        self.assertEqual(
            job["if"],
            "github.event_name == 'workflow_dispatch' && inputs.windows_desktop",
        )
        self.assertEqual(job["needs"], "manifest_contract")
        self.assertEqual(job["runs-on"], "windows-latest")
        self.assertEqual(job["strategy"]["matrix"]["variant"], ["portable", "setup"])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertNotIn("permissions", job)
        self.assertNotIn("secrets.", str(job))
        self.assertEqual(job["steps"][0]["with"]["persist-credentials"], "false")

    def test_fixture_checkout_keeps_canonical_manifest_bytes(self):
        attributes = (ROOT / ".gitattributes").read_text().splitlines()
        self.assertIn("tests/fixtures/update-manifest-v1.json -text", attributes)

    def test_only_the_standard_user_branch_can_launch_the_interactive_app(self):
        script = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        launch, controller = script.split("if (-not $admin)", 1)
        self.assertIn("if ($StandardLaunch)", launch)
        self.assertLess(
            launch.index("if ($admin)"), launch.index("Start-Process -FilePath $exe")
        )
        self.assertIn("RequireStandard($child)", launch)
        self.assertNotIn("Start-Process -FilePath $exe", controller)
        self.assertIn("RequireStandard($app)", controller)
        self.assertIn("$status -ne 'NotSigned'", controller)

    def test_basic_user_requires_verified_context_before_any_app_launch(self):
        script = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        guard = "RequireStandard([Diagnostics.Process]::GetCurrentProcess())"
        self.assertEqual(script.count("Start-Process -FilePath $exe"), 1)
        self.assertLess(
            script.index(guard), script.index("Start-Process -FilePath $exe")
        )
        self.assertLess(
            script.index("RequireStandard($child)"), script.index("launched.pid")
        )
        self.assertIn("foreach ($path in $shell, $PSCommandPath)", script)
        self.assertIn("$shell = Join-Path $PSHOME 'powershell.exe'", script)
        self.assertIn("-File $PSCommandPath -Variant $Variant -StandardLaunch", script)
        self.assertIn("& $runAs /trustlevel:0x20000 /machine:amd64 $command", script)
        self.assertIn("Basic User harness rejected phase=$phase", script)
        self.assertNotIn("-Verb RunAs", script)

    def test_active_firewall_has_one_fully_enforced_block_for_each_path(self):
        controller = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        policy = (ROOT / "scripts/windows-desktop-firewall.ps1").read_text()
        self.assertIn(
            "Get-NetFirewallRule -PolicyStore ActiveStore -Name $key", controller
        )
        self.assertIn("$active.Count -ne 1", controller)
        self.assertIn("$filters.Count -ne 1", controller)
        self.assertIn(
            "Assert-DesktopBlock -Rule $active[0] -Filter $filters[0]", controller
        )
        self.assertLess(
            controller.index("\nAssert-ProgramIsolation\n"),
            controller.index("Start-Process -FilePath $setup"),
        )
        self.assertIn("$Rule.CimInstanceProperties", policy)
        self.assertIn("@($fields['EnforcementStatus'].Value)", policy)
        self.assertIn("$status.Count -ne 1", policy)
        self.assertIn("$status[0] -ne $required", policy)
        self.assertIn(
            "if ($ActiveProfiles -contains $Profile) { 1 } else { 5 }", policy
        )
        self.assertIn("Domain = 1; Private = 2; Public = 4", policy)
        self.assertIn(
            "Enabled = 1; Action = 4; Profiles = $bits[$Profile]; Direction = 1", policy
        )
        self.assertIn(
            "foreach ($profileName in 'Domain','Private','Public')", controller
        )
        self.assertIn(
            "-Action Block -Program $program -Profile $profileName", controller
        )
        self.assertIn(
            "-Profile $rules[$key].profile -ActiveProfiles $inUse", controller
        )
        self.assertEqual(
            controller.count(
                "Get-DesktopProfiles -Connections @(Get-NetConnectionProfile)"
            ),
            2,
        )
        self.assertIn("Compare-Object $inUse $after", controller)
        self.assertIn("$expected.Direction = 2", policy)
        self.assertIn("[string]::Equals($Filter.Program, $Program,", policy)
        workflow = (ROOT / ".github/workflows/policy-ci.yml").read_text()
        self.assertLess(
            workflow.index("./tests/windows_desktop_firewall.ps1"),
            workflow.index("./scripts/check-windows-desktop.ps1"),
        )

    def test_window_ownership_brackets_the_physical_screen_read(self):
        code = (ROOT / "scripts/WindowsDesktop.cs").read_text()
        sample = code.split("public static Frame Sample(", 1)[1]
        before, after = sample.split("ReadScreen(area)")
        for section in (before, after):
            self.assertIn("OwnedRegion(app, window)", section)
