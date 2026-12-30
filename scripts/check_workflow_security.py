#!/usr/bin/env python3
"""Static GitHub Actions workflow security and supply-chain pin policy gate.

Enforces eight supply-chain, permission, and cancellation invariants across
every ``.github/workflows/*.yml`` workflow and ``.github/actions/*/action.yml``
composite action:
1. 100% full 40-lowercase-hex commit-SHA pinning on external ``uses:``
   references (plus verified local ``./.github/workflows/<file>.yml`` calls on
   reusable workflow jobs and digest-pinned ``docker://...@sha256:<64hex>``);
2. ``persist-credentials: false`` on every ``actions/checkout`` step;
3. ``digest-mismatch: error`` on every ``actions/download-artifact`` step (and
   no step- or job-level ``continue-on-error`` that ignores that failure
   outside the reviewed optional coverage-shard compatibility step);
4. Explicit positive integer ``retention-days`` on every
   ``actions/upload-artifact`` step;
5. Zero ``${{ }}`` expression interpolation inside ``run:`` shell blocks;
6. Explicit least-privilege top-level ``permissions:`` (``{}`` or
   ``contents: read`` only) and explicit mapping-only job-level permissions
   (never ``write-all`` or ``read-all``);
7. Reusable workflow callers must grant at least every permission requested by
   jobs in the called local workflow;
8. Zero job-level ``always()`` conditions (use ``!cancelled()`` so cancelled
   workflow runs cannot start downstream jobs).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
ACTIONS_DIR = ROOT / ".github" / "actions"
POSITIVE_INT = re.compile(r"^[1-9][0-9]*$")
EXTERNAL_SHA_PIN = re.compile(
    r"^([A-Za-z0-9-]+/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)@(?!0{40})([0-9a-f]{40})$"
)
DOCKER_DIGEST_PIN = re.compile(r"^docker://[^\s@]+@sha256:(?!0{64})[0-9a-f]{64}$")
LOCAL_REUSABLE_WORKFLOW = re.compile(r"^\./\.github/workflows/([A-Za-z0-9_.-]+\.ya?ml)$")
EXPRESSION_OPEN = re.compile(r"\$\{\{")
JOB_ALWAYS_CALL = re.compile(r"\balways\s*\(\s*\)", re.IGNORECASE)
PERMISSION_RANKS = {"none": 0, "read": 1, "write": 2}
ALLOWED_TOP_LEVEL_PERMISSIONS = (
    {},
    {"contents": "read"},
)
OPTIONAL_DOWNLOAD_STEPS = frozenset({
    ("validate.yml", "coverage_join", "Download coverage shards"),
})


class _WorkflowAstLoader(yaml.BaseLoader):
    """Preserve raw scalar styles and reject duplicate or merged YAML keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value) or "<<" in mapping:
            raise yaml.YAMLError("duplicate or merged YAML mapping")
        return mapping


def _mapping_nodes(node: yaml.Node) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        raise ValueError("expected YAML mapping")
    result: dict[str, yaml.Node] = {}
    seen_lower: set[str] = set()
    for key_node, val_node in node.value:
        if not isinstance(key_node, yaml.ScalarNode):
            raise ValueError("non-scalar YAML key")
        key = key_node.value
        lowered = key.lower()
        if key == "<<" or lowered in seen_lower:
            raise ValueError("duplicate or ambiguous YAML key")
        seen_lower.add(lowered)
        result[lowered] = val_node
    return result


def _is_unquoted_bool_false(node: yaml.Node | None) -> bool:
    return (
        isinstance(node, yaml.ScalarNode)
        and node.style in (None, "")
        and node.value == "false"
    )


def _is_unquoted_positive_int(node: yaml.Node | None) -> bool:
    return (
        isinstance(node, yaml.ScalarNode)
        and node.style in (None, "")
        and POSITIVE_INT.fullmatch(node.value) is not None
    )


