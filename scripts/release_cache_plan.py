#!/usr/bin/env python3
"""Derive the release build's cache identities from build-matrix.yml itself.

Release builds run on a fresh tag ref, and GitHub scopes caches by ref, so a
cache a tag run saves is unreachable from the next tag. Release builds
therefore only restore; the master-scoped warm-up workflow saves. Nothing here
hand-copies a key: the warm-up reads the platform matrix from plan.yml, and the
toolchain pins, the Go core identity script and every cache path/key/
restore-key from build-matrix.yml at the same commit, then evaluates those
expressions for the current runner. An expression it does not understand is
an error, never a guess, so a drifted build workflow fails the warm-up loudly
instead of silently warming a key the build never reads.

Use --json with any command to print its result without writing GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
BUILD_MATRIX = ROOT / ".github/workflows/build-matrix.yml"
PLAN = ROOT / ".github/workflows/plan.yml"
LINUX_MEDIA_LOCK = ROOT / "policy/requirements-linux-media.txt"
LINUX_MEDIA_TOOLS = ("meson", "cmake", "ninja")

# Logical cache -> exact step-name prefix in build-matrix.yml. Each runner
# selects the one variant whose `if:` holds for it.
CACHES = {
    "gocore": "Restore built Go core",
    "gomod": "Restore Go module cache",
    "gocache": "Restore Go compiler cache",
    "pub": "Restore pub cache (lockfile-verified",
}
PLATFORM_CACHES = {"gradle": ("android", "Restore Gradle dependency caches"),
                   "linux_media": ("linux", "Restore Linux native media")}
IDENTITY_STEP = "Record Go core cache identity"
SOURCE_TITLE = re.compile(r"Source attestation ([0-9a-f]{40})")
EXPR = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
VERSION = r"[0-9]+(?:\.[0-9]+)+"


class PlanError(RuntimeError):
    def __init__(self, message: str, issue: str = "invalid_cache_plan"):
        super().__init__(message)
        self.issue = issue


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        print(json.dumps({"ok": False, "issues": ["usage"]}, sort_keys=True))
        self.exit(2)


def steps(text: str) -> list[tuple[str, str]]:
    """(name, block) for every `      - name:` step, in order."""
    marker = re.compile(r"(?m)^      - name: (.+)$")
    found = list(marker.finditer(text))
    out = []
    for i, match in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        block = text[match.start():end]
        nxt = re.search(r"(?m)^(?:      - (?!name:)|  [A-Za-z0-9_-]+:|\S)", block[1:])
        if nxt:
            block = block[: nxt.start() + 1]
        out.append((match.group(1).strip(), block))
    return out


def field(block: str, name: str) -> str | None:
    """A scalar or `|` block field of a step's `with:` (or the step itself)."""
    lines = block.splitlines()
    for i, line in enumerate(lines):
        match = re.match(rf"^(\s+){re.escape(name)}:\s?(.*)$", line)
        if not match:
            continue
        indent, value = len(match.group(1)), match.group(2).strip()
        if value != "|":
            return value
        body = []
        for nxt in lines[i + 1:]:
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) <= indent:
                break
            if nxt.strip():
                body.append(nxt.strip())
        return "\n".join(body)
    return None


def hash_files(path: Path) -> str:
    """GitHub hashFiles() for one file: sha256 over the file's sha256 digest."""
    if not path.is_file():
        return ""
    outer = hashlib.sha256()
    outer.update(hashlib.sha256(path.read_bytes()).digest())
    return outer.hexdigest()


