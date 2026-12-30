"""Ratchet for tunable, host-path, domain and port literals in CI scripts.

The classes match the yueto-ci literal lint: numeric literals on timeout,
interval, ttl, retry, delay, limit, threshold, budget, batch, worker, max
and min names; numeric literals passed to sleep; absolute host paths;
http(s) URLs and yue.to / yuetong / yuetoto domains; and port literals.
Shell files use the same classes for assignments, sleep, connect timeouts,
URLs and host paths.

``scripts/constants.py`` is the config module. ``scripts/brand_literals.py``
is the brand projection. Counts in ``policy/literal-classes.json`` may only
go down.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT / "policy" / "literal-classes.json"
CONSTANTS_PATH = ROOT / "scripts" / "constants.py"
CLASSES = ("tunable", "host-path", "domain", "port")
SKIPPED = {
    "scripts/brand_literals.py": "brand projection; domains are defined there",
    "scripts/constants.py": "config module; values are defined there",
}
TUNABLE_NAME = re.compile(
    r"timeout|interval|ttl|retries|retry|delay|threshold|budget|batch|workers|limit|max|min",
    re.I,
)
SHELL_NAME = re.compile(
    r"timeout|interval|ttl|retries|retry|delay|threshold|budget|batch|workers|limit|max|min|seconds|attempts|lifetime",
    re.I,
)
PORT_NAME = re.compile(r"(?:^|_)port(?:$|_)", re.I)
HOST_PREFIXES = ("/etc/", "/var/lib/", "/opt/", "/run/", "/usr/local/")
URL_RE = re.compile(r"https?://[A-Za-z0-9]")
BRAND_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:[A-Za-z0-9-]+\.)*(?:yue\.to|yuetong\.[A-Za-z0-9.-]+|yuetoto\.[A-Za-z0-9.-]+)",
    re.I,
)
PORT_TEXT_RE = re.compile(
    r"(?:(?:\d{1,3}\.){3}\d{1,3}|localhost|postgres):(\d{2,5})(?=/|:|$|\?|\s)"
    r"|:(\d{2,5})/"
)
SHELL_ASSIGN = re.compile(
    r"(?:^|[^\w])([A-Za-z_][A-Za-z0-9_]*)=\"?(-?[0-9]+(?:\.[0-9]+)?)\"?(?:\s|$)"
)
SHELL_SLEEP = re.compile(r"(?:^|[\s;|&])sleep\s+([0-9]+(?:\.[0-9]+)?)\b")
SHELL_CONNECT = re.compile(r"--connect-timeout\s+([0-9]+(?:\.[0-9]+)?)\b")
SKIP_NUMBERS = {0, 1, -1}


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _number(node: ast.expr, *, include_unit_values: bool = False) -> int | float | None:
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        if node.value in SKIP_NUMBERS and not include_unit_values:
            return None
        return node.value
    return None


def _host_path(text: str) -> bool:
    for prefix in HOST_PREFIXES:
        start = 0
        while True:
            found = text.find(prefix, start)
            if found < 0:
                break
            if found == 0 or not (text[found - 1].isalnum() or text[found - 1] in "._-"):
                return True
            start = found + len(prefix)
    return False


class _Scanner(ast.NodeVisitor):
    def __init__(self) -> None:
        self.hits = {name: 0 for name in CLASSES}
        self.notes: list[str] = []

    def _add(self, kind: str, line: int, detail: object) -> None:
        self.hits[kind] += 1
        self.notes.append(f"L{line} {kind} {detail!r}"[:180])

    def _tunable(self, node: ast.expr, line: int, detail: str) -> None:
        # Even a one-second timeout sets an operational deadline.
        if _number(node, include_unit_values=(detail == "timeout")) is not None:
            self._add("tunable", line, detail)

    def _port_number(self, node: ast.expr, line: int, detail: str) -> None:
        if _number(node) is not None:
            self._add("port", line, detail)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            if _host_path(node.value):
                self._add("host-path", node.lineno, node.value[:80])
            if URL_RE.search(node.value) or BRAND_RE.search(node.value):
                self._add("domain", node.lineno, node.value[:80])
            if PORT_TEXT_RE.search(node.value):
                self._add("port", node.lineno, node.value[:80])
        self.generic_visit(node)

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg and TUNABLE_NAME.search(node.arg):
            self._tunable(node.value, node.lineno, node.arg)
        if node.arg and PORT_NAME.search(node.arg):
            self._port_number(node.value, node.lineno, node.arg)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if TUNABLE_NAME.search(name):
                self._tunable(node.value, node.lineno, name)
            if PORT_NAME.search(name):
                self._port_number(node.value, node.lineno, name)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and node.value is not None:
            name = node.target.id
            if TUNABLE_NAME.search(name):
                self._tunable(node.value, node.lineno, name)
            if PORT_NAME.search(name):
                self._port_number(node.value, node.lineno, name)
        self.generic_visit(node)

    def _defaults(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        positional = node.args.posonlyargs + node.args.args
        for arg, default in zip(positional[-len(node.args.defaults):], node.args.defaults):
            if TUNABLE_NAME.search(arg.arg):
                self._tunable(default, default.lineno, arg.arg)
            if PORT_NAME.search(arg.arg):
                self._port_number(default, default.lineno, arg.arg)
        for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
            if default is None:
                continue
            if TUNABLE_NAME.search(arg.arg):
                self._tunable(default, default.lineno, arg.arg)
            if PORT_NAME.search(arg.arg):
                self._port_number(default, default.lineno, arg.arg)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._defaults(node)
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._defaults(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _call_name(node.func) == "sleep":
            for arg in node.args:
                self._tunable(arg, getattr(arg, "lineno", node.lineno), "sleep")
        self.generic_visit(node)


def _shell_hits(path: Path) -> tuple[dict[str, int], list[str]]:
    hits = {name: 0 for name in CLASSES}
    notes: list[str] = []

    def add(kind: str, line: int, detail: object) -> None:
        hits[kind] += 1
        notes.append(f"L{line} {kind} {detail!r}"[:180])

    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _host_path(line):
            add("host-path", line_number, stripped[:80])
        if URL_RE.search(line) or BRAND_RE.search(line):
            add("domain", line_number, stripped[:80])
        if PORT_TEXT_RE.search(line):
            add("port", line_number, stripped[:80])
        sleep = SHELL_SLEEP.search(line)
        if sleep is not None and float(sleep.group(1)) not in SKIP_NUMBERS:
            add("tunable", line_number, f"sleep {sleep.group(1)}")
        connect = SHELL_CONNECT.search(line)
        if connect is not None and float(connect.group(1)) not in SKIP_NUMBERS:
            add("tunable", line_number, f"connect-timeout {connect.group(1)}")
        for match in SHELL_ASSIGN.finditer(line):
            raw = float(match.group(2)) if "." in match.group(2) else int(match.group(2))
            if raw in SKIP_NUMBERS or not SHELL_NAME.search(match.group(1)):
                continue
            add("tunable", line_number, f"{match.group(1)}={match.group(2)}")
    return hits, notes


def scan() -> dict[str, dict[str, int]]:
    found: dict[str, dict[str, int]] = {}
    notes: list[str] = []
    for path in sorted((ROOT / "scripts").glob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        if relative in SKIPPED:
            continue
        scanner = _Scanner()
        scanner.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        positive = {kind: count for kind, count in scanner.hits.items() if count}
        if positive:
            found[relative] = positive
            notes.extend(f"{relative} {note}" for note in scanner.notes)
    shell_paths = [ROOT / "release.sh", *sorted((ROOT / "scripts").glob("*.sh"))]
    for path in shell_paths:
        relative = path.relative_to(ROOT).as_posix()
        hits, shell_notes = _shell_hits(path)
        positive = {kind: count for kind, count in hits.items() if count}
        if positive:
            found[relative] = positive
            notes.extend(f"{relative} {note}" for note in shell_notes)
    scan.notes = notes  # type: ignore[attr-defined]
    return found


def _positive(files: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    cleaned: dict[str, dict[str, int]] = {}
    for path, counts in files.items():
        kept = {kind: int(counts.get(kind, 0)) for kind in CLASSES if int(counts.get(kind, 0))}
        if kept:
            cleaned[path] = kept
    return cleaned


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )


def _baseline_ceilings(repo_root: Path = ROOT) -> list[tuple[str, dict[str, dict[str, int]]]]:
    inside = _git(repo_root, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return []
    revs: list[tuple[str, str]] = []
    seen_shas: set[str] = set()
    for base_ref in ("origin/master", "master"):
        mb = _git(repo_root, "merge-base", "HEAD", base_ref)
        if mb.returncode == 0 and mb.stdout.strip():
            sha = mb.stdout.strip()
            seen_shas.add(sha)
            revs.append((f"merge-base({base_ref})", sha))
            break
    head = _git(repo_root, "rev-parse", "--verify", "HEAD")
    if head.returncode == 0 and head.stdout.strip() and head.stdout.strip() not in seen_shas:
        revs.append(("HEAD", head.stdout.strip()))
    ceilings: list[tuple[str, dict[str, dict[str, int]]]] = []
    for label, rev in revs:
        listed = _git(repo_root, "ls-tree", "--name-only", rev, "--", "policy/literal-classes.json")
        if listed.returncode != 0:
            raise AssertionError(f"cannot inspect {label} policy/literal-classes.json")
        if not listed.stdout.strip():
            continue
        shown = _git(repo_root, "show", f"{rev}:policy/literal-classes.json")
        if shown.returncode != 0:
            raise AssertionError(f"cannot read {label} policy/literal-classes.json")
        payload = json.loads(shown.stdout)
        ceilings.append((label, _positive(payload.get("files", {}))))
    return ceilings


def _baseline_rises(repo_root: Path = ROOT) -> list[str]:
    ceilings = _baseline_ceilings(repo_root)
    payload = json.loads((repo_root / "policy" / "literal-classes.json").read_text(encoding="utf-8"))
    current = _positive(payload["files"])
    rises: list[str] = []
    for label, previous in ceilings:
        for path in sorted(set(previous) | set(current)):
            for kind in CLASSES:
                before = previous.get(path, {}).get(kind, 0)
                after = current.get(path, {}).get(kind, 0)
                if after > before:
                    rises.append(f"{label}: {path} {kind} rose from {before} to {after}")
    return rises


class LiteralClassRatchetTest(unittest.TestCase):
    def test_one_second_timeout_is_a_tunable(self) -> None:
        scanner = _Scanner()
        scanner.visit(ast.parse("proc.wait(timeout=1)\nproc.wait(timeout=grace)"))
        self.assertEqual(scanner.hits["tunable"], 1)

    def test_current_counts_match_baseline(self) -> None:
        current = scan()
        payload = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(list(payload["classes"]), list(CLASSES))
        self.assertEqual(payload["area"], "scripts")
        baseline = _positive(payload["files"])
        rises = []
        for path in sorted(set(current) | set(baseline)):
            for kind in CLASSES:
                actual = current.get(path, {}).get(kind, 0)
                allowed = baseline.get(path, {}).get(kind, 0)
                if actual > allowed:
                    rises.append(f"{path} {kind} {allowed} -> {actual}")
        if rises:
            self.fail(
                "literal counts rose\n"
                + "\n".join(rises)
                + "\ncurrent "
                + json.dumps(current, sort_keys=True)
                + "\nbaseline "
                + json.dumps(baseline, sort_keys=True)
                + "\n"
                + "\n".join(getattr(scan, "notes", []))
            )

    def test_baseline_counts_only_go_down(self) -> None:
        rises = _baseline_rises(ROOT)
        self.assertEqual(rises, [], "\n".join(rises))

    def test_committed_baseline_rise_against_origin_master_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            (repo / "policy").mkdir()
            baseline = repo / "policy" / "literal-classes.json"
            git_id = (
                "-c", "user.name=Test",
                "-c", "user.email=test@example.invalid",
                "-c", "commit.gpgsign=false",
                "-c", "core.hooksPath=/dev/null",
            )
            self.assertEqual(_git(repo, "init", "-q", "-b", "master").returncode, 0)
            baseline.write_text(
                json.dumps({"schema": 1, "area": "scripts", "classes": list(CLASSES),
                            "files": {"scripts/example.py": {"domain": 2}}}),
                encoding="utf-8",
            )
            self.assertEqual(_git(repo, "add", "policy/literal-classes.json").returncode, 0)
            self.assertEqual(_git(repo, *git_id, "commit", "-q", "-m", "base").returncode, 0)
            self.assertEqual(_git(repo, "update-ref", "refs/remotes/origin/master", "HEAD").returncode, 0)
            self.assertEqual(_git(repo, "checkout", "-q", "-b", "lane/raise").returncode, 0)
            # Commit a raised ceiling so working tree == HEAD > origin/master.
            baseline.write_text(
                json.dumps({"schema": 1, "area": "scripts", "classes": list(CLASSES),
                            "files": {"scripts/example.py": {"domain": 3}}}),
                encoding="utf-8",
            )
            self.assertEqual(_git(repo, "add", "policy/literal-classes.json").returncode, 0)
            self.assertEqual(_git(repo, *git_id, "commit", "-q", "-m", "raise ceiling").returncode, 0)
            rises = _baseline_rises(repo)
            self.assertTrue(
                any("merge-base(origin/master): scripts/example.py domain rose from 2 to 3" in r for r in rises),
                rises,
            )
            # Committing a decrease passes cleanly.
            baseline.write_text(
                json.dumps({"schema": 1, "area": "scripts", "classes": list(CLASSES),
                            "files": {"scripts/example.py": {"domain": 1}}}),
                encoding="utf-8",
            )
            self.assertEqual(_git(repo, "add", "policy/literal-classes.json").returncode, 0)
            self.assertEqual(_git(repo, *git_id, "commit", "-q", "-m", "lower ceiling").returncode, 0)
            self.assertEqual(_baseline_rises(repo), [])

    def test_rendered_endpoints_match_the_previous_bytes(self) -> None:
        constants = _load(CONSTANTS_PATH, "ci_constants_rendered")
        self.assertEqual(
            constants.YUELINK_PRIVATE_REPOSITORY,
            "https://github.com/onesyue/yuelink.git",
        )
        self.assertEqual(
            f"fetch {constants.YUELINK_PRIVATE_REPOSITORY}",
            "fetch https://github.com/onesyue/yuelink.git",
        )
        self.assertEqual(
            f"--cert-oidc-issuer {constants.ACTIONS_OIDC_ISSUER}",
            "--cert-oidc-issuer https://token.actions.githubusercontent.com",
        )
        self.assertEqual(
            f"--predicate-type {constants.SLSA_PROVENANCE_PREDICATE}",
            "--predicate-type https://slsa.dev/provenance/v1",
        )
        self.assertEqual(
            f"{constants.CLOUDFLARE_API_ORIGIN}/client/v4/accounts/example/r2/buckets/example/lock",
            "https://api.cloudflare.com/client/v4/accounts/example/r2/buckets/example/lock",
        )
        self.assertEqual(
            f"http.lowSpeedLimit={constants.SOURCE_FETCH_LOW_SPEED_BYTES_PER_SECOND}",
            "http.lowSpeedLimit=1000",
        )
        self.assertEqual(
            f"http.lowSpeedTime={constants.SOURCE_FETCH_LOW_SPEED_SECONDS}",
            "http.lowSpeedTime=60",
        )
        self.assertEqual(constants.PUBLIC_TAG_VERIFY_ATTEMPTS, 12)
        self.assertEqual(str(constants.PUBLIC_TAG_VERIFY_INTERVAL_SECONDS), "5")
        self.assertEqual(
            f"--kill-after={constants.COVERAGE_GROUP_KILL_AFTER_SECONDS}s "
            f"{constants.COVERAGE_GROUP_DEADLINE_SECONDS}",
            "--kill-after=30s 300",
        )

    def test_sparse_checkout_scripts_keep_their_own_literals(self) -> None:
        """These two jobs check out one script and no constants module."""
        checker = _load(
            ROOT / "scripts" / "check-mihomo-upgrade-compat.py",
            "mihomo_literals",
        )
        self.assertEqual(
            checker.UPSTREAM_URL, "https://github.com/MetaCubeX/mihomo.git"
        )
        self.assertEqual(checker.FORK_URL, "https://github.com/onesyue/mihomo.git")
        self.assertEqual(checker.FETCH_TIMEOUT_SECONDS, "120")
        self.assertEqual(
            checker.GIT_FETCH_HTTP_ARGS,
            (
                "-c",
                "http.connectTimeout=15",
                "-c",
                "http.lowSpeedLimit=1024",
                "-c",
                "http.lowSpeedTime=20",
            ),
        )
        mirror = _load(
            ROOT / "scripts" / "select-ubuntu-https-mirror.py",
            "ubuntu_mirror_literals",
        )
        self.assertEqual(mirror.MIRROR_LIST_PATH, Path("/etc/apt/apt-mirrors.txt"))
        self.assertEqual(mirror.PROBE_TIMEOUT_SECONDS, "8")

    def test_ci_check_env_override_reads_the_named_defaults(self) -> None:
        module = _load(ROOT / "scripts" / "ci_check.py", "ci_check_literals")
        saved = {name: os.environ.get(name) for name in ("CI_CHECK_ATTEMPTS", "CI_CHECK_INTERVAL")}
        try:
            os.environ.pop("CI_CHECK_ATTEMPTS", None)
            os.environ.pop("CI_CHECK_INTERVAL", None)
            self.assertEqual(module.attempt_budget(), (30, 20.0))
            os.environ["CI_CHECK_ATTEMPTS"] = "4"
            os.environ["CI_CHECK_INTERVAL"] = "3"
            self.assertEqual(module.attempt_budget(), (4, 3.0))
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_coverage_worker_cap_reads_the_named_default(self) -> None:
        module = _load(ROOT / "scripts" / "flutter_coverage" / "runner.py", "coverage_literals")
        snapshot = {
            "effective_cpus": 8,
            "available_memory_bytes": 64 * 1024 ** 3,
            "capacity_status": "VISIBLE_BOUNDS",
        }
        saved = os.environ.get("YUELINK_COVERAGE_MAX_WORKERS")
        try:
            os.environ.pop("YUELINK_COVERAGE_MAX_WORKERS", None)
            self.assertEqual(module.WORKERS, 4)
            self.assertEqual(module.worker_count(snapshot), 4)
            os.environ["YUELINK_COVERAGE_MAX_WORKERS"] = "2"
            self.assertEqual(module.worker_count(snapshot), 2)
        finally:
            if saved is None:
                os.environ.pop("YUELINK_COVERAGE_MAX_WORKERS", None)
            else:
                os.environ["YUELINK_COVERAGE_MAX_WORKERS"] = saved


    def test_call_sites_import_the_moved_literals(self) -> None:
        constants = _load(CONSTANTS_PATH, "moved_literal_constants")
        manifest_source = (ROOT / "scripts" / "verify-update-manifest.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("timedelta(days=45)", manifest_source)
        self.assertNotIn("timedelta(hours=6)", manifest_source)
        self.assertIn(
            'timedelta(seconds=_LIMITS["MAX_MANIFEST_LIFETIME_SECONDS"])',
            manifest_source,
        )
        self.assertIn(
            'timedelta(seconds=_LIMITS["MAX_PUBLISH_CLOCK_SKEW_SECONDS"])',
            manifest_source,
        )
        manifest = _load(
            ROOT / "scripts" / "verify-update-manifest.py", "moved_manifest"
        )
        self.assertEqual(
            manifest.MAX_MANIFEST_LIFETIME.total_seconds(),
            constants.MAX_MANIFEST_LIFETIME_SECONDS,
        )
        self.assertEqual(
            manifest.MAX_PUBLISH_CLOCK_SKEW.total_seconds(),
            constants.MAX_PUBLISH_CLOCK_SKEW_SECONDS,
        )

        pin_source = (ROOT / "scripts" / "reconcile-yuelink-pin.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("1024 * 1024", pin_source)
        self.assertNotIn("timedelta(hours=6)", pin_source)
        self.assertIn('MAX_BYTES = _LIMITS["MAX_UPDATE_MANIFEST_BYTES"]', pin_source)
        self.assertIn(
            'timedelta(seconds=_LIMITS["MAX_PUBLISH_CLOCK_SKEW_SECONDS"])',
            pin_source,
        )
        pin = _load(ROOT / "scripts" / "reconcile-yuelink-pin.py", "moved_pin")
        self.assertEqual(pin.MAX_BYTES, constants.MAX_UPDATE_MANIFEST_BYTES)
        self.assertEqual(
            pin._PUBLISH_CLOCK_SKEW.total_seconds(),
            constants.MAX_PUBLISH_CLOCK_SKEW_SECONDS,
        )

        drift_source = (ROOT / "scripts" / "release_drift.py").read_text(encoding="utf-8")
        self.assertNotIn("24 * 60 * 60", drift_source)
        self.assertIn('_LIMITS["UNTAGGED_SHIPPED_SOURCE_SECONDS"]', drift_source)

        shell = (ROOT / "scripts" / "create-r2-lock-attestation.sh").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("fetch_with_budget 30 3 10", shell)
        self.assertNotIn("--max-filesize 262144", shell)
        self.assertIn("fetch_with_budget 60 4 15", shell)
        for name in (
            "R2_LOCK_FETCH_BUDGET_SECONDS",
            "R2_LOCK_FETCH_ATTEMPTS",
            "R2_LOCK_FETCH_ATTEMPT_CAP_SECONDS",
            "R2_PROOF_MAX_RESPONSE_BYTES",
        ):
            self.assertIn(f'constants.py" {name}', shell)
            self.assertIn(f'"${name}"', shell)
            self.assertEqual(
                int(getattr(constants, name)),
                {
                    "R2_LOCK_FETCH_BUDGET_SECONDS": 30,
                    "R2_LOCK_FETCH_ATTEMPTS": 3,
                    "R2_LOCK_FETCH_ATTEMPT_CAP_SECONDS": 10,
                    "R2_PROOF_MAX_RESPONSE_BYTES": 262144,
                }[name],
            )
if __name__ == "__main__":
    current = scan()
    print(json.dumps(current, indent=2, sort_keys=True))
    print("\n".join(getattr(scan, "notes", [])))