def _parse_pinned_action(
    uses_value: str,
    workflow_dir: Path,
    *,
    allow_local_workflow: bool,
) -> tuple[bool, str | None]:
    if allow_local_workflow:
        local_match = LOCAL_REUSABLE_WORKFLOW.fullmatch(uses_value)
        if local_match is not None:
            target = workflow_dir / local_match.group(1)
            ok = target.is_file() and not target.is_symlink()
            return ok, None
    if DOCKER_DIGEST_PIN.fullmatch(uses_value) is not None:
        return True, None
    ext_match = EXTERNAL_SHA_PIN.fullmatch(uses_value)
    if ext_match is None:
        return False, None
    slug = ext_match.group(1)
    if {".", ".."}.intersection(slug.split("/")):
        return False, None
    return True, slug.lower()


def _download_step_context(
    step: dict[str, yaml.Node],
    file_name: str,
    job_id: str,
) -> tuple[str, str, str] | None:
    uses_node = step.get("uses")
    if not isinstance(uses_node, yaml.ScalarNode):
        return None
    _, slug = _parse_pinned_action(
        uses_node.value,
        Path("."),
        allow_local_workflow=False,
    )
    if slug != "actions/download-artifact":
        return None
    name_node = step.get("name")
    step_name = name_node.value if isinstance(name_node, yaml.ScalarNode) else ""
    return (file_name, job_id, step_name)


def _sequence_has_required_download(
    steps_node: yaml.Node | None,
    file_name: str,
    job_id: str,
) -> bool:
    if not isinstance(steps_node, yaml.SequenceNode):
        return False
    for step_node in steps_node.value:
        try:
            step = _mapping_nodes(step_node)
        except ValueError:
            continue
        context = _download_step_context(step, file_name, job_id)
        if context is not None and context not in OPTIONAL_DOWNLOAD_STEPS:
            return True
    return False


def _workflow_text_has_required_download(file_name: str, raw_text: str) -> bool:
    try:
        root_node = yaml.compose(raw_text, Loader=_WorkflowAstLoader)
        if root_node is None:
            return False
        top = _mapping_nodes(root_node)
        jobs_node = top.get("jobs")
        if not isinstance(jobs_node, yaml.MappingNode):
            return False
        jobs_map = _mapping_nodes(jobs_node)
    except (yaml.YAMLError, RecursionError, ValueError):
        return False
    for job_id, job_node in jobs_map.items():
        try:
            job = _mapping_nodes(job_node)
        except ValueError:
            continue
        if _sequence_has_required_download(job.get("steps"), file_name, job_id):
            return True
    return False


def _local_workflow_has_required_download(workflow_dir: Path, uses_value: str) -> bool:
    match = LOCAL_REUSABLE_WORKFLOW.fullmatch(uses_value)
    if match is None:
        return False
    target = workflow_dir / match.group(1)
    try:
        if target.is_symlink() or not target.is_file():
            return False
        raw_text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return _workflow_text_has_required_download(target.name, raw_text)


def _reject_job_continue_on_error(
    job: dict[str, yaml.Node],
    where: dict[str, Any],
    errors: list[dict[str, Any]],
    *,
    swallows: bool,
) -> None:
    """Job continue-on-error lets the workflow pass after a failed download."""
    if not swallows:
        return
    coe_node = job.get("continue-on-error")
    if coe_node is not None and not _is_unquoted_bool_false(coe_node):
        errors.append({**where, "code": "download_continue_on_error"})


