"""Compare workflow switches and updater defaults with policy/flags.json."""

import ast
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SWITCH_VALUES = {"0", "1", "true", "false", "yes", "no"}
SWITCH_NAME = re.compile(r"ENABLE|DISABLE|REQUIRE|SKIP|FORCE|_MODE", re.IGNORECASE)
VAR_REFERENCE = re.compile(r"\bvars\.([A-Za-z_][\w]*)\b", re.IGNORECASE)
VAR_BINDING = re.compile(
    r"\$\{\{\s*vars\.(\w+)\s*(?:\|\|\s*'((?:[^']|'')*)'\s*)?\}\}", re.IGNORECASE
)
SHELL_DEFAULT = re.compile(r"\$\{([A-Z_][A-Z0-9_]*):-([^}]*)\}")
XCODE_SETTING = re.compile(r"(\w+_PREFIX_MAPPING|COMPILATION_CACHE_ENABLE_CACHING)\s*=\s*(.*)")
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
WORKFLOW = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")


class WorkflowLoader(yaml.BaseLoader):
    """Keep scalar spelling but don't let a duplicate key hide a switch."""

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise yaml.YAMLError("duplicate workflow key")
        return mapping


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate manifest key")
    return obj


def input_file(root, relative):
    path = root / relative
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
        raise ValueError(f"expected a regular file in the checkout: {relative}")
    return path


def reviewed_settings(root):
    path = input_file(root, "policy/flags.json")
    manifest = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(manifest, dict) or set(manifest) != {"workflows", "variables"}:
        raise ValueError("expected workflows and variables")
    workflows, variables = manifest["workflows"], manifest["variables"]
    if not isinstance(workflows, dict) or not isinstance(variables, dict) or not (workflows or variables):
        raise ValueError("expected non-empty flag policy with object sections")

    expected = {}
    for workflow, sources in workflows.items():
        if not WORKFLOW.fullmatch(workflow) or not isinstance(sources, dict) or not sources:
            raise ValueError("invalid workflow row")
        for source, settings in sources.items():
            if source not in {"env", "xcconfig", "shell_defaults"} or not isinstance(settings, dict) or not settings:
                raise ValueError(f"{workflow}: invalid settings source")
            for name, value in settings.items():
                if not NAME.fullmatch(name) or not isinstance(value, str):
                    raise ValueError(f"{workflow} {source}: invalid setting name or value")
                expected[workflow, source, name] = value

    scripts = defaultdict(dict)
    required = {"env_workflows", "workflow_default"}
    script_fields = {"script", "constant", "script_default"}
    for name, row in variables.items():
        if not NAME.fullmatch(name) or not isinstance(row, dict) or set(row) not in (required, required | script_fields):
            raise ValueError("invalid variable row")
        names = row["env_workflows"]
        if (
            not isinstance(row["workflow_default"], str)
            or not isinstance(names, list)
            or not all(isinstance(item, str) and WORKFLOW.fullmatch(item) for item in names)
            or len(names) != len(set(names))
        ):
            raise ValueError(f"{name}: invalid workflow bindings")
        for workflow in names:
            if (workflow, "env", name) in expected:
                raise ValueError(f"{workflow}: conflicting env and variable bindings for {name}")
            expected[workflow, "var_env", name] = row["workflow_default"]
        if "script" in row:
            script = row["script"]
            if (
                not isinstance(script, str)
                or not re.fullmatch(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py", script)
                or not isinstance(row["constant"], str)
                or not NAME.fullmatch(row["constant"])
                or not isinstance(row["script_default"], (str, type(None)))
            ):
                raise ValueError(f"{name}: invalid script binding")
            scripts[script][name] = row
    return expected, variables, scripts


def entries(node, seen):
    """Visit mapping entries and list items, including individual matrix values."""
    if not isinstance(node, (dict, list)) or id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, dict):
        for key, value in node.items():
            yield key, value
            yield from entries(value, seen)
    elif isinstance(node, list):
        for item in node:
            yield None, item
            yield from entries(item, seen)


def run_settings(script):
    for line in script.splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        for name, value in SHELL_DEFAULT.findall(line):
            yield "shell_defaults", name, value
        setting = XCODE_SETTING.fullmatch(line)
        if setting:
            yield "xcconfig", *setting.groups()


