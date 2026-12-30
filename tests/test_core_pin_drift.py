"""Core submodule pin reports for the read-only release drift monitor."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
# RFC 5737 TEST-NET-1. Synthetic remotes cite this host. The diagnostic never dials it.
TEST_NET_1_HOST = "192.0.2.10"
TEST_NET_REMOTE = f"https://{TEST_NET_1_HOST}/mihomo.git"
PIN = "a" * 40
TIP = "b" * 40
OTHER = "c" * 40
MISSING = "d" * 40


def load_drift():
    spec = importlib.util.spec_from_file_location(
        "release_drift_core_pins", ROOT / "scripts/release_drift.py"
    )
    if spec is None or spec.loader is None:
        raise AssertionError("cannot load release_drift.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DRIFT = load_drift()


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def git_out(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "master", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    git(path, "config", "user.email", "pin@example.invalid")
    git(path, "config", "user.name", "Pin Test")
    git(path, "config", "commit.gpgsign", "false")
    git(path, "config", "tag.gpgsign", "false")
    git(path, "config", "core.hooksPath", "/dev/null")
    git(path, "config", "protocol.https.allow", "never")
    git(path, "config", "protocol.http.allow", "never")


def commit_empty(repo: Path, message: str) -> str:
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git_out(repo, "rev-parse", "HEAD")


def lock_remote(repo: Path) -> None:
    git(repo, "remote", "set-url", "origin", TEST_NET_REMOTE)
    git(repo, "config", "protocol.https.allow", "never")
    git(repo, "config", "protocol.http.allow", "never")


def build_upstream(path: Path) -> dict[str, str]:
    init_repo(path)
    base = commit_empty(path, "base")
    tip = commit_empty(path, "upstream master")
    git(path, "checkout", "-q", "-b", "side", base)
    side = commit_empty(path, "side")
    git(path, "checkout", "-q", "master")
    return {"base": base, "tip": tip, "side": side}


def commit_gitlinks(parent: Path, links: dict[str, str]) -> None:
    init_repo(parent)
    for path, sha in links.items():
        git(parent, "update-index", "--add", "--cacheinfo", f"160000,{sha},{path}")
    git(parent, "commit", "-q", "-m", "pin core")
    git(parent, "update-ref", "refs/remotes/origin/master", "HEAD")


def clone_submodule(upstream: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "clone", "-q", upstream.as_uri(), str(dest)],
        check=True,
        capture_output=True,
        text=True,
    )
    lock_remote(dest)


def write_gate(repo: Path) -> None:
    script = repo / "scripts"
    script.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "sha": "e" * 40,
        "tag": "v1.2.3",
        "version": "1.2.3",
        "first_shipped_at": None,
    })
    path = script / "check-version-bump.sh"
    path.write_text(
        "#!/bin/bash\n"
        "[[ \"$*\" == '--ref refs/remotes/origin/master --report-json' ]] || exit 2\n"
        "cat <<'JSON'\n"
        f"{payload}\n"
        "JSON\n"
    )
    path.chmod(0o755)


def run_drift(repo: Path, manifest: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/release-drift.sh"),
            str(repo),
            "--no-fetch",
            "--manifest-file",
            str(manifest),
            *extra,
        ],
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )


class ResolveCorePinTests(unittest.TestCase):
    def row(self, **kwargs):
        defaults = dict(
            parent_readable=True,
            pinned=PIN,
            submodule_found=True,
            available=TIP,
            pin_in_history=True,
            ancestor=True,
        )
        defaults.update(kwargs)
        return DRIFT.resolve_core_pin("core/mihomo", **defaults)

    def test_status_matrix_never_blocks_release(self):
        cases = (
            (dict(parent_readable=False, pinned=PIN), DRIFT.PIN_STATUS_UNKNOWN, None, None, None),
            (dict(pinned=None, available=None, pin_in_history=None, ancestor=None),
             DRIFT.PIN_STATUS_UNRECORDED, None, None, None),
            (dict(pinned="not-a-sha"), DRIFT.PIN_STATUS_UNKNOWN, None, None, None),
            (dict(submodule_found=False, available=None, pin_in_history=None, ancestor=None),
             DRIFT.PIN_STATUS_HISTORY_MISSING, PIN, None, None),
            (dict(pin_in_history=None, ancestor=None), DRIFT.PIN_STATUS_UNKNOWN, PIN, TIP, None),
            (dict(pin_in_history=False, ancestor=None), DRIFT.PIN_STATUS_PIN_MISSING, PIN, TIP, None),
            (dict(available=None, ancestor=None), DRIFT.PIN_STATUS_AVAILABLE_MISSING, PIN, None, None),
            (dict(available="not-a-sha", ancestor=None), DRIFT.PIN_STATUS_UNKNOWN, PIN, None, None),
            (dict(available=PIN, ancestor=False), DRIFT.PIN_STATUS_CURRENT, PIN, PIN, True),
            (dict(ancestor=True), DRIFT.PIN_STATUS_BEHIND, PIN, TIP, True),
            (dict(ancestor=False), DRIFT.PIN_STATUS_NOT_ANCESTOR, PIN, TIP, False),
            (dict(ancestor=None), DRIFT.PIN_STATUS_UNKNOWN, PIN, TIP, None),
        )
        for overrides, status, pinned, available, ancestor in cases:
            with self.subTest(status=status, overrides=sorted(overrides)):
                row = self.row(**overrides)
                self.assertEqual(row["status"], status)
                self.assertEqual(row["pinned"], pinned)
                self.assertEqual(row["available"], available)
                self.assertIs(row["ancestor"], ancestor)
                self.assertIs(row["blocks_release"], False)
                self.assertEqual(row["action"], DRIFT.CORE_PIN_ACTIONS[status])
                self.assertNotIn(TEST_NET_1_HOST, row["action"])

    def test_behind_action_says_release_is_not_blocked(self):
        row = self.row(ancestor=True)
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_BEHIND)
        self.assertIn("does not block release", row["action"])

    def test_core_pin_reasons_are_nonblocking(self):
        reasons = [
            "channel_mismatch",
            "untagged_recent",
            "core_pin_behind",
            "source_regression",
            *DRIFT.CORE_PIN_REASONS.values(),
        ]
        self.assertEqual(
            DRIFT.blocking_drift_reasons(reasons),
            ["channel_mismatch", "source_regression"],
        )
        for status, reason in DRIFT.CORE_PIN_REASONS.items():
            self.assertEqual(DRIFT.core_pin_reason(status), reason)
            self.assertIn(reason, DRIFT.NONBLOCKING_DRIFT_REASONS)
        self.assertIsNone(DRIFT.core_pin_reason(DRIFT.PIN_STATUS_CURRENT))

    def test_parser_rejects_escaped_gitlink_paths(self):
        good = f"160000 commit {PIN}\tcore/mihomo"
        escaped = f"160000 commit {OTHER}\tcore/../mihomo"
        blob = f"100644 blob {TIP}\tcore/mihomo/README.md"
        found = DRIFT._parse_gitlinks("\n".join((good, escaped, blob, "")))
        self.assertEqual(found, {"core/mihomo": PIN})

    def test_reader_source_does_not_contact_remotes(self):
        source = (ROOT / "scripts/release_drift.py").read_text(encoding="utf-8")
        body = source[source.index("CORE_TREE = "):source.index("\ndef main(")]
        self.assertNotIn("'fetch'", body)
        self.assertNotIn('"fetch"', body)
        self.assertNotIn("https://", body)
        self.assertNotIn("http://", body)


class GitCorePinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.upstream = self.root / "upstream"
        self.commits = build_upstream(self.upstream)

    def parent_with(self, links: dict[str, str], *, checkout: str | None, drop_master: bool = False) -> Path:
        parent = self.root / "parent"
        commit_gitlinks(parent, links)
        if checkout is not None:
            dest = parent / "core" / "mihomo"
            clone_submodule(self.upstream, dest)
            git(dest, "checkout", "-q", "--detach", checkout)
            if drop_master:
                git(dest, "update-ref", "-d", "refs/remotes/origin/master")
        return parent

    def assert_remote_untouched(self, repo: Path, expected_tip: str):
        self.assertEqual(git_out(repo, "remote", "get-url", "origin"), TEST_NET_REMOTE)
        self.assertEqual(git_out(repo, "rev-parse", "refs/remotes/origin/master"), expected_tip)
        self.assertEqual(git_out(repo, "config", "--get", "protocol.https.allow"), "never")

    def test_behind_reports_both_shas_and_does_not_fail(self):
        pin = self.commits["base"]
        tip = self.commits["tip"]
        parent = self.parent_with({"core/mihomo": pin}, checkout=pin)
        sub = parent / "core" / "mihomo"
        before = git_out(sub, "rev-parse", "HEAD")
        rows = DRIFT.read_core_pins(parent)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["path"], "core/mihomo")
        self.assertEqual(row["pinned"], pin)
        self.assertEqual(row["available"], tip)
        self.assertIs(row["ancestor"], True)
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_BEHIND)
        self.assertIs(row["blocks_release"], False)
        self.assertEqual(before, git_out(sub, "rev-parse", "HEAD"))
        self.assert_remote_untouched(sub, tip)

    def test_current_pin_matches_checked_master(self):
        tip = self.commits["tip"]
        parent = self.parent_with({"core/mihomo": tip}, checkout=tip)
        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_CURRENT)
        self.assertEqual(row["pinned"], tip)
        self.assertEqual(row["available"], tip)
        self.assertIs(row["ancestor"], True)
        self.assertIs(row["blocks_release"], False)

    def test_diverged_pin_is_not_an_ancestor(self):
        parent = self.parent_with({"core/mihomo": self.commits["side"]}, checkout=self.commits["side"])
        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_NOT_ANCESTOR)
        self.assertEqual(row["pinned"], self.commits["side"])
        self.assertEqual(row["available"], self.commits["tip"])
        self.assertIs(row["ancestor"], False)
        self.assertIs(row["blocks_release"], False)

    def test_pin_missing_from_checked_history_keeps_available_sha(self):
        parent = self.parent_with({"core/mihomo": MISSING}, checkout=self.commits["tip"])
        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_PIN_MISSING)
        self.assertEqual(row["pinned"], MISSING)
        self.assertEqual(row["available"], self.commits["tip"])
        self.assertIsNone(row["ancestor"])

    def test_history_missing_when_submodule_is_not_checked_out(self):
        pin = self.commits["base"]
        parent = self.parent_with({"core/mihomo": pin}, checkout=None)
        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_HISTORY_MISSING)
        self.assertEqual(row["pinned"], pin)
        self.assertIsNone(row["available"])
        self.assertIsNone(row["ancestor"])

    def test_empty_core_directory_is_not_parent_ancestor_success(self):
        parent = self.root / "empty-core"
        init_repo(parent)
        git(parent, "commit", "-q", "--allow-empty", "-m", "base")
        pin = git_out(parent, "rev-parse", "HEAD")
        git(parent, "commit", "-q", "--allow-empty", "-m", "tip")
        git(parent, "update-index", "--add", "--cacheinfo", f"160000,{pin},core/mihomo")
        git(parent, "commit", "-q", "-m", "record pin")
        git(parent, "update-ref", "refs/remotes/origin/master", "HEAD")
        (parent / "core" / "mihomo").mkdir(parents=True)
        walked = subprocess.run(
            [
                "git", "-C", str(parent / "core" / "mihomo"),
                "merge-base", "--is-ancestor", pin, "refs/remotes/origin/master",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(walked.returncode, 0, walked.stderr)

        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_HISTORY_MISSING)
        self.assertEqual(row["pinned"], pin)
        self.assertIsNone(row["available"])
        self.assertIsNone(row["ancestor"])
        self.assertIs(row["blocks_release"], False)

        write_gate(parent)
        manifest = self.root / "empty-core.json"
        manifest.write_text(json.dumps({"version": "1.2.3"}))
        result = run_drift(parent, manifest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("core/mihomo status: history_missing", result.stdout)
        self.assertIn("core/mihomo ancestor: unknown", result.stdout)
        self.assertNotIn("status: behind", result.stdout)
        self.assertNotIn("status: current", result.stdout)
        self.assertNotIn(TEST_NET_1_HOST, result.stdout)
        self.assertNotIn(TEST_NET_1_HOST, result.stderr)

        foreign = self.root / "empty-foreign"
        commit_gitlinks(foreign, {"core/mihomo": MISSING})
        (foreign / "core" / "mihomo").mkdir(parents=True)
        foreign_row = DRIFT.read_core_pins(foreign)[0]
        self.assertEqual(foreign_row["status"], DRIFT.PIN_STATUS_HISTORY_MISSING)
        self.assertEqual(foreign_row["pinned"], MISSING)
        self.assertIsNone(foreign_row["available"])
        self.assertIsNone(foreign_row["ancestor"])
        self.assertIs(foreign_row["blocks_release"], False)

    def test_missing_chain_object_is_not_an_ancestor_match(self):
        parent = self.root / "gappy"
        init_repo(parent)
        sub = parent / "core" / "mihomo"
        init_repo(sub)
        git(sub, "config", "gc.auto", "0")
        git(sub, "commit", "-q", "--allow-empty", "-m", "base")
        pin = git_out(sub, "rev-parse", "HEAD")
        git(sub, "commit", "-q", "--allow-empty", "-m", "middle")
        middle = git_out(sub, "rev-parse", "HEAD")
        git(sub, "commit", "-q", "--allow-empty", "-m", "tip")
        tip = git_out(sub, "rev-parse", "HEAD")
        git(sub, "remote", "add", "origin", TEST_NET_REMOTE)
        lock_remote(sub)
        git(sub, "update-ref", "refs/remotes/origin/master", tip)
        git(sub, "commit-graph", "write", "--reachable")
        obj = sub / ".git" / "objects" / middle[:2] / middle[2:]
        self.assertTrue(obj.is_file())
        obj.unlink()
        missing = subprocess.run(
            ["git", "-C", str(sub), "cat-file", "-e", f"{middle}^{{commit}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(missing.returncode, 0, missing.stderr)
        git(parent, "update-index", "--add", "--cacheinfo", f"160000,{pin},core/mihomo")
        git(parent, "commit", "-q", "-m", "pin core")
        git(parent, "update-ref", "refs/remotes/origin/master", "HEAD")

        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["pinned"], pin)
        self.assertEqual(row["available"], tip)
        self.assertIsNone(row["ancestor"])
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_UNKNOWN)
        self.assertNotEqual(row["status"], DRIFT.PIN_STATUS_BEHIND)
        self.assertNotEqual(row["status"], DRIFT.PIN_STATUS_CURRENT)
        self.assertIs(row["blocks_release"], False)

    def test_available_master_missing_from_checked_history(self):
        pin = self.commits["base"]
        parent = self.parent_with({"core/mihomo": pin}, checkout=pin, drop_master=True)
        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_AVAILABLE_MISSING)
        self.assertEqual(row["pinned"], pin)
        self.assertIsNone(row["available"])
        self.assertIsNone(row["ancestor"])

    def test_unrecorded_and_each_extra_gitlink(self):
        parent = self.root / "plain"
        init_repo(parent)
        (parent / "README").write_text("plain\n")
        git(parent, "add", "README")
        git(parent, "commit", "-q", "-m", "plain")
        git(parent, "update-ref", "refs/remotes/origin/master", "HEAD")
        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_UNRECORDED)
        self.assertIsNone(row["pinned"])

        linked = self.root / "two"
        commit_gitlinks(linked, {
            "core/mihomo": self.commits["tip"],
            "core/other": self.commits["base"],
        })
        clone_submodule(self.upstream, linked / "core" / "mihomo")
        rows = {row["path"]: row for row in DRIFT.read_core_pins(linked)}
        self.assertEqual(set(rows), {"core/mihomo", "core/other"})
        self.assertEqual(rows["core/mihomo"]["status"], DRIFT.PIN_STATUS_CURRENT)
        self.assertEqual(rows["core/other"]["status"], DRIFT.PIN_STATUS_HISTORY_MISSING)
        self.assertEqual(rows["core/other"]["pinned"], self.commits["base"])
        self.assertIs(rows["core/mihomo"]["blocks_release"], False)
        self.assertIs(rows["core/other"]["blocks_release"], False)

    def test_checked_module_git_dir_without_worktree(self):
        pin = self.commits["base"]
        tip = self.commits["tip"]
        parent = self.root / "modules"
        commit_gitlinks(parent, {"core/mihomo": pin})
        modules = parent / ".git" / "modules" / "core" / "mihomo"
        modules.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-c", "protocol.file.allow=always", "clone", "--bare", "-q",
             self.upstream.as_uri(), str(modules)],
            check=True,
            capture_output=True,
            text=True,
        )
        git(modules, "remote", "set-url", "origin", TEST_NET_REMOTE)
        git(modules, "config", "protocol.https.allow", "never")
        git(modules, "config", "protocol.http.allow", "never")
        git(modules, "update-ref", "refs/remotes/origin/master", tip)
        self.assertFalse((parent / "core" / "mihomo").exists())
        row = DRIFT.read_core_pins(parent)[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_BEHIND)
        self.assertEqual(row["pinned"], pin)
        self.assertEqual(row["available"], tip)
        self.assertIs(row["ancestor"], True)
        self.assert_remote_untouched(modules, tip)

    def test_unreadable_parent_is_unknown(self):
        row = DRIFT.read_core_pins(self.root / "missing")[0]
        self.assertEqual(row["status"], DRIFT.PIN_STATUS_UNKNOWN)
        self.assertIsNone(row["pinned"])
        self.assertIsNone(row["available"])
        self.assertIsNone(row["ancestor"])

    def test_monitor_reports_behind_without_failing_channel_gate(self):
        pin = self.commits["base"]
        tip = self.commits["tip"]
        parent = self.parent_with({"core/mihomo": pin}, checkout=pin)
        write_gate(parent)
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({"version": "1.2.3"}))
        result = run_drift(parent, manifest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"core/mihomo pinned: {pin}", result.stdout)
        self.assertIn(f"core/mihomo available: {tip}", result.stdout)
        self.assertIn("core/mihomo ancestor: yes", result.stdout)
        self.assertIn("core/mihomo status: behind", result.stdout)
        self.assertIn("does not block release", result.stdout)
        self.assertIn("release drift: NOTE: core/mihomo behind", result.stderr)
        self.assertNotIn("FAIL", result.stderr)
        self.assertNotIn(TEST_NET_1_HOST, result.stdout)
        self.assertNotIn(TEST_NET_1_HOST, result.stderr)
        self.assert_remote_untouched(parent / "core" / "mihomo", tip)

        manifest.write_text(json.dumps({"version": "1.2.2"}))
        mismatched = run_drift(parent, manifest)
        self.assertEqual(mismatched.returncode, 1, mismatched.stdout)
        self.assertIn("channel differs", mismatched.stderr)
        self.assertIn("core/mihomo status: behind", mismatched.stdout)

        reported = run_drift(parent, manifest, "--json")
        self.assertEqual(reported.returncode, 1, reported.stderr)
        payload = json.loads(reported.stdout)
        self.assertFalse(payload["ok"])
        self.assertIn("channel_mismatch", payload["issues"])
        self.assertIn("core_pin_behind", payload["reasons"])
        self.assertNotIn("core_pin_behind", payload["issues"])
        self.assertEqual(payload["core_pins"][0]["pinned"], pin)
        self.assertEqual(payload["core_pins"][0]["available"], tip)
        self.assertIs(payload["core_pins"][0]["ancestor"], True)
        self.assertIs(payload["core_pins"][0]["blocks_release"], False)
        self.assertEqual(payload["status"], "fail")

        manifest.write_text(json.dumps({"version": "1.2.3"}))
        warned = run_drift(parent, manifest, "--json")
        self.assertEqual(warned.returncode, 0, warned.stderr)
        warning = json.loads(warned.stdout)
        self.assertTrue(warning["ok"])
        self.assertEqual(warning["status"], "warn")
        self.assertEqual(warning["issues"], [])
        self.assertIn("core_pin_behind", warning["reasons"])
        self.assertEqual(warning["core_pins"][0]["status"], "behind")

    def test_non_git_fixture_stays_a_version_report(self):
        repo = self.root / "stub"
        write_gate(repo)
        manifest = self.root / "stub.json"
        manifest.write_text(json.dumps({"version": "1.2.3"}))
        result = run_drift(repo, manifest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("yuelink master sha:", result.stdout)
        self.assertIn("core/mihomo status: unknown", result.stdout)
        self.assertIn("release drift: NOTE: core/mihomo unknown", result.stderr)
        self.assertNotIn("FAIL", result.stderr)