def _check_action_inputs(
    slug: str | None,
    step: dict[str, yaml.Node],
    context: tuple[str, str, str],
    where: dict[str, Any],
    counts: dict[str, int],
    errors: list[dict[str, Any]],
) -> None:
    if slug is None:
        return
    with_node = step.get("with")
    with_map: dict[str, yaml.Node] = {}
    if with_node is not None:
        try:
            with_map = _mapping_nodes(with_node)
        except ValueError:
            errors.append({**where, "code": "invalid_step_with"})
            return

    if slug == "actions/checkout":
        counts["checkouts"] += 1
        if not _is_unquoted_bool_false(with_map.get("persist-credentials")):
            errors.append({**where, "code": "checkout_persist_credentials"})
    elif slug == "actions/download-artifact":
        counts["downloads"] += 1
        dm_node = with_map.get("digest-mismatch")
        if not isinstance(dm_node, yaml.ScalarNode) or dm_node.value != "error":
            errors.append({**where, "code": "download_digest_mismatch"})
        coe_node = step.get("continue-on-error")
        if coe_node is not None and not _is_unquoted_bool_false(coe_node):
            if context not in OPTIONAL_DOWNLOAD_STEPS:
                errors.append({**where, "code": "download_continue_on_error"})
    elif slug == "actions/upload-artifact":
        counts["uploads"] += 1
        if not _is_unquoted_positive_int(with_map.get("retention-days")):
            errors.append({**where, "code": "upload_retention_days"})


def _check_step_node(
    step_node: yaml.Node,
    *,
    file_name: str,
    job_id: str,
    where: dict[str, Any],
    workflow_dir: Path,
    counts: dict[str, int],
    errors: list[dict[str, Any]],
) -> None:
    try:
        step = _mapping_nodes(step_node)
    except ValueError:
        errors.append({**where, "code": "invalid_step"})
        return

    name_node = step.get("name")
    step_name = name_node.value if isinstance(name_node, yaml.ScalarNode) else ""
    has_uses = "uses" in step
    has_run = "run" in step
    if has_uses == has_run:
        errors.append({**where, "code": "invalid_step"})
        return

    if has_uses:
        counts["uses"] += 1
        uses_node = step["uses"]
        if not isinstance(uses_node, yaml.ScalarNode) or not uses_node.value.strip():
            errors.append({**where, "code": "unpinned_action"})
            return
        pinned, slug = _parse_pinned_action(
            uses_node.value,
            workflow_dir,
            allow_local_workflow=False,
        )
        if not pinned:
            errors.append({**where, "code": "unpinned_action"})
            return
        _check_action_inputs(
            slug,
            step,
            (file_name, job_id, step_name),
            where,
            counts,
            errors,
        )
        return

    counts["runs"] += 1
    run_node = step["run"]
    if not isinstance(run_node, yaml.ScalarNode) or not run_node.value.strip():
        errors.append({**where, "code": "invalid_step"})
        return
    if EXPRESSION_OPEN.search(run_node.value) is not None:
        errors.append({**where, "code": "expression_in_run"})


def _parse_permissions(
    node: yaml.Node | None,
) -> tuple[dict[str, str] | None, str | None]:
    if node is None:
        return None, "missing"
    if not isinstance(node, yaml.MappingNode):
        return None, "invalid"
    try:
        mapping = _mapping_nodes(node)
    except ValueError:
        return None, "invalid"
    parsed: dict[str, str] = {}
    for scope, val_node in mapping.items():
        if not isinstance(val_node, yaml.ScalarNode):
            return None, "invalid"
        level = val_node.value.strip().lower()
        if level not in PERMISSION_RANKS:
            return None, "invalid"
        parsed[scope] = level
    return parsed, None


def _effective_permissions(
    top_perms: dict[str, str] | None,
    job: dict[str, yaml.Node],
) -> tuple[dict[str, str] | None, str | None]:
    if "permissions" not in job:
        return (dict(top_perms) if top_perms is not None else {}), None
    return _parse_permissions(job["permissions"])


