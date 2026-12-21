from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/source-attestation.yml"
RELEASE = ROOT / "release.sh"
SOURCE_VERIFIER = ROOT / "scripts/verify-source-attestation.sh"
README = ROOT / "README.md"
DEPENDABOT = ROOT / ".github/dependabot.yml"

EXPECTED_EXTERNAL_ACTION_REPOS = {
    "android-actions/setup-android",
    "onesyue/yuelink-ci",
}

WORKFLOW_MARKERS = (
    "run-name: Source attestation ${{ inputs.source_sha }}",
    '[[ ! "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]',
    "git show-ref --verify --quiet refs/remotes/origin/master",
    'git merge-base --is-ancestor "$SOURCE_SHA" refs/remotes/origin/master',
    "python3 .mihomo-upgrade-compat-tools/scripts/check-mihomo-upgrade-compat.py --source-root . --fetch-ci-history",
    "bash scripts/ci/test_android_release_signing.sh",
    'dart format --output=none --set-exit-if-changed "${changed_files[@]}"',
    "flutter analyze --no-fatal-infos",
    "bash scripts/check_imports.sh",
    "bash scripts/check_cocoapods_residue.sh",
    "dart run tool/automation/workflow_guard.dart",
    "bash scripts/security_scan.sh --json",
    "test -f windows/third_party/wintun/wintun.sha256",
    'repos/${GITHUB_REPOSITORY}/contents/scripts/release-signing-key.asc?ref=${BUILDER_SHA}',
    'gpg --batch --import "$key"',
    'dart run tool/automation/release_guard.dart --tag "$RELEASE_TAG"',
    "dart run tool/automation/manifest_guard.dart --self-check",
    "ref: ${{ github.sha }}",
    "python3 -m unittest discover -s scripts/native_tests/source_offer",
    "GITLEAKS_VERSION: '8.30.1'",
    "GITLEAKS_LINUX_X64_SHA256: '551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb'",
    "gitleaks/releases/download/v${GITLEAKS_VERSION}",
    "| sha256sum -c -",
    'test "$(gitleaks version)" = "$GITLEAKS_VERSION"',
    "gitleaks git --config .gitleaks.toml --redact --verbose .",
    "module: [core, service]",
    "GO_VERSION: '1.27.5'",
    "MODULE: ${{ matrix.module }}",
    'bash scripts/ci/govulncheck_targets.sh "$MODULE"',
    "flutter test integration_test/ -d macos --reporter expanded",
    "dart run tool/windows_durability_probe.dart",
    "python3 scripts/ci/test_core_package_runtime.py -v",
    "dart setup.dart build -p windows -a amd64",
    'python3 -m zipfile -c "$RUNNER_TEMP/yuelink-native-core.zip" core/build/windows-amd64/libclash.dll',
    'python3 scripts/performance/core_package_probe.py',
    '--artifact "$RUNNER_TEMP/yuelink-native-core.zip" --require-leases',
    "needs: [source_contract, gitleaks, govulncheck, macos_integration, windows_durability]",
    "- name: Upload source proof\n        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9",
    "actions/attest-build-provenance@a2bbfa25375fe432b6a289bc6b6cd05ecd0c4c32",
    "'.sourceSha == $sha and (.gates | length) == 16'",
    "python3 scripts/select-source-reuse-artifact.py",
    "actions: read",
    "((.runAttempt | tonumber) <= ($signing | tonumber))",
    '"gitleaks-full-history"',
    '"govulncheck-core-service"',
    '"macos-integration"',
    '"windows-durability"',
    '"windows-native-core-runtime"',
)

SNAPSHOT_LIMIT_MARKERS = (
    'local -r SOURCE_FETCH_LOW_SPEED_BYTES_PER_SECOND="$(python3 "$_ci_constants" SOURCE_FETCH_LOW_SPEED_BYTES_PER_SECOND)"',
    'local -r SOURCE_FETCH_LOW_SPEED_SECONDS="$(python3 "$_ci_constants" SOURCE_FETCH_LOW_SPEED_SECONDS)"',
    'local -r SOURCE_FETCH_ATTEMPTS="$(python3 "$_ci_constants" SOURCE_FETCH_ATTEMPTS)"',
    '-c "http.lowSpeedLimit=$SOURCE_FETCH_LOW_SPEED_BYTES_PER_SECOND"',
    '-c "http.lowSpeedTime=$SOURCE_FETCH_LOW_SPEED_SECONDS"',
    "for ((attempt = 1; attempt <= SOURCE_FETCH_ATTEMPTS; attempt++)); do",
)

RELEASE_MARKERS = (
    '[[ ! "$TAG" =~ ^$stable_tag$ ]]',
    "prerelease 发布链已停用",
    'repos/onesyue/yuelink/git/ref/tags/$TAG',
    'repos/onesyue/yuelink/git/tags/$PRIVATE_TAG_OBJECT_SHA',
    '.verification.verified == true and .verification.reason == "valid"',
    "actions/workflows/source-attestation.yml/runs?event=workflow_dispatch&head_sha=$BUILDER_COMMIT",
    '.display_title == \\"$ATTESTATION_TITLE\\"',
    '.head_sha == \\"$BUILDER_COMMIT\\"',
    '.conclusion == \\"success\\"',
    "bash scripts/verify-source-attestation.sh",
    'git verify-commit "$BUILDER_COMMIT"',
    '.commit.verification.verified == true',
    'remote_public_tag_state() {',
    'inspect_remote_public_tag() {',
    'wait_for_verified_remote_public_tag() {',
    '[ "$remote_state" = exists ]',
    'if ! git push origin "refs/tags/$TAG:refs/tags/$TAG"; then',
    'remote_state="$(remote_public_tag_state)" || exit 1',
    'push 返回失败；重新读取远端真相',
    '60 秒内未确认 verified/valid',
    '绝不删除、覆盖或重打该 tag',
    "PUBLIC_TAG_MESSAGE=\"$(printf",
    "ATTESTED_SOURCE_COMMIT=%s\\nSOURCE_ATTESTATION_RUN_ID=%s",
    'git tag -s -m "$PUBLIC_TAG_MESSAGE" "$TAG" "$BUILDER_COMMIT"',
    '.message == $message',
    '(.verification.signature // null) as $signature',
    'startswith("-----BEGIN PGP SIGNATURE-----\\n")',
    '.message == ($message + "\\n" + $signature)',
    'git verify-tag "$TAG"',
    "inspect_local_public_tag() {",
    'git cat-file tag "$TAG"',
    'signed_payload.count(begin) == 1',
    'signed_payload.count(end) == 1',
    'signed_payload.endswith(end)',
    "hashlib.sha256(annotation).hexdigest()",
    'printf \'%s\\n\' "$PUBLIC_TAG_MESSAGE"',
    '[ "$actual_annotation_sha" = "$expected_annotation_sha" ]',
    "  inspect_local_public_tag\n",
    "--depth=1",
    *SNAPSHOT_LIMIT_MARKERS,
    "fetch_private_source_snapshot() {",
    "tail -n 20",
    "sibling working tree",
    'bash scripts/verify-source-version.sh "$SOURCE_SNAPSHOT" "$TAG" "$SOURCE_COMMIT"',
)

