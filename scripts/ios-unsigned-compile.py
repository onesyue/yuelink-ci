#!/usr/bin/env python3
"""Compile Runner, PacketTunnel and the widget (when present) on an iOS simulator.

The destination comes from `xcrun simctl list -j` on the runner. A device
SDK destination is not selected. The receipt records only the outcome.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from constants import (
    GO_KERNEL_BUILD_TAGS,
    IOS_COMPILER_DISCOVERY_TIMEOUT_SECONDS,
    IOS_GIT_REV_PARSE_TIMEOUT_SECONDS,
    IOS_NATIVE_BUILD_TIMEOUT_SECONDS,
    IOS_OTOOL_PROBE_TIMEOUT_SECONDS,
    IOS_SIMCTL_LIST_TIMEOUT_SECONDS,
)

TARGETS = ("Runner", "PacketTunnel")
# Sources that ship the home-screen widget must also compile it (fail closed).
WIDGET_TARGET = "YueLinkWidget"
WIDGET_SOURCE = Path("ios") / WIDGET_TARGET
_SWIFT_LINE = re.compile(
    r"SwiftCompile\b.*(?:/|\\)(?P<target>Runner|PacketTunnel|YueLinkWidget)(?:/|\\)"
)


def required_targets(checkout: Path) -> tuple[str, ...]:
    """Runner and PacketTunnel always; the widget when the source has it."""
    if (checkout / WIDGET_SOURCE).is_dir():
        return TARGETS + (WIDGET_TARGET,)
    return TARGETS


# The candidate Release configuration sets SUPPORTED_PLATFORMS to iphoneos,
# and Flutter only supports Debug on the simulator. PacketTunnel links
# libclash through SDK-specific search paths; simulator outputs belong in sim/.
CONFIGURATION = "Debug"
PRODUCT_DIRECTORY = "Debug-iphonesimulator"
_SIMULATOR_PLATFORM = re.compile(r"platform[ \t]+(?:7|IOSSIMULATOR)")
_UDID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
# Mach-O names of the native entry points consumed by PacketTunnelProvider.
_TUNNEL_EXPORTS = frozenset(
    [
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
)


def simulator_destination(payload: dict) -> str:
    """Return `platform=iOS Simulator,id=<udid>` for an available iPhone."""
    devices = payload.get("devices") if isinstance(payload, dict) else None
    if not isinstance(devices, dict) or not devices:
        raise ValueError("simctl")
    for entries in devices.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("isAvailable") is not True:
                continue
            name = entry.get("name")
            udid = entry.get("udid")
            if (
                isinstance(name, str)
                and name.startswith("iPhone")
                and isinstance(udid, str)
                and _UDID.fullmatch(udid)
            ):
                return f"platform=iOS Simulator,id={udid}"
    raise ValueError("simctl")


def compile_argv(destination: str, derived: Path) -> list[str]:
    prefix = "platform=iOS Simulator,id="
    if not destination.startswith(prefix) or not _UDID.fullmatch(destination[len(prefix):]):
        raise ValueError("destination")
    return [
        "xcodebuild",
        "-workspace",
        "ios/Runner.xcworkspace",
        "-scheme",
        "Runner",
        "-configuration",
        CONFIGURATION,
        "-sdk",
        "iphonesimulator",
        "-destination",
        destination,
        "-derivedDataPath",
        str(derived),
        "CODE_SIGNING_ALLOWED=NO",
        "CODE_SIGNING_REQUIRED=NO",
        "CODE_SIGN_IDENTITY=",
        "build",
    ]


def swift_compile_issues(log: str, targets: tuple[str, ...] = TARGETS) -> list[str]:
    seen = {match.group("target") for match in _SWIFT_LINE.finditer(log)}
    issues = [
        f"missing SwiftCompile evidence for {target}"
        for target in targets
        if target not in seen
    ]
    if "** BUILD SUCCEEDED **" not in log:
        issues.append("build did not succeed")
    return issues


def simulator_archive_issues(text: str) -> list[str]:
    """Check every object, including a member with no platform declaration."""
    # otool -l prints a heading ending in "(member.o):" for each archive member.
    preamble, *members = re.split(r"(?m)^.+\):[ \t]*$", text)
    if members and re.search(r"(?m)^[ \t]*platform", preamble):
        return ["platform outside an archive member"]
    for member in members or [text]:
        platforms = [
            line.strip()
            for line in member.splitlines()
            if line.lstrip().startswith("platform")
        ]
        if len(platforms) != 1 or not _SIMULATOR_PLATFORM.fullmatch(platforms[0]):
            return ["expected one iOS simulator platform per Mach-O image"]
    return []


def _inspect(path: Path, *args: str) -> str:
    result = _capture(
        ["xcrun", *args, str(path)], path.parent, IOS_OTOOL_PROBE_TIMEOUT_SECONDS
    )
    if result.returncode or result.stderr.strip() or not result.stdout.strip():
        raise ValueError(f"cannot inspect {path.name}")
    return result.stdout


def _simulator_image(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing native image {path.name}")
    if _inspect(path, "lipo", "-archs").split() != ["arm64"]:
        raise ValueError(f"unexpected architecture for {path.name}")
    commands = _inspect(path, "otool", "-l")
    if simulator_archive_issues(commands):
        raise ValueError(f"unexpected platform for {path.name}")
    return commands


def _require_kernel(path: Path) -> None:
    symbols = _inspect(path, "nm", "-gjU").splitlines()
    if _TUNNEL_EXPORTS.difference(symbols):
        raise ValueError(f"incomplete PacketTunnel exports in {path.name}")


def _has_dylib_command(commands: str, command: str, name: str) -> bool:
    return bool(
        re.search(
            rf"(?m)^[ \t]*cmd {command}\n[ \t]*cmdsize \d+\n"
            rf"[ \t]*name {re.escape(name)} \(offset \d+\)$",
            commands,
        )
    )


def _linked_code(executable: Path) -> Path:
    commands = _simulator_image(executable)
    if not os.access(executable, os.X_OK) or not re.search(
        r"(?m)^\s*cmd LC_MAIN$", commands
    ):
        raise ValueError(f"no executable entry point for {executable.name}")
    # Xcode can put the linked code in a debug dylib behind a launch stub.
    # Never use the existence of a sibling file as proof of that link.
    names = re.findall(r"(?m)^\s*name\s+(\S+\.debug\.dylib)\s+", commands)
    if not names:
        return executable
    library = executable.with_suffix(".debug.dylib")
    expected = f"@rpath/{library.name}"
    if names != [expected] or not _has_dylib_command(
        commands, "LC_LOAD_DYLIB", expected
    ):
        raise ValueError(f"unexpected debug link for {executable.name}")
    identity = _simulator_image(library)
    if not _has_dylib_command(identity, "LC_ID_DYLIB", expected):
        raise ValueError(f"unexpected debug library for {executable.name}")
    return library


def product_issues(derived: Path, widget: bool = False) -> list[str]:
    product = derived / "Build" / "Products" / PRODUCT_DIRECTORY / "Runner.app"
    extension = product / "PlugIns" / "PacketTunnel.appex"
    if not product.is_dir():
        return ["Runner.app was not produced"]
    if widget:
        appex = product / "PlugIns" / f"{WIDGET_TARGET}.appex"
        if appex.is_symlink() or not appex.is_dir():
            return [f"{WIDGET_TARGET}.appex was not embedded"]
    path = extension
    while path != derived.parent:
        if path.is_symlink():
            return ["indirect product directory"]
        path = path.parent
    try:
        _linked_code(product / "Runner")
        _require_kernel(_linked_code(extension / "PacketTunnel"))
    except ValueError as exc:
        return [str(exc)]
    return []


def _emit_failure(text: str) -> None:
    text = re.sub(
        r"(?i)\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b",
        "<redacted-id>",
        text,
    )
    lines = [line[:400] for line in text.splitlines() if line.strip()]
    # Clang's final error omits ld's cause and undefined-symbol references.
    # Include the preceding diagnostic block, while keeping console output bounded.
    indices = [i for i, line in enumerate(lines) if "error:" in line.lower()]
    selected = set()
    for index in indices[-20:]:
        selected.update(range(max(0, index - 12), index + 1))
    tail = [lines[i] for i in sorted(selected)][-80:] or lines[-20:]
    if tail:
        print("\n".join(tail), file=sys.stderr)


def _capture(
    argv: list[str], cwd: Path, timeout: int
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def build_simulator_kernel(source: Path, log) -> None:
    """Build into PacketTunnel's simulator SDK library search directory."""
    sdk = _capture(
        ["xcrun", "--sdk", "iphonesimulator", "--show-sdk-path"],
        source,
        IOS_COMPILER_DISCOVERY_TIMEOUT_SECONDS,
    )
    cc = _capture(
        ["xcrun", "--sdk", "iphonesimulator", "--find", "clang"],
        source,
        IOS_COMPILER_DISCOVERY_TIMEOUT_SECONDS,
    )
    log.write(sdk.stdout + sdk.stderr + cc.stdout + cc.stderr)
    if (
        sdk.returncode != 0
        or cc.returncode != 0
        or not sdk.stdout.strip()
        or not cc.stdout.strip()
    ):
        raise ValueError("kernel")
    flags = (
        "-target arm64-apple-ios15.5-simulator -isysroot "
        f"{sdk.stdout.strip()} -mios-simulator-version-min=15.5"
    )
    env = os.environ.copy()
    env["GOOS"] = "ios"
    env["GOARCH"] = "arm64"
    env["CGO_ENABLED"] = "1"
    env["CC"] = cc.stdout.strip()
    env["CGO_CFLAGS"] = flags
    env["CGO_LDFLAGS"] = flags
    env["GOTOOLCHAIN"] = env.get("GOTOOLCHAIN") or "local"
    if "-mod=" not in env.get("GOFLAGS", ""):
        env["GOFLAGS"] = (env.get("GOFLAGS", "") + " -mod=readonly").strip()
    archive = source / "ios" / "Frameworks" / "sim" / "libclash.a"
    archive.parent.mkdir(parents=True, exist_ok=True)
    code = subprocess.run(
        [
            "go",
            "build",
            "-buildmode=c-archive",
            "-trimpath",
            "-ldflags=-s -w -X github.com/metacubex/mihomo/constant.Version=yuelink",
            "-tags",
            GO_KERNEL_BUILD_TAGS,
            "-o",
            str(archive),
            ".",
        ],
        cwd=source / "core",
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
        timeout=IOS_NATIVE_BUILD_TIMEOUT_SECONDS,
        check=False,
    ).returncode
    if code != 0:
        raise ValueError("kernel")
    log.write(_simulator_image(archive))
    _require_kernel(archive)


