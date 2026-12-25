"""Simulate the workflow tools checkout layout, not just YAML string presence."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))
from test_mihomo_upgrade_compat import build_fork, populated_source

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/source-attestation.yml"
POLICY = ROOT / ".github/workflows/policy-ci.yml"
COMMAND = (
    "python3 .mihomo-upgrade-compat-tools/scripts/"
    "check-mihomo-upgrade-compat.py --source-root ."
)
TOOLS_REPOSITORY = "repository: onesyue/yuelink-ci"
TOOLS_REF = "ref: ${{ github.sha }}"
SCRIPT_RELATIVE = "scripts/check-mihomo-upgrade-compat.py"
FLOOR_RELATIVE = "tests/fixtures/mihomo-upgrade-compat/reviewed-patch-floor.json"
REQUIRED_TOOLS_PATHS = (SCRIPT_RELATIVE, FLOOR_RELATIVE)


def tools_checkout_step(workflow_text: str) -> str:
    parts = workflow_text.split("Checkout mihomo upgrade-compat tools")
    if len(parts) != 2:
        raise AssertionError(
            f"expected exactly one upgrade-compat tools checkout, found {len(parts) - 1}"
        )
    return parts[1].split("\n      - name:", 1)[0]


def sparse_checkout_paths(step: str) -> tuple[str, ...]:
    """Return the exact file whitelist from a tools checkout step."""
    lines = step.splitlines()
    paths: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith("sparse-checkout:"):
            rest = stripped.split(":", 1)[1].strip()
            step_indent = len(line) - len(line.lstrip(" "))
            if rest in {"|", ">", "|-", ">-", "|+", ">+"}:
                index += 1
                while index < len(lines):
                    raw = lines[index]
                    if raw.strip() == "":
                        index += 1
                        continue
                    indent = len(raw) - len(raw.lstrip(" "))
                    if indent <= step_indent:
                        break
                    paths.append(raw.strip())
                    index += 1
                continue
            if rest:
                paths.append(rest)
        index += 1
    if not paths:
        raise AssertionError("tools checkout has no sparse-checkout whitelist")
    return tuple(paths)


def assert_minimal_tools_checkout(test: unittest.TestCase, step: str) -> tuple[str, ...]:
    test.assertIn("persist-credentials: false", step)
    test.assertNotIn("ssh-key:", step)
    test.assertNotIn("token:", step)
    test.assertNotIn("secrets.", step)
    test.assertIn(TOOLS_REPOSITORY, step)
    test.assertIn(TOOLS_REF, step)
    test.assertIn("sparse-checkout-cone-mode: false", step)
    paths = sparse_checkout_paths(step)
    test.assertEqual(set(paths), set(REQUIRED_TOOLS_PATHS), paths)
    test.assertEqual(len(paths), len(set(paths)))
    return paths


def materialize_tools_checkout(dest: Path, paths: tuple[str, ...], *, source: Path = ROOT) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for relative in paths:
        candidate = Path(relative)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise AssertionError(f"refusing unsafe sparse-checkout path {relative}")
        src = source / relative
        if not src.is_file():
            raise AssertionError(f"reviewed tools commit is missing {relative}")
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)


def offline_checker_command() -> list[str]:
    """Exercise the chain after source history is present, without changing donor refs."""
    return ["python3", *COMMAND.split()[1:]]


def listed_tools_files(tools: Path) -> list[str]:
    return sorted(
        path.relative_to(tools).as_posix()
        for path in tools.rglob("*")
        if path.is_file()
    )


def discover_yuelink() -> Path | None:
    candidates = []
    override = os.environ.get("YUELINK_SOURCE")
    if override:
        candidates.append(Path(override))
    if os.environ.get("YUETO_ROOT"):
        candidates.append(Path(os.environ["YUETO_ROOT"]) / "yuelink")
    candidates.append(Path.home() / "Projects/yueto/yuelink")
    seen: set[Path] = set()
    for path in candidates:
        path = path.resolve()
        if path in seen:
            continue
        seen.add(path)
        if (path / "docs/governance/mihomo-fork-ledger.json").is_file() and (
            path / "core/mihomo"
        ).exists() and donor_can_run_offline_checker(path):
            return path
    return None


def donor_can_run_offline_checker(path: Path) -> bool:
    """A donor must be able to answer the offline checker, or the test is not about it.

    A stale local checkout (a ledger from before assessed_meta_head existed, or a
    mihomo clone without the upstream stable tag the fork does not publish) used to
    surface as a false red "missing upstream.assessed_meta_head" / "tag not present".
    Such a donor is skipped; point YUELINK_SOURCE at a current checkout to run it.
    The CI runners fetch the tag themselves (--fetch-ci-history) and do not use this.
    """
    spec = importlib.util.spec_from_file_location(
        "mihomo_upgrade_compat_checker", ROOT / SCRIPT_RELATIVE
    )
    assert spec and spec.loader
    checker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(checker)
    try:
        ledger = checker.load_ledger(path / "docs/governance/mihomo-fork-ledger.json")
        floor = checker.load_floor(ROOT / FLOOR_RELATIVE)
        upstream = ledger["upstream"]
        if any(key not in upstream for key in checker.REQUIRED_UPSTREAM):
            return False
        donor_pin = ledger["fork"]["pinned_head"]
        floor_pin = floor.get("pinned_head")
        tag = f"refs/tags/{upstream['stable_tag']}^{{commit}}"
    except (checker.CompatError, KeyError, TypeError):
        return False
    probe = subprocess.run(
        ["git", "-C", str(path / "core/mihomo"), "rev-parse", "--verify", "--quiet", tag],
        capture_output=True, text=True, check=False,
    )
    if probe.returncode != 0:
        return False
    if isinstance(floor_pin, str) and donor_pin != floor_pin:
        behind_floor = subprocess.run(
            [
                "git",
                "-C",
                str(path / "core/mihomo"),
                "merge-base",
                "--is-ancestor",
                donor_pin,
                floor_pin,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if behind_floor.returncode == 0:
            return False
    return True


def attach_mihomo_history(workspace: Path, donor: Path) -> None:
    destination = workspace / "core/mihomo"
    source = donor / "core/mihomo"
    if destination.exists() and destination.is_dir() and not any(destination.iterdir()):
        destination.rmdir()
    if destination.exists() or destination.is_symlink():
        raise AssertionError(f"cannot attach mihomo history over {destination}")
    destination.symlink_to(source.resolve(), target_is_directory=True)


def add_yuelink_workspace(workspace: Path, donor: Path) -> None:
    result = subprocess.run(
        [
            "git",
            "-C",
            str(donor),
            "worktree",
            "add",
            "--detach",
            str(workspace),
            "HEAD",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stdout + result.stderr)
    attach_mihomo_history(workspace, donor)


def remove_yuelink_workspace(workspace: Path, donor: Path) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(donor),
            "worktree",
            "remove",
            "--force",
            str(workspace),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


def plant_untrusted_source_floor(workspace: Path) -> None:
    planted = workspace / FLOOR_RELATIVE
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_text(
        json.dumps(
            {
                "schema": 1,
                "patch_ids": ["0" * 40],
                "notes": "untrusted source-root floor",
            }
        ),
        encoding="utf-8",
    )


class ToolsCheckoutWhitelistTests(unittest.TestCase):
    def test_attestation_moves_only_the_untracked_builder_checkout(self) -> None:
        workflow = WORKFLOW.read_text()
        move = "      - name: Move verified builder tools out of the source worktree\n"
        before, after = workflow.split(move)
        self.assertIn("Verify mihomo fork ledger upgrade compatibility", before)
        self.assertIn("Release metadata guard", after)
        step = after.split("\n      - name:", 1)[0]
        command = ["bash", "-c", textwrap.dedent(step.split("        run: |\n", 1)[1])]

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "source"
            subprocess.run(["git", "init", "-q", str(source)], check=True)
            tools = source / ".mihomo-upgrade-compat-tools"
            subprocess.run(["git", "init", "-q", str(tools)], check=True)
            (tools / "reviewed.py").write_text("# checked builder input\n")
            self.assertEqual(
                subprocess.check_output(["git", "status", "--porcelain"], cwd=source, text=True),
                "?? .mihomo-upgrade-compat-tools/\n",
            )
            (source / "tracked.txt").write_text("original\n")
            subprocess.run(["git", "add", "tracked.txt"], cwd=source, check=True)
            (source / "tracked.txt").write_text("unexpected change\n")
            (source / "unexpected.txt").touch()
            runner_temp = root / "runner temp"
            runner_temp.mkdir()
            env = {**os.environ, "RUNNER_TEMP": str(runner_temp)}
            subprocess.run(command, cwd=source, env=env, check=True)
            status = subprocess.check_output(["git", "status", "--porcelain"], cwd=source, text=True)
            self.assertEqual(status.splitlines(), ["AM tracked.txt", "?? unexpected.txt"])
            self.assertEqual(len(list(runner_temp.rglob("reviewed.py"))), 1)

            tools.mkdir()
            (tools / "source-owned").touch()
            subprocess.run(["git", "add", ".mihomo-upgrade-compat-tools"], cwd=source, check=True)
            self.assertNotEqual(subprocess.run(command, cwd=source, env=env).returncode, 0)
            self.assertTrue((tools / "source-owned").is_file())

    def test_attestation_and_policy_share_the_reviewed_script_and_floor(self) -> None:
        attestation_paths = assert_minimal_tools_checkout(
            self, tools_checkout_step(WORKFLOW.read_text(encoding="utf-8"))
        )
        policy_paths = assert_minimal_tools_checkout(
            self, tools_checkout_step(POLICY.read_text(encoding="utf-8"))
        )
        self.assertEqual(attestation_paths, policy_paths)
        self.assertEqual(set(attestation_paths), set(REQUIRED_TOOLS_PATHS))

    def test_tools_come_from_workflow_sha_not_the_source_under_test(self) -> None:
        attestation = WORKFLOW.read_text(encoding="utf-8")
        tools = tools_checkout_step(attestation)
        assert_minimal_tools_checkout(self, tools)
        live = [
            line.strip()
            for line in tools.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn(TOOLS_REF, live)
        self.assertFalse(any("inputs.source_sha" in line for line in live))
        header = attestation.split("\non:\n", 1)[1].split("\njobs:", 1)[0]
        self.assertIn("workflow_dispatch:", header)
        self.assertNotIn("pull_request:", header)
        self.assertNotIn("push:", header)
        policy = POLICY.read_text(encoding="utf-8")
        job = policy.split("source_version:", 1)[1]
        self.assertIn(
            "if: github.event_name == 'workflow_dispatch' && inputs.yuelink_sha != ''",
            job.split("steps:", 1)[0],
        )
        policy_tools = tools_checkout_step(job)
        assert_minimal_tools_checkout(self, policy_tools)
        policy_live = [
            line.strip()
            for line in policy_tools.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertIn(TOOLS_REF, policy_live)
        self.assertFalse(any("inputs.yuelink_sha" in line for line in policy_live))
        source_checkout = job.split("Checkout requested YueLink commit and release tags", 1)[1].split(
            "\n      - name:", 1
        )[0]
        self.assertIn("repository: onesyue/yuelink", source_checkout)
        self.assertIn("ref: ${{ inputs.yuelink_sha }}", source_checkout)


class ToolsCheckoutLayoutSimulationTests(unittest.TestCase):
    def test_script_only_layout_fail_closes_and_ignores_a_source_floor(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = populated_source(root, build_fork(root))
            plant_untrusted_source_floor(workspace)
            tools = workspace / ".mihomo-upgrade-compat-tools"
            materialize_tools_checkout(tools, (SCRIPT_RELATIVE,))
            self.assertEqual(listed_tools_files(tools), [SCRIPT_RELATIVE])
            result = subprocess.run(
                offline_checker_command(),
                cwd=workspace,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("reviewed patch floor is unreadable", result.stderr)
            self.assertNotIn("PASS:", result.stdout)

    def test_extracted_official_floor_is_applied_and_cannot_be_replaced_by_source(self) -> None:
        paths = assert_minimal_tools_checkout(
            self, tools_checkout_step(WORKFLOW.read_text(encoding="utf-8"))
        )
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = populated_source(root, build_fork(root))
            plant_untrusted_source_floor(workspace)
            tools = workspace / ".mihomo-upgrade-compat-tools"
            materialize_tools_checkout(tools, paths)
            self.assertEqual(set(listed_tools_files(tools)), set(paths))
            result = subprocess.run(
                offline_checker_command(),
                cwd=workspace,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("reviewed floor patch-id", result.stderr)
            self.assertNotIn("reviewed patch floor is unreadable", result.stderr)
            self.assertNotIn("PASS:", result.stdout)

    def test_extracted_workflow_layout_runs_the_reviewed_floor_on_live_yuelink(self) -> None:
        donor = discover_yuelink()
        if donor is None:
            self.skipTest(
                "no local YueLink checkout with ledger and mihomo history; "
                "policy-ci runners do not ship one"
            )
        paths = assert_minimal_tools_checkout(
            self, tools_checkout_step(WORKFLOW.read_text(encoding="utf-8"))
        )
        with tempfile.TemporaryDirectory() as raw:
            workspace = Path(raw) / "workspace"
            add_yuelink_workspace(workspace, donor)
            try:
                tools = workspace / ".mihomo-upgrade-compat-tools"
                materialize_tools_checkout(tools, paths)
                self.assertEqual(set(listed_tools_files(tools)), set(paths))
                result = subprocess.run(
                    offline_checker_command(),
                    cwd=workspace,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(
                    "PASS: mihomo ledger is internally consistent and patch-preserving",
                    result.stdout,
                )
            finally:
                remove_yuelink_workspace(workspace, donor)

    def test_reviewed_floor_enforces_thunderclap_patch_on_local_mihomo_history(self) -> None:
        default_donor = (
            Path(os.environ["YUETO_ROOT"]) / "yuelink"
            if os.environ.get("YUETO_ROOT")
            else Path.home() / "Projects/yueto/yuelink"
        )
        donor = Path(os.environ.get("YUELINK_SOURCE") or default_donor).resolve()
        mihomo = donor / "core/mihomo"
        ledger_file = donor / "docs/governance/mihomo-fork-ledger.json"
        floor = json.loads((ROOT / FLOOR_RELATIVE).read_text(encoding="utf-8"))
        floor_pin = floor["pinned_head"]
        base_sha = floor["base"]
        stable_tag = floor["stable_tag"]
        if not (ledger_file.is_file() and mihomo.exists()):
            self.skipTest("no local YueLink checkout with core/mihomo history")
        for ref in (f"refs/tags/{stable_tag}^{{commit}}", f"{floor_pin}^{{commit}}", f"{floor_pin}~1^{{commit}}"):
            probe = subprocess.run(
                ["git", "-C", str(mihomo), "rev-parse", "--verify", "--quiet", ref],
                capture_output=True, text=True, check=False,
            )
            if probe.returncode != 0:
                self.skipTest(f"local core/mihomo lacks {ref}")
        prev_pin = subprocess.check_output(
            ["git", "-C", str(mihomo), "rev-parse", f"{floor_pin}~1"],
            text=True,
        ).strip()
        paths = assert_minimal_tools_checkout(
            self, tools_checkout_step(WORKFLOW.read_text(encoding="utf-8"))
        )
        with tempfile.TemporaryDirectory() as raw:
            workspace = Path(raw) / "workspace"
            add_yuelink_workspace(workspace, donor)
            try:
                tools = workspace / ".mihomo-upgrade-compat-tools"
                materialize_tools_checkout(tools, paths)
                ws_ledger_path = workspace / "docs/governance/mihomo-fork-ledger.json"
                ledger = json.loads(ws_ledger_path.read_text(encoding="utf-8"))
                if ledger["upstream"]["base"] != base_sha:
                    self.skipTest("local YueLink ledger is on a different upstream rebase base")
                rev_prev = subprocess.check_output(
                    ["git", "-C", str(mihomo), "rev-list", "--reverse", f"{base_sha}..{prev_pin}"],
                    text=True,
                ).split()
                if set(rev_prev).issubset(set(ledger["commit_order"])):
                    # Verify pre-advance pin fails closed (1 missing patch-id).
                    stale_ledger = json.loads(json.dumps(ledger))
                    stale_ledger["fork"]["pinned_head"] = prev_pin
                    stale_ledger["fork"]["ahead_by"] = len(rev_prev)
                    stale_ledger["commit_order"] = rev_prev
                    keep = set(rev_prev)
                    for bucket in ("runtime_commits", "assurance_commits", "backport_commits"):
                        stale_ledger[bucket] = [c for c in stale_ledger[bucket] if c["sha"] in keep]
                    ws_ledger_path.write_text(json.dumps(stale_ledger), encoding="utf-8")
                    subprocess.run(
                        ["git", "-C", str(workspace), "update-index", "--cacheinfo", f"160000,{prev_pin},core/mihomo"],
                        check=True,
                    )
                    stale_res = subprocess.run(
                        offline_checker_command(),
                        cwd=workspace,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(stale_res.returncode, 1, stale_res.stdout + stale_res.stderr)
                    self.assertIn("1 reviewed floor patch-id(s) missing", stale_res.stderr)

                    # Verify advancing ledger + gitlink to floor_pin passes.
                    rev_cur = [*rev_prev, floor_pin]
                    cur_ledger = json.loads(json.dumps(stale_ledger))
                    cur_ledger["fork"]["pinned_head"] = floor_pin
                    cur_ledger["fork"]["ahead_by"] = len(rev_cur)
                    cur_ledger["commit_order"] = rev_cur
                    cur_ledger["runtime_commits"].append(
                        {"sha": floor_pin, "intent": "Reviewed floor commit admission check"}
                    )
                    ws_ledger_path.write_text(json.dumps(cur_ledger), encoding="utf-8")
                    subprocess.run(
                        ["git", "-C", str(workspace), "update-index", "--cacheinfo", f"160000,{floor_pin},core/mihomo"],
                        check=True,
                    )
                    cur_res = subprocess.run(
                        offline_checker_command(),
                        cwd=workspace,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(cur_res.returncode, 0, cur_res.stdout + cur_res.stderr)
                    self.assertIn(
                        "PASS: mihomo ledger is internally consistent and patch-preserving",
                        cur_res.stdout,
                    )
            finally:
                remove_yuelink_workspace(workspace, donor)


if __name__ == "__main__":
    unittest.main()