def _read_regular_text(path: Path, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise PlanError(f"missing or unsafe {label}")
    return path.read_text(encoding="utf-8")


def _workspace_hash_target(workspace: Path, raw_rel: str) -> Path:
    rel = Path(raw_rel)
    if rel.is_absolute() or ".." in rel.parts or raw_rel.startswith(("/", "\\")):
        raise PlanError(f"hashFiles path escapes workspace: {raw_rel!r}")
    root = workspace.resolve()
    candidate = root / rel
    if candidate.is_symlink():
        raise PlanError(f"hashFiles target must not be a symlink: {raw_rel!r}")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise PlanError(f"hashFiles path escapes workspace: {raw_rel!r}")
    return candidate


def evaluate(text: str, ctx: dict[str, str], workspace: Path) -> str:
    def one(match: re.Match[str]) -> str:
        expr = match.group(1)
        if expr in ctx:
            return ctx[expr]
        hashed = re.fullmatch(r"hashFiles\('([^'*?]+)'\)", expr)
        if hashed:
            return hash_files(_workspace_hash_target(workspace, hashed.group(1)))
        ternary = re.fullmatch(r"runner\.os == '(\w+)' && '([^']*)' \|\| '([^']*)'", expr)
        if ternary:
            return ternary.group(2) if ctx["runner.os"] == ternary.group(1) else ternary.group(3)
        raise PlanError(f"unsupported expression in build-matrix.yml: ${{{{ {expr} }}}}")
    return EXPR.sub(one, text)


def condition(expr: str | None, ctx: dict[str, str]) -> bool:
    if expr is None:
        return True
    match = re.fullmatch(r"(runner\.os|matrix\.platform) (==|!=) '(\w+)'", expr.strip())
    if not match:
        raise PlanError(f"unsupported cache step condition: {expr}")
    equal = ctx[match.group(1)] == match.group(3)
    return equal if match.group(2) == "==" else not equal


def env_pin(text: str, name: str) -> str:
    values = set(re.findall(rf"(?m)^[ \t]*{name}:[ \t]*(.*?)[ \t]*$", text))
    if len(values) != 1 or not re.fullmatch(f"'{VERSION}'", next(iter(values))):
        raise PlanError(f"{name} must have exactly one pinned value, found {sorted(values)}")
    return values.pop()[1:-1]


def one_value(pattern: str, text: str, what: str) -> str:
    values = set(re.findall(pattern, text))
    if len(values) != 1:
        raise PlanError(f"{what} must have exactly one value, found {sorted(values)}")
    return values.pop()


def linux_media_tools(lock_text: str) -> dict[str, str]:
    """Parse exact SHA-256-locked Linux media build tools from requirements-linux-media.txt."""
    logical_lines: list[str] = []
    current = ""
    for raw_line in lock_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            if current:
                raise PlanError("unterminated line continuation in Linux media lockfile")
            continue
        if stripped.endswith("\\"):
            current += stripped[:-1].strip() + " "
        else:
            logical_lines.append((current + stripped).strip())
            current = ""
    if current:
        raise PlanError("unterminated line continuation in Linux media lockfile")
    tools: dict[str, str] = {}
    for entry in logical_lines:
        tokens = entry.split()
        spec = tokens[0]
        match = re.fullmatch(rf"([a-z0-9_-]+)==({VERSION})", spec)
        if not match:
            raise PlanError(f"Linux media lockfile entry must pin exact pkg==version: {spec!r}")
        pkg, version = match.group(1), match.group(2)
        if pkg in tools:
            raise PlanError(f"duplicate Linux media tool in lockfile: {pkg!r}")
        hashes = tokens[1:]
        if not hashes or any(not re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", item) for item in hashes):
            raise PlanError(f"Linux media tool {pkg!r} must carry only --hash=sha256:<64hex> digests")
        tools[pkg] = version
    if set(tools) != set(LINUX_MEDIA_TOOLS):
        raise PlanError(f"Linux media lockfile must pin exactly {LINUX_MEDIA_TOOLS}, found {sorted(tools)}")
    return tools


def verify_linux_media_lock(text: str, lock_text: str | None = None) -> dict[str, str]:
    if lock_text is None:
        lock_text = _read_regular_text(LINUX_MEDIA_LOCK, "policy/requirements-linux-media.txt")
    tools = linux_media_tools(lock_text)
    recipe = identity_script(text, "Build source-locked Linux native media")
    for required in ("--require-hashes", "--only-binary=:all:", "policy/requirements-linux-media.txt"):
        if required not in recipe:
            raise PlanError(f"Linux media build recipe lost {required!r}")
    if re.search(r"pip['\"]?\s+install\s+(?:(?!--require-hashes)[^\n])*?(?:meson|cmake|ninja)", recipe):
        raise PlanError("Linux media build recipe contains unhashed pip install")
    suffix = f"-meson{tools['meson']}-cmake{tools['cmake']}-ninja{tools['ninja']}"
    cache_steps = [block for name, block in steps(text) if name.startswith("Restore Linux native media")]
    if len(cache_steps) != 1:
        raise PlanError(f"expected one 'Restore Linux native media' step, found {len(cache_steps)}")
    raw_key = field(cache_steps[0], "key") or ""
    if not raw_key.endswith(suffix):
        raise PlanError(f"Restore Linux native media cache key must end with {suffix!r}, got {raw_key!r}")
    return tools


def toolchain(text: str) -> dict[str, str]:
    verify_linux_media_lock(text)
    return {
        "go_version": env_pin(text, "GO_VERSION"),
        "flutter_version": env_pin(text, "FLUTTER_VERSION"),
        "ndk": one_value(rf'sdkmanager "ndk;({VERSION})"', text, "android ndk"),
        "xcode": one_value(rf"test \"\$version\" = 'Xcode ({VERSION})'", text, "xcode"),
    }


def platform_matrix(plan_text: str) -> list[dict[str, str]]:
    literal = one_value(r"(?m)^[ \t]*ALL='(.*)'[ \t]*$", plan_text, "plan ALL matrix")
    try:
        rows = json.loads(literal)
    except (ValueError, RecursionError) as exc:
        raise PlanError("plan ALL matrix is not valid JSON") from exc
    if not isinstance(rows, list) or not rows:
        raise PlanError("plan ALL matrix must be a non-empty array")
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"platform", "os"}:
            raise PlanError("plan matrix rows must be exactly {platform, os}")
        for name in ("platform", "os"):
            value = row[name]
            if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", value):
                raise PlanError(f"invalid plan matrix {name}")
        if row["platform"] in seen:
            raise PlanError(f"duplicate plan platform {row['platform']!r}")
        seen.add(row["platform"])
    return rows


def selected_matrix(platform: str | None) -> list[dict[str, str]]:
    rows = platform_matrix(_read_regular_text(PLAN, ".github/workflows/plan.yml"))
    if platform is not None:
        rows = [row for row in rows if row["platform"] == platform]
        if len(rows) != 1:
            raise PlanError(f"expected one release runner for {platform!r}, found {len(rows)}")
    return rows


def source_sha(title: str, explicit: str) -> str:
    if explicit:
        if not re.fullmatch(r"[0-9a-f]{40}", explicit):
            raise PlanError("source_sha must be 40 lowercase hex")
        return explicit
    match = SOURCE_TITLE.fullmatch(title.strip())
    if not match:
        raise PlanError(f"not a source attestation run title: {title!r}")
    return match.group(1)


def identity_script(text: str, step_name: str = IDENTITY_STEP) -> str:
    named = [block for name, block in steps(text) if name == step_name]
    if len(named) != 1:
        raise PlanError(f"{step_name} appears {len(named)} times")
    body = named[0].split("run: |\n", 1)
    if len(body) != 2:
        raise PlanError(f"{step_name} has no run block")
    lines = []
    for line in body[1].splitlines():
        if line.startswith("          "):
            lines.append(line[10:])
        elif not line.strip():
            lines.append("")
        else:
            break
    script = "\n".join(lines).strip()
    if not script:
        raise PlanError(f"{step_name} has an empty run block")
    return script + "\n"


def recorded_identity(environ: dict[str, str]) -> dict[str, str]:
    """CORE_* exactly as the build's identity script recorded them."""
    values = {name: environ.get(name, "") for name in ("CORE_SHA", "CORE_ARCH_SCOPE", "CORE_INPUTS_SHA")}
    if not re.fullmatch(r"[0-9a-f]{40}", values["CORE_SHA"]) \
            or not re.fullmatch(r"[0-9a-f]{40}", values["CORE_INPUTS_SHA"]) \
            or values["CORE_ARCH_SCOPE"] not in ("amd64", "all"):
        raise PlanError("run the build-matrix identity script first (CORE_* missing or malformed)")
    return values


def cache_plan(text: str, ctx: dict[str, str], workspace: Path) -> dict[str, dict[str, str]]:
    for name in ("matrix.platform", "runner.os"):
        if not ctx.get(name, "").strip():
            raise PlanError(f"missing cache context: {name}")
    plan = {}
    all_steps = steps(text)
    caches = dict(CACHES)
    caches.update({name: prefix for name, (platform, prefix) in PLATFORM_CACHES.items()
                   if platform == ctx["matrix.platform"]})
    for logical, prefix in caches.items():
        chosen = [block for name, block in all_steps
                  if name.startswith(prefix) and condition(field(block, "if"), ctx)]
        if len(chosen) != 1:
            raise PlanError(f"{prefix!r}: expected one step for {ctx['runner.os']}, found {len(chosen)}")
        block = chosen[0]
        if not re.search(r"(?m)^ +uses: actions/cache(/restore)?@[0-9a-f]{40}(?=\s|$)", block):
            raise PlanError(f"{prefix!r} is not an actions/cache step")
        entry = {}
        for name in ("path", "key", "restore-keys"):
            value = field(block, name)
            if value is not None:
                entry[name] = evaluate(value, ctx, workspace)
        if any(not entry.get(name, "").strip() for name in ("path", "key")):
            raise PlanError(f"{prefix!r} lost its path or key")
        if "\n" in entry["key"] or any(
            not value.strip() or value in ("''", '""', "~", "null") or value.startswith("#")
            for value in entry.values()
        ):
            raise PlanError(f"{prefix!r} has an invalid cache field")
        if "${{" in "".join(entry.values()):
            raise PlanError(f"{prefix!r} still has an unevaluated expression")
        plan[logical] = entry
    if "linux_media" in plan:
        verify_linux_media_lock(text)
    return plan


def write_outputs(values: dict[str, str]) -> None:
    lines = []
    for name, value in values.items():
        delimiter = "EOF_" + hashlib.sha256(value.encode()).hexdigest()[:16]
        lines.append(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as out:
            out.writelines(lines)
    else:
        sys.stdout.writelines(lines)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    as_json = "--json" in argv
    parser_type = JsonArgumentParser if as_json else argparse.ArgumentParser
    parser = parser_type(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", help="source sha, platform matrix and toolchain pins")
    p.add_argument("--title", default="")
    p.add_argument("--source-sha", default="")
    p.add_argument("--platform", help="select one platform from the canonical release matrix")
    sub.add_parser("identity-script", help="print build-matrix.yml's Go core identity script")
    recipe = sub.add_parser("step-script", help="print a canonical warm-up recipe")
    recipe.add_argument("name", choices=("Install Linux build dependencies",
                        "Record Linux media identity", "Build source-locked Linux native media"))
    k = sub.add_parser("keys", help="evaluate build-matrix cache paths/keys for this runner")
    k.add_argument("--platform", required=True)
    k.add_argument("--workspace", default=".")
    args = parser.parse_args([arg for arg in argv if arg != "--json"])

    def report(**result: object) -> None:
        print(json.dumps({"command": args.command, **result}, sort_keys=True))

    try:
        text = _read_regular_text(BUILD_MATRIX, ".github/workflows/build-matrix.yml")
        if not text.strip() or "\0" in text:
            raise PlanError("build-matrix.yml is empty or malformed")
        if args.command == "plan":
            rows = selected_matrix(args.platform)
            sha = source_sha(args.title, args.source_sha)
            pins = toolchain(text)
            if as_json:
                report(ok=True, source_sha=sha, matrix=sorted(rows, key=lambda row: row["platform"]), **pins)
            else:
                write_outputs({"source_sha": sha, "matrix": json.dumps(rows, separators=(",", ":")), **pins})
            return 0
        if args.command in ("identity-script", "step-script"):
            name = args.name if args.command == "step-script" else IDENTITY_STEP
            script = identity_script(text, name)
            if as_json:
                report(ok=True, name=name, script=script)
            else:
                sys.stdout.write(script)
            return 0
        selected_matrix(args.platform)
        if not args.workspace.strip():
            raise PlanError("cache workspace is empty")
        workspace = Path(args.workspace).resolve()
        if not workspace.is_dir():
            raise PlanError(f"cache workspace is not a directory: {workspace}")
        identity = recorded_identity(dict(os.environ))
        for name in ("RUNNER_OS", "RUNNER_ARCH", "RUNNER_TEMP", "GITHUB_SHA"):
            value = os.environ.get(name, "")
            if not value.strip() or "\n" in value or "\r" in value:
                raise PlanError(f"missing or malformed {name}", name)
        if not re.fullmatch(r"[0-9a-f]{40}", os.environ["GITHUB_SHA"]):
            raise PlanError("GITHUB_SHA must be 40 lowercase hex")
        ctx = {
            "matrix.platform": args.platform,
            "runner.os": os.environ["RUNNER_OS"],
            "runner.arch": os.environ["RUNNER_ARCH"],
            "runner.temp": os.environ["RUNNER_TEMP"],
            "env.LINUX_MEDIA_INPUTS_SHA": os.environ.get("LINUX_MEDIA_INPUTS_SHA", ""),
            "github.sha": os.environ["GITHUB_SHA"],
            "env.GO_VERSION": env_pin(text, "GO_VERSION"),
            **{f"env.{name}": value for name, value in identity.items()},
        }
        if args.platform == "linux" and not re.fullmatch(r"[0-9a-f]{40}", ctx["env.LINUX_MEDIA_INPUTS_SHA"]):
            raise PlanError("run the canonical Linux media identity script first")
        plan = cache_plan(text, ctx, workspace)
        if as_json:
            report(ok=True, identity=identity, caches=plan)
            return 0
        values = dict(identity)
        for logical, entry in plan.items():
            for name, value in entry.items():
                values[f"{logical}_{name.replace('-', '_')}"] = value
        write_outputs(values)
        return 0
    except (PlanError, OSError, UnicodeError) as error:
        if as_json:
            report(ok=False, issues=[error.issue if isinstance(error, PlanError) else "unreadable_input"])
        else:
            print(f"::error::{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