def _exact_sha(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", value or ""):
        raise ValueError("sha")
    return value


def _head(checkout: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=IOS_GIT_REV_PARSE_TIMEOUT_SECONDS,
        check=False,
    )
    head = proc.stdout.strip()
    if proc.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("identity")
    return head


def verify(args: argparse.Namespace) -> int:
    source_sha = _exact_sha(args.expected_source)
    builder_sha = _exact_sha(args.expected_builder)
    source = args.checkout.resolve()
    builder = Path(__file__).resolve().parents[1]
    temp_dir = os.environ.get("RUNNER_TEMP", "")
    if not temp_dir.strip():
        raise ValueError("RUNNER_TEMP is required")
    temp = Path(temp_dir).resolve()
    output = args.receipt.resolve()
    build_log = temp / "ios-unsigned-compile.log"
    if (not output.is_relative_to(temp) or args.receipt.is_symlink() or output.exists()
            or build_log.is_symlink() or output == build_log):
        raise ValueError("receipt location")
    output.parent.mkdir(parents=True, exist_ok=True)
    receipt = {
        "schema": 1,
        "status": "failed",
        "source": source_sha,
        "builder": builder_sha,
        "sdk": "iphonesimulator",
        "stage": "identity",
    }
    result = 1
    failure = "verification failed"
    log_path: Path | None = None
    try:
        if _head(source) != source_sha or _head(builder) != builder_sha:
            raise ValueError("identity")
        receipt["stage"] = "simctl"
        listing = subprocess.run(
            ["xcrun", "simctl", "list", "-j"],
            cwd=source,
            capture_output=True,
            text=True,
            timeout=IOS_SIMCTL_LIST_TIMEOUT_SECONDS,
            check=False,
        )
        if listing.returncode != 0:
            raise ValueError("simctl")
        destination = simulator_destination(json.loads(listing.stdout))
        derived = source / "derived"
        log_path = build_log
        with log_path.open("w", encoding="utf-8") as log:
            receipt["stage"] = "kernel"
            build_simulator_kernel(source, log)
            receipt["stage"] = "compile"
            code = subprocess.run(
                compile_argv(destination, derived),
                cwd=source,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=IOS_NATIVE_BUILD_TIMEOUT_SECONDS,
                check=False,
            ).returncode
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        targets = required_targets(source)
        issues = swift_compile_issues(log_text, targets) + product_issues(
            derived, widget=WIDGET_TARGET in targets
        )
        if code != 0 or issues:
            raise ValueError("compile")
        receipt["status"] = "passed"
        receipt["stage"] = "passed"
        result = 0
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        if isinstance(exc, subprocess.TimeoutExpired):
            failure = "command timed out"
        elif isinstance(exc, (OSError, subprocess.SubprocessError)):
            failure = "command or file operation failed"
        receipt["outcome"] = "verification_failed"
        if log_path is not None and log_path.is_file():
            _emit_failure(log_path.read_text(encoding="utf-8", errors="replace"))
    finally:
        with output.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(receipt, indent=2) + "\n")
    if getattr(args, "json", False):
        report = {"ok": result == 0, **receipt}
        if result:
            report["error"] = failure
        print(json.dumps(report))
    return result


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    def path_arg(raw: str) -> Path:
        if not raw.strip():
            raise argparse.ArgumentTypeError("path cannot be empty")
        return Path(raw)

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--checkout", type=path_arg, required=True)
    parser.add_argument("--expected-source", required=True)
    parser.add_argument("--expected-builder", required=True)
    parser.add_argument("--receipt", type=path_arg, required=True)
    parser.add_argument("--json", action="store_true", help="print the verification result on stdout")
    try:
        options = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
        if len(options) != len(set(options)):
            parser.error("repeated option")
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code == 2 and "--json" in argv:
            print(json.dumps({"ok": False, "stage": "arguments", "error": "invalid arguments"}))
        raise
    try:
        return verify(args)
    except (OSError, ValueError, RuntimeError) as exc:
        if args.json:
            error = str(exc) if isinstance(exc, ValueError) else "invalid checkout or receipt location"
            print(json.dumps({"ok": False, "stage": "setup", "error": error}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
