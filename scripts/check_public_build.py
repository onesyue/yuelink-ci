#!/usr/bin/env python3
"""Self-check for the canonical public build workflow.

The private repository no longer carries a product workflow, so this file is
not a projection of one. Write mode is refused by sync-build.sh. build.yml
calls plan, validate, build-matrix, publish and the dial gate. A missing
called workflow, a missing marker, or a private checkout without the deploy
key fails closed.
"""

from __future__ import annotations

import json
import re
import runpy
import sys
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))

MIN_PRIVATE_CHECKOUTS = _LIMITS["MIN_PRIVATE_CHECKOUTS"]
CALLED = {
    "plan": "plan.yml",
    "validate": "validate.yml",
    "build": "build-matrix.yml",
    "publish": "publish.yml",
}
INSTALLER = re.compile(
    r"onesyue/yuelink-ci/\.github/actions/setup-flutter@[0-9a-f]{40}"
)
_JOB_HEAD = re.compile(r"(?m)^(?=  [A-Za-z0-9_-]+:\s*$)")
REQUIRED = (
    "PUBLIC CI MIRROR",
    "resolve-release-tag.sh",
    "vless-reality-tfo",
    "vless-reality",
    "vless-ws-tls",
    "hysteria2",
    "stable manifest must contain all 9 platform artifacts",
    "dart run tool/windows_durability_probe.dart",
    "name: Sign root manifest and promote (in-pipeline)",
    'bash scripts/ci/promote_in_pipeline.sh "$APP_VERSION"',
    'bash .public-builder/sync-build.sh --check "$GITHUB_WORKSPACE"',
    "repository: onesyue/yuelink-ci",
    "FLUTTER_VERSION:",
    "GO_VERSION:",
    "needs.plan.result == 'success'",
    "needs.validate.result == 'success'",
    "needs.dial_gate.result == 'success'",
    "needs.dial_gate_summary.result == 'success'",
    "value: ${{ jobs.source_binding.outputs.source_commit }}",
    "value: ${{ jobs.preflight.outputs.tag_kind }}",
)
DIAL_PLATFORMS = ("windows", "macos", "linux", "android")
VERSION_KEYS = ("FLUTTER_VERSION", "GO_VERSION")


def build_job_needs(text: str) -> list[str]:
    for job in _JOB_HEAD.split(text):
        if not job.startswith("  build:\n"):
            continue
        inline = re.search(r"(?m)^    needs:\s*\[([^\]]*)\]\s*$", job)
        if not inline:
            return []
        return [
            item.strip().strip("'\"")
            for item in inline.group(1).split(",")
            if item.strip()
        ]
    return []


def job_body(text: str, name: str) -> str:
    prefix = f"  {name}:\n"
    for job in _JOB_HEAD.split(text):
        if job.startswith(prefix):
            return job
    return ""


def composed_text(path: Path) -> str:
    """Concatenate the orchestrator and the four workflows it always calls.

    A missing sibling raises. The dial workflow is reached by
    composed_workflow(), because the orchestrator calls it by path.
    """
    parts = [path.read_text(encoding="utf-8")]
    for name in CALLED.values():
        sibling = path.parent / name
        if not sibling.is_file():
            raise FileNotFoundError(sibling)
        parts.append(sibling.read_text(encoding="utf-8"))
    return "\n".join(parts)


_LOCAL_USES = re.compile(
    r"uses:\s+\./\.github/workflows/([A-Za-z0-9_.-]+\.ya?ml)\b"
)


def version_pins(text: str, name: str) -> set[str]:
    # Collect even empty or malformed declarations. A valid sibling cannot
    # supply the missing value for this workflow.
    declarations = re.findall(rf"(?m)^[ \t]*{name}[ \t]*:(.*)$", text)
    return {re.split(r"[ \t]+#", value, maxsplit=1)[0].strip() for value in declarations}


def composed_workflow(path: Path) -> str:
    """Caller text plus every local reusable workflow it reaches.

    A checkout or a dial step that moved into a called workflow still counts.
    A missing called file fails closed instead of looking like a smaller
    workflow. Remote actions are not workflows and are left unread.
    """
    return "\n".join(workflow_parts(path).values())


def workflow_parts(path: Path) -> dict[Path, str]:
    repo = path.resolve()
    while not (repo / ".github" / "workflows").is_dir():
        if repo.parent == repo:
            raise FileNotFoundError(f"no workflow directory above {path}")
        repo = repo.parent
    seen: set[Path] = set()
    parts: dict[Path, str] = {}

    def add(item: Path) -> None:
        resolved = item.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        if not item.is_file():
            raise FileNotFoundError(f"reusable workflow is missing: {item}")
        text = item.read_text(encoding="utf-8")
        parts[item] = text
        for name in _LOCAL_USES.findall(text):
            add(repo / ".github" / "workflows" / name)

    add(path)
    joined = "\n".join(parts.values())
    marker = "scripts/pr_platform_scope.py"
    if marker in joined:
        matrix = repo / "scripts" / "dial_platform_matrix.yml"
        if not matrix.is_file():
            raise FileNotFoundError(f"dial platform matrix is missing: {matrix}")
        parts[matrix] = matrix.read_text(encoding="utf-8")
    return parts


def expected_secret_mappings(job: str) -> list[str]:
    if job == "plan":
        return []
    lines = ["\n      SRC_DEPLOY_KEY: ${{ secrets.SRC_DEPLOY_KEY }}"]
    android = ("KEYSTORE_BASE64", "KEYSTORE_PASSWORD", "KEY_ALIAS", "KEY_PASSWORD")
    storage = ("R2_KEY_ID", "R2_APP_KEY", "CLOUDFLARE_R2_CONFIG_TOKEN")
    keys = {
        "validate": android + storage,
        "build": android + storage,
        "publish": storage + ("UPDATE_MANIFEST_ED25519_PRIVATE_KEY_B64",),
    }
    for key in keys.get(job, ()):
        value = f"secrets.{key}"
        if job == "validate" and key != "CLOUDFLARE_R2_CONFIG_TOKEN":
            value += " != '' && 'configured'"
        expression = ("${{ github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v') && "
                      + value + " || '' }}")
        lines.append(f"\n      {key}: {expression}")
    return ["".join(lines)]


