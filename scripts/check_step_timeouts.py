#!/usr/bin/env python3
"""Bound release test and build steps to a named timeout of 1-360 minutes.

With no arguments this checks the platform matrix, validate workflow, and
release caller. Pass one workflow path to check that file alone.
"""

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKFLOWS = (
    ROOT / ".github/workflows/build-matrix.yml",
    ROOT / ".github/workflows/validate.yml",
    ROOT / ".github/workflows/build.yml",
)
STEP_ALLOWANCE = 360
TEST_OR_BUILD = re.compile(
    r"\b(?:go\s+(?:test|build)|flutter\s+(?:test|build)"
    r"|bash\s+scripts/ci/release_preflight\.sh"
    r"|bash\s+scripts/ci/run_flutter_coverage\.sh)\b"
)
TIMEOUT = re.compile(
    r"\$\{\{\s*fromJSON\(env\.([A-Z][A-Z0-9_]*_STEP_TIMEOUT_MINUTES)\)\s*\}\}"
)
SENSITIVE_LABEL = re.compile(
    r"bearer\b|basic\s|password|secret|token|(?:private|api)[ _-]?key|gh[pousr]_|github_pat_|[a-z0-9]{32,}",
    re.IGNORECASE,
)
NO_HEAVY_STEPS = "no test or build steps found"


class WorkflowLoader(yaml.BaseLoader):
    """Keep scalar spelling and reject keys that would silently replace a check."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.YAMLError("duplicate workflow key")
        return mapping


def runs_tests_or_builds(step):
    commands = "\n".join(
        line
        for line in step.get("run", "").splitlines()
        if not line.lstrip().startswith("#")
    )
    commands = commands.replace("\\\n", "")
    return bool(TEST_OR_BUILD.search(commands))


def positive_minutes(value):
    if type(value) is int:
        return value if value > 0 else None
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def step_timeout_error(workflow, job, step):
    reference = step.get("timeout-minutes")
    if reference is None or reference == "":
        return "timeout-minutes must reference a named step timeout"
    match = TIMEOUT.fullmatch(reference) if isinstance(reference, str) else None
    if not match:
        if type(reference) is int or (
            isinstance(reference, str) and re.fullmatch(r"[+-]?[0-9]+", reference)
        ):
            minutes = positive_minutes(reference)
            if minutes is None or minutes > STEP_ALLOWANCE:
                return (
                    "timeout-minutes must reference a variable of "
                    f"1-{STEP_ALLOWANCE} whole minutes"
                )
        return "timeout-minutes must reference a named step timeout"
    variable = match[1]
    label = "step timeout variable" if SENSITIVE_LABEL.search(variable) else variable
    job_minutes = positive_minutes(job.get("timeout-minutes"))
    if "timeout-minutes" in job and job_minutes is None:
        return "job timeout-minutes must be positive whole minutes"
    effective_minutes = 0
    for scope, owner in (("workflow", workflow), ("job", job), ("step", step)):
        env = owner.get("env", {})
        if not isinstance(env, dict):
            return f"{scope} env must be a mapping"
        if variable not in env:
            if scope == "workflow":
                return f"workflow env does not define {label}"
            continue
        minutes = positive_minutes(env.get(variable))
        if minutes is None or minutes > STEP_ALLOWANCE:
            return (
                f"{scope} env {label} must be positive whole minutes "
                f"(1-{STEP_ALLOWANCE})"
            )
        effective_minutes = minutes
    if job_minutes is not None and effective_minutes >= job_minutes:
        return f"{label} must be below job timeout-minutes ({job_minutes})"
    return None


def valid_step(step):
    if not isinstance(step, dict) or ("run" in step) == ("uses" in step):
        return False
    command = step.get("run", step.get("uses"))
    return (
        isinstance(command, str)
        and bool(command.strip())
        and all(isinstance(step.get(key, ""), str) for key in ("name", "id"))
    )


def check_workflow(workflow):
    errors = []
    checked = 0
    if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict):
        return 0, ["workflow jobs must be a mapping"]
    for number, (job_name, job) in enumerate(workflow["jobs"].items(), 1):
        if not isinstance(job_name, str) or not re.fullmatch(
            r"[a-zA-Z_][a-zA-Z0-9_-]*", job_name
        ):
            errors.append(f"job {number}: invalid job id")
            continue
        if SENSITIVE_LABEL.search(job_name):
            job_name = f"job {number}"
        if isinstance(job, dict) and "uses" in job:
            if "steps" in job or not isinstance(job["uses"], str) or not job["uses"].strip():
                errors.append(f"{job_name}: invalid reusable workflow")
            continue
        if not isinstance(job, dict) or not isinstance(job.get("steps"), list) or not job["steps"]:
            errors.append(f"{job_name}: expected a job with a list of steps")
            continue
        for index, step in enumerate(job["steps"], 1):
            if not valid_step(step):
                errors.append(f"{job_name} / step {index}: invalid step")
                continue
            if not runs_tests_or_builds(step):
                continue
            checked += 1
            error = step_timeout_error(workflow, job, step)
            if not error:
                continue
            label = step.get("name") or step.get("id") or f"step {index}"
            if not re.fullmatch(r"[\w .(),&/+-]{1,100}", label) or SENSITIVE_LABEL.search(label):
                label = f"step {index}"
            errors.append(f"{job_name} / {label}: {error}")
    if not checked and not errors:
        errors.append(NO_HEAVY_STEPS)
    return checked, errors


def load_workflow(path):
    try:
        with path.open(encoding="utf-8") as source:
            workflow = yaml.load(source, Loader=WorkflowLoader)
    except (OSError, UnicodeError):
        return None, ["cannot read workflow"]
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError):
        return None, ["invalid workflow YAML"]
    return workflow, []


def check_paths(paths):
    checked = 0
    errors = []
    multiple = len(paths) != 1
    for path in paths:
        workflow, load_errors = load_workflow(path)
        if load_errors:
            found = load_errors
            count = 0
        else:
            count, found = check_workflow(workflow)
        checked += count
        for error in found:
            if error == NO_HEAVY_STEPS:
                continue
            errors.append(f"{path.name}: {error}" if multiple else error)
    if checked == 0 and not errors:
        errors.append(NO_HEAVY_STEPS)
    return checked, errors


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflows", nargs="*", type=Path)
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    args = parser.parse_args(argv)
    paths = tuple(args.workflows) or DEFAULT_WORKFLOWS
    checked, errors = check_paths(paths)
    if args.json:
        print(json.dumps({"ok": not errors, "checked": checked, "errors": errors}))
    else:
        for error in errors:
            print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
