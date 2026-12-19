"""Check signed release inputs and hosted runner capabilities before building."""

import argparse
import json
import os
import platform
import re
import runpy
import subprocess
import sys
from pathlib import Path

from coverage_tools import coverage_tools_ready
from release_drift import STABLE_TAG, drift_reasons, parse_object, read_manifest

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
        reason = "prerelease is retired" if "-" in args.tag else "仅接受规范的稳定版标签 vX.Y.Z"
        return check("stable_tag", False, reason)
    check("stable_tag", True, "stable vX.Y.Z")
    if not re.fullmatch("[0-9a-f]{40}", args.builder):
        return check("tag_binding", False, "构建提交无效")
    resolved = subprocess.run(["bash", args.resolver, args.tag, args.builder],
                              capture_output=True, text=True)
    if resolved.returncode:
        lightweight = "public release ref must be an annotated tag" in resolved.stdout
        name = "tag_not_annotated" if lightweight else "tag_binding"
        return check(name, False, "expected verified annotated tag on the exact builder")
    try:
        binding = parse_object(resolved.stdout)
        source, run_id = binding.get("source"), binding.get("attestation_run")
        if (binding.get("tag") != args.tag or binding.get("builder") != args.builder
                or not isinstance(source, str) or not re.fullmatch("[0-9a-f]{40}", source)
                or not isinstance(run_id, str) or not re.fullmatch("[1-9][0-9]*", run_id)):
            raise ValueError
    except (ValueError, RecursionError):
        return check("tag_binding", False, "标签解析结果无效或与请求不符")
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


def classify_manifest(manifest: object) -> dict:
    """仅诊断合成数据，不验签、不读取凭据，也不作为发布凭据。"""
    if not isinstance(manifest, dict):
        return {"status": "fail", "checks": {
            "preflight": {"status": "fail", "reasons": ["invalid_manifest"]}}}

    tag = manifest.get("tag")
    valid_tag = isinstance(tag, str) and STABLE_TAG.fullmatch(tag)
    try:
        drift = drift_reasons(tag, manifest.get("version"), manifest.get("first_shipped_at"),
                              manifest.get("observed_at"))
    except ValueError:
        drift = ["invalid_drift_input"]
    # Import only for this opt-in command. The verifier's CLI never runs here.
    closure = runpy.run_path(str(Path(__file__).with_name("verify-release-closure.py")))
    result = closure["offline_closure"](manifest)
    checks = {
        "preflight": {"status": "pass" if valid_tag else "fail",
                      "reasons": ["stable_tag" if valid_tag else "invalid_tag"]},
        "drift": {"status": "pass" if not drift else "warn" if drift == ["untagged_recent"] else "fail",
                  "reasons": drift or ["channel_matches"]},
        "closure": {"status": "pass" if result == "closure_complete" else "fail",
                    "reasons": [result]},
    }
    statuses = {item["status"] for item in checks.values()}
    status = "fail" if "fail" in statuses else "warn" if "warn" in statuses else "pass"
    return {"status": status, "checks": checks}


def diagnose(path: Path) -> int:
    try:
        with path.open("rb") as stream:
            manifest = read_manifest(stream)
    except (OSError, ValueError, RecursionError):
        manifest = None
    report = classify_manifest(manifest)
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] == "fail")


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
    offline = commands.add_parser(
        "diagnose", help="离线诊断合成发布清单",
        description="仅离线诊断，不验签。提供 tag、version、platforms、sha256Sums 原文、"
                    "sha256SumsSha256 和 artifacts（按文件名提供 sha256、size）。"
                    "有未打标签的变更时，提供 first_shipped_at 与 observed_at（秒）。")
    offline.add_argument("manifest", type=Path, help="合成清单的 JSON 文件路径")
    args = parser.parse_args()
    if args.command == "diagnose":
        return diagnose(args.manifest)
    try:
        if args.command == "capability":
            ready = check_capability(args.name)
        elif args.command == "coverage":
            ready = coverage_tools_ready(args.actual, args.builder)
        else:
            ready = release_binding(args)
    except (OSError, KeyError, ValueError, ImportError, subprocess.SubprocessError):
        ready = check(args.command, False, "无法读取或验证预检结果")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(main())
