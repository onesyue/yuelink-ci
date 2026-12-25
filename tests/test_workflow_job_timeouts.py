"""Every non-reusable workflow job must bound timeout-minutes and share unified SHA pins."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
DIAL_MATRIX_PATH = ROOT / "scripts" / "dial_platform_matrix.yml"
MAX_JOB_TIMEOUT_MINUTES = 360
POSITIVE_INT = re.compile(r"^[1-9][0-9]*$")
MATRIX_TIMEOUT_EXPR = "${{ matrix.timeout_minutes }}"
PINNED_USES = re.compile(
    r"^([A-Za-z0-9-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)@([0-9a-f]{40})$"
)
VERIFIED_ACTION_PINS = {
    "actions/attest-build-provenance": "4d101475d8b20a2381f78447822ac1eab6504dd8",
    "actions/checkout": "3d3c42e5aac5ba805825da76410c181273ba90b1",
    "actions/download-artifact": "9000827ccba6bdab643e8b6fd33ac0654aef8333",
    "actions/setup-go": "b7ad1dad31e06c5925ef5d2fc7ad053ef454303e",
}


class _StrictWorkflowLoader(yaml.BaseLoader):
    """Preserve raw scalar spelling and reject duplicate YAML keys."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.YAMLError("duplicate workflow key")
        return mapping


def _parse_yaml_scalar_int(node: yaml.Node) -> int | None:
    if not isinstance(node, yaml.ScalarNode):
        return None
    if node.style is not None and node.style != "":
        return None
    if POSITIVE_INT.fullmatch(node.value) is None:
        return None
    value = int(node.value)
    if not 1 <= value <= MAX_JOB_TIMEOUT_MINUTES:
        return None
    return value


def _mapping_items(node: yaml.Node) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        raise ValueError("expected YAML mapping")
    result: dict[str, yaml.Node] = {}
    for key_node, val_node in node.value:
        if not isinstance(key_node, yaml.ScalarNode) or key_node.value in result:
            raise ValueError("invalid or duplicate YAML key")
        result[key_node.value] = val_node
    return result


def collect_job_timeout_issues(
    workflow_texts: dict[str, str],
    *,
    dial_matrix_text: str,
) -> tuple[int, list[str]]:
    issues: list[str] = []
    checked_jobs = 0

    try:
        matrix_root = yaml.compose(dial_matrix_text, Loader=_StrictWorkflowLoader)
    except yaml.YAMLError:
        return 0, ["dial_platform_matrix.yml: invalid YAML"]
    if not isinstance(matrix_root, yaml.SequenceNode) or not matrix_root.value:
        issues.append("dial_platform_matrix.yml: expected non-empty matrix list")
    else:
        for idx, row_node in enumerate(matrix_root.value, 1):
            try:
                row_map = _mapping_items(row_node)
            except ValueError:
                issues.append(f"dial_platform_matrix.yml row {idx}: invalid mapping")
                continue
            tm_node = row_map.get("timeout_minutes")
            if tm_node is None or _parse_yaml_scalar_int(tm_node) is None:
                issues.append(
                    f"dial_platform_matrix.yml row {idx}: missing or invalid timeout_minutes"
                )

    for wf_name, text in sorted(workflow_texts.items()):
        try:
            root_node = yaml.compose(text, Loader=_StrictWorkflowLoader)
            top = _mapping_items(root_node)
        except (yaml.YAMLError, ValueError):
            issues.append(f"{wf_name}: invalid workflow YAML")
            continue
        jobs_node = top.get("jobs")
        if jobs_node is None:
            issues.append(f"{wf_name}: missing jobs mapping")
            continue
        try:
            jobs = _mapping_items(jobs_node)
        except ValueError:
            issues.append(f"{wf_name}: invalid jobs mapping")
            continue
        if not jobs:
            issues.append(f"{wf_name}: jobs mapping is empty")
            continue
        for job_id, job_node in jobs.items():
            try:
                job_fields = _mapping_items(job_node)
            except ValueError:
                issues.append(f"{wf_name}:{job_id}: invalid job mapping")
                continue
            if "uses" in job_fields:
                if "timeout-minutes" in job_fields:
                    issues.append(
                        f"{wf_name}:{job_id}: reusable workflow caller cannot set timeout-minutes"
                    )
                continue
            checked_jobs += 1
            tm_node = job_fields.get("timeout-minutes")
            if tm_node is None:
                issues.append(f"{wf_name}:{job_id}: missing timeout-minutes")
                continue
            if (
                isinstance(tm_node, yaml.ScalarNode)
                and tm_node.value.strip() == MATRIX_TIMEOUT_EXPR
                and wf_name == "dial-gate.yml"
                and job_id == "dial_gate"
            ):
                continue
            if _parse_yaml_scalar_int(tm_node) is None:
                issues.append(
                    f"{wf_name}:{job_id}: timeout-minutes must be an unquoted integer in 1..{MAX_JOB_TIMEOUT_MINUTES}"
                )
    return checked_jobs, issues


