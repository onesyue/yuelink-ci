"""Negative controls for the manual Windows package checks."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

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

    def test_json_usage_and_runner_failures_are_redacted(self):
        for variant, stage, expected in (
            ("private-value", "usage", 2),
            ("setup", "runner", 1),
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                self.subTest(variant=variant),
                patch.dict(os.environ, {"RUNNER_ENVIRONMENT": "private-runner"}),
                patch.object(packages, "fetch") as fetch,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(packages.main([variant, "--json"]), expected)
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(
                    json.loads(stdout.getvalue()),
                    {
                        "check": "fetch-windows-desktop",
                        "stage": stage,
                        "ok": False,
                        "exit_code": expected,
                    },
                )
                fetch.assert_not_called()

    def test_offline_setup_validates_all_metadata_before_media(self):
        portable = io.BytesIO()
        with zipfile.ZipFile(portable, "w") as output:
            for name in sorted(packages.REQUIRED):
                output.writestr(name, b"payload")
        data = {
            "manifest": b"private-notes",
            "portable": portable.getvalue(),
            "setup": b"installer",
        }
        platforms = {
            f"windows-amd64-{kind}": {
                "url": kind,
                "sha256": hashlib.sha256(data[kind]).hexdigest(),
            }
            for kind in ("portable", "setup")
        }
        valid = {"sourceCommit": "a" * 40, "platforms": platforms}
        for manifest, extra, code in (
            (None, ["--json"], 1),
            ({"platforms": platforms}, ["--json"], 1),
            ({**valid, "platforms": []}, ["--json"], 1),
            (
                {**valid, "platforms": {**platforms, "windows-amd64-setup": {}}},
                ["--json"],
                1,
            ),
            (valid, ["--json"], 0),
            (valid, [], 0),
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                tempfile.TemporaryDirectory() as tmp,
                self.subTest(code=code, extra=extra),
            ):
                work = Path(tmp)
                floor = work / "floor"
                floor.write_bytes(data["manifest"])
                policy = {
                    "MINIMUM_MANIFEST": floor,
                    "verify": Mock(return_value=manifest),
                }
                with (
                    patch.object(packages, "_runner_directory", return_value=work),
                    patch.object(
                        packages.runpy,
                        "run_path",
                        side_effect=[{"URL_UPDATE_MANIFEST": "manifest"}, policy],
                    ),
                    patch.object(
                        packages,
                        "fetch",
                        side_effect=lambda url, path, cap: path.write_bytes(data[url]),
                    ) as fetch,
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    self.assertEqual(packages.main([*extra, "setup"]), code)
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(fetch.call_count, 1 if code else 3)
                if extra:
                    self.assertEqual(
                        json.loads(stdout.getvalue()),
                        {
                            "check": "fetch-windows-desktop",
                            "stage": "manifest" if code else "setup",
                            "ok": code == 0,
                            "exit_code": code,
                        },
                    )
                else:
                    lines = stdout.getvalue().splitlines()
                    self.assertEqual(
                        [line.split()[0] for line in lines],
                        [
                            "update.json",
                            "portable.zip",
                            "Validated",
                            "setup.exe",
                        ],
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

    def test_isolated_windows_user_is_acquired_and_released_by_identity(self):
        controller = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        self.assertLess(
            controller.index("RUNNER_ENVIRONMENT"), controller.index("New-LocalUser")
        )
        self.assertIn("$env:GITHUB_JOB -ne 'windows_desktop'", controller)
        self.assertIn("GetFolderPath('ProgramFiles')", controller)
        self.assertIn("-AccountExpires (Get-Date).AddMinutes(15)", controller)
        self.assertIn("'S-1-5-32-545'", controller)
        self.assertNotIn("'S-1-5-32-544'", controller)
        self.assertLess(
            controller.index("Invoke-DesktopUser probe"),
            controller.index("Start-Process -FilePath $setup"),
        )
        self.assertLess(
            controller.index("Assert-Payload\n"),
            controller.index("Invoke-DesktopUser observe"),
        )
        self.assertIn("} finally {\n    $secret.Dispose()", controller)
        self.assertIn("Remove-DesktopFixture $account", controller)
        self.assertIn("Remove-LocalUser -SID $sid", fixture)
        self.assertIn("$rows[0].SID -ne $sid.Value", fixture)
        self.assertIn("Remove-CimInstance -InputObject $rows[0]", fixture)
        self.assertIn("LoadUserProfile = $true", fixture)
        self.assertIn("GetOwnerSid", fixture)
        self.assertIn("$identity.Sid -ne $sid", fixture)
        self.assertIn("RequireStandard($app, $sid)", fixture)
        self.assertNotIn("Start-Process -FilePath $exe", controller + fixture)
        self.assertIn("$status -ne 'NotSigned'", controller)

    def test_disposable_profile_cleanup_needs_two_absent_reads(self):
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        cleanup = fixture.split("function Remove-DesktopFixture", 1)[1].split(
            "function Set-DesktopEnvironment", 1
        )[0]
        self.assertIn("Wait-DesktopProfileRemoval $Account", cleanup)
        self.assertIn("$absent -ge 2", cleanup)
        self.assertIn("$poll -lt 90", cleanup)
        self.assertIn("$rows[0].Loaded -isnot [bool]", cleanup)
        self.assertIn("[IO.FileAttributes]::ReparsePoint", cleanup)
        self.assertEqual(cleanup.count("Remove-CimInstance -InputObject"), 1)
        self.assertNotRegex(
            cleanup, r"(?i)Remove-Item|Directory\]::Delete|takeown|icacls"
        )
        controls = (ROOT / "tests/windows_desktop_fixture.ps1").read_text()
        self.assertIn(
            "Profile cleanup controls passed (3 accepted, 14 rejected)", controls
        )

    def test_residual_profile_evidence_is_bounded_and_read_only(self):
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        cleanup, view = fixture.split("function Get-DesktopResidue", 1)
        view = view.split("function Set-DesktopEnvironment", 1)[0]
        self.assertIn("if ($requested -and $state -eq 'directory')", cleanup)
        self.assertIn("Get-DesktopResidue $Account.Name", cleanup)
        self.assertIn('throw "Desktop profile cleanup timed out state=$state"', cleanup)
        self.assertIn("FileAttributes]::ReparsePoint", view)
        self.assertIn(".EnumerateFileSystemInfos()", view)
        self.assertIn("-ge 64", view)
        self.assertNotRegex(
            view,
            r"(?i)Remove-|Set-Item|Delete|Get-Content|ReadAll|Recurse|AllDirectories",
        )
        self.assertIn(
            "Residue controls passed (10 bounded, no private output)",
            (ROOT / "tests/windows_desktop_fixture.ps1").read_text(),
        )

    def test_cache_observation_is_read_only_and_cannot_replace_profile_cleanup(self):
        main = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        view = (ROOT / "scripts/windows-desktop-cache.ps1").read_text()
        self.assertLess(
            main.index("Get-DesktopTaskSnapshot"), main.index("New-LocalUser")
        )
        self.assertLess(
            main.index("Invoke-DesktopUser observe"), main.index("Wait-DesktopCache")
        )
        self.assertLess(
            main.index("Wait-DesktopCache"), main.index("Remove-DesktopFixture")
        )
        self.assertIn("GetRunningTasks(1)", view)
        self.assertIn("GetOwnerSid", view)
        self.assertIn("$worker.SessionId", view)
        self.assertIn("$worker.CreationDate", view)
        self.assertIn("CacheTask", view)
        self.assertIn("WebCacheLock.dat", fixture)
        self.assertIn("WebCache", fixture)
        self.assertNotRegex(
            view,
            r"(?i)Stop-|Remove-|\.Stop\(|\.Delete\(|\.Terminate\(|Set-Item|Set-Scheduled|"
            r"Add-Type|Get-Content|File\]::|Start-Process|schtasks|taskkill",
        )
        self.assertIn(
            "Cache controls passed (read only)",
            (ROOT / "tests/windows_desktop_fixture.ps1").read_text(),
        )

    def test_controller_only_observes_the_fixed_cache_marker(self):
        main = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        worker = (ROOT / "scripts/windows-desktop-user.ps1").read_text()
        view = (ROOT / "scripts/windows-desktop-cache.ps1").read_text()
        native = (ROOT / "scripts/WindowsCacheQuery.cs").read_text()
        self.assertEqual(main.count("WindowsCacheQuery.cs"), 1)
        self.assertNotIn("WindowsCacheQuery", worker)
        self.assertLess(main.index("WindowsCacheQuery.cs"), main.index("New-LocalUser"))
        self.assertLess(
            main.index("Invoke-DesktopUser observe"),
            main.index("Wait-DesktopCacheFile"),
        )
        self.assertLess(
            main.index("Wait-DesktopCacheFile"), main.index("Remove-DesktopFixture")
        )
        self.assertIn("WebCacheLock.dat", native)
        self.assertIn("FileAttributes.ReparsePoint", native)
        self.assertIn("DllImportSearchPath.System32", native)
        self.assertEqual(
            sorted(re.findall(r"extern int (Rm\w+)\(", native)),
            ["RmEndSession", "RmGetList", "RmRegisterResources", "RmStartSession"],
        )
        self.assertNotRegex(
            native,
            r"(?i)Shutdown|StopProcess|Kill\(|Terminate|RmRestart|[.]Delete\(|[.]OpenWrite|"
            r"[.]WriteAll|RegistryKey|Console\.|ReadAll|EnumerateFiles|GetFiles\(",
        )
        self.assertIn("ToFileTimeUtc()", view)
        self.assertIn("GetOwnerSid", view)
        self.assertIn("finally", view)
        self.assertIn("$query.Close()", view)
        self.assertIn(
            "Cache owner controls passed (observations only)",
            (ROOT / "tests/windows_desktop_fixture.ps1").read_text(),
        )

    def test_standard_observer_gets_the_local_profile_without_a_runner_environment(
        self,
    ):
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        worker = (ROOT / "scripts/windows-desktop-user.ps1").read_text()
        profile = (ROOT / "scripts/windows-desktop-profile.ps1").read_text()
        controller = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        self.assertIn("'windows-desktop-profile.ps1'", controller)
        self.assertIn("DESKTOP_VARIANT", profile)
        self.assertIn("CI$", profile)
        self.assertIn("Unexpected CI environment", profile)
        for guard in (
            "$PSVersionTable.PSEdition -cne 'Desktop'",
            "$PSVersionTable.PSVersion.Major -ne 5",
            "$PSVersionTable.PSVersion.Minor -ne 1",
            "$Credential.UserName -cne",
            "[Diagnostics.ProcessStartInfo]::new()",
            "$info.UserName = $Account.Name",
            "$info.Domain = $env:COMPUTERNAME",
            "$info.Password = $Credential.Password",
            "$info.UseShellExecute = $false",
            "$info.LoadUserProfile = $true",
            "$info.RedirectStandardInput = $true",
            "$info.RedirectStandardOutput = $true",
            "$info.RedirectStandardError = $true",
            "$observer.StandardInput.Close()",
            "$observer.StandardOutput.Dispose()",
            "$observer.StandardError.Dispose()",
            "$observer.Dispose()",
        ):
            self.assertIn(guard, fixture)
        self.assertNotRegex(
            fixture,
            r"(?i)\.Environment\b|UseNewEnvironment|"
            r"PasswordInClearText|GetNetworkCredential|ExecutionPolicy|ReadToEnd|"
            r"\.WaitForExit\(\)|Get-Content",
        )
        self.assertEqual(fixture.count(".ReadBlockAsync("), 2)
        self.assertLess(
            fixture.rindex(".ReadBlockAsync("), fixture.index(".WaitForExit(")
        )
        for key in (
            "$env:USERNAME",
            "$env:USERDOMAIN",
            "$env:USERPROFILE",
            "$env:APPDATA",
            "$env:LOCALAPPDATA",
            "Assert-DesktopProfile",
        ):
            self.assertLess(
                worker.index(key), worker.index("[WindowsDesktop]::ProveDesktop()")
            )

    def test_clean_observer_environment_and_independent_profile_registration(self):
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        controller = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        self.assertEqual(fixture.lower().count(".environmentvariables"), 1)
        clean = fixture.split("function Set-DesktopEnvironment(", 1)[1].split("\n}", 1)[
            0
        ]
        self.assertIn("$block = $Info.EnvironmentVariables\n    $block.Clear()", clean)
        self.assertNotRegex(clean, r"(?i)\$env:|GetEnvironmentVariable|Get-ChildItem")
        self.assertLess(clean.index("$block.Clear()"), clean.index("$block.Add("))
        self.assertIn("$block.Count -ne $fields.Count", clean)
        self.assertIn("$block[$key] -cne $fields[$key]", clean)
        self.assertIn(
            "Set-DesktopEnvironment $info $Account.Name ([Environment]::MachineName) "
            "([Environment]::SystemDirectory)\n    return [Diagnostics.Process]::Start($info)",
            fixture,
        )
        check = controller.index("Confirm-DesktopRegistration $account")
        self.assertLess(controller.index("Invoke-DesktopUser probe"), check)
        self.assertLess(check, controller.index("Start-Process -FilePath $setup"))
        self.assertLess(check, controller.index("Invoke-DesktopUser observe"))
        verify = fixture.split("function Confirm-DesktopRegistration(", 1)[1].split(
            "\n}", 1
        )[0]
        self.assertIn("Get-CimInstance Win32_UserProfile -Filter", verify)
        self.assertIn("Assert-DesktopRegistration $profiles", verify)
        self.assertIn("FileAttributes]::ReparsePoint", verify)
        self.assertEqual(verify.count("-ErrorAction Stop"), 2)
        self.assertIn(
            "catch {\n        throw 'Desktop profile validation failed'", verify
        )
        self.assertNotRegex(verify, r"(?i)write-|out-file|\$_|\$error\b")

    def test_observers_load_one_controller_assembly_from_protected_staging(self):
        controller = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        worker = (ROOT / "scripts/windows-desktop-user.ps1").read_text()
        self.assertEqual(controller.count("WindowsDesktop.cs"), 1)
        self.assertIn("-OutputAssembly $observerPath", controller)
        self.assertIn(
            "$observerHash = (Get-FileHash -LiteralPath $observerPath", controller
        )
        self.assertNotIn("WindowsDesktop.cs", worker)
        self.assertNotIn("ReferencedAssemblies", worker)
        self.assertEqual(worker.count("Add-Type"), 1)
        self.assertIn("-ExpectedObserverHash {5}", fixture)
        self.assertIn("$Account.SID.Value, $session, $observerHash", fixture)
        for script in (controller, worker):
            self.assertIn("'WindowsDesktop.dll'", script)
            self.assertIn(
                "[WindowsDesktop].Assembly.Location -ne $observerPath", script
            )
        order = [
            "Assert-DesktopProfile @profileCheck",
            "Assert-ObserverDigest $observerPath $ExpectedObserverHash",
            "Add-Type -LiteralPath $observerPath",
            "[WindowsDesktop].Assembly.Location",
            "[WindowsDesktop]::RequireStandard($self, $ExpectedSid)",
            "[WindowsDesktop]::ProveDesktop()",
            "Start-Process -FilePath $exe",
        ]
        positions = [worker.index(x) for x in order]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(
            controller.index("New-Item -ItemType Directory -Path $stageDir"),
            controller.index("-OutputAssembly"),
        )
        self.assertLess(
            controller.index("-OutputAssembly"), controller.index("New-LocalUser")
        )

    def test_token_query_requires_exact_success_and_a_zero_dword(self):
        code = (ROOT / "scripts/WindowsDesktop.cs").read_text()
        for check in (
            'EntryPoint = "GetTokenInformation"',
            "out uint value",
            "GetTokenDword(handle, 20, out elevation, sizeof(uint), out length)",
            "GetTokenDword(handle, 18, out kind, sizeof(uint), out length)",
            "if (length != sizeof(uint))",
            "if (elevation != 0)",
            "if (kind != 1)",
            'integrity != "S-1-16-8192"',
        ):
            self.assertIn(check, code)
        elevation = code.split("uint elevation, kind;", 1)[1].split(
            "GetTokenDword(handle, 18", 1
        )[0]
        self.assertNotIn("Marshal.ReadInt32", elevation)
        worker = (ROOT / "scripts/windows-desktop-user.ps1").read_text()
        self.assertIn("WindowsBuiltInRole]::User", worker)
        self.assertIn("WindowsBuiltInRole]::Administrator", worker)

    def test_identity_only_mode_cannot_reach_installer_or_application(self):
        controller = (ROOT / "scripts/check-windows-desktop.ps1").read_text()
        workflow = (ROOT / ".github/workflows/policy-ci.yml").read_text()
        self.assertIn("windows_identity_only:", workflow)
        self.assertIn("inputs.windows_identity_only", workflow)
        self.assertIn("-IdentityOnly:", workflow)
        self.assertIn("Windows identity only", workflow)
        stop = controller.index("if ($IdentityOnly)")
        self.assertLess(controller.index("Confirm-DesktopRegistration $account"), stop)
        self.assertLess(stop, controller.index("Start-Process -FilePath $setup"))
        self.assertLess(stop, controller.index("Invoke-DesktopUser observe"))
        self.assertIn("return", controller[stop:].split("}", 1)[0])
        self.assertIn("} finally {", controller[stop:])

    def test_rejection_preserves_separate_token_observations_without_identifiers(self):
        code = (ROOT / "scripts/WindowsDesktop.cs").read_text()
        probe = code.split("public static void RequireStandard(", 1)[1].split(
            "private static void ValidateStandard(", 1
        )[0]
        self.assertEqual(probe.count("OpenProcessToken("), 1)
        for item in (
            "GetTokenDword(handle, 20",
            "GetTokenDword(handle, 18",
            "ReadInformation(handle, 25",
            "ReadInformation(handle, 1,",
            "ReadInformation(handle, 2,",
            "ReadSid(data, length, 0) == expectedSid",
            'failure.Data["TokenObservation"]',
        ):
            self.assertIn(item, probe)
        self.assertLess(
            probe.index('elevation == 0 ? "zero"'),
            probe.index("GetTokenDword(handle, 18"),
        )
        self.assertIn('"S-1-5-32-544"', code)
        self.assertIn('"S-1-5-32-545"', code)
        self.assertIn("attributes & 0x14", code)
        self.assertIn("Marshal.GetLastWin32Error()", code)
        self.assertIn("CultureInfo.InvariantCulture", code)
        worker = (ROOT / "scripts/windows-desktop-user.ps1").read_text()
        self.assertIn("GetBaseException().Data['TokenObservation']", worker)

    def test_profile_diagnostics_are_closed_and_hide_environment_values(self):
        fixture = (ROOT / "scripts/windows-desktop-fixture.ps1").read_text()
        worker = (ROOT / "scripts/windows-desktop-user.ps1").read_text()
        profile = (ROOT / "scripts/windows-desktop-profile.ps1").read_text()
        phases = (
            "identity|profile-source|known-folders|environment|marker|domain|computer|"
            "user|login|drive|stage|root|profile|roaming|appdata|local|localdata|"
            "existing-settings|temporary|observer-digest|observer-load|observer-path|"
            "integrity|token-read|token-query|token-denied|token-size|token-type|"
            "token-elevation|token-default-elevation|token-level|desktop|settings|launch|frames|close"
        )
        self.assertIn(rf"'\ARejected phase=({phases})\z'", fixture)
        self.assertIn(
            "Assert-DesktopProfile @profileCheck -Failure ([ref]$stage)", worker
        )
        self.assertNotRegex(profile, r"(?i)write-|out-file|throw\s+[^\x27]")
        self.assertEqual(worker.count('Write-Output "Rejected phase=$stage"'), 1)
        for line in (profile + "\n" + worker).splitlines():
            code = line.strip()
            if code.startswith(("$stage =", "$Failure.Value =")):
                self.assertIn(
                    code.split("=", 1)[1].strip(), {f"'{x}'" for x in phases.split("|")}
                )

    def test_standard_observer_owns_the_real_profile_and_both_frames(self):
        worker = (ROOT / "scripts/windows-desktop-user.ps1").read_text()
        launch = worker.index("Start-Process -FilePath $exe")
        for check in (
            "$identity.User.Value -ne $ExpectedSid",
            "$self.SessionId -ne $ExpectedSession",
            "WindowsBuiltInRole]::Administrator",
            "GetFolderPath('ApplicationData')",
            "Existing app settings",
            "Assert-DesktopProfile",
            "RequireStandard($self, $ExpectedSid)",
            "ProveDesktop()",
            "if ($Phase -eq 'probe')",
            "[IO.FileMode]::CreateNew",
        ):
            self.assertLess(worker.index(check), launch, check)
        self.assertIn("RequireStandard($app, $ExpectedSid)", worker)
        self.assertIn("Sample($app, $window)", worker)
        self.assertIn("$app.CloseMainWindow()", worker)
        self.assertNotIn("-Verb RunAs", worker)
        self.assertNotIn("Set-Acl", worker)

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