def workflow_settings(document, filename, expected, references):
    for key, value in entries(document, set()):
        if isinstance(value, str):
            references.update(name.upper() for name in VAR_REFERENCE.findall(value))
        # defaults.run is a mapping, while a step's run is a script.
        if key == "run" and isinstance(value, str):
            yield from run_settings(value)
        if key == "env":
            if not isinstance(value, dict):
                raise yaml.YAMLError("invalid env block")
            for name, scalar in value.items():
                if not isinstance(scalar, str) or not name.strip():
                    raise yaml.YAMLError("invalid environment setting")
                binding = VAR_BINDING.fullmatch(scalar)
                if binding and binding[1].upper() == name:
                    # GitHub supplies an empty string for an unset repository variable.
                    yield "var_env", name, (binding[2] or "").replace("''", "'")
                elif (filename, "var_env", name) in expected:
                    yield "var_env", name, None
                else:
                    yield "env", name, scalar


def script_defaults(path, rows):
    """Read literals and their argparse bindings without importing release code."""
    module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    constants = {
        node.target.id: node.value
        for node in module.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    bindings = defaultdict(list)
    for node in ast.walk(module):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "add_argument":
            continue
        for keyword in node.keywords:
            call = keyword.value
            if keyword.arg != "default" or not isinstance(call, ast.Call):
                continue
            if ast.unparse(call.func) != "os.environ.get" or not call.args:
                continue
            key = call.args[0]
            if isinstance(key, ast.Constant):
                fallback = call.args[1] if len(call.args) == 2 else None
                bindings[key.value].append(fallback.id if isinstance(fallback, ast.Name) else None)

    for name, row in rows.items():
        constant = row["constant"]
        literal = constants.get(constant)
        if not isinstance(literal, ast.Constant) or literal.value != row["script_default"]:
            yield f"{row['script']} {name}: {constant} differs from the reviewed default"
        if bindings[name] != [constant]:
            yield f"{row['script']} {name}: argument default must use {constant}"


def check(root):
    try:
        root = root.resolve()
        expected, variables, scripts = reviewed_settings(root)
    except (OSError, RuntimeError, UnicodeError):
        return ["cannot read policy/flags.json"]
    except ValueError as exc:
        return [f"invalid policy/flags.json: {exc}"]

    seen = set()
    used_vars = set()
    errors = []
    directory = root / ".github/workflows"
    try:
        paths = sorted(path for path in directory.iterdir() if path.suffix in {".yml", ".yaml"})
    except OSError:
        paths = []
    if not paths:
        errors.append("no workflow YAML files found")
    for path in paths:
        # BaseLoader preserves literal spelling, including YES, false and quoted 1.
        try:
            workflow = input_file(root, path.relative_to(root))
            document = yaml.load(workflow.read_text(encoding="utf-8"), Loader=WorkflowLoader)
            if not isinstance(document, dict) or not document:
                raise yaml.YAMLError("invalid workflow root")
            references = set()
            settings = list(workflow_settings(document, path.name, expected, references))
        except (yaml.YAMLError, OSError, ValueError, RuntimeError):
            errors.append(f"{path.name}: invalid workflow YAML")
            continue
        for source, name, value in settings:
            location = (path.name, source, name)
            if location in expected:
                seen.add(location)
                if value != expected[location]:
                    errors.append(f"{' '.join(location)}: differs from the reviewed value")
            elif (
                source in {"var_env", "xcconfig"}
                or SWITCH_NAME.search(name)
                or isinstance(value, str) and value.lower() in SWITCH_VALUES
            ):
                errors.append(f"{' '.join(location)}: missing manifest row")
        for name in sorted(references - variables.keys()):
            errors.append(f"{path.name} vars.{name}: missing manifest row")
        used_vars.update(references)

    for location in sorted(expected.keys() - seen):
        errors.append(f"{' '.join(location)}: reviewed setting missing from workflow")
    for name in sorted(variables.keys() - used_vars):
        errors.append(f"vars.{name}: reviewed variable has no workflow reference")
    for script, rows in scripts.items():
        try:
            errors.extend(script_defaults(input_file(root, script), rows))
        except (OSError, ValueError, RuntimeError, SyntaxError):
            errors.append(f"{script}: cannot read or parse reviewed script")
    return errors


def main(argv: list[str]) -> int:
    if argv not in ([], ["--json"]):
        errors = ["usage: check_flag_manifest.py [--json]"]
        code = 2
    else:
        errors = check(ROOT)
        code = int(bool(errors))
    if "--json" in argv:
        print(json.dumps({
            "check": "flag_manifest", "ok": not errors, "issues": sorted(errors), "exit_code": code,
        }, sort_keys=True))
    else:
        for error in errors:
            print(error, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