SOURCE_VERIFIER_MARKERS = (
    '[[ "$TAG" =~ ^$stable_tag$ ]]',
    '"repos/$REPOSITORY/actions/runs/$RUN_ID"',
    "(.id | tostring) == $run",
    '"repos/$REPOSITORY/actions/workflows/source-attestation.yml"',
    '.name == $expected_name',
    '.name == "Source attestation"',
    '.state == "active"',
    '((.workflow_id | tostring) == $workflow_id)',
    '.name == ("Source attestation " + $source)',
    '.display_title == ("Source attestation " + $source)',
    ".path == $workflow and .event == \"workflow_dispatch\"",
    '.status == "completed" and .conclusion == "success"',
    ".head_sha == $builder and .head_branch == \"master\"",
    ".repository.full_name == $repository",
    "RUN_ATTEMPT=",
    'gh run download "$RUN_ID"',
    '--name "yuelink-source-attestation-$SOURCE_COMMIT"',
    "artifact must contain exactly one regular proof file",
    '(keys | sort) == (([',
    '.sourceRepository == "onesyue/yuelink" and .sourceSha == $source',
    '.releaseTag == $release',
    '.builderRepository == "onesyue/yuelink-ci" and\n    .workflowSha == $builder and .runId == $run and .runAttempt == $attempt',
    '(.runAttempt | test("^[1-9][0-9]*$")) and\n        ((.runAttempt | tonumber) <= ($attempt | tonumber))',
    '($gates - ["flutter-tests-floor-2044"]) == ([',
    '.reuse.flutter.gates == ["flutter-analyze"] or',
    '"windows-native-core-runtime"',
    'gh attestation verify "$proof"',
    '--repo "$REPOSITORY"',
    'ACTIONS_OIDC_ISSUER="$(python3 "$SCRIPT_DIR/constants.py" ACTIONS_OIDC_ISSUER)"',
    'SLSA_PROVENANCE_PREDICATE="$(python3 "$SCRIPT_DIR/constants.py" SLSA_PROVENANCE_PREDICATE)"',
    '--cert-oidc-issuer "$ACTIONS_OIDC_ISSUER"',
    '--predicate-type "$SLSA_PROVENANCE_PREDICATE"',
    '--signer-workflow "$WORKFLOW_IDENTITY"',
    "--source-ref refs/heads/master",
    '--source-digest "$BUILDER_COMMIT"',
    '--signer-digest "$BUILDER_COMMIT"',
    "--deny-self-hosted-runners",
)

README_MARKERS = (
    "source_sha=\"$SOURCE_SHA\"",
    "Owner decision B5 removed the full Flutter suite",
    "local test output is never accepted",
    "GitHub artifact attestation",
    "2026-08-21",
    "allowed_actions=selected",
    "sha_pinning_required=true",
    "github_owned_allowed=true",
    "verified_allowed=false",
    "android-actions/setup-android@*",
    "onesyue/yuelink-ci@*",
    "existing name succeeds",
    "uncertain push is followed by a fresh",
    "never deletes, overwrites or re-tags",
)


def actions_policy_issues(automation: dict[str, str], readme: str) -> list[str]:
    issues: list[str] = []
    # Any workflow or composite-action path is allowed. What is required is
    # that every `uses:` ref is a 40-hex commit, so adding a workflow does not
    # need a second edit of this list.
    if not automation:
        issues.append("public automation inventory is empty")

    repositories: set[str] = set()
    action_count = 0
    for path, source in automation.items():
        actions = re.findall(r"(?m)^\s*(?:-\s*)?uses:\s*([^\s#]+)", source)
        for action in actions:
            if re.fullmatch(r"\./\.github/workflows/[A-Za-z0-9._-]+\.ya?ml", action):
                target = action[2:]
                if target not in automation:
                    issues.append(
                        f"{path}: reusable workflow is not in the automation inventory: {action}"
                    )
                continue
            action_count += 1
            if action.startswith("./"):
                # A same-commit reusable workflow is pinned by this commit.
                # Anything else local still needs a 40-hex action pin, which
                # a path without "@" cannot have.
                local_workflow = re.fullmatch(
                    r"\./\.github/workflows/[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml",
                    action,
                )
                if local_workflow and "@" not in action:
                    target = action[2:]
                    if target not in automation:
                        issues.append(
                            f"{path}: reusable workflow is not in the automation inventory: {action}"
                        )
                    continue
                issues.append(f"{path}: local/dynamic action is outside the policy")
                continue
            action_path, separator, ref = action.rpartition("@")
            if not separator or not re.fullmatch(r"[0-9a-f]{40}", ref):
                issues.append(f"{path}: mutable or malformed action ref: {action}")
                continue
            parts = action_path.split("/")
            if len(parts) < 2:
                issues.append(f"{path}: malformed action repository: {action}")
                continue
            repositories.add("/".join(parts[:2]))
    if action_count == 0:
        issues.append("public action inventory is unexpectedly empty")

    external = {
        repository
        for repository in repositories
        if repository.split("/", 1)[0] not in {"actions", "github"}
    }
    if external != EXPECTED_EXTERNAL_ACTION_REPOS:
        issues.append("external action repositories do not match the live closed set")

    policy_start = readme.find("following exact closed set")
    policy_block = None
    if policy_start >= 0:
        match = re.search(r"```\n(?P<body>.*?)\n```", readme[policy_start:], re.S)
        if match is not None:
            policy_block = {
                line for line in match.group("body").splitlines() if line
            }
    expected_patterns = {
        f"{repository}@*" for repository in EXPECTED_EXTERNAL_ACTION_REPOS
    }
    if policy_block != expected_patterns:
        issues.append("README selected-actions patterns are not the exact live closure")
    return issues