def _check_workflow_ast(
    path: Path,
    top: dict[str, yaml.Node],
    where_file: dict[str, Any],
    counts: dict[str, int],
    errors: list[dict[str, Any]],
    reusable_calls: list[tuple[dict[str, Any], str, dict[str, str]]],
    workflow_job_perms: dict[str, list[dict[str, str]]],
) -> None:
    top_perms, top_err = _parse_permissions(top.get("permissions"))
    if top_err == "missing":
        errors.append({**where_file, "code": "missing_top_level_permissions"})
    elif top_err is not None or top_perms not in ALLOWED_TOP_LEVEL_PERMISSIONS:
        errors.append({**where_file, "code": "unsafe_top_level_permissions"})

    jobs_node = top.get("jobs")
    if not isinstance(jobs_node, yaml.MappingNode) or not jobs_node.value:
        errors.append({**where_file, "code": "missing_jobs"})
        return
    try:
        jobs_map = _mapping_nodes(jobs_node)
    except ValueError:
        errors.append({**where_file, "code": "invalid_workflow"})
        return

    counts["workflows"] += 1
    job_perms_list: list[dict[str, str]] = []
    for job_idx, (job_key, job_node) in enumerate(jobs_map.items(), 1):
        where_job = {**where_file, "job": job_idx}
        try:
            job = _mapping_nodes(job_node)
        except ValueError:
            errors.append({**where_job, "code": "invalid_job"})
            continue
        counts["jobs"] += 1

        if_node = job.get("if")
        if isinstance(if_node, yaml.ScalarNode) and JOB_ALWAYS_CALL.search(if_node.value):
            errors.append({**where_job, "code": "job_if_always"})

        job_perms, job_perm_err = _effective_permissions(top_perms, job)
        if job_perm_err is not None or job_perms is None:
            errors.append({**where_job, "code": "unsafe_job_permissions"})
            job_perms = {}
        else:
            job_perms_list.append(job_perms)

        if "uses" in job:
            if "steps" in job:
                errors.append({**where_job, "code": "invalid_reusable_job"})
            counts["uses"] += 1
            uses_node = job["uses"]
            if not isinstance(uses_node, yaml.ScalarNode):
                errors.append({**where_job, "code": "unpinned_action"})
                continue
            pinned, _ = _parse_pinned_action(
                uses_node.value,
                path.parent,
                allow_local_workflow=True,
            )
            if not pinned:
                errors.append({**where_job, "code": "unpinned_action"})
                continue
            local_match = LOCAL_REUSABLE_WORKFLOW.fullmatch(uses_node.value)
            if local_match is not None:
                reusable_calls.append((where_job, local_match.group(1), job_perms))
            _reject_job_continue_on_error(
                job,
                where_job,
                errors,
                swallows=_local_workflow_has_required_download(
                    path.parent,
                    uses_node.value,
                ),
            )
            continue

        steps_node = job.get("steps")
        if not isinstance(steps_node, yaml.SequenceNode) or not steps_node.value:
            errors.append({**where_job, "code": "invalid_job_steps"})
            continue
        _reject_job_continue_on_error(
            job,
            where_job,
            errors,
            swallows=_sequence_has_required_download(
                steps_node,
                path.name,
                job_key,
            ),
        )
        for step_idx, step_node in enumerate(steps_node.value, 1):
            _check_step_node(
                step_node,
                file_name=path.name,
                job_id=job_key,
                where={**where_job, "step": step_idx},
                workflow_dir=path.parent,
                counts=counts,
                errors=errors,
            )
    workflow_job_perms[path.name] = job_perms_list


def _check_composite_action_ast(
    path: Path,
    top: dict[str, yaml.Node],
    where_file: dict[str, Any],
    counts: dict[str, int],
    errors: list[dict[str, Any]],
) -> None:
    runs_node = top.get("runs")
    try:
        runs_map = _mapping_nodes(runs_node) if runs_node is not None else {}
    except ValueError:
        errors.append({**where_file, "code": "invalid_action"})
        return
    using_node = runs_map.get("using")
    if not isinstance(using_node, yaml.ScalarNode) or not using_node.value.strip():
        errors.append({**where_file, "code": "invalid_action"})
        return
    counts["actions"] += 1
    if using_node.value != "composite":
        return
    steps_node = runs_map.get("steps")
    if not isinstance(steps_node, yaml.SequenceNode) or not steps_node.value:
        errors.append({**where_file, "code": "invalid_action_steps"})
        return
    for step_idx, step_node in enumerate(steps_node.value, 1):
        _check_step_node(
            step_node,
            file_name=path.name,
            job_id="composite",
            where={**where_file, "step": step_idx},
            workflow_dir=path.parent,
            counts=counts,
            errors=errors,
        )


