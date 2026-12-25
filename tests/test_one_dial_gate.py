"""One dial workflow serves pull requests and release, without a weaker pass rule."""

from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / ".github" / "workflows" / "build.yml"
DIAL = ROOT / ".github" / "workflows" / "dial-gate.yml"
SYNC = ROOT / "sync-build.sh"
IOS = ROOT / "scripts" / "ios-unsigned-compile.py"
TABLE = "| platform | protocol | baseline success | candidate success (minimum) | baseline median ms | candidate median ms (limit) | pass |"

def _caller_job(build: str) -> str:
    marker = "\n  dial_gate:\n"
    if build.count(marker) != 1:
        return ""
    lines: list[str] = []
    for line in build.split(marker, 1)[1].splitlines():
        if (
            line.startswith("  ")
            and not line.startswith("   ")
            and line.rstrip().endswith(":")
            and not line.startswith("  #")
        ):
            break
        lines.append(line)
    return "\n".join(lines)


def _permission_lines(block: str) -> set[str]:
    granted: set[str] = set()
    in_permissions = False
    for line in block.splitlines():
        if line == "    permissions:":
            in_permissions = True
            continue
        if not in_permissions:
            continue
        if line.startswith("      ") and ": " in line:
            granted.add(line.strip())
            continue
        break
    return granted

def one_dial_issues(build: str, dial: str, sync: str, ios: str) -> list[str]:
    issues: list[str] = []
    if build.count("\n  dial_gate:\n") != 1:
        issues.append("build.yml must call the dial gate once")
    if "uses: ./.github/workflows/dial-gate.yml" not in build:
        issues.append("dial gate is not the reusable workflow")
    caller = _caller_job(build)
    granted = _permission_lines(caller)
    if granted != {"contents: read", "actions: read", "attestations: read"}:
        issues.append("dial caller must grant least-privilege contents: read, actions: read and attestations: read")
    if "actions: write" in caller or "actions: write" in dial:
        issues.append("dial gate must not grant unused actions: write")
    fork_guard = "github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository"
    if fork_guard not in caller:
        issues.append("dial caller must reject fork pull_request events without private deploy key")
    summary_block = build.split("\n  dial_gate_summary:\n", 1)[1].split("\n    steps:\n", 1)[0] if "\n  dial_gate_summary:\n" in build else ""
    if fork_guard not in summary_block:
        issues.append("dial summary must skip fork pull_request events alongside dial_gate")
    grants = dict(item.split(": ", 1) for item in granted)
    ranks = {"none": 0, "read": 1, "write": 2}
    for fragment in dial.split("\n    permissions:\n")[1:]:
        requested = _permission_lines("    permissions:\n" + fragment)
        extra = {
            item for item in requested
            if ranks.get(item.split(": ", 1)[1], 99)
            > ranks.get(grants.get(item.split(": ", 1)[0], "none"), 0)
        }
        if extra:
            issues.append(
                "dial workflow requests permissions the caller does not grant: "
                + ", ".join(sorted(extra))
            )
    if "needs.dial_gate.result == 'success'" not in build:
        issues.append("release no longer blocks on the dial gate")
    if "needs.dial_gate_summary.result == 'success'" not in build:
        issues.append("release no longer blocks on the dial summary")
    thresholds = (ROOT / "scripts/dial_thresholds.py").read_text()
    if TABLE not in thresholds or "lines = [TABLE_HEADER, TABLE_DIVIDER]" not in build:
        issues.append("dial table shape changed")
    matrix = (ROOT / "scripts" / "dial_platform_matrix.yml").read_text(encoding="utf-8")
    for name in ("windows", "macos", "linux", "android"):
        if f"\n- name: {name}\n" not in "\n" + matrix:
            issues.append(f"missing platform {name}")
    if "\n- name: ios\n" in "\n" + matrix or "\n          - name: ios\n" in dial:
        issues.append("iOS dial must not block the gate")
    if "ios_unsigned_compile:" not in dial:
        issues.append("unsigned iOS compilation is missing")
    if "ios_unsigned_compile:" in dial:
        unsigned = dial.split("  ios_unsigned_compile:", 1)[1]
        if "inputs.run_pr_checks && needs.platform_scope.outputs.ios == 'true'" not in unsigned:
            issues.append("unsigned iOS compilation must retain its required PR check")
        if "needs: [dial_gate]" in unsigned.split("steps:", 1)[0]:
            issues.append("unsigned iOS compilation must run with platform scope, not after the dial gate")
    if "linux_auth_storage:" not in dial:
        issues.append("auth and storage verification is missing")
    if dial.count("ssh-key:") < 4:
        issues.append("private source checkouts lost ssh-key")
    if "feat/real-dial-gate-20261111" in sync or "feat/real-dial-gate-20261111" in dial:
        issues.append("deleted dial branch returned")
    if "generic/platform" in ios or "generic/platform" in dial:
        issues.append("device SDK destination returned")
    return issues


