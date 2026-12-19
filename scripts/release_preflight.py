"""Check signed release inputs and hosted runner capabilities before building."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys

from coverage_tools import coverage_tools_ready


STABLE_TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
GIT_SHA = re.compile(r"[0-9a-f]{40}")
XCODE_DEVELOPER_DIR = Path("/Applications/Xcode_26.6.app/Contents/Developer")
XCODE_VERSION = "Xcode 26.6"
KVM_DEVICE = Path("/dev/kvm")
KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12
HOSTS = {"macos": ("Darwin", "arm64"), "linux": ("Linux", "x86_64"),
         "windows": ("Windows", "amd64")}


def check(name: str, ready: bool, reason: str) -> bool:
    print(f"{'READY' if ready else 'NOT-READY'} {name} {reason}", flush=True)
    return ready


def check_capability(name: str) -> bool:
    if name == "xcode":
        tool = XCODE_DEVELOPER_DIR / "usr/bin/xcodebuild"
        if tool.is_file():
            version = subprocess.run([str(tool), "-version"], capture_output=True, text=True)
            if version.returncode == 0 and version.stdout.splitlines()[:1] == [XCODE_VERSION]:
                return check(name, True, f"{XCODE_VERSION} at {XCODE_DEVELOPER_DIR}")
        return check(name, False, f"CAPABILITY-MISSING xcode {XCODE_DEVELOPER_DIR}")
    if name == "android-kvm":
        import fcntl

        try:
            with KVM_DEVICE.open("rb") as device:
                available = fcntl.ioctl(device, KVM_GET_API_VERSION) == KVM_API_VERSION
        except OSError:
            available = False
        reason = f"{KVM_DEVICE} API {KVM_API_VERSION}" if available else "CAPABILITY-MISSING android-kvm"
        return check(name, available, reason)
    system, arch = HOSTS[name]
    ready = (platform.system(), platform.machine().lower()) == (system, arch)
    return check(name, ready, f"{system}/{arch}" if ready else f"CAPABILITY-MISSING {name} {system}/{arch}")


def release_binding(args: argparse.Namespace) -> bool:
    if not STABLE_TAG.fullmatch(args.tag):
        return check("stable_tag", False, "expected canonical stable vX.Y.Z; prerelease is retired")
    check("stable_tag", True, "stable vX.Y.Z")
    if not GIT_SHA.fullmatch(args.builder):
        return check("tag_binding", False, "expected an exact builder commit")
    resolved = subprocess.run(["bash", args.resolver, args.tag, args.builder],
                              capture_output=True, text=True)
    if resolved.returncode:
        lightweight = "public release ref must be an annotated tag" in resolved.stdout
        name = "tag_not_annotated" if lightweight else "tag_binding"
        return check(name, False, "expected verified annotated tag on the exact builder")
    try:
        binding = json.loads(resolved.stdout)
    except json.JSONDecodeError:
        return check("tag_binding", False, "invalid tag resolver JSON")
    if (not isinstance(binding, dict) or binding.get("tag") != args.tag
            or binding.get("builder") != args.builder):
        return check("tag_binding", False, "resolver returned a different tag or builder")
    source, run_id = binding.get("source"), binding.get("attestation_run")
    tag_object = binding.get("tag_object")
    if (not isinstance(source, str) or not GIT_SHA.fullmatch(source)
            or not isinstance(tag_object, str) or not GIT_SHA.fullmatch(tag_object)
            or not isinstance(run_id, str) or not re.fullmatch("[1-9][0-9]*", run_id)):
        return check("tag_binding", False, "invalid signed tag coordinates")
    check("tag_binding", True, f"verified annotated {args.tag} on {args.builder}")
    if args.dispatch_source is not None and args.dispatch_source != source:
        return check("dispatch_source", False, "source_sha differs from the signed annotation")
    verified = subprocess.run(["bash", args.verifier, "proof", args.tag, source, args.builder, run_id],
                              capture_output=True, text=True)
    if verified.returncode:
        if "tag version does not match attested pubspec" in verified.stderr:
            return check("pubspec_version", False, "tag version does not match attested pubspec")
        return check("source_attestation", False, f"no verified green proof for source {source} on builder {args.builder}")
    check("source_attestation", True, f"verified green run {run_id} for source {source}")
    # The signed releaseTag is read from pubspec.yaml at this exact private
    # source commit by source-attestation.yml. The verifier checks its equality.
    check("pubspec_version", True, f"attested pubspec at {source} matches {args.tag}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"source_commit={source}\nattestation_run_id={run_id}\n")
    print(f"ATTESTED_SOURCE_COMMIT={source}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    binding = commands.add_parser("release")
    for arg in ("tag", "builder", "resolver", "verifier"):
        binding.add_argument("--" + arg, required=True)
    binding.add_argument("--dispatch-source")
    caps = commands.add_parser("capability")
    caps.add_argument("name", choices=[*HOSTS, "xcode", "android-kvm"])
    coverage = commands.add_parser("coverage")
    coverage.add_argument("actual")
    coverage.add_argument("builder")
    args = parser.parse_args()
    if args.command == "capability":
        ready = check_capability(args.name)
    elif args.command == "coverage":
        ready = coverage_tools_ready(args.actual, args.builder)
    else:
        ready = release_binding(args)
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
