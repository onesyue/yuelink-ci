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


def composed_workflow(path: Path) -> str:
    """Caller text plus every local reusable workflow it reaches.

    A checkout or a dial step that moved into a called workflow still counts.
    A missing called file fails closed instead of looking like a smaller
    workflow. Remote actions are not workflows and are left unread.
    """
    repo = path.resolve()
    while not (repo / ".github" / "workflows").is_dir():
        if repo.parent == repo:
            raise FileNotFoundError(f"no workflow directory above {path}")
        repo = repo.parent
    seen: set[Path] = set()
    parts: list[str] = []

    def add(item: Path) -> None:
        resolved = item.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        if not item.is_file():
            raise FileNotFoundError(f"reusable workflow is missing: {item}")
        text = item.read_text(encoding="utf-8")
        parts.append(text)
        for name in _LOCAL_USES.findall(text):
            add(repo / ".github" / "workflows" / name)

    add(path)
    joined = "\n".join(parts)
    marker = "scripts/pr_platform_scope.py"
    if marker in joined:
        matrix = repo / "scripts" / "dial_platform_matrix.yml"
        if not matrix.is_file():
            raise FileNotFoundError(f"dial platform matrix is missing: {matrix}")
        parts.append(matrix.read_text(encoding="utf-8"))
    return "\n".join(parts)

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
    for name in ("FLUTTER_VERSION", "GO_VERSION"):
        values = set(re.findall(rf"(?m)^\s*{name}:\s*'([0-9.]+)'\s*$", text))
        if len(values) != 1:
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


def _check_workflow(path: Path) -> tuple[list[str], list[str]]:
    if not path.is_file():
        return [f"missing public workflow {path}"], ["Pass the path to .github/workflows/build.yml."]
    missing = [name for name in CALLED.values() if not (path.parent / name).is_file()]
    if missing:
        return (
            [f"missing reusable workflow {name}" for name in missing],
            ["Restore the listed reusable workflows next to build.yml."],
        )
    try:
        text = composed_workflow(path)
    except FileNotFoundError as exc:
        return [str(exc)], ["Restore the referenced workflow or dial platform matrix in the checkout."]
    found = issues(text)
    hints = []
    if found:
        hints.append("Compare build.yml and its called workflows with the reviewed versions and restore the listed requirements.")
    if any("SRC_DEPLOY_KEY" in item or "secrets mapping" in item for item in found):
        hints.append("Check each job's explicit secret mappings and use SRC_DEPLOY_KEY for private checkouts.")
    if any("setup-flutter" in item or "pinned value" in item for item in found):
        hints.append("Use the same pinned SDK versions and setup-flutter commit across all jobs.")
    return found, hints


def main(argv: list[str]) -> int:
    args = argv[1:]
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
    if len(args) != 1 or "--json" in args:
        print("usage: check_public_build.py <build.yml>", file=sys.stderr)
        return 2
    path = Path(args[0])
    try:
        found, hints = _check_workflow(path)
    except (OSError, UnicodeError) as exc:
        if not as_json:
            raise
        found, hints = [str(exc)], ["Restore readable UTF-8 workflow files and retry."]
    if as_json:
        print(json.dumps({
            "check": "public-build",
            "ok": not found,
            "summary": {"workflow": str(path), "issues": len(found)},
            "errors": sorted(found),
            "hints": sorted(hints),
        }, sort_keys=True))
        return int(bool(found))
    if found:
        for item in found:
            print(f"::error::{item}", file=sys.stderr)
        return 1
    print("public build workflow self-check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
