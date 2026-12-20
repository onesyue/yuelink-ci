"""Simulator destination and SwiftCompile evidence for unsigned iOS compilation."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import constants

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "ios_unsigned_compile", ROOT / "scripts" / "ios-unsigned-compile.py"
)
assert SPEC and SPEC.loader
compile_mod = importlib.util.module_from_spec(SPEC)
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    SPEC.loader.exec_module(compile_mod)

PHONE = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"


def _listing(available: bool, name: str = "iPhone 17") -> dict:
    return {
        "devices": {
            "com.apple.CoreSimulator.SimRuntime.iOS-26-6": [
                {
                    "name": name,
                    "udid": PHONE,
                    "isAvailable": available,
                }
            ]
        }
    }


class IosUnsignedCompileTests(unittest.TestCase):
    def test_destination_cannot_append_xcode_options(self) -> None:
        for suffix in (",OS=latest", "\n", " "):
            with self.subTest(suffix=suffix):
                listing = _listing(True)
                next(iter(listing["devices"].values()))[0]["udid"] += suffix
                with self.assertRaises(ValueError):
                    compile_mod.simulator_destination(listing)
                with self.assertRaises(ValueError):
                    compile_mod.compile_argv("platform=iOS Simulator,id=" + PHONE + suffix, Path("derived"))

    def test_native_build_limits_stay_pinned(self) -> None:
        self.assertEqual(
            compile_mod.IOS_NATIVE_BUILD_TIMEOUT_SECONDS,
            constants.IOS_NATIVE_BUILD_TIMEOUT_SECONDS,
        )
        self.assertEqual(constants.IOS_NATIVE_BUILD_TIMEOUT_SECONDS, 2400)
        self.assertEqual(
            compile_mod.IOS_COMPILER_DISCOVERY_TIMEOUT_SECONDS,
            constants.IOS_COMPILER_DISCOVERY_TIMEOUT_SECONDS,
        )
        self.assertEqual(constants.IOS_COMPILER_DISCOVERY_TIMEOUT_SECONDS, 60)

    def test_available_iphone_is_selected_from_simctl_json(self) -> None:
        listing = _listing(True)
        listing["devices"]["com.apple.CoreSimulator.SimRuntime.iOS-26-6"].insert(
            0,
            {"name": "iPad Pro", "udid": "IPAD", "isAvailable": True},
        )
        destination = compile_mod.simulator_destination(listing)
        self.assertEqual(destination, f"platform=iOS Simulator,id={PHONE}")

    def test_unavailable_iphone_fails(self) -> None:
        with self.assertRaises(ValueError):
            compile_mod.simulator_destination(_listing(False))

    def test_compile_uses_the_simulator_sdk(self) -> None:
        argv = compile_mod.compile_argv(
            f"platform=iOS Simulator,id={PHONE}", Path("derived")
        )
        self.assertIn("iphonesimulator", argv)
        self.assertIn("build", argv)
        self.assertNotIn("CODE_SIGNING_ALLOWED=YES", argv)
        self.assertEqual(argv[argv.index("-configuration") + 1], "Debug")
        self.assertNotIn("Release", argv)
        self.assertEqual(compile_mod.PRODUCT_DIRECTORY, "Debug-iphonesimulator")
        source = (ROOT / "scripts" / "ios-unsigned-compile.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("generic/platform", source)

    def test_device_destination_is_rejected(self) -> None:
        forbidden = "generic" + "/platform=iOS"
        with self.assertRaises(ValueError):
            compile_mod.compile_argv(forbidden, Path("derived"))

    def test_warm_success_without_swift_compile_fails(self) -> None:
        issues = compile_mod.swift_compile_issues("** BUILD SUCCEEDED **\n")
        self.assertTrue(any("Runner" in issue for issue in issues))
        self.assertTrue(any("PacketTunnel" in issue for issue in issues))

    def test_swift_compile_of_both_targets_passes(self) -> None:
        log = "SwiftCompile normal arm64 Compiling A.swift /src/ios/Runner/A.swift\nSwiftCompile normal arm64 Compiling B.swift /src/ios/PacketTunnel/B.swift\n** BUILD SUCCEEDED **"
        self.assertEqual(compile_mod.swift_compile_issues(log), [])

    def test_widget_source_requires_widget_compile_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            self.assertEqual(
                compile_mod.required_targets(checkout), compile_mod.TARGETS
            )
            (checkout / "ios" / "YueLinkWidget").mkdir(parents=True)
            targets = compile_mod.required_targets(checkout)
        self.assertIn("YueLinkWidget", targets)
        log = "SwiftCompile normal arm64 Compiling A.swift /src/ios/Runner/A.swift\nSwiftCompile normal arm64 Compiling B.swift /src/ios/PacketTunnel/B.swift\n** BUILD SUCCEEDED **"
        issues = compile_mod.swift_compile_issues(log, targets)
        self.assertEqual(issues, ["missing SwiftCompile evidence for YueLinkWidget"])
        log += "\nSwiftCompile normal arm64 Compiling W.swift /src/ios/YueLinkWidget/W.swift"
        self.assertEqual(compile_mod.swift_compile_issues(log, targets), [])

    def test_device_archive_is_not_a_simulator_binary(self) -> None:
        self.assertTrue(compile_mod.simulator_archive_issues(""))
        self.assertTrue(compile_mod.simulator_archive_issues("platform 2\n"))
        self.assertEqual(
            compile_mod.simulator_archive_issues("platform IOSSIMULATOR\n"), []
        )
        self.assertEqual(compile_mod.simulator_archive_issues("platform 7\n"), [])

    def test_malformed_platform_and_every_archive_member_are_checked(self) -> None:
        simulator = "libclash.a(go.o):\n  cmd LC_BUILD_VERSION\n platform 7\n"
        self.assertEqual(compile_mod.simulator_archive_issues(simulator * 2), [])
        for invalid in (
            "platform 7 wrong",
            "not a platform 7",
            "platform IOSSIMULATOR\nplatform 2",
            "platform 2\n" + simulator,
            simulator + "libclash.a(other.o):\n cmd LC_VERSION_MIN_IPHONEOS",
            simulator + "libclash.a(other.o):\n cmd LC_BUILD_VERSION\n platform 2",
        ):
            with self.subTest(report=invalid):
                self.assertTrue(compile_mod.simulator_archive_issues(invalid))

    def test_prepare_step_targets_the_simulator(self) -> None:
        job = (ROOT / ".github/workflows/dial-gate.yml").read_text(encoding="utf-8")
        job = job.split("ios_unsigned_compile:", 1)[1]
        self.assertIn("flutter build ios --simulator --config-only --no-pub", job)
        self.assertNotIn("flutter build ios --release", job)
        self.assertNotIn("dart setup.dart build -p ios", job)


class IosJsonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.receipt = Path(temp.name) / "result.json"
        self.argv = [
            "--checkout", temp.name, "--expected-source", "a" * 40,
            "--expected-builder", "a" * 40, "--receipt", str(self.receipt),
        ]
        self.stdout = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.stdout))
        self.enterContext(patch.dict(os.environ, RUNNER_TEMP=temp.name))

    def test_json_matches_receipt_without_simulator_id(self):
        listing = subprocess.CompletedProcess([], 0, stdout=json.dumps(_listing(True)))
        with (
            patch.object(compile_mod, "_head", return_value="a" * 40),
            patch.object(compile_mod, "build_simulator_kernel"),
            patch.object(compile_mod, "swift_compile_issues", return_value=[]),
            patch.object(compile_mod, "product_issues", return_value=[]),
            patch.object(subprocess, "run", side_effect=[listing, subprocess.CompletedProcess([], 0)]),
        ):
            self.assertEqual(compile_mod.main(["--json", *self.argv]), 0)
        self.assertEqual(json.loads(self.stdout.getvalue()), {"ok": True, **json.loads(self.receipt.read_text())})
        self.assertNotIn(PHONE, self.stdout.getvalue())

    def test_timeout_preserves_failure_stage_without_command_output(self):
        with (
            patch.object(compile_mod, "_head", return_value="a" * 40),
            patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(PHONE, 1)),
        ):
            self.assertEqual(compile_mod.main([*self.argv, "--json"]), 1)
        data = json.loads(self.stdout.getvalue())
        self.assertFalse(data["ok"])
        self.assertEqual(data["stage"], "simctl")
        self.assertIn("timed out", data["error"])
        self.assertNotIn(PHONE, self.stdout.getvalue())
        self.assertEqual(json.loads(self.receipt.read_text())["outcome"], "verification_failed")

    def test_missing_temp_and_invalid_arguments_do_not_run_commands(self):
        os.environ.pop("RUNNER_TEMP")
        with patch.object(subprocess, "run") as run:
            self.assertEqual(compile_mod.main(self.argv), 1)
            self.assertEqual(self.stdout.getvalue(), "")
            self.assertEqual(compile_mod.main(["--json", *self.argv]), 1)
            self.assertEqual(json.loads(self.stdout.getvalue())["stage"], "setup")
            for extra in (["--json"], ["--rece", "bad"], ["--checkout=other"]):
                with self.subTest(extra=extra), contextlib.redirect_stdout(io.StringIO()) as out:
                    with self.assertRaises(SystemExit) as raised:
                        compile_mod.main(["--json", *self.argv, *extra])
                    self.assertEqual(raised.exception.code, 2)
                    self.assertEqual(json.loads(out.getvalue())["stage"], "arguments")
            run.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_receipt_cannot_be_the_compile_log(self):
        log = self.receipt.with_name("ios-unsigned-compile.log")
        with patch.object(subprocess, "run") as run:
            self.assertEqual(compile_mod.main([*self.argv[:-1], str(log), "--json"]), 1)
            run.assert_not_called()
        self.assertFalse(log.exists())
        self.assertEqual(json.loads(self.stdout.getvalue())["error"], "receipt location")


class FailureDiagnosticsTests(unittest.TestCase):
    def test_linker_cause_survives_generic_clang_error(self) -> None:
        log = "Ld PacketTunnel normal arm64\nld: framework 'MissingFramework' not found\nclang: error: linker command failed with exit code 1"
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            compile_mod._emit_failure(log)
        self.assertIn("ld: framework 'MissingFramework' not found", stderr.getvalue())

    def test_undefined_symbol_references_are_preserved(self) -> None:
        log = 'Undefined symbols for architecture arm64:\n  "_missing_native_call", referenced from:\n      _start in bridge.o\nld: symbol(s) not found for architecture arm64\nclang: error: linker command failed with exit code 1'
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            compile_mod._emit_failure(log)
        self.assertIn("_missing_native_call", stderr.getvalue())

    def test_simulator_identifier_is_redacted_from_context(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            compile_mod._emit_failure(
                f"destination id={PHONE}\nclang: error: link failed"
            )
        self.assertNotIn(PHONE, stderr.getvalue())
        self.assertIn("<redacted-id>", stderr.getvalue())


PLATFORM = "      cmd LC_BUILD_VERSION\n platform 7\n"
EXPORTS = [
    "_ForceGc",
    "_ForceGcNow",
    "_FreeCString",
    "_GetDataPlaneStats",
    "_InitCore",
    "_IsRunning",
    "_NotifyNetworkChanged",
    "_ResetDNS",
    "_SetMemoryBudget",
    "_StartCoreWithBorrowedTun",
    "_StopCore",
    "_ValidateConfigSyntax",
]


class SimulatorProductTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.derived = Path(temp.name)
        self.product = self.derived / "Build/Products/Debug-iphonesimulator/Runner.app"
        self.extension = self.product / "PlugIns/PacketTunnel.appex"
        self.extension.mkdir(parents=True)
        self.runner = self.product / "Runner"
        self.tunnel = self.extension / "PacketTunnel"
        self.reports: dict[tuple[str, Path], str] = {}
        self.probe = patch.object(compile_mod, "_capture", side_effect=self.capture)
        self.probe.start()
        self.addCleanup(self.probe.stop)

    def capture(self, argv, cwd, timeout):
        self.assertEqual(argv[0], "xcrun")
        self.assertEqual(timeout, constants.IOS_OTOOL_PROBE_TIMEOUT_SECONDS)
        command = " ".join(argv[1:-1])
        report = self.reports.get((command, Path(argv[-1])))
        if report is None:
            return subprocess.CompletedProcess(argv, 1, "", "unavailable")
        return subprocess.CompletedProcess(argv, 0, report, "")

    def install(self, *, debug=False) -> None:
        for binary in (self.runner, self.tunnel):
            binary.write_bytes(b"fixture")
            binary.chmod(0o755)
            self.reports["lipo -archs", binary] = "arm64\n"
            commands = PLATFORM + "      cmd LC_MAIN\n"
            code = binary
            if debug:
                code = binary.with_suffix(".debug.dylib")
                code.write_bytes(b"debug")
                self.reports["lipo -archs", code] = "arm64\n"
                link = f"     name @rpath/{code.name} (offset 24)\n"
                commands += "      cmd LC_LOAD_DYLIB\n  cmdsize 56\n" + link
                self.reports["otool -l", code] = (
                    PLATFORM + "      cmd LC_ID_DYLIB\n  cmdsize 56\n" + link
                )
            self.reports["otool -l", binary] = commands
            if binary == self.tunnel:
                self.reports["nm -gjU", code] = "\n".join(EXPORTS) + "\n"

    def test_empty_bundle_or_missing_extension_does_not_pass(self):
        self.assertTrue(compile_mod.product_issues(self.derived))
        self.install()
        self.tunnel.unlink()
        self.assertTrue(compile_mod.product_issues(self.derived))
        self.tunnel.symlink_to(self.runner)
        self.assertTrue(compile_mod.product_issues(self.derived))

    def test_direct_link_and_debug_dylib_both_pass(self):
        for debug in (False, True):
            self.install(debug=debug)
            self.assertEqual(compile_mod.product_issues(self.derived), [])

    def test_widget_appex_must_be_embedded_when_required(self):
        self.install()
        self.assertEqual(compile_mod.product_issues(self.derived), [])
        issues = compile_mod.product_issues(self.derived, widget=True)
        self.assertEqual(issues, ["YueLinkWidget.appex was not embedded"])
        widget = self.product / "PlugIns" / "YueLinkWidget.appex"
        widget.symlink_to(self.extension)
        self.assertTrue(compile_mod.product_issues(self.derived, widget=True))
        widget.unlink()
        widget.mkdir()
        self.assertEqual(compile_mod.product_issues(self.derived, widget=True), [])

    def test_redirected_plugin_directory_is_not_embedded(self):
        self.install()
        plugins = self.extension.parent
        target = self.derived / "external"
        plugins.rename(target)
        plugins.symlink_to(target, target_is_directory=True)
        self.assertTrue(compile_mod.product_issues(self.derived))

    def test_failed_nm_or_non_executable_runner_is_rejected(self):
        self.install()
        self.runner.chmod(0o644)
        self.assertTrue(compile_mod.product_issues(self.derived))
        self.runner.chmod(0o755)
        del self.reports["nm -gjU", self.tunnel]
        self.assertTrue(compile_mod.product_issues(self.derived))

    def test_only_the_linked_extension_image_can_supply_all_symbols(self):
        for debug in (True, False):
            self.install(debug=debug)
            library = self.tunnel.with_suffix(".debug.dylib")
            current, inactive = (
                (library, self.tunnel) if debug else (self.tunnel, library)
            )
            self.reports["nm -gjU", inactive] = "\n".join(EXPORTS)
            for symbol in EXPORTS:
                with self.subTest(debug=debug, missing=symbol):
                    self.reports["nm -gjU", current] = "\n".join(
                        name if name != symbol else name + "V2" for name in EXPORTS
                    )
                    self.assertTrue(compile_mod.product_issues(self.derived))

    def test_failed_probe_wrong_cpu_or_platform_on_any_image_fails(self):
        self.install(debug=True)
        for executable in (self.runner, self.tunnel):
            for path in (executable, executable.with_suffix(".debug.dylib")):
                for probe, bad in (
                    ("lipo -archs", "x86_64\n"),
                    ("lipo -archs", "arm64 x86_64\n"),
                    ("otool -l", "platform 2\n"),
                    ("otool -l", None),
                ):
                    with (
                        self.subTest(image=path.name, probe=probe, bad=bad),
                        patch.dict(self.reports, {(probe, path): bad}),
                    ):
                        self.assertTrue(compile_mod.product_issues(self.derived))

    def test_missing_debug_dylib_or_wrong_link_is_not_a_direct_build(self):
        self.install(debug=True)
        self.reports["nm -gjU", self.tunnel] = "\n".join(EXPORTS)
        key = ("otool -l", self.tunnel)
        original = self.reports[key]
        self.reports[key] = original.replace("@rpath/PacketTunnel.", "@rpath/Old.")
        self.assertTrue(compile_mod.product_issues(self.derived))
        self.reports[key] = original.replace("LC_LOAD_DYLIB", "LC_LOAD_WEAK_DYLIB")
        self.assertTrue(compile_mod.product_issues(self.derived))
        self.reports[key] = original
        self.tunnel.with_suffix(".debug.dylib").unlink()
        self.assertTrue(compile_mod.product_issues(self.derived))


class SimulatorKernelTests(unittest.TestCase):
    def test_build_installs_into_simulator_search_path_without_overwriting_device(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)
            frameworks = source / "ios" / "Frameworks"
            frameworks.mkdir(parents=True)
            device = frameworks / "libclash.a"
            device.write_bytes(b"device archive")
            expected = frameworks / "sim" / "libclash.a"

            def build(argv, **kwargs):
                output = Path(argv[argv.index("-o") + 1])
                self.assertTrue(output.parent.is_dir())
                output.write_bytes(b"simulator archive")
                output.with_suffix(".h").write_text("// generated header")
                self.assertEqual(kwargs["env"]["GOOS"], "ios")
                self.assertIn("-simulator", kwargs["env"]["CGO_CFLAGS"])
                return subprocess.CompletedProcess(argv, 0)

            probes = [
                subprocess.CompletedProcess([], 0, "/sdk\n", ""),
                subprocess.CompletedProcess([], 0, "/clang\n", ""),
                subprocess.CompletedProcess([], 0, "arm64\n", ""),
                subprocess.CompletedProcess([], 0, PLATFORM, ""),
                subprocess.CompletedProcess([], 0, "\n".join(EXPORTS), ""),
            ]
            with (
                patch.object(compile_mod, "_capture", side_effect=probes) as capture,
                patch.object(compile_mod.subprocess, "run", side_effect=build),
            ):
                compile_mod.build_simulator_kernel(source, io.StringIO())
            self.assertTrue(
                expected.is_file(), "Xcode's simulator search path has no archive"
            )
            self.assertTrue(expected.with_suffix(".h").is_file())
            self.assertEqual(device.read_bytes(), b"device archive")
            self.assertEqual(capture.call_args.args[0][-1], str(expected))