def source_flutter_issues(workflow: str) -> list[str]:
    # The installer commit is whichever 40-hex pin the workflow uses. Copying
    # that SHA into this check went stale on the previous pin move and hid later
    # failures. The count and `cache: true` stay: three receipt-verified usages,
    # because `cache: false` puts about five minutes back on every attestation.
    # YUELINK_FLUTTER_INSTALLER repeats that pin for the private preflight. It
    # is not a fourth installer use.
    issues: list[str] = []
    pins = list(
        re.finditer(
            r"uses:\s*(onesyue/yuelink-ci/\.github/actions/setup-flutter@[0-9a-f]{40})",
            workflow,
        )
    )
    if len(pins) != 3:
        issues.append("source attestation must have exactly three installer usages")
    refs: list[str] = []
    for index, match in enumerate(pins):
        refs.append(match.group(1))
        start = match.start()
        end = workflow.find("\n      - ", start)
        if end < 0:
            end = len(workflow)
        block = workflow[start:end]
        if block.count("cache: true") != 1:
            issues.append(
                f"source installer usage {index + 1} must enable the "
                "receipt-verified cache (reviewed 2026-08-31)"
            )
        if "cache: false" in block or "channel:" in block:
            issues.append(f"source installer usage {index + 1} has legacy inputs")
    envs = re.findall(
        r"(?m)^[ ]*YUELINK_FLUTTER_INSTALLER:\s*(\S+)\s*$",
        workflow,
    )
    if set(envs) != set(refs) or len(set(refs)) != 1:
        issues.append(
            "YUELINK_FLUTTER_INSTALLER must match the setup-flutter usages"
        )
    return issues


def windows_runtime_issues(workflow: str) -> list[str]:
    issues: list[str] = []
    match = re.search(r"(?ms)^  windows_durability:\n(?P<body>.*?)(?=^  attest:)", workflow)
    if match is None:
        return ["Windows native runtime job is missing"]
    body = match.group("body")
    if "runs-on: windows-latest" not in body:
        issues.append("Windows native runtime must execute on Windows")
    if re.search(r"(?m)^\s*(?:if|continue-on-error):", body):
        issues.append("Windows native runtime must be unconditional and fatal")
    steps = re.split(r"(?m)^      - ", body)
    required = {
        "Exercise the Windows privilege fallback": [
            (
                "        run: flutter test --no-pub --run-skipped --reporter expanded "
                '--plain-name "falls back to net session on Windows when helper not installed" '
                "test/services/desktop_tun_diagnostics_test.dart"
            ),
        ],
        "Verify real Windows port reclamation checks": [
            "        run: python3 scripts/ci/test_core_package_runtime.py -v",
        ],
        "Build and exercise native Windows core before release tags": [
            "        run: |",
            "          set -euo pipefail",
            "          dart setup.dart build -p windows -a amd64",
            '          python3 -m zipfile -c "$RUNNER_TEMP/yuelink-native-core.zip" core/build/windows-amd64/libclash.dll',
            '          python3 scripts/performance/core_package_probe.py \\',
            '            --artifact "$RUNNER_TEMP/yuelink-native-core.zip" --require-leases \\',
            '            --output "$RUNNER_TEMP/yuelink-native-core-runtime.json"',
        ],
    }
    for name, commands in required.items():
        matches = [step for step in steps if step.startswith("name: " + name + "\n")]
        if len(matches) != 1 or any(command not in matches[0].splitlines() for command in commands):
            issues.append(f"Windows native runtime executable step changed: {name}")
    return issues

def source_snapshot_issues(release: str) -> list[str]:
    """The private tag snapshot is a depth-1 fetch, then the unchanged verifier."""
    issues: list[str] = []
    start = release.find("fetch_private_source_snapshot() {")
    call = release.find("\nfetch_private_source_snapshot\n")
    verify = release.find(
        'bash scripts/verify-source-version.sh '
        '"$SOURCE_SNAPSHOT" "$TAG" "$SOURCE_COMMIT"'
    )
    tag = release.find('git tag -s -m "$PUBLIC_TAG_MESSAGE"')
    if min(start, call, verify, tag) < 0 or not (start < call < verify < tag):
        issues.append(
            "shallow source snapshot must be fetched and verified before the public tag"
        )
    end = release.find("\n}\n", start) if start >= 0 else -1
    body = release[start:end] if start >= 0 and end > start else ""
    for marker in (
        "--depth=1",
        "-c credential.helper=",
        "-c 'credential.helper=!gh auth git-credential'",
        "--no-tags",
        'local -r YUELINK_PRIVATE_REPOSITORY="$(python3 "$_ci_constants" YUELINK_PRIVATE_REPOSITORY)"',
        '"$YUELINK_PRIVATE_REPOSITORY"',
        "-u GIT_TRACE",
        "-u GIT_TRACE_PACKET",
        "-u GIT_TRACE_CURL",
        "-u GIT_CURL_VERBOSE",
        "-u GIT_TRACE_PERFORMANCE",
        "tail -n 20",
    ):
        if marker not in body:
            issues.append(f"source snapshot fetch missing {marker!r}")
    for marker in SNAPSHOT_LIMIT_MARKERS:
        if body.count(marker) != 1:
            issues.append(f"source snapshot fetch must use exactly one {marker!r}")
    for forbidden in ("verify-source-version", "verify-tag", "2>/dev/null"):
        if forbidden in body:
            issues.append(f"source snapshot fetch must not contain {forbidden!r}")
    for forbidden in ("../yuelink", "git -C ../"):
        if forbidden in release:
            issues.append(f"release must not fall back to a sibling tree via {forbidden!r}")
    version_path = ROOT / "scripts/verify-source-version.sh"
    version_text = version_path.read_text(encoding="utf-8") if version_path.is_file() else ""
    for marker in (
        'tag_object="$(git -C "$repo" rev-parse --verify "refs/tags/$tag")"',
        'git -C "$repo" -c gpg.minTrustLevel=fully verify-tag "$tag_object"',
        'tagged_commit="$(git -C "$repo" rev-parse --verify "${tag_object}^{commit}")"',
        'git -C "$repo" cat-file tag "$tag_object"',
        'show "${tagged_commit}:$name"',
        'read_source_file pubspec.yaml',
        'read_source_file CHANGELOG.md',
        'python3 "$script_dir/check-release-changelog.py" "$tag" < "$metadata/CHANGELOG.md"',
    ):
        if marker not in version_text:
            issues.append(f"verify-source-version.sh missing {marker!r}")
    return issues


