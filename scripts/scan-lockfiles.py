#!/usr/bin/env python3
"""Scan the YueLink lockfiles and enforce the CI advisory policy."""

import json
import math
import os
import re
import runpy
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))


def go_sbom(core):
    if not (core / "go.sum").is_file():
        raise ValueError("missing Go checksums")

    env = {**os.environ, "GOWORK": "off", "GOFLAGS": ""}

    def go(*args, timeout):
        return subprocess.run(
            ["go", *args], cwd=core, env=env, capture_output=True, text=True,
            timeout=timeout, check=True,
        ).stdout

    # go.sum includes historical versions and modules needed only to resolve
    # the dependency graph. In a tidy Go 1.17+ module, go.mod lists the modules
    # that provide imported packages, including tests and platform build tags.
    go("mod", "tidy", "-diff", timeout=_LIMITS["GO_MOD_TIDY_TIMEOUT_SECONDS"])
    checksums = (core / "go.sum").read_text(encoding="utf-8").splitlines()
    if not any(line.strip() for line in checksums) or any(
        len(line.split()) != 3 for line in checksums if line.strip()
    ):
        raise ValueError("Go 校验清单为空或格式无效")
    manifest = json.loads(
        go("mod", "edit", "-json", timeout=_LIMITS["GO_MOD_EDIT_TIMEOUT_SECONDS"])
    )
    required = [module["Path"] for module in manifest["Require"]]
    if not required or not all(isinstance(path, str) and path for path in required):
        raise ValueError("empty Go requirements")

    # Report replacement coordinates when versioned. A local replacement has
    # no registry version, but its third-party imports are in the tidy graph.
    coordinates = (
        r'{{with or .Replace .}}{{if .Version}}{{printf "%s\t%s" .Path .Version}}{{end}}{{end}}'
    )
    selected = go("list", "-m", "-mod=readonly", "-f", coordinates, *required, timeout=_LIMITS["GO_LIST_TIMEOUT_SECONDS"])
    modules = {tuple(line.split("\t")) for line in selected.splitlines() if line}
    if not modules or any(len(pair) != 2 or not all(pair) for pair in modules):
        raise ValueError("empty Go scan inventory")
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "components": [
            {
                "type": "library",
                "name": name,
                "version": version,
                "purl": f"pkg:golang/{quote(name, safe='/')}@{quote(version, safe='')}",
            }
            for name, version in sorted(modules)
        ],
    }


def version_key(version, ecosystem):
    match = re.fullmatch(
        r"v?(\d+)\.(\d+)\.(\d+)(?:-([\w.-]+))?(?:\+([\w.-]+))?", version
    )
    if match is None:
        return None
    major, minor, patch, prerelease, build = match.groups()

    def identifiers(value):
        return tuple(
            (0, int(part)) if part.isdecimal() else (1, part)
            for part in value.split(".")
        ) if value else ()

    # Pub orders build suffixes. Go SemVer treats +incompatible as metadata.
    return (
        int(major), int(minor), int(patch), prerelease is None,
        identifiers(prerelease), identifiers(build) if ecosystem == "Pub" else (),
    )


def has_fix(vulnerability, package):
    ecosystem = package["ecosystem"]
    installed = version_key(package["version"], ecosystem)
    if installed is None:
        return False
    for affected in vulnerability.get("affected", []):
        identity = affected.get("package", {})
        if (identity.get("name"), identity.get("ecosystem")) != (
            package["name"], ecosystem
        ):
            continue
        for version_range in affected.get("ranges", []):
            if version_range["type"] not in {"ECOSYSTEM", "SEMVER"}:
                continue
            for event in version_range["events"]:
                fixed = version_key(event.get("fixed", ""), ecosystem)
                if fixed is not None and fixed > installed:
                    return True
    return False


def entries(value):
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ValueError("扫描结果列表无效")
    return value


def summarize(report):
    counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "UNKNOWN": 0}
    blocking = 0
    for source in entries(report["results"]):
        for finding in entries(source["packages"]):
            advisories = {
                v["id"]: v for v in entries(finding.get("vulnerabilities", []))
            }
            groups = entries(finding.get("groups", []))
            if advisories and not groups:
                raise ValueError("漏洞缺少分组")
            for group in groups:
                score = group["max_severity"]
                if (
                    isinstance(score, bool)
                    or not group["ids"]
                    or not isinstance(group["ids"], list)
                ):
                    raise ValueError("漏洞分组无效")
                score = 0 if score in (None, "") else float(score)
                if not math.isfinite(score):
                    raise ValueError("漏洞评分无效")
                if 9 <= score <= 10:
                    severity = "CRITICAL"
                elif 7 <= score < 9:
                    severity = "HIGH"
                elif 4 <= score < 7:
                    severity = "MEDIUM"
                elif 0 < score < 4:
                    severity = "LOW"
                else:
                    severity = "UNKNOWN"
                counts[severity] += 1
                if severity in {"HIGH", "CRITICAL"} and any(
                    has_fix(advisories[advisory], finding["package"])
                    for advisory in group["ids"]
                ):
                    blocking += 1
    return counts, blocking


GO_INPUT = "core/go.mod + go.sum"
SCAN_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    OverflowError,
    RecursionError,
    subprocess.SubprocessError,
)