def issues(text: str) -> list[str]:
    found: list[str] = []
    if not text.strip():
        return ["public build workflow is empty"]
    for marker in REQUIRED:
        if marker not in text:
            found.append(f"public build workflow lost {marker!r}")
    for job, name in CALLED.items():
        body = job_body(text, job)
        if not re.search(rf"(?m)^    uses: \./\.github/workflows/{re.escape(name)}(?: +#.*)?$", body):
            found.append(f"build.yml {job} job does not call {name}")
            continue
        mappings = re.findall(r"(?m)^    secrets:([^\n]*(?:\n {6}[^\n]*)*)", body)
        if mappings != expected_secret_mappings(job):
            found.append(f"{name} call has an unexpected secrets mapping")
    if "ubuntu-latest" in text:
        found.append("public build workflow uses the floating ubuntu-latest label")
    lines = text.splitlines()
    private = [
        index
        for index, line in enumerate(lines)
        if line.strip() == "repository: onesyue/yuelink"
    ]
    if len(private) < MIN_PRIVATE_CHECKOUTS:
        found.append(
            "private source checkouts fell below the floor "
            f"({len(private)} < {MIN_PRIVATE_CHECKOUTS})"
        )
    for index in private:
        window = "\n".join(lines[index : index + 8])
        if "ssh-key: ${{ secrets.SRC_DEPLOY_KEY }}" not in window:
            found.append(
                f"private checkout near line {index + 1} has no SRC_DEPLOY_KEY"
            )
    installers = set(INSTALLER.findall(text))
    if len(installers) != 1:
        found.append(
            f"expected one setup-flutter installer, found {sorted(installers)}"
        )
    envs = set(
        re.findall(r"(?m)^[ ]*YUELINK_FLUTTER_INSTALLER:\s*(\S+)\s*$", text)
    )
    if envs != installers:
        found.append(
            "YUELINK_FLUTTER_INSTALLER "
            f"{sorted(envs)} must match setup-flutter {sorted(installers)}"
        )
    for name in VERSION_KEYS:
        pins = version_pins(text, name)
        values = {pin[1:-1] for pin in pins if re.fullmatch(r"'[0-9]+\.[0-9]+\.[0-9]+'", pin)}
        if len(pins) != 1 or len(values) != 1:
            found.append(f"{name} must be one pinned value, found {sorted(values)}")
    if "validate" not in build_job_needs(text):
        found.append("build job must need validate")
    if not re.search(r"(?m)^  preflight:\s*$", text):
        found.append("reusable workflows lost the preflight job")
    publish = job_body(text, "publish")
    if "needs.build.result" in publish:
        found.append("publish must not require the build job to succeed")
    for platform in DIAL_PLATFORMS:
        if not re.search(rf"(?m)^[ ]*- name: {platform}\s*$", text):
            found.append(f"dial gate lost {platform}")
    android = re.search(
        r"uses:\s*android-actions/setup-android@\S+.*?(?=\n      - )",
        text,
        re.S,
    )
    packages = (
        []
        if android is None
        else [
            value.strip().strip("'\"")
            for value in re.findall(
                r"(?m)^\s+packages:\s*([^#\n]+)",
                android.group(0),
            )
        ]
    )
    if packages != ["platform-tools"]:
        found.append(
            "Android SDK packages must explicitly be platform-tools; "
            f"saw {packages}"
        )
    return found


def workflow_issues(path: Path) -> list[str]:
    if not path.is_file():
        return [f"missing public workflow {path}"]
    missing = [name for name in CALLED.values() if not (path.parent / name).is_file()]
    if missing:
        return [f"missing reusable workflow {name}" for name in missing]
    parts = workflow_parts(path)
    found = issues("\n".join(parts.values()))
    for item, text in parts.items():
        if item == path or item.name in CALLED.values() or item.name == "dial-gate.yml":
            for key in VERSION_KEYS:
                if not version_pins(text, key):
                    found.append(f"{key} 在 {item.name} 中缺少版本声明。")
    return found


def report(count: int, errors: list[str]) -> None:
    print(json.dumps({
        "check": "public-build", "ok": not errors,
        "summary": {"issues": count}, "errors": errors,
    }, ensure_ascii=False, sort_keys=True))


def main(argv: list[str]) -> int:
    args = argv[1:]
    diagnostic = "--json" in args
    if diagnostic:
        args.remove("--json")
    if len(args) != 1 or "--json" in args:
        if diagnostic:
            report(1, ["请指定一个公开构建工作流文件。"])
        else:
            print("usage: check_public_build.py <build.yml>", file=sys.stderr)
        return 2
    try:
        found = workflow_issues(Path(args[0]))
    except (OSError, ValueError, RuntimeError) as exc:
        found = [str(exc)]
    if diagnostic:
        # The plain diagnostics can contain file names and raw workflow values.
        errors = []
        if any(item.startswith(VERSION_KEYS) for item in found):
            errors.append("请检查各工作流是否固定了相同的 Flutter 和 Go 版本。")
        if found and not errors:
            errors.append("请检查公开构建工作流及其引用的文件。")
        report(len(found), errors)
        return int(bool(found))
    if found:
        for item in found:
            print(f"::error::{item}", file=sys.stderr)
        return 1
    print("public build workflow self-check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