def contract_issues(
    workflow: str,
    release: str,
    readme: str,
    verifier: str | None = None,
) -> list[str]:
    issues: list[str] = []
    verifier = SOURCE_VERIFIER.read_text(encoding="utf-8") if verifier is None else verifier

    for marker in WORKFLOW_MARKERS:
        if marker not in workflow:
            issues.append(f"source workflow missing {marker!r}")
    # 2026-08-31 并行化后，SOURCE_SHA 输入校验从 source_contract 独有变成
    # 五个 job（source_contract + 四个探针）逐 job 自带。存在性检查对
    # "删掉其中一处"失明（其余四处仍命中 `in`），必须按精确计数钉住——
    # 少一处 = 某个探针在未经校验的输入上跑，多一处 = 出现了未登记的 job。
    validation_marker = '[[ ! "$SOURCE_SHA" =~ ^[0-9a-f]{40}$ ]]'
    validation_count = workflow.count(validation_marker)
    if validation_count != 5:
        issues.append(
            "SOURCE_SHA validation must appear in exactly 5 jobs "
            f"(source_contract + 4 probes), found {validation_count}"
        )
    # Source contracts use exact-builder tools for signed baseline selection;
    # macOS uses the same binding for its machine-test parser. B5 remains intact.
    for job, expected in (("source_contract", 2), ("macos_integration", 1)):
        match = re.search(rf"(?ms)^  {job}:\n(.*?)(?=^  [a-z_]+:|\Z)", workflow)
        block = match.group(1) if match else ""
        if block.count("ref: ${{ github.sha }}") != expected:
            issues.append(f"{job} must checkout exactly {expected} current attestation tool revision")
    for marker in RELEASE_MARKERS:
        if marker not in release:
            issues.append(f"release gate missing {marker!r}")
    for marker in SOURCE_VERIFIER_MARKERS:
        if marker not in verifier:
            issues.append(f"shared source verifier missing {marker!r}")
    for marker in README_MARKERS:
        if marker not in readme:
            issues.append(f"policy missing {marker!r}")

    for marker, expected_count in (
        ('.verification.verified == true and .verification.reason == "valid"', 2),
        ('[ "$remote_state" = exists ]', 2),
        ('git verify-tag "$TAG"', 1),
        ("--depth=1", 1),
        ('-c "http.connectTimeout=', 2),
        ('-c "http.lowSpeedLimit=', 2),
        ('-c "http.lowSpeedTime=', 2),
    ):
        if release.count(marker) != expected_count:
            issues.append(
                f"release gate must contain exactly {expected_count} occurrences of {marker!r}"
            )
    issues.extend(source_flutter_issues(workflow))
    issues.extend(windows_runtime_issues(workflow))

    source_checkouts = re.findall(
        r"(?m)^\s*repository:\s*onesyue/yuelink\s*$", workflow
    )
    if len(source_checkouts) != 6:
        issues.append("five source jobs and the signed baseline must checkout yuelink")
    if workflow.count("fetch-depth: 0") != 6:
        issues.append("every source checkout must use full history")
    if workflow.count("submodules: recursive") != 5:
        issues.append("every source checkout must resolve recursive modules")
    if "write-all" in workflow:
        issues.append("source workflow may not use write-all")

    external_uses = re.findall(r"(?m)^\s*uses:\s*([^\s#]+)", workflow)
    for action in external_uses:
        if action.startswith("./"):
            continue
        _, separator, ref = action.rpartition("@")
        if not separator or not re.fullmatch(r"[0-9a-f]{40}", ref):
            issues.append(f"mutable or malformed action ref: {action}")

    source_gate = release.find("bash scripts/verify-source-attestation.sh")
    tag_creation = release.find('git tag -s -m "$PUBLIC_TAG_MESSAGE"')
    if source_gate < 0 or tag_creation < 0 or source_gate > tag_creation:
        issues.append("proven source gate must run before public tag creation")
    if "git tag \"$TAG\"" in release:
        issues.append("public release tag must not be lightweight")

    creation = release.find('git tag -s -m "$PUBLIC_TAG_MESSAGE"')
    local_inspection = release.find("  inspect_local_public_tag\n", creation)
    push = release.find(
        'if ! git push origin "refs/tags/$TAG:refs/tags/$TAG"; then', creation
    )
    if min(creation, local_inspection, push) < 0 or not (
        creation < local_inspection < push
    ):
        issues.append("every public push must follow exact local tag message inspection")

    inspect_start = release.find("inspect_remote_public_tag() {")
    inspect_end = release.find("wait_for_verified_remote_public_tag() {")
    inspect_block = release[inspect_start:inspect_end]
    for marker in (
        '[ "$ref_type" = tag ]',
        '.object.type == "commit" and .object.sha == $builder',
        '.verification.verified == true and .verification.reason == "valid"',
    ):
        if marker not in inspect_block:
            issues.append(f"remote public tag inspection missing {marker!r}")

    if release.count("wait_for_verified_remote_public_tag") != 3:
        issues.append(
            "remote public tag must be verified for both existing and pushed paths"
        )
    push = release.find(
        'if ! git push origin "refs/tags/$TAG:refs/tags/$TAG"; then'
    )
    push_recheck = release.find(
        'remote_state="$(remote_public_tag_state)" || exit 1', push
    )
    post_push_verify = release.find("  wait_for_verified_remote_public_tag", push)
    if min(push, push_recheck, post_push_verify) < 0 or not (
        push < push_recheck < post_push_verify
    ):
        issues.append("failed/uncertain push must re-read and verify remote truth")
    issues.extend(source_snapshot_issues(release))
    return issues



