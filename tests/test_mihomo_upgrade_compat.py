"""Offline mihomo upgrade-compat gates for release admission."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/check-mihomo-upgrade-compat.py"
WORKFLOW = ROOT / ".github/workflows/source-attestation.yml"
POLICY = ROOT / ".github/workflows/policy-ci.yml"
SOURCE_CONTRACT = ROOT / "tests/test_source_attestation_contract.py"
DEFAULT_FLOOR = ROOT / "tests/fixtures/mihomo-upgrade-compat/reviewed-patch-floor.json"
COMMAND = (
    "python3 .mihomo-upgrade-compat-tools/scripts/"
    "check-mihomo-upgrade-compat.py --source-root . --fetch-ci-history"
)
TOOLS_CHECKOUT_PATH = "path: .mihomo-upgrade-compat-tools"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "compat-test",
    "GIT_AUTHOR_EMAIL": "compat-test@example.invalid",
    "GIT_COMMITTER_NAME": "compat-test",
    "GIT_COMMITTER_EMAIL": "compat-test@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
}


def load_checker():
    spec = importlib.util.spec_from_file_location("mihomo_upgrade_compat", SCRIPT)
    if spec is None or spec.loader is None:
        raise FileNotFoundError(f"missing checker: {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha(n: int) -> str:
    return f"{n:040x}"


def classified(sha_n: int, intent: str) -> dict[str, str]:
    return {"sha": sha(sha_n), "intent": intent}


def valid_ledger() -> dict:
    runtime = [
        classified(1, "Keep Hysteria2 close orderly"),
        classified(2, "Preserve VLESS Reality handshake"),
    ]
    assurance = [classified(3, "Offline inventory tooling")]
    backport = [
        {
            "sha": sha(4),
            "intent": "AnyTLS idle pool fix",
            "upstream_branch": "Meta",
            "included_in_stable": "v1.19.32",
            "not_in_stable": "v1.19.31",
            "upstream_commit": "5019cc09",
        }
    ]
    order = [item["sha"] for item in [*runtime, *assurance, *backport]]
    return {
        "schema": 1,
        "as_of": "2026-11-24",
        "upstream": {
            "repository": "https://github.com/MetaCubeX/mihomo.git",
            "channel": "Meta",
            "stable_tag": "v1.19.31",
            "base": sha(100),
            "latest_stable_tag": "v1.19.34",
            "assessment_date": "2026-11-11",
            "assessed_meta_head": sha(134),
            "assessment_compare_url": (
                "https://github.com/MetaCubeX/mihomo/compare/v1.19.31...v1.19.34"
            ),
            "separate_unadopted_prs": [],
            "adopted_prs": ["https://github.com/onesyue/mihomo/pull/5"],
        },
        "fork": {
            "repository": "https://github.com/onesyue/mihomo.git",
            "branch": "master",
            "pinned_head": order[-1],
            "ahead_by": len(order),
            "behind_by": 0,
        },
        "commit_order": order,
        "runtime_commits": runtime,
        "assurance_commits": assurance,
        "backport_commits": backport,
        "retired_backports": [],
        "changed_files": ["adapter/adapter.go", "tunnel/tunnel.go"],
    }


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def run_checker(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, SCRIPT, *args], capture_output=True, text=True, check=False, timeout=30,
        env={**os.environ, **GIT_ENV, "GIT_ALLOW_PROTOCOL": "file"},
    )


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args],
        check=check,
        text=True,
        capture_output=True,
        env=env,
    )


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "master")
    git(path, "config", "user.name", "compat-test")
    git(path, "config", "user.email", "compat-test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit_file(repo: Path, relative: str, content: str, message: str) -> str:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git(repo, "add", relative)
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def patch_id(repo: Path, sha: str) -> str:
    checker = load_checker()
    digest = checker.patch_id_for(repo, sha)
    if digest is None:
        raise AssertionError(f"expected a patch-id for {sha}")
    return digest


def ledger_from_fork(
    *,
    base: str,
    pin: str,
    order: list[str],
    intents: list[str],
    assessed: str,
) -> dict:
    runtime = [{"sha": order[i], "intent": intents[i]} for i in range(len(order))]
    return {
        "schema": 1,
        "as_of": "2026-11-24",
        "upstream": {
            "repository": "https://github.com/MetaCubeX/mihomo.git",
            "channel": "Meta",
            "stable_tag": "v1.19.31",
            "base": base,
            "latest_stable_tag": "v1.19.34",
            "assessment_date": "2026-11-11",
            "assessed_meta_head": assessed,
            "assessment_compare_url": (
                "https://github.com/MetaCubeX/mihomo/compare/v1.19.31...v1.19.34"
            ),
            "separate_unadopted_prs": [],
            "adopted_prs": ["https://github.com/onesyue/mihomo/pull/5"],
        },
        "fork": {
            "repository": "https://github.com/onesyue/mihomo.git",
            "branch": "master",
            "pinned_head": pin,
            "ahead_by": len(order),
            "behind_by": 0,
        },
        "commit_order": order,
        "runtime_commits": runtime,
        "assurance_commits": [],
        "backport_commits": [],
        "retired_backports": [],
        "changed_files": ["a.txt"],
    }


def build_fork(root: Path) -> dict:
    """Create a tiny fork still based on v1.19.31 while v1.19.34 exists beside it."""
    mihomo = init_repo(root / "mihomo")
    base = commit_file(mihomo, "README", "base\n", "base")
    git(mihomo, "tag", "v1.19.31")
    git(mihomo, "checkout", "-b", "assessed")
    assessed = commit_file(mihomo, "UPSTREAM", "v1.19.34\n", "upstream 1.19.34")
    git(mihomo, "tag", "v1.19.34")
    git(mihomo, "checkout", "master")
    patches = [
        ("keep-hy2.txt", "hy2 close\n", "Keep Hysteria2 close orderly"),
        ("keep-vless.txt", "vless reality\n", "Preserve VLESS Reality handshake"),
    ]
    records = []
    for name, content, message in patches:
        sha_ = commit_file(mihomo, name, content, message)
        records.append({"sha": sha_, "intent": message, "patch_id": patch_id(mihomo, sha_)})
    pin = records[-1]["sha"]
    order = [item["sha"] for item in records]
    ledger = ledger_from_fork(
        base=base,
        pin=pin,
        order=order,
        intents=[item["intent"] for item in records],
        assessed=assessed,
    )
    floor = {"schema": 1, "patch_ids": [item["patch_id"] for item in records]}
    return {
        "mihomo": mihomo,
        "base": base,
        "pin": pin,
        "assessed": assessed,
        "records": records,
        "ledger": ledger,
        "floor": floor,
    }


def populated_source(root: Path, fork: dict, ledger: dict | None = None) -> Path:
    parent = init_repo(root / "yuelink")
    write_json(parent / "docs/governance/mihomo-fork-ledger.json", ledger or fork["ledger"])
    checkout = parent / "core/mihomo"
    git(fork["mihomo"], "clone", "--no-hardlinks", str(fork["mihomo"]), str(checkout))
    git(checkout, "checkout", "--detach", fork["pin"] if ledger is None else ledger["fork"]["pinned_head"])
    git(
        parent,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{(ledger or fork['ledger'])['fork']['pinned_head']},core/mihomo",
    )
    return parent


class MihomoUpgradeCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.checker = load_checker()
        self.ledger = valid_ledger()
        self.temps: list[Path] = []

    def tearDown(self) -> None:
        for path in self.temps:
            shutil.rmtree(path, ignore_errors=True)

    def scratch(self) -> Path:
        path = Path(tempfile.mkdtemp(prefix="mihomo-compat-"))
        self.temps.append(path)
        return path

    def test_ahead_count_must_match_commit_order(self) -> None:
        self.ledger["fork"]["ahead_by"] = 99
        with self.assertRaisesRegex(self.checker.CompatError, "ahead_by"):
            self.checker.inspect(self.ledger)

    def test_behind_claim_is_rejected(self) -> None:
        self.ledger["fork"]["behind_by"] = 3
        with self.assertRaisesRegex(self.checker.CompatError, "behind"):
            self.checker.inspect(self.ledger)

    def test_commit_order_must_end_at_the_pin(self) -> None:
        self.ledger["commit_order"] = list(reversed(self.ledger["commit_order"]))
        with self.assertRaisesRegex(self.checker.CompatError, "pinned_head"):
            self.checker.inspect(self.ledger)

    def test_non_meta_channel_is_rejected(self) -> None:
        self.ledger["upstream"]["channel"] = "Alpha"
        with self.assertRaisesRegex(self.checker.CompatError, "Meta"):
            self.checker.inspect(self.ledger)

    def test_upstream_head_without_patch_train_is_rejected(self) -> None:
        head = self.ledger["upstream"]["assessed_meta_head"]
        self.ledger["fork"]["pinned_head"] = head
        self.ledger["fork"]["ahead_by"] = 0
        self.ledger["commit_order"] = []
        self.ledger["runtime_commits"] = []
        self.ledger["assurance_commits"] = []
        self.ledger["backport_commits"] = []
        with self.assertRaisesRegex(self.checker.CompatError, "patch-preserving"):
            self.checker.inspect(self.ledger)

    def test_stable_tag_advance_without_base_change_is_rejected(self) -> None:
        previous = deepcopy(self.ledger)
        self.ledger["upstream"]["stable_tag"] = "v1.19.34"
        self.ledger["upstream"]["assessment_compare_url"] = (
            "https://github.com/MetaCubeX/mihomo/compare/v1.19.34...v1.19.34"
        )
        with self.assertRaisesRegex(self.checker.CompatError, "base"):
            self.checker.validate_transition(self.ledger, previous)

    def test_stable_pins_are_canonical_and_ordered_numerically(self) -> None:
        upstream = self.ledger["upstream"]
        upstream["assessment_compare_url"] += "?diff=split#files"
        self.checker.inspect(self.ledger)
        del upstream["assessment_compare_url"]
        upstream.update(stable_tag="v1.9.0", latest_stable_tag="v1.10.0")
        self.checker.inspect(self.ledger)
        for field, value in (
            ("stable_tag", "v01.9.0"), ("stable_tag", "v1.09.0"),
            ("stable_tag", "v1.9.00"), ("stable_tag", "v1.9.0-rc1"),
            ("stable_tag", "1.9.0"), ("stable_tag", "v1.9.0\n"),
            ("latest_stable_tag", "v1.010.0"), ("latest_stable_tag", "v1.8.999"),
            ("latest_stable_tag", None), ("latest_stable_tag", True),
            ("assessment_compare_url", "https://github.com/MetaCubeX/mihomo/compare/v1.9.0...v1.10.01"),
            ("assessment_compare_url", "https://github.com/MetaCubeX/mihomo/compare/v1.10.0...v1.9.0"),
            ("assessment_compare_url", "https://github.com/MetaCubeX/mihomo/compare/a...b#/compare/v1.9.0...v1.10.0"),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(self.checker.CompatError):
                self.checker.inspect({**self.ledger, "upstream": {**upstream, field: value}})

    def test_commit_pins_reject_null_shas_and_inconsistent_patch_trains(self) -> None:
        for value in (None, 123, "abcd1234", "A" * 40, "a" * 41, sha(0), sha(2) + "\n"):
            with self.subTest(value=value), self.assertRaises(self.checker.CompatError):
                ledger = deepcopy(self.ledger)
                ledger["commit_order"][-1] = ledger["fork"]["pinned_head"] = value
                ledger["backport_commits"][0]["sha"] = value
                self.checker.inspect(ledger)
        for field, value in (
            ("base", sha(0)), ("base", sha(1)), ("base", sha(4)),
            ("assessed_meta_head", sha(0)), ("assessed_meta_head", sha(4)),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(self.checker.CompatError):
                ledger = deepcopy(self.ledger)
                ledger["upstream"][field] = value
                self.checker.inspect(ledger)

    def compare_ledgers(self, previous: dict, *flags: str) -> subprocess.CompletedProcess[str]:
        root = self.scratch()
        write_json(root / "old.json", previous)
        write_json(root / "new.json", self.ledger)
        return run_checker("--ledger", root / "new.json", "--previous-ledger", root / "old.json", *flags)

    def test_diff_reports_valid_upgrade_and_additions_without_ledger_text(self) -> None:
        previous = deepcopy(self.ledger)
        previous["config_keys"] = ["dns.enable"]
        self.ledger["config_keys"] = ["tun.enable", "dns.enable", "allow-lan"]
        self.ledger["upstream"].update(stable_tag="v1.19.34", base=sha(101))
        del self.ledger["upstream"]["assessment_compare_url"]
        self.ledger["fork"]["pinned_head"] = sha(5)
        self.ledger["commit_order"] = [sha(2), sha(1), sha(3), sha(5)]
        self.ledger["backport_commits"][0].update(sha=sha(5), intent="private intent")
        result = self.compare_ledgers(previous, "--diff-json")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertNotIn("private", result.stdout)
        self.assertEqual(json.loads(result.stdout), {
            "check": "mihomo_upgrade_compat", "exit_code": 0,
            "counts": {"commits": 4, "ledger_verified": 1, "transition_verified": 1},
            "diff": {
                "pins": {
                    "stable_tag": {"before": "v1.19.31", "after": "v1.19.34"},
                    "base": {"before": sha(100), "after": sha(101)},
                    "pinned_head": {"before": sha(4), "after": sha(5)},
                },
                "commits": {"added": [sha(5)], "removed": [sha(4)], "reordered": True},
                "config_keys": {"added": ["allow-lan", "tun.enable"], "removed": [], "renamed": {}},
                "breaking": [],
            },
        })

    def test_diff_does_not_infer_config_changes_from_legacy_ledgers(self) -> None:
        previous = deepcopy(self.ledger)
        for additions in ({}, {"config_keys": ["mode"]}):
            self.ledger.update(additions)
            result = self.compare_ledgers(previous, "--diff-json")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)["diff"], {
                "pins": {}, "commits": {"added": [], "removed": [], "reordered": False},
                "config_keys": None, "breaking": [],
            })

    def test_fixed_base_and_pin_cannot_describe_a_different_commit_set(self) -> None:
        previous = deepcopy(self.ledger)
        self.ledger["commit_order"][0] = self.ledger["runtime_commits"][0]["sha"] = sha(7)
        result = self.compare_ledgers(previous, "--diff-json")
        self.assertEqual(result.returncode, 1)
        diff = json.loads(result.stdout)["diff"]
        self.assertEqual(diff["breaking"], ["commit_range_changed"])
        self.assertEqual(diff["commits"], {"added": [sha(7)], "removed": [sha(1)], "reordered": False})

    def test_removed_and_renamed_keys_are_separate_breaking_changes(self) -> None:
        previous = {**self.ledger, "config_keys": ["dns.enable", "old-key", "mode"]}
        self.ledger.update(config_keys=["new-key", "mode", "dns.enabled"],
                           config_key_renames={"old-key": "new-key"})
        result = self.compare_ledgers(previous, "--diff-json")
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["counts"]["transition_rejected"], 1)
        self.assertEqual(report["diff"]["config_keys"], {
            "added": ["dns.enabled"], "removed": ["dns.enable"], "renamed": {"old-key": "new-key"},
        })
        self.assertEqual(report["diff"]["breaking"], ["config_keys_removed", "config_keys_renamed"])
        plain = self.compare_ledgers(previous)
        self.assertEqual(plain.returncode, 1)
        self.assertIn("removed config keys: dns.enable", plain.stderr)
        self.assertIn("old-key -> new-key", plain.stderr)
        for flag in ("--json", "--summary-json"):
            summary = self.compare_ledgers(previous, flag)
            self.assertEqual((summary.returncode, summary.stderr), (1, ""))
            self.assertEqual(json.loads(summary.stdout), {k: v for k, v in report.items() if k != "diff"})

    def test_transition_rejects_downgrade_moved_tag_and_missing_inventory(self) -> None:
        previous = {**deepcopy(self.ledger), "config_keys": ["mode"]}
        del self.ledger["upstream"]["assessment_compare_url"]
        self.ledger["upstream"]["base"] = sha(101)
        for tag, reason in (("v1.19.31", "base_changed"), ("v1.9.99", "stable_tag_downgrade")):
            with self.subTest(tag=tag):
                self.ledger["upstream"]["stable_tag"] = tag
                result = self.compare_ledgers(previous, "--diff-json")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout)["diff"]["breaking"], [reason, "config_keys_missing"])

    def test_malformed_config_inventories_and_renames_are_rejected(self) -> None:
        previous = {**self.ledger, "config_keys": ["a", "b"]}
        for keys, renames in (
            (None, {}), ("a", {}), (["a", "a"], {}), ([""], {}), (["a..b"], {}),
            (["a\n"], {}), ([{}], {}), (["c"], []), (["c"], {"a": []}),
            (["c"], {"a": "c", "b": "c"}), (["c"], {"a": "missing"}),
            (["a", "c"], {"a": "c"}), (["c"], {"unknown": "c"}), (["b"], {"a": "b"}),
        ):
            with self.subTest(keys=keys, renames=renames), self.assertRaises(self.checker.CompatError):
                self.checker.validate_transition(
                    {**self.ledger, "config_keys": keys, "config_key_renames": renames}, previous,
                )

    def test_diff_json_usage_and_malformed_inputs_are_redacted(self) -> None:
        path = self.scratch() / "private.json"
        write_json(path, self.ledger)
        bad = path.with_name("invalid.json")
        bad.write_text('{"private":1,"private":2}', encoding="utf-8")
        for args, code, reason in (
            (("--ledger", path), 2, "usage"),
            (("--ledger", path, "--previous-ledger"), 2, "usage"),
            (("--ledger", path, "--previous-ledger", bad), 1, "previous_rejected"),
            (("--ledger", bad, "--previous-ledger", path), 1, "ledger_rejected"),
        ):
            with self.subTest(reason=reason):
                result = run_checker("--diff-json", *args)
                self.assertEqual((result.returncode, result.stderr), (code, ""))
                self.assertEqual(json.loads(result.stdout), {
                    "check": "mihomo_upgrade_compat", "exit_code": code, "counts": {reason: 1}, "diff": None,
                })
        conflict = run_checker("--diff-json", "--json", "--ledger", path, "--previous-ledger", path)
        self.assertEqual(conflict.returncode, 2)
        self.assertNotIn("diff", json.loads(conflict.stdout))

    def test_cli_without_arguments_is_usage_only(self) -> None:
        result = subprocess.run(
            ["python3", str(SCRIPT)],
            check=False,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr.lower() + result.stdout.lower())

    def test_summary_distinguishes_structural_inspection_from_admission(self) -> None:
        path = self.scratch() / "private-ledger.json"
        write_json(path, self.ledger)
        for flag in ("--json", "--summary-json"):
            result = run_checker(flag, "--ledger", path)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout), {
                "check": "mihomo_upgrade_compat", "exit_code": 0,
                "counts": {"ledger_verified": 1, "commits": len(self.ledger["commit_order"])},
            })
        for options in ((), ("--private-token",), ("--ledger",), ("--fetch-ci-history",)):
            with self.subTest(options=options):
                result = run_checker("--json", *options)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), {
                    "check": "mihomo_upgrade_compat", "exit_code": 2, "counts": {"usage": 1},
                })

    def test_bad_ledgers_fail_without_disclosing_bytes_or_paths(self) -> None:
        path = self.scratch() / "private-ledger.json"
        for data in (
            None, b"\xff", b'{"secret":', b'{"secret":1,"secret":2}', b"[" * 2000,
            b"[]", b"{}", json.dumps({**self.ledger, "schema": True}).encode(),
            json.dumps({**self.ledger, "secret": float("nan")}).encode(),
        ):
            with self.subTest(data=data):
                if data is not None:
                    path.write_bytes(data)
                plain = run_checker("--ledger", path)
                self.assertEqual(plain.returncode, 1)
                self.assertTrue(plain.stderr.startswith("FAIL:"), plain.stderr)
                result = run_checker("--json", "--ledger", path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), {
                    "check": "mihomo_upgrade_compat", "exit_code": 1,
                    "counts": {"ledger_rejected": 1},
                })

    def test_optional_checks_cannot_be_silently_skipped_in_json_mode(self) -> None:
        path = self.scratch() / "private.json"
        write_json(path, self.ledger)
        for option, value, failure in (
            ("--previous-ledger", path.parent, "previous_rejected"),
            ("--gitlink", sha(123), "ledger_rejected"),
            ("--floor", path, "floor_rejected"),
        ):
            with self.subTest(option=option):
                result = run_checker("--ledger", path, option, value, "--json")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout)["counts"][failure], 1)
                self.assertNotIn(str(path.parent), result.stdout)
                self.assertNotIn(sha(123), result.stdout)

    def test_missing_or_partial_floor_metadata_is_invalid(self) -> None:
        path = self.scratch() / "floor.json"
        for floor in (
            {"schema": 1}, {"patch_ids": [sha(1)]},
            {"schema": 1, "patch_ids": [sha(1)], "stable_tag": "v1.2.3"},
            {"schema": 1, "patch_ids": [sha(1)], "base": sha(2)},
        ):
            with self.subTest(floor=floor):
                write_json(path, floor)
                with self.assertRaises(self.checker.CompatError):
                    self.checker.load_floor(path)
        path.write_bytes(b"\xff")
        with self.assertRaises(self.checker.CompatError):
            self.checker.load_floor(path)

    def test_partial_patch_id_scan_cannot_succeed(self) -> None:
        repo = self.scratch()
        diff = subprocess.CompletedProcess(["git"], 0, "nonempty diff", "")
        with patch.object(self.checker, "git", return_value=diff):
            for output in ("", sha(1) + " private", sha(1) + "\n" + sha(2)):
                with (
                    self.subTest(output=output),
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(["git"], 0, output, "")),
                    self.assertRaises(self.checker.CompatError),
                ):
                    self.checker.patch_id_for(repo, sha(1))

    def test_truncated_history_is_rejected_before_patch_selection(self) -> None:
        truncated = subprocess.CompletedProcess(["git"], 0, f"{sha(1)} {sha(0)}\n", "")
        with (
            patch.object(self.checker, "git", return_value=truncated),
            self.assertRaisesRegex(self.checker.CompatError, "incomplete patch history"),
        ):
            self.checker.non_merge_patch_ids(
                self.scratch(), sha(0), sha(2), expected_order=[sha(1), sha(2)]
            )


class MihomoHistoryAndFloorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.checker = load_checker()
        self.temps: list[Path] = []
        self.root = Path(tempfile.mkdtemp(prefix="mihomo-hist-"))
        self.temps.append(self.root)
        self.fork = build_fork(self.root)

    def tearDown(self) -> None:
        for path in self.temps:
            shutil.rmtree(path, ignore_errors=True)

    def floor_path(self, floor: dict | None = None) -> Path:
        path = self.root / "floor.json"
        write_json(path, floor or self.fork["floor"])
        return path

    def test_pin_on_declared_1_19_31_passes_even_if_1_19_34_exists(self) -> None:
        parent = populated_source(self.root / "ok", self.fork)
        self.checker.check_source_root(parent, floor_path=self.floor_path())
        # The assessed tag is present but must not be treated as a required pin.
        self.assertEqual(
            git(self.fork["mihomo"], "rev-parse", "v1.19.34^{commit}").stdout.strip(),
            self.fork["assessed"],
        )

    def test_source_summary_checks_real_history_and_rejects_a_partial_floor(self) -> None:
        parent = populated_source(self.root / "private", self.fork)
        floor = self.floor_path()
        args = ("--summary-json", "--source-root", parent, "--floor", floor)
        result = run_checker(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), {
            "check": "mihomo_upgrade_compat", "exit_code": 0,
            "counts": {"ledger_verified": 1, "commits": 2, "history_verified": 1,
                       "patch_ids": 2, "floor_verified": 1},
        })
        for raw in (b"\xff", b'{"schema":1}', json.dumps(
            {"schema": 1, "patch_ids": [sha(123)]}
        ).encode()):
            with self.subTest(raw=raw):
                floor.write_bytes(raw)
                result = run_checker(*args)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "")
                summary = json.loads(result.stdout)
                self.assertEqual(summary["exit_code"], 1)
                self.assertEqual(summary["counts"]["source_rejected"], 1)
                self.assertNotIn("floor_verified", summary["counts"])
                self.assertNotIn(str(parent), result.stdout)
                self.assertNotIn(sha(123), result.stdout)

    def test_missing_history_is_rejected_not_passed(self) -> None:
        parent = init_repo(self.root / "nohist")
        write_json(parent / "docs/governance/mihomo-fork-ledger.json", self.fork["ledger"])
        git(
            parent,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{self.fork['pin']},core/mihomo",
        )
        with self.assertRaisesRegex(self.checker.CompatError, "history unavailable"):
            self.checker.check_source_root(parent, floor_path=self.floor_path())

    def test_empty_core_directory_is_not_parent_history(self) -> None:
        parent = self.root / "parent-with-history"
        git(self.fork["mihomo"], "clone", "--no-hardlinks", str(self.fork["mihomo"]), str(parent))
        write_json(parent / "docs/governance/mihomo-fork-ledger.json", self.fork["ledger"])
        (parent / "core" / "mihomo").mkdir(parents=True)
        git(
            parent,
            "update-index",
            "--add",
            "--cacheinfo",
            f"160000,{self.fork['pin']},core/mihomo",
        )
        walked = parent / "core" / "mihomo"
        self.assertEqual(git(walked, "rev-parse", "--is-inside-work-tree").stdout.strip(), "true")
        self.assertEqual(
            git(walked, "rev-parse", "--absolute-git-dir").stdout.strip(),
            git(parent, "rev-parse", "--absolute-git-dir").stdout.strip(),
        )
        self.assertEqual(
            git(
                walked, "merge-base", "--is-ancestor", self.fork["base"], self.fork["pin"], check=False,
            ).returncode,
            0,
        )
        with self.assertRaises(self.checker.CompatError) as caught:
            self.checker.check_source_root(parent, floor_path=self.floor_path())
        message = str(caught.exception)
        self.assertIn("history unavailable", message)
        self.assertIn("not a git repository", message)
        self.assertNotIn("behind", message)
        self.assertEqual(caught.exception.reason, "history_unavailable")

    def test_commit_graph_missing_link_is_history_unavailable(self) -> None:
        parent = populated_source(self.root / "graph", self.fork)
        checkout = parent / "core" / "mihomo"
        git(checkout, "config", "gc.auto", "0")
        git(checkout, "commit-graph", "write", "--reachable")
        missing = self.fork["records"][0]["sha"]
        obj = checkout / ".git" / "objects" / missing[:2] / missing[2:]
        self.assertTrue(obj.is_file(), obj)
        obj.unlink()
        gone = git(checkout, "cat-file", "-e", f"{missing}^{{commit}}", check=False)
        self.assertNotEqual(gone.returncode, 0, gone.stderr)
        lied = git(
            checkout,
            "merge-base",
            "--is-ancestor",
            self.fork["base"],
            self.fork["pin"],
            check=False,
        )
        self.assertEqual(lied.returncode, 0, lied.stderr)
        honest = git(
            checkout,
            "-c",
            "core.commitGraph=false",
            "merge-base",
            "--is-ancestor",
            self.fork["base"],
            self.fork["pin"],
            check=False,
        )
        self.assertNotEqual(honest.returncode, 0, honest.stderr)
        with self.assertRaises(self.checker.CompatError) as caught:
            self.checker.check_source_root(parent, floor_path=self.floor_path())
        message = str(caught.exception)
        self.assertIn("history unavailable", message)
        self.assertNotIn("behind", message)
        self.assertEqual(caught.exception.reason, "history_unavailable")

    def test_source_diff_checks_history_and_floor_before_reporting_a_rename(self) -> None:
        previous = self.root / "previous.json"
        write_json(previous, {**self.fork["ledger"], "config_keys": ["tun.old"]})
        ledger = {**self.fork["ledger"], "config_keys": ["tun.new"], "config_key_renames": {"tun.old": "tun.new"}}
        parent = populated_source(self.root / "source", self.fork, ledger)
        args = ("--diff-json", "--source-root", parent, "--previous-ledger", previous, "--floor")
        rejected = run_checker(*args, self.floor_path({"schema": 1, "patch_ids": [sha(7)]}))
        self.assertEqual(rejected.returncode, 1)
        self.assertIsNone(json.loads(rejected.stdout)["diff"])
        result = run_checker(*args, self.floor_path())
        self.assertEqual((result.returncode, result.stderr), (1, ""))
        report = json.loads(result.stdout)
        self.assertEqual(report["counts"]["history_verified"], 1)
        self.assertEqual(report["counts"]["floor_verified"], 1)
        self.assertEqual(report["diff"]["breaking"], ["config_keys_renamed"])
        self.assertEqual(report["diff"]["config_keys"]["renamed"], {"tun.old": "tun.new"})

    def ci_source(self, *, shallow: bool = False) -> Path:
        parent = populated_source(self.root / "ci", self.fork)
        checkout = parent / "core/mihomo"
        donor = self.fork["mihomo"].as_uri()
        shutil.rmtree(checkout)
        depth = ["--depth", "1"] if shallow else []
        git(parent, "clone", "--no-tags", *depth, donor, str(checkout))
        for authority in (self.checker.UPSTREAM_URL, self.checker.FORK_URL):
            git(checkout, "config", "--add", f"url.{donor}.insteadOf", authority)
        return parent

    def test_ci_checks_an_annotated_upstream_tag_and_exact_shallow_fork_history(self) -> None:
        repo = self.fork["mihomo"]
        git(repo, "tag", "-d", "v1.19.31")
        git(repo, "tag", "-a", "v1.19.31", self.fork["base"], "-m", "upstream stable")
        parent = self.ci_source(shallow=True)
        checkout = parent / "core/mihomo"
        self.assertEqual(git(checkout, "rev-parse", "--is-shallow-repository").stdout.strip(), "true")
        self.assertEqual(git(checkout, "tag", "--list").stdout.strip(), "")
        self.checker.check_source_root(parent, floor_path=self.floor_path(), fetch_ci_history=True)
        self.assertEqual(git(checkout, "rev-parse", "--is-shallow-repository").stdout.strip(), "false")
        self.assertEqual(git(checkout, "rev-parse", "HEAD").stdout.strip(), self.fork["pin"])
        self.assertEqual(git(checkout, "tag", "--list").stdout.strip(), "v1.19.31")
        self.assertEqual(git(checkout, "cat-file", "-t", "refs/tags/v1.19.31").stdout.strip(), "tag")
        self.assertEqual(git(checkout, "rev-parse", "v1.19.31^{commit}").stdout.strip(), self.fork["base"])

    def test_ci_rejects_missing_upstream_tag_even_with_matching_cached_tag(self) -> None:
        parent = self.ci_source()
        git(parent / "core/mihomo", "tag", "v1.19.31", self.fork["base"])
        git(self.fork["mihomo"], "tag", "-d", "v1.19.31")
        with self.assertRaisesRegex(self.checker.CompatError, "git fetch"):
            self.checker.check_source_root(parent, floor_path=self.floor_path(), fetch_ci_history=True)

    def test_ci_rejects_wrong_canonical_tag_target(self) -> None:
        parent = self.ci_source()
        git(self.fork["mihomo"], "tag", "-f", "v1.19.31", self.fork["assessed"])
        with self.assertRaisesRegex(self.checker.CompatError, "does not point at the declared base"):
            self.checker.check_source_root(parent, floor_path=self.floor_path(), fetch_ci_history=True)

    def test_ci_does_not_replace_a_conflicting_cached_tag(self) -> None:
        parent = self.ci_source()
        checkout = parent / "core/mihomo"
        git(checkout, "tag", "v1.19.31", self.fork["pin"])
        with self.assertRaisesRegex(self.checker.CompatError, "git fetch"):
            self.checker.check_source_root(parent, floor_path=self.floor_path(), fetch_ci_history=True)
        self.assertEqual(git(checkout, "rev-parse", "v1.19.31^{commit}").stdout.strip(), self.fork["pin"])

    def test_reused_stable_tag_must_match_the_independently_reviewed_base(self) -> None:
        parent = self.ci_source()
        floor = {**self.fork["floor"], "stable_tag": "v1.19.31", "base": self.fork["assessed"]}
        with self.assertRaisesRegex(self.checker.CompatError, "differs from the reviewed floor"):
            self.checker.check_source_root(parent, floor_path=self.floor_path(floor), fetch_ci_history=True)

    def test_ci_rejects_wrong_checkout_before_fetching(self) -> None:
        parent = self.ci_source()
        git(parent / "core/mihomo", "checkout", "--detach", self.fork["base"])
        with self.assertRaisesRegex(self.checker.CompatError, "checked-out mihomo HEAD"):
            self.checker.check_source_root(parent, floor_path=self.floor_path(), fetch_ci_history=True)

    def test_ci_fetch_passes_http_low_speed_guards_and_timeout_budget(self) -> None:
        parent = self.ci_source(shallow=True)
        recorded: list[tuple[tuple[str, ...], dict[str, object]]] = []
        real_git = self.checker.git

        def spy_git(repo: Path, *args: str, **kwargs: object):
            if args[:1] == ("fetch",):
                recorded.append((args, dict(kwargs)))
            return real_git(repo, *args, **kwargs)

        with patch.object(self.checker, "git", side_effect=spy_git):
            self.checker.check_source_root(parent, floor_path=self.floor_path(), fetch_ci_history=True)
        self.assertEqual(len(recorded), 2)
        for _args, kwargs in recorded:
            self.assertEqual(
                kwargs.get("git_options"),
                (
                    "-c",
                    "http.connectTimeout=15",
                    "-c",
                    "http.lowSpeedLimit=1024",
                    "-c",
                    "http.lowSpeedTime=20",
                ),
            )
            self.assertEqual(kwargs.get("timeout"), 120)

        with (
            patch.object(
                subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["git", "fetch"], 120),
            ),
            self.assertRaisesRegex(self.checker.CompatError, "git fetch.*timed out after 120s") as ctx,
        ):
            self.checker.git(
                parent / "core/mihomo",
                "fetch",
                "--no-tags",
                git_options=self.checker.GIT_FETCH_HTTP_ARGS,
                timeout=120,
            )
        self.assertIsInstance(ctx.exception.__cause__, subprocess.TimeoutExpired)

    def test_missing_stable_tag_is_rejected(self) -> None:
        git(self.fork["mihomo"], "tag", "-d", "v1.19.31")
        parent = populated_source(self.root / "notag", self.fork)
        with self.assertRaisesRegex(self.checker.CompatError, "stable_tag"):
            self.checker.check_source_root(parent, floor_path=self.floor_path())

    def test_behind_declared_base_is_rejected_even_if_ledger_claims_zero(self) -> None:
        # Move pin back to the base while leaving behind_by=0 in the ledger.
        ledger = deepcopy(self.fork["ledger"])
        ledger["fork"]["pinned_head"] = self.fork["base"]
        ledger["fork"]["ahead_by"] = 0
        ledger["commit_order"] = []
        ledger["runtime_commits"] = []
        # inspect() already rejects ahead_by 0; use a pin that is an ancestor
        # of base? Instead: create a pin on an older side branch off a parent
        # of base is hard. Rebuild: checkout base, reset pin claim to a commit
        # that does not contain later base? Simpler: amend ledger base to a
        # future commit (the assessed 1.19.34 head) while pin stays on 1.19.31
        # line — pin is then behind the declared base.
        ledger = deepcopy(self.fork["ledger"])
        ledger["upstream"]["base"] = self.fork["assessed"]
        ledger["upstream"]["stable_tag"] = "v1.19.34"
        ledger["upstream"]["assessment_compare_url"] = (
            "https://github.com/MetaCubeX/mihomo/compare/v1.19.34...v1.19.34"
        )
        parent = populated_source(self.root / "behind", self.fork, ledger)
        with self.assertRaisesRegex(self.checker.CompatError, "behind its declared base"):
            self.checker.check_source_root(parent, floor_path=self.floor_path())

    def test_gitlink_mismatch_is_rejected(self) -> None:
        parent = populated_source(self.root / "mismatch", self.fork)
        git(
            parent,
            "update-index",
            "--cacheinfo",
            f"160000,{self.fork['assessed']},core/mihomo",
        )
        with self.assertRaisesRegex(self.checker.CompatError, "gitlink"):
            self.checker.check_source_root(parent, floor_path=self.floor_path())

    def test_same_intent_different_patch_fails_the_floor(self) -> None:
        # Re-commit the second patch with the same subject but different bytes.
        git(self.fork["mihomo"], "reset", "--hard", self.fork["records"][0]["sha"])
        sha_ = commit_file(
            self.fork["mihomo"],
            "keep-vless.txt",
            "different vless patch\n",
            "Preserve VLESS Reality handshake",
        )
        order = [self.fork["records"][0]["sha"], sha_]
        ledger = ledger_from_fork(
            base=self.fork["base"],
            pin=sha_,
            order=order,
            intents=[item["intent"] for item in self.fork["records"]],
            assessed=self.fork["assessed"],
        )
        fork = dict(self.fork, pin=sha_, ledger=ledger)
        parent = populated_source(self.root / "retitle", fork, ledger)
        with self.assertRaisesRegex(self.checker.CompatError, "floor patch-id"):
            self.checker.check_source_root(parent, floor_path=self.floor_path())

    def test_rewritten_subject_with_same_patch_still_passes(self) -> None:
        git(self.fork["mihomo"], "reset", "--hard", self.fork["records"][0]["sha"])
        sha_ = commit_file(
            self.fork["mihomo"],
            "keep-vless.txt",
            "vless reality\n",
            "completely rewritten subject",
        )
        order = [self.fork["records"][0]["sha"], sha_]
        ledger = ledger_from_fork(
            base=self.fork["base"],
            pin=sha_,
            order=order,
            intents=["Keep Hysteria2 close orderly", "completely rewritten subject"],
            assessed=self.fork["assessed"],
        )
        fork = dict(self.fork, pin=sha_, ledger=ledger)
        parent = populated_source(self.root / "reword", fork, ledger)
        self.checker.check_source_root(parent, floor_path=self.floor_path())

    def test_self_consistent_drop_without_updating_floor_is_rejected(self) -> None:
        # Drop the second patch, rewrite the ledger so it is internally consistent,
        # and do not pass --previous-ledger. The reviewed floor must still fail closed.
        git(self.fork["mihomo"], "reset", "--hard", self.fork["records"][0]["sha"])
        ledger = ledger_from_fork(
            base=self.fork["base"],
            pin=self.fork["records"][0]["sha"],
            order=[self.fork["records"][0]["sha"]],
            intents=[self.fork["records"][0]["intent"]],
            assessed=self.fork["assessed"],
        )
        ledger["retired_backports"] = [
            {
                "intent": self.fork["records"][1]["intent"],
                "upstream_commit": "deadbeef",
                "retired": "claimed retired only in the source ledger",
            }
        ]
        fork = dict(self.fork, pin=self.fork["records"][0]["sha"], ledger=ledger)
        parent = populated_source(self.root / "drop", fork, ledger)
        with self.assertRaisesRegex(self.checker.CompatError, "floor patch-id"):
            self.checker.check_source_root(parent, floor_path=self.floor_path())

    def test_same_base_forward_commits_pass_without_bumping_floor_pinned_head(self) -> None:
        floor = {
            **self.fork["floor"],
            "stable_tag": "v1.19.31",
            "base": self.fork["base"],
            "pinned_head": self.fork["pin"],
            "ahead_by": len(self.fork["records"]),
            "non_merge_commits": len(self.fork["floor"]["patch_ids"]),
        }
        floor_file = self.floor_path(floor)
        extra_sha = commit_file(
            self.fork["mihomo"],
            "forward-fix.txt",
            "hy2 pacing guard\n",
            "Guard HY2 reactive port hop idle cadence",
        )
        order = [*(item["sha"] for item in self.fork["records"]), extra_sha]
        intents = [*(item["intent"] for item in self.fork["records"]), "Guard HY2 reactive port hop idle cadence"]
        forward_ledger = ledger_from_fork(
            base=self.fork["base"],
            pin=extra_sha,
            order=order,
            intents=intents,
            assessed=self.fork["assessed"],
        )
        fork = dict(self.fork, pin=extra_sha, ledger=forward_ledger)
        parent = populated_source(self.root / "forward-same-base", fork, forward_ledger)
        # Passes without editing floor_file's pinned_head / ahead_by / patch_ids.
        self.checker.check_source_root(parent, floor_path=floor_file)

        # Rewriting history away from floor.pinned_head on the same upstream.base
        # (even if all patch-ids are cherry-picked identically) fails closed when
        # floor.pinned_head is bound.
        git(self.fork["mihomo"], "checkout", "-B", "side-rewrite", self.fork["records"][0]["sha"])
        rewritten = commit_file(
            self.fork["mihomo"],
            "keep-vless.txt",
            "vless reality\n",
            "Rewritten second commit diverging from floor pinned_head",
        )
        side_order = [self.fork["records"][0]["sha"], rewritten]
        side_ledger = ledger_from_fork(
            base=self.fork["base"],
            pin=rewritten,
            order=side_order,
            intents=[self.fork["records"][0]["intent"], "Rewritten second commit"],
            assessed=self.fork["assessed"],
        )
        side_parent = populated_source(self.root / "side-rewrite", dict(self.fork, pin=rewritten, ledger=side_ledger), side_ledger)
        with self.assertRaisesRegex(self.checker.CompatError, "fast-forward past reviewed floor pinned_head"):
            self.checker.check_source_root(side_parent, floor_path=floor_file)

    def test_cli_is_read_only_and_applies_the_explicit_floor(self) -> None:
        parent = populated_source(self.root / "cli", self.fork)
        floor = self.floor_path()
        good = subprocess.run(
            ["python3", str(SCRIPT), "--source-root", str(parent), "--floor", str(floor)],
            check=False,
            text=True,
            capture_output=True,
        )
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertIn("PASS", good.stdout)
        broken = deepcopy(self.fork["ledger"])
        broken["fork"]["behind_by"] = 1
        write_json(parent / "docs/governance/mihomo-fork-ledger.json", broken)
        before = {
            path.relative_to(parent): path.read_bytes()
            for path in parent.rglob("*")
            if path.is_file()
        }
        bad = subprocess.run(
            ["python3", str(SCRIPT), "--source-root", str(parent), "--floor", str(floor)],
            check=False,
            text=True,
            capture_output=True,
        )
        self.assertEqual(bad.returncode, 1, bad.stdout)
        self.assertIn("FAIL", bad.stderr)
        after = {
            path.relative_to(parent): path.read_bytes()
            for path in parent.rglob("*")
            if path.is_file()
        }
        self.assertEqual(before, after)

    def test_cli_source_root_without_floor_flag_uses_the_reviewed_fixture(self) -> None:
        parent = populated_source(self.root / "default-floor", self.fork)
        result = subprocess.run(
            ["python3", str(SCRIPT), "--source-root", str(parent)],
            check=False,
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("floor patch-id", result.stderr)
        self.assertTrue(DEFAULT_FLOOR.is_file())
        self.assertGreater(len(json.loads(DEFAULT_FLOOR.read_text())["patch_ids"]), 1)


class MihomoUpgradeCompatWorkflowTests(unittest.TestCase):
    def test_source_attestation_fetches_provenance_for_the_checker_before_flutter(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn(TOOLS_CHECKOUT_PATH, workflow)
        self.assertIn(COMMAND, workflow)
        self.assertLess(
            workflow.index("Verify mihomo fork ledger upgrade compatibility"),
            workflow.index("Set up Flutter"),
        )
        step = workflow.split("Checkout mihomo upgrade-compat tools", 1)[1].split(
            "\n      - name:", 1
        )[0]
        self.assertIn("persist-credentials: false", step)
        self.assertNotIn("ssh-key:", step)
        self.assertNotIn("token:", step)
        self.assertNotIn("secrets.", step)

    def test_source_attestation_contract_counts_the_early_tools_checkout(self) -> None:
        source = SOURCE_CONTRACT.read_text(encoding="utf-8")
        self.assertIn('("source_contract", 2)', source)

    def test_policy_ci_source_dispatch_runs_the_same_checker(self) -> None:
        policy = POLICY.read_text(encoding="utf-8")
        self.assertIn(
            "if: github.event_name == 'workflow_dispatch' && inputs.yuelink_sha != ''",
            policy,
        )
        job = policy.split("source_version:", 1)[1]
        self.assertIn(TOOLS_CHECKOUT_PATH, job)
        self.assertIn(COMMAND, job)
        checkout = job.split("Checkout requested YueLink commit and release tags", 1)[1].split(
            "\n      - name:", 1
        )[0]
        self.assertIn("submodules: recursive", checkout)
        tools = job.split("Checkout mihomo upgrade-compat tools", 1)[1].split(
            "\n      - name:", 1
        )[0]
        self.assertIn("persist-credentials: false", tools)
        self.assertNotIn("ssh-key:", tools)
        self.assertNotIn("token:", tools)
        self.assertNotIn("secrets.", tools)


if __name__ == "__main__":
    unittest.main()