def tidy_drift(error):
    # Only the fixed headers from go mod tidy -diff are public. A nonzero
    # status by itself can also mean a parse, download or tool failure.
    if not isinstance(error, subprocess.CalledProcessError) or error.cmd != [
        "go",
        "mod",
        "tidy",
        "-diff",
    ]:
        return []
    lines = (error.stdout or "").splitlines()
    return [
        f"core/{name}"
        for name in ("go.mod", "go.sum")
        if f"diff current/{name} tidy/{name}" in lines
    ]


def check_pub_lock(path):
    contents = path.read_text(encoding="utf-8-sig")
    try:
        import yaml
    except ModuleNotFoundError:
        # The standalone OSV job has no Python dependencies. Let OSV parse
        # the YAML there, but require a versioned inventory in generated locks.
        if not re.search(r"(?m)^packages:", contents) or not re.search(
            r"(?:^\s+|[{,]\s*)version:\s*[^\s#}\]]", contents, re.MULTILINE
        ):
            raise ValueError("缺少依赖版本")
        return
    try:
        document = yaml.safe_load(contents)
    except yaml.YAMLError as exc:
        raise ValueError("锁文件格式无效") from exc
    packages = document.get("packages") if isinstance(document, dict) else None
    if not isinstance(packages, dict) or not packages:
        raise ValueError("缺少依赖清单")
    for package in packages.values():
        version = package.get("version") if isinstance(package, dict) else None
        if not isinstance(version, str) or not version.strip():
            raise ValueError("缺少依赖版本")


def scan_inputs(scanner, source, report, structured):
    scanner = Path(scanner).resolve()
    source = Path(source).resolve()
    with tempfile.TemporaryDirectory(prefix="yuelink-osv-") as directory:
        work = Path(directory)
        config = work / "osv-scanner.toml"
        config.touch()
        bom = work / "go-modules.cdx.json"
        report["input"] = GO_INPUT
        try:
            bom.write_text(json.dumps(go_sbom(source / "core")))
        except SCAN_ERRORS as exc:
            report["drift"] = tidy_drift(exc)
            if not structured:
                print("core/go.mod + go.sum: Go dependency inventory unverified")
            return 2
        for lockfile, option in (
            ("pubspec.lock", f"--lockfile={source / 'pubspec.lock'}"),
            (GO_INPUT, f"--sbom={bom}"),
        ):
            report["input"] = lockfile
            if lockfile == "pubspec.lock":
                check_pub_lock(source / lockfile)
            scan = subprocess.run(
                [
                    str(scanner),
                    "scan",
                    "source",
                    option,
                    f"--config={config}",
                    "--no-resolve",
                    "--no-call-analysis",
                    "--all-vulns",
                    "--format=json",
                ],
                cwd=work,
                capture_output=True,
                text=True,
                timeout=_LIMITS["OSV_SCAN_TIMEOUT_SECONDS"],
                check=False,
            )
            # Raw output can contain dependency names from the private repository.
            if scan.returncode not in {0, 1}:
                report["osv_exit"] = scan.returncode
                if not structured:
                    print(f"{lockfile}: OSV scan unverified (exit {scan.returncode})")
                return 2
            counts, blocking = summarize(json.loads(scan.stdout))
            if scan.returncode == 1 and not any(counts.values()):
                raise ValueError("扫描器报告发现漏洞，但结果为空")
            report["scans"].append(
                {
                    "lockfile": lockfile,
                    "osv_exit": scan.returncode,
                    "counts": counts,
                    "blocking": blocking,
                }
            )
            if not structured:
                summary = ", ".join(
                    f"{severity} {count}" for severity, count in counts.items()
                )
                print(
                    f"- `{lockfile}` (OSV exit {scan.returncode}): {summary}; blocking {blocking}"
                )
    del report["input"]
    return int(any(item["blocking"] for item in report["scans"]))


def main(scanner, source, *, json_output=False):
    report = {"schema_version": 1, "drift": [], "scans": []}
    try:
        code = scan_inputs(scanner, source, report, json_output)
    except SCAN_ERRORS:
        if not json_output:
            print(
                "OSV scan unverified: could not read or scan both dependency inputs",
                file=sys.stderr,
            )
        code = 2
    if json_output:
        status, reason = (
            ("ok", "未发现需要阻断的漏洞"),
            ("blocked", "存在可修复的高危或严重漏洞"),
            ("unverified", "依赖输入或扫描结果无法核实"),
        )[code]
        if report["drift"]:
            status, reason = "drift", "Go 依赖清单与整理结果不一致"
        report.update(exit_code=code, status=status, reason=reason)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    args = sys.argv[1:]
    structured = "--json" in args
    if structured:
        args.remove("--json")
    if len(args) != 2:
        if structured:
            print(
                json.dumps(
                    {
                        "schema_version": 1,
                        "exit_code": 2,
                        "status": "unverified",
                        "reason": "需要扫描器和源码目录两个参数",
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(
                "OSV scan unverified: could not read or scan both dependency inputs",
                file=sys.stderr,
            )
        sys.exit(2)
    sys.exit(main(*args, json_output=structured))