def installer_lane_drift_issues(root: Path) -> list[str]:
    """The attestation lane and the release build lane must install the same
    Flutter through the same installer commit.

    The build lane is build.yml plus every reusable workflow it calls. A
    missing called workflow fails closed. Repeating one pin is still one pin.
    """
    issues: list[str] = []
    pin_re = re.compile(
        r"onesyue/yuelink-ci/\.github/actions/setup-flutter@([0-9a-f]{40})"
    )
    version_re = re.compile(r"^  FLUTTER_VERSION: '([0-9.]+)'$", re.MULTILINE)
    workflow_dir = root / ".github/workflows"
    attest_path = workflow_dir / "source-attestation.yml"
    build_path = workflow_dir / "build.yml"
    if not attest_path.is_file() or not build_path.is_file():
        return ["attestation or build workflow is missing"]
    attest_text = attest_path.read_text(encoding="utf-8")
    caller = build_path.read_text(encoding="utf-8")
    parts = [caller]
    seen: set[str] = set()
    for name in re.findall(
        r"uses:\s*\./\.github/workflows/([A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml)",
        caller,
    ):
        if name in seen:
            continue
        seen.add(name)
        sibling = workflow_dir / name
        if not sibling.is_file():
            issues.append(f"build.yml calls missing workflow {name}")
            continue
        parts.append(sibling.read_text(encoding="utf-8"))
    build_text = "\n".join(parts)

    def lane(name: str, text: str) -> tuple[set[str], set[str]]:
        pins = set(pin_re.findall(text))
        versions = set(version_re.findall(text))
        if len(pins) != 1:
            issues.append(
                f"{name} must use exactly one installer commit, saw {sorted(pins)}"
            )
        if len(versions) != 1:
            issues.append(
                f"{name} must declare exactly one FLUTTER_VERSION, saw {sorted(versions)}"
            )
        return pins, versions

    attest = lane("source-attestation.yml", attest_text)
    build = lane("build.yml", build_text)
    if attest[0] != build[0]:
        issues.append(
            "source-attestation.yml and build.yml pin different installer commits: "
            f"{sorted(attest[0])} vs {sorted(build[0])}"
        )
    if attest[1] != build[1]:
        issues.append(
            "source-attestation.yml and build.yml pin different FLUTTER_VERSION: "
            f"{sorted(attest[1])} vs {sorted(build[1])}"
        )
    installer_path = root / ".github/actions/setup-flutter/install_flutter_sdk.py"
    if not installer_path.is_file():
        issues.append("checked-out installer is missing")
        return issues
    installer = installer_path.read_text(encoding="utf-8")
    for version in attest[1] | build[1]:
        for system in ("Linux", "Darwin", "Windows"):
            if f'("{version}", "{system}")' not in installer:
                issues.append(
                    f"checked-out installer has no ({version}, {system}) release tuple"
                )
    return issues


class SourceAttestationContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = WORKFLOW.read_text(encoding="utf-8")
        self.release = RELEASE.read_text(encoding="utf-8")
        self.verifier = SOURCE_VERIFIER.read_text(encoding="utf-8")
        self.readme = README.read_text(encoding="utf-8")
        automation_paths = {
            *ROOT.glob(".github/workflows/*.yml"),
            *ROOT.glob(".github/workflows/*.yaml"),
            *ROOT.glob(".github/actions/**/action.yml"),
            *ROOT.glob(".github/actions/**/action.yaml"),
        }
        self.automation = {
            path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(automation_paths)
        }

    def test_current_contract_is_complete(self) -> None:
        self.assertEqual(contract_issues(self.workflow, self.release, self.readme), [])
        self.assertLess(
            self.workflow.index(
                "scripts/release-signing-key.asc?ref="),
            self.workflow.index(
                'dart run tool/automation/release_guard.dart --tag "$RELEASE_TAG"'),
        )

    def test_release_attestation_does_not_run_full_flutter_suite(self):
        # 2026-10-30 Jim decision (plan B5): the release attestation keeps
        # analyze, gitleaks, govulncheck, probes and contracts, but no longer
        # runs (or claims) the complete Flutter suite / coverage floor.
        for forbidden in ("run-flutter-coverage.py", "coverage_ratchet.dart",
                          "flutter-tests-floor-2044", "Run complete Flutter suite"):
            self.assertNotIn(forbidden, self.workflow)
        capture = self.workflow.split(
            "      - name: Capture executed Flutter gate identities\n", 1)[1].split(
            "\n      - name:", 1)[0]
        self.assertNotIn("continue-on-error", capture)
        self.assertNotIn("if:", capture)
        self.assertLess(self.workflow.index("flutter analyze --no-fatal-infos"),
                        self.workflow.index("Capture executed Flutter gate identities"))

    def test_each_critical_workflow_gate_is_mutation_sensitive(self) -> None:
        for marker in WORKFLOW_MARKERS:
            with self.subTest(marker=marker):
                mutated = self.workflow.replace(marker, "", 1)
                self.assertNotEqual(mutated, self.workflow)
                self.assertTrue(contract_issues(mutated, self.release, self.readme))

    def test_windows_native_runtime_cannot_be_skipped_or_commented(self) -> None:
        step = "      - name: Build and exercise native Windows core before release tags\n"
        for replacement in (
            step + "        continue-on-error: true\n",
            step + "        if: false\n",
        ):
            with self.subTest(replacement=replacement):
                self.assertTrue(windows_runtime_issues(self.workflow.replace(step, replacement)))
        for command in (
            "flutter test --no-pub --run-skipped --reporter expanded",
            "python3 scripts/ci/test_core_package_runtime.py -v",
            "dart setup.dart build -p windows -a amd64",
            "python3 scripts/performance/core_package_probe.py",
        ):
            with self.subTest(command=command):
                self.assertTrue(windows_runtime_issues(self.workflow.replace(command, "# " + command)))
        self.assertTrue(windows_runtime_issues(self.workflow.replace("--require-leases", "")))
        for option in ("--run-skipped", "--plain-name", "test/services/desktop_tun_diagnostics_test.dart"):
            with self.subTest(option=option):
                self.assertTrue(windows_runtime_issues(self.workflow.replace(option, "")))

    def test_each_release_enforcement_is_mutation_sensitive(self) -> None:
        for marker in RELEASE_MARKERS:
            with self.subTest(marker=marker):
                mutated = self.release.replace(marker, "", 1)
                self.assertNotEqual(mutated, self.release)
                self.assertTrue(contract_issues(self.workflow, mutated, self.readme))

    def test_each_shared_source_verifier_gate_is_mutation_sensitive(self) -> None:
        for marker in SOURCE_VERIFIER_MARKERS:
            with self.subTest(marker=marker):
                mutated = self.verifier.replace(marker, "", 1)
                self.assertNotEqual(mutated, self.verifier)
                self.assertTrue(
                    contract_issues(
                        self.workflow,
                        self.release,
                        self.readme,
                        verifier=mutated,
                    )
                )

    def test_policy_cannot_drop_machine_proof_requirements(self) -> None:
        for marker in README_MARKERS:
            with self.subTest(marker=marker):
                mutated = self.readme.replace(marker, "", 1)
                self.assertNotEqual(mutated, self.readme)
                self.assertTrue(contract_issues(self.workflow, self.release, mutated))

    def test_mutable_action_ref_is_rejected(self) -> None:
        mutated = self.workflow.replace(
            "actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803",
            "actions/checkout@v6",
            1,
        )
        issues = contract_issues(mutated, self.release, self.readme)
        self.assertTrue(any("mutable or malformed action ref" in issue for issue in issues))

    def test_lightweight_public_tag_mutation_is_rejected(self) -> None:
        mutated = self.release.replace(
            'git tag -s -m "$PUBLIC_TAG_MESSAGE" "$TAG" "$BUILDER_COMMIT"',
            'git tag "$TAG"',
            1,
        )
        issues = contract_issues(self.workflow, mutated, self.readme)
        self.assertTrue(any("must not be lightweight" in issue for issue in issues))

    def test_remote_tag_builder_drift_is_rejected(self) -> None:
        mutated = self.release.replace(
            '.object.type == "commit" and .object.sha == $builder',
            '.object.type == "commit"',
            1,
        )
        issues = contract_issues(self.workflow, mutated, self.readme)
        self.assertTrue(any("inspection missing" in issue for issue in issues))

    def test_remote_tag_verification_drift_is_rejected(self) -> None:
        inspect = self.release.index("inspect_remote_public_tag() {")
        marker = (
            '.verification.verified == true and '
            '.verification.reason == "valid"'
        )
        position = self.release.index(marker, inspect)
        mutated = self.release[:position] + "true" + self.release[position + len(marker) :]
        issues = contract_issues(self.workflow, mutated, self.readme)
        self.assertTrue(any("inspection missing" in issue for issue in issues))

    def test_push_failure_remote_recheck_is_mandatory(self) -> None:
        mutated = self.release.replace(
            '    remote_state="$(remote_public_tag_state)" || exit 1\n',
            "",
            1,
        )
        issues = contract_issues(self.workflow, mutated, self.readme)
        self.assertTrue(any("re-read and verify" in issue for issue in issues))

    def test_post_push_github_verification_is_mandatory(self) -> None:
        position = self.release.rfind("  wait_for_verified_remote_public_tag\n")
        self.assertGreater(position, 0)
        mutated = (
            self.release[:position]
            + self.release[position + len("  wait_for_verified_remote_public_tag\n") :]
        )
        issues = contract_issues(self.workflow, mutated, self.readme)
        self.assertTrue(any("both existing and pushed" in issue for issue in issues))

    def test_attestation_and_build_lanes_share_installer_and_flutter(self) -> None:
        self.assertEqual(installer_lane_drift_issues(ROOT), [])

    def test_installer_lane_drift_is_rejected(self) -> None:
        import shutil
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp)
            (fake / ".github/workflows").mkdir(parents=True)
            (fake / ".github/actions/setup-flutter").mkdir(parents=True)
            shutil.copy(WORKFLOW, fake / ".github/workflows/source-attestation.yml")
            caller_text = (ROOT / ".github/workflows/build.yml").read_text(
                encoding="utf-8"
            )
            called = re.findall(
                r"uses:\s*\./\.github/workflows/([A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml)",
                caller_text,
            )
            self.assertTrue(called)
            shutil.copy(
                ROOT / ".github/workflows/build.yml",
                fake / ".github/workflows/build.yml",
            )
            for name in called:
                shutil.copy(
                    ROOT / ".github/workflows" / name,
                    fake / ".github/workflows" / name,
                )
            shutil.copy(
                ROOT / ".github/actions/setup-flutter/install_flutter_sdk.py",
                fake / ".github/actions/setup-flutter/install_flutter_sdk.py",
            )
            self.assertEqual(installer_lane_drift_issues(fake), [])
            missing = fake / ".github/workflows" / called[0]
            missing.unlink()
            self.assertTrue(
                any(
                    "missing workflow" in item
                    for item in installer_lane_drift_issues(fake)
                )
            )
            shutil.copy(ROOT / ".github/workflows" / called[0], missing)
            current = re.search(
                r"setup-flutter@([0-9a-f]{40})", self.workflow
            )
            self.assertIsNotNone(current)
            current_pin = current.group(1)
            other = "0" * 40 if current_pin != "0" * 40 else "1" * 40
            stale = self.workflow.replace(current_pin, other)
            (fake / ".github/workflows/source-attestation.yml").write_text(
                stale, encoding="utf-8"
            )
            issues = installer_lane_drift_issues(fake)
            self.assertTrue(any("different installer commits" in i for i in issues))
            (fake / ".github/workflows/source-attestation.yml").write_text(
                self.workflow.replace("FLUTTER_VERSION: '3.47.8'", "FLUTTER_VERSION: '3.47.9'"),
                encoding="utf-8",
            )
            issues = installer_lane_drift_issues(fake)
            self.assertTrue(any("different FLUTTER_VERSION" in i for i in issues))
            self.assertTrue(any("no (3.47.9, Linux)" in i for i in issues))

    def test_every_public_workflow_action_is_commit_pinned(self) -> None:
        self.assertEqual(actions_policy_issues(self.automation, self.readme), [])

    def test_each_source_attestation_flutter_cache_mutation_is_rejected(self) -> None:
        # Reversed direction since the 2026-08-31 decision: the reviewed
        # state is `cache: true`; a quiet flip back to `false` must go red.
        starts = [
            match.start()
            for match in re.finditer(
                r"uses:\s*onesyue/yuelink-ci/\.github/actions/setup-flutter@[0-9a-f]{40}",
                self.workflow,
            )
        ]
        self.assertEqual(len(starts), 3)
        for index, start in enumerate(starts):
            cache = self.workflow.index("cache: true", start)
            with self.subTest(usage=index + 1):
                mutated = (
                    self.workflow[:cache]
                    + "cache: false"
                    + self.workflow[cache + len("cache: true") :]
                )
                self.assertTrue(source_flutter_issues(mutated))

    def test_actions_policy_rejects_unknown_external_repository(self) -> None:
        automation = dict(self.automation)
        automation[".github/workflows/policy-ci.yml"] += (
            "\n      - uses: unknown-owner/unknown-action@" + "a" * 40 + "\n"
        )
        self.assertTrue(actions_policy_issues(automation, self.readme))

    def test_actions_policy_rejects_unused_documented_pattern(self) -> None:
        mutated = self.readme.replace(
            "android-actions/setup-android@*\n",
            "android-actions/setup-android@*\nunused/example@*\n",
            1,
        )
        self.assertTrue(actions_policy_issues(self.automation, mutated))

    def test_actions_policy_accepts_a_new_path_when_its_action_is_pinned(self) -> None:
        automation = dict(self.automation)
        automation[".github/workflows/added-later.yml"] = (
            "jobs:\n  check:\n    steps:\n      - uses: actions/checkout@"
            + ("ab" * 20)
            + "\n"
        )
        self.assertEqual(actions_policy_issues(automation, self.readme), [])

    def test_actions_policy_rejects_a_local_action_path(self) -> None:
        automation = dict(self.automation)
        automation[".github/workflows/added-later.yml"] = (
            "jobs:\n  check:\n    steps:\n      - uses: ./local-action\n"
        )
        issues = actions_policy_issues(automation, self.readme)
        self.assertTrue(any("local/dynamic action" in item for item in issues))

    def test_actions_policy_allows_a_same_repo_workflow(self) -> None:
        automation = dict(self.automation)
        automation[".github/workflows/added-later.yml"] = (
            "jobs:\n  check:\n    uses: ./.github/workflows/dial-gate.yml\n"
        )
        self.assertEqual(actions_policy_issues(automation, self.readme), [])

    def test_actions_policy_rejects_an_unpinned_action_ref(self) -> None:
        automation = dict(self.automation)
        automation[".github/workflows/added-later.yml"] = (
            "jobs:\n  check:\n    steps:\n      - uses: actions/checkout@v1\n"
        )
        issues = actions_policy_issues(automation, self.readme)
        self.assertTrue(any("mutable or malformed action ref" in item for item in issues))

    def test_actions_policy_allows_a_same_commit_reusable_workflow(self) -> None:
        automation = dict(self.automation)
        automation[".github/workflows/added-later.yml"] = (
            "jobs:\n  check:\n    steps:\n"
            "      - uses: ./.github/workflows/plan.yml\n"
        )
        self.assertEqual(actions_policy_issues(automation, self.readme), [])

    def test_actions_policy_rejects_a_missing_or_unpinned_local_use(self) -> None:
        automation = dict(self.automation)
        cases = (
            "      - uses: ./not-a-workflow\n",
            "      - uses: ./.github/actions/setup-flutter\n",
            "      - uses: ./.github/workflows/missing.yml\n",
            "      - uses: ./.github/workflows/plan.yml@v1\n",
        )
        for step in cases:
            with self.subTest(step=step.strip()):
                automation[".github/workflows/added-later.yml"] = (
                    "jobs:\n  check:\n    steps:\n" + step
                )
                self.assertTrue(actions_policy_issues(automation, self.readme))

    def test_sha_pinning_policy_has_dependabot_maintenance(self) -> None:
        dependabot = DEPENDABOT.read_text(encoding="utf-8")
        self.assertEqual(dependabot.count("package-ecosystem: github-actions"), 1)
        self.assertRegex(dependabot, r"(?m)^\s+directory: /$")
        self.assertRegex(dependabot, r"(?m)^\s+interval: weekly$")
        limit = re.search(r"(?m)^\s+open-pull-requests-limit:\s*(\d+)\s*$", dependabot)
        self.assertIsNotNone(limit)
        self.assertEqual(int(limit.group(1)), 0)
        self.assertIn("sha_pinning_required=true", self.readme)
        self.assertIn(
            "Local or dynamically\nresolved actions are intentionally absent",
            self.readme,
        )

    def test_run_scripts_do_not_expand_github_expressions(self) -> None:
        """Actions values enter shell scripts through step env, not templates."""

        for workflow_path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            lines = workflow_path.read_text(encoding="utf-8").splitlines()
            for index, line in enumerate(lines):
                match = re.match(r"^(\s*)(?:-\s+)?run:\s*(.*)$", line)
                if match is None:
                    continue
                indent = len(match.group(1))
                value = match.group(2)
                script_lines = [value]
                if re.fullmatch(r"[>|][-+]?", value):
                    script_lines = []
                    for following in lines[index + 1 :]:
                        following_indent = len(following) - len(following.lstrip())
                        if following.strip() and following_indent <= indent:
                            break
                        script_lines.append(following)
                script = "\n".join(script_lines)
                with self.subTest(workflow=workflow_path.name, line=index + 1):
                    self.assertNotIn("${{", script)

    def test_r2_prune_runs_are_serialized(self) -> None:
        prune = (ROOT / ".github/workflows/nightly.yml").read_text(encoding="utf-8")
        self.assertIn("group: yuelink-r2-prune", prune)
        self.assertIn("cancel-in-progress: false", prune)

    def test_workflow_run_prune_validates_source_without_consuming_artifacts(self) -> None:
        prune = (ROOT / ".github/workflows/nightly.yml").read_text(encoding="utf-8")
        markers = (
            "zizmor: ignore[dangerous-triggers] no upstream artifacts/code",
            "Validate trusted Build workflow_run identity",
            "SOURCE_REPOSITORY: ${{ github.event.workflow_run.repository.full_name }}",
            "SOURCE_HEAD_REPOSITORY: ${{ github.event.workflow_run.head_repository.full_name }}",
            "SOURCE_EVENT: ${{ github.event.workflow_run.event }}",
            "SOURCE_CONCLUSION: ${{ github.event.workflow_run.conclusion }}",
            "SOURCE_HEAD_SHA: ${{ github.event.workflow_run.head_sha }}",
            "SOURCE_WORKFLOW_PATH: ${{ github.event.workflow_run.path }}",
            '[ "$SOURCE_REPOSITORY" = "$GITHUB_REPOSITORY" ]',
            '[ "$SOURCE_HEAD_REPOSITORY" = "$GITHUB_REPOSITORY" ]',
            "push|workflow_dispatch)",
            '[ "$SOURCE_CONCLUSION" = success ]',
            '[ "$SOURCE_WORKFLOW_PATH" = .github/workflows/build.yml ]',
            '[[ "$SOURCE_HEAD_SHA" =~ ^[0-9a-f]{40}$ ]]',
            'gh api "repos/$GITHUB_REPOSITORY/commits/$SOURCE_HEAD_SHA" --jq .sha',
            "ref: ${{ github.sha }}",
        )
        for marker in markers:
            with self.subTest(marker=marker):
                self.assertIn(marker, prune)
        self.assertNotIn("actions/download-artifact", prune)

    def test_manifest_failure_reporting_without_ticket_permissions(self) -> None:
        manifest = (ROOT / ".github/workflows/nightly.yml").read_text()
        self.assertNotIn("issues: write", manifest)
        self.assertNotIn("gh issue", manifest)
        report = manifest.split("Report manifest failure", 1)[1]
        self.assertIn("if: failure()", report)
        script = textwrap.dedent(report.split("run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary"
            for detail in ("checksum mismatch", ""):
                result = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                                        env={**os.environ, "DETAIL": detail,
                                             "GITHUB_SERVER_URL": "https://example.invalid",
                                             "GITHUB_REPOSITORY": "owner/repo", "GITHUB_RUN_ID": "123",
                                             "GITHUB_STEP_SUMMARY": str(summary)}, timeout=10)
                self.assertEqual(result.returncode, 1)
                self.assertIn("::error::", result.stdout)
                self.assertIn(detail or "fetch/shape error", summary.read_text())
                self.assertIn("/owner/repo/actions/runs/123", summary.read_text())

    def test_ephemeral_signer_bridge_is_bound_to_one_private_run(self) -> None:
        bridge = (ROOT / ".github/workflows/ephemeral-signer-bridge.yml").read_text(
            encoding="utf-8"
        )
        markers = (
            "private_run_id:",
            "private_run_attempt:",
            "PRIVATE_RUN_ID: ${{ inputs.private_run_id }}",
            "PRIVATE_RUN_ATTEMPT: ${{ inputs.private_run_attempt }}",
            '[[ "$PRIVATE_RUN_ID" =~ ^[1-9][0-9]{0,19}$ ]]',
            '[[ "$PRIVATE_RUN_ATTEMPT" =~ ^[1-9][0-9]{0,5}$ ]]',
            'runner_label="yuelink-signer-${PRIVATE_RUN_ID}-${PRIVATE_RUN_ATTEMPT}"',
            "--unattended --ephemeral --disableupdate",
            "--no-default-labels",
            '--labels "$runner_label"',
            "trap cleanup EXIT",
            'find -P "$runner_dir" -mindepth 1 -delete',
            "timeout --signal=TERM --kill-after=30s 4200 ./run.sh",
        )
        for marker in markers:
            with self.subTest(marker=marker):
                self.assertIn(marker, bridge)
        self.assertIn("https://github.com/onesyue/yuelink", bridge)
        self.assertNotIn("actions/checkout", bridge)

    def test_go_version_matches_release_builder(self):
        """source-attestation 的 GO_VERSION 必须等于 build.yml 的。

        🚨 这条取代的是上面那张必需字符串表里的 `GO_VERSION: '1.x.y'` 字面量。
        那个写法守不住它要守的东西：两份工作流各自钉一个字面量，改一边、把测试里的
        字面量跟着改，测试照样绿——而 attestation 证明的就变成了另一份标准库。
        2026-09-20 实测踩到：私有构建器升到 1.27.1、`sync-build.sh` 只镜像 build.yml
        不碰 source-attestation.yml，于是两边分叉而 35 条契约测试全绿。

        attestation 的全部意义是「证明公开构建跑的就是私有源那套检查」，标准库版本
        不同就证不了。所以判据必须是**相等**，不是**等于某个我写下的值**。
        """
        import re as _re

        def go_version(path: str) -> str:
            body = (ROOT / path).read_text(encoding="utf-8")
            hits = _re.findall(r"(?m)^\s*GO_VERSION:\s*'([^']+)'\s*$", body)
            assert len(hits) == 1, f"{path}: 期望恰好一处 GO_VERSION，实际 {len(hits)} 处"
            return hits[0]

        attest = go_version(".github/workflows/source-attestation.yml")
        build = go_version(".github/workflows/build.yml")
        assert attest == build, (
            f"source-attestation 用 Go {attest}，而发布构建器用 Go {build}。"
            "attestation 证明的是另一份标准库，等于没证。"
            "两份公开工作流的 Go 版本必须一起改。")

    def test_flutter_version_matches_release_builder(self):
        """同理，Flutter 版本也必须两边一致。"""
        import re as _re

        def flutter_version(path: str) -> str:
            body = (ROOT / path).read_text(encoding="utf-8")
            hits = _re.findall(r"(?m)^\s*FLUTTER_VERSION:\s*'([^']+)'\s*$", body)
            assert len(hits) == 1, f"{path}: 期望恰好一处 FLUTTER_VERSION，实际 {len(hits)} 处"
            return hits[0]

        assert (flutter_version(".github/workflows/source-attestation.yml")
                == flutter_version(".github/workflows/build.yml"))


if __name__ == "__main__":
    unittest.main()