def check_paths(
    workflow_paths: list[Path],
    action_paths: list[Path] | None = None,
) -> dict[str, Any]:
    errors: list[dict[str, Any]] = []
    counts = {
        "workflows": 0,
        "actions": 0,
        "jobs": 0,
        "uses": 0,
        "checkouts": 0,
        "downloads": 0,
        "uploads": 0,
        "runs": 0,
    }
    actions = list(action_paths or [])
    if not workflow_paths:
        return {"ok": False, **counts, "errors": [{"code": "no_workflows"}]}

    reusable_calls: list[tuple[dict[str, Any], str, dict[str, str]]] = []
    workflow_job_perms: dict[str, list[dict[str, str]]] = {}

    all_targets: list[tuple[str, Path]] = [
        *[("workflow", p) for p in workflow_paths],
        *[("action", p) for p in actions],
    ]
    for idx, (kind, path) in enumerate(all_targets, 1):
        where_file: dict[str, Any] = {"file": idx, "name": path.name}
        try:
            if path.is_symlink() or not path.is_file():
                errors.append({**where_file, "code": "unreadable_file"})
                continue
            raw_text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            errors.append({**where_file, "code": "unreadable_file"})
            continue
        try:
            root_node = yaml.compose(raw_text, Loader=_WorkflowAstLoader)
            if root_node is None:
                raise ValueError("empty YAML")
            yaml.load(raw_text, Loader=_WorkflowAstLoader)
            top = _mapping_nodes(root_node)
        except (yaml.YAMLError, RecursionError, ValueError):
            errors.append({**where_file, "code": f"invalid_{kind}"})
            continue
        if kind == "workflow":
            _check_workflow_ast(
                path,
                top,
                where_file,
                counts,
                errors,
                reusable_calls,
                workflow_job_perms,
            )
        else:
            _check_composite_action_ast(path, top, where_file, counts, errors)

    for where_job, callee_name, caller_perms in reusable_calls:
        callee_perms_list = workflow_job_perms.get(callee_name)
        if callee_perms_list is None:
            continue
        insufficient = False
        for callee_perms in callee_perms_list:
            for scope, required_level in callee_perms.items():
                granted_level = caller_perms.get(scope, "none")
                if PERMISSION_RANKS[required_level] > PERMISSION_RANKS[granted_level]:
                    insufficient = True
                    break
            if insufficient:
                break
        if insufficient:
            errors.append({**where_job, "code": "reusable_caller_permissions"})

    if counts["jobs"] == 0 and not errors:
        errors.append({"code": "no_jobs"})
    if counts["uses"] == 0 and not errors:
        errors.append({"code": "no_action_references"})

    return {"ok": not errors, **counts, "errors": errors}


def check_repo(root: Path = ROOT) -> dict[str, Any]:
    wf_dir = root / ".github" / "workflows"
    act_dir = root / ".github" / "actions"
    workflow_paths = (
        sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")])
        if wf_dir.is_dir() and not wf_dir.is_symlink()
        else []
    )
    action_paths = (
        sorted([*act_dir.glob("*/action.yml"), *act_dir.glob("*/action.yaml")])
        if act_dir.is_dir() and not act_dir.is_symlink()
        else []
    )
    return check_paths(workflow_paths, action_paths)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("workflows", nargs="*", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.workflows:
        report = check_paths(list(args.workflows))
    else:
        report = check_repo(ROOT)
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        for err in report["errors"]:
            loc = str(err.get("name") or "workflows")
            for key in ("job", "step"):
                if key in err:
                    loc += f" / {key} {err[key]}"
            print(f"{loc}: {err['code']}", file=sys.stderr)
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