class OneDialGateTests(unittest.TestCase):
    def test_live_files_keep_four_platforms_and_the_release_block(self) -> None:
        issues = one_dial_issues(
            BUILD.read_text(encoding="utf-8"),
            DIAL.read_text(encoding="utf-8"),
            SYNC.read_text(encoding="utf-8"),
            IOS.read_text(encoding="utf-8"),
        )
        self.assertEqual(issues, [])

    def test_dropping_unsigned_ios_compilation_fails(self) -> None:
        dial = DIAL.read_text(encoding="utf-8").replace("ios_unsigned_compile:", "ios_compile_removed:", 1)
        issues = one_dial_issues(
            BUILD.read_text(encoding="utf-8"),
            dial,
            SYNC.read_text(encoding="utf-8"),
            IOS.read_text(encoding="utf-8"),
        )
        self.assertTrue(any("unsigned iOS" in issue for issue in issues))

    def test_caller_must_grant_least_privilege_without_actions_write(self) -> None:
        build_missing_read = BUILD.read_text(encoding="utf-8").replace(
            "    needs: [plan]\n"
            "    permissions:\n"
            "      contents: read\n"
            "      actions: read\n",
            "    needs: [plan]\n"
            "    permissions:\n"
            "      contents: read\n",
            1,
        )
        issues = one_dial_issues(
            build_missing_read,
            DIAL.read_text(encoding="utf-8"),
            SYNC.read_text(encoding="utf-8"),
            IOS.read_text(encoding="utf-8"),
        )
        self.assertTrue(any("actions: read" in issue for issue in issues))

        dial_overprivileged = DIAL.read_text(encoding="utf-8").replace(
            "  platform_scope:\n    name: PR platform scope\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    permissions:\n      contents: read\n",
            "  platform_scope:\n    name: PR platform scope\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    permissions:\n      contents: read\n      actions: write\n",
            1,
        )
        over_issues = one_dial_issues(
            BUILD.read_text(encoding="utf-8"),
            dial_overprivileged,
            SYNC.read_text(encoding="utf-8"),
            IOS.read_text(encoding="utf-8"),
        )
        self.assertTrue(any("actions: write" in issue for issue in over_issues))

    def test_fork_pull_request_guard_is_required_on_dial_gate_and_summary(self) -> None:
        fork_guard = "github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository"
        raw_build = BUILD.read_text(encoding="utf-8")
        caller = _caller_job(raw_build)
        mutated_caller = caller.replace(fork_guard, "github.event_name == 'pull_request'", 1)
        self.assertNotEqual(mutated_caller, caller)
        caller_issues = one_dial_issues(
            raw_build.replace(caller, mutated_caller, 1),
            DIAL.read_text(encoding="utf-8"),
            SYNC.read_text(encoding="utf-8"),
            IOS.read_text(encoding="utf-8"),
        )
        self.assertTrue(any("fork pull_request" in issue for issue in caller_issues))

        summary_head = raw_build.split("\n  dial_gate_summary:\n", 1)[1].split("\n    steps:\n", 1)[0]
        mutated_summary = summary_head.replace(fork_guard, "github.event_name == 'pull_request'", 1)
        self.assertNotEqual(mutated_summary, summary_head)
        summary_issues = one_dial_issues(
            raw_build.replace(summary_head, mutated_summary, 1),
            DIAL.read_text(encoding="utf-8"),
            SYNC.read_text(encoding="utf-8"),
            IOS.read_text(encoding="utf-8"),
        )
        self.assertTrue(any("fork pull_request" in issue for issue in summary_issues))

    def test_missing_attestation_permission_fails(self) -> None:
        build = BUILD.read_text()
        caller = _caller_job(build)
        mutated = caller.replace("      attestations: read\n", "", 1)
        self.assertNotEqual(mutated, caller)
        issues = one_dial_issues(build.replace(caller, mutated, 1), DIAL.read_text(), SYNC.read_text(), IOS.read_text())
        self.assertTrue(any("attestations: read" in issue for issue in issues))