def collect_action_pin_drift_issues(workflow_texts: dict[str, str]) -> tuple[int, list[str]]:
    issues: list[str] = []
    seen_shas: dict[str, set[str]] = {}
    checked_uses = 0

    for wf_name, text in sorted(workflow_texts.items()):
        try:
            doc = yaml.load(text, Loader=_StrictWorkflowLoader)
        except yaml.YAMLError:
            issues.append(f"{wf_name}: invalid workflow YAML")
            continue
        jobs = doc.get("jobs") if isinstance(doc, dict) else None
        if not isinstance(jobs, dict):
            issues.append(f"{wf_name}: missing jobs")
            continue
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            if "uses" in job:
                uses = str(job["uses"])
                if not uses.startswith("./.github/workflows/"):
                    checked_uses += 1
                    match = PINNED_USES.fullmatch(uses)
                    if match is None:
                        issues.append(f"{wf_name}:{job_id}: unpinned job uses {uses!r}")
                    else:
                        seen_shas.setdefault(match.group(1), set()).add(match.group(2))
                continue
            for idx, step in enumerate(job.get("steps") or [], 1):
                if not isinstance(step, dict) or "uses" not in step:
                    continue
                uses = str(step["uses"])
                checked_uses += 1
                match = PINNED_USES.fullmatch(uses)
                if match is None:
                    issues.append(f"{wf_name}:{job_id}:step{idx}: unpinned uses {uses!r}")
                    continue
                action_name, sha = match.groups()
                # Normalize actions/cache/restore and actions/cache/save to actions/cache family
                family = "actions/cache" if action_name.startswith("actions/cache/") else action_name
                seen_shas.setdefault(family, set()).add(sha)

    for family, shas in sorted(seen_shas.items()):
        if len(shas) > 1:
            issues.append(f"{family}: drifted SHAs across workflows: {sorted(shas)}")
    for action_name, expected_sha in sorted(VERIFIED_ACTION_PINS.items()):
        observed = seen_shas.get(action_name)
        if observed != {expected_sha}:
            issues.append(
                f"{action_name}: expected verified pin {expected_sha}, got {sorted(observed or ())}"
            )
    return checked_uses, issues


class WorkflowJobTimeoutAndPinContractTests(unittest.TestCase):
    def _load_workflows(self) -> dict[str, str]:
        paths = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertGreaterEqual(len(paths), 12)
        return {path.name: path.read_text(encoding="utf-8") for path in paths}

    def test_every_non_reusable_job_defines_bounded_timeout_minutes(self) -> None:
        workflows = self._load_workflows()
        dial_matrix = DIAL_MATRIX_PATH.read_text(encoding="utf-8")
        checked, issues = collect_job_timeout_issues(
            workflows, dial_matrix_text=dial_matrix
        )
        self.assertEqual(issues, [])
        self.assertGreaterEqual(checked, 28)

    def test_missing_or_invalid_job_timeout_fails_closed(self) -> None:
        workflows = self._load_workflows()
        dial_matrix = DIAL_MATRIX_PATH.read_text(encoding="utf-8")

        mutated_missing = dict(workflows)
        mutated_missing["publish.yml"] = mutated_missing["publish.yml"].replace(
            "    timeout-minutes: 30\n", "", 1
        )
        self.assertNotEqual(mutated_missing["publish.yml"], workflows["publish.yml"])
        _, issues = collect_job_timeout_issues(
            mutated_missing, dial_matrix_text=dial_matrix
        )
        self.assertIn("publish.yml:release: missing timeout-minutes", issues)

        for bad_literal in ("0", "-5", "'30'", "361", "${{ env.TIMEOUT }}"):
            with self.subTest(bad_literal=bad_literal):
                mutated = dict(workflows)
                mutated["publish.yml"] = mutated["publish.yml"].replace(
                    "    timeout-minutes: 30\n",
                    f"    timeout-minutes: {bad_literal}\n",
                    1,
                )
                _, bad_issues = collect_job_timeout_issues(
                    mutated, dial_matrix_text=dial_matrix
                )
                self.assertTrue(
                    any("publish.yml:release:" in item for item in bad_issues),
                    bad_issues,
                )

        broken_matrix = dial_matrix.replace("  timeout_minutes: 90\n", "", 1)
        _, matrix_issues = collect_job_timeout_issues(
            workflows, dial_matrix_text=broken_matrix
        )
        self.assertTrue(
            any("dial_platform_matrix.yml row 1" in item for item in matrix_issues),
            matrix_issues,
        )

    def test_external_actions_have_zero_intra_repo_sha_drift(self) -> None:
        workflows = self._load_workflows()
        checked, issues = collect_action_pin_drift_issues(workflows)
        self.assertEqual(issues, [])
        self.assertGreaterEqual(checked, 90)

    def test_action_pin_drift_is_detected(self) -> None:
        workflows = self._load_workflows()
        drifted = dict(workflows)
        drifted["build.yml"] = drifted["build.yml"].replace(
            "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333",
            "actions/download-artifact@" + ("a" * 40),
            1,
        )
        _, issues = collect_action_pin_drift_issues(drifted)
        self.assertTrue(
            any("actions/download-artifact: drifted SHAs" in item for item in issues),
            issues,
        )


if __name__ == "__main__":
    unittest.main()
