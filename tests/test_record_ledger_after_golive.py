from __future__ import annotations

import json
import shutil
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/record-ledger-after-golive.sh"
RELEASE = ROOT / "release.sh"


def ledger_text(version: str) -> str:
    return f"schema: 2\nyuelink:\n  version: {version}\n  source_commit: abc\n"


class RecordLedgerAfterGoLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Hermetic signing key: CI runners have no personal signing key.
        gpg = shutil.which("gpg")
        if gpg is None:
            raise AssertionError("gpg is required for signed-ledger readback tests")
        cls._gpg_home_owner = tempfile.TemporaryDirectory()
        home = Path(cls._gpg_home_owner.name) / "gnupg"
        home.mkdir(mode=0o700)
        cls.gpg_env = {"GNUPGHOME": str(home)}
        subprocess.run([gpg, "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
                        "--quick-generate-key", "Ledger Test <ledger-test@example.invalid>",
                        "ed25519", "sign", "0"], env={**os.environ, **cls.gpg_env},
                       check=True, capture_output=True, text=True)
        listing = subprocess.run([gpg, "--batch", "--with-colons", "--list-secret-keys"],
                                 env={**os.environ, **cls.gpg_env}, check=True,
                                 capture_output=True, text=True).stdout
        cls.fingerprint = next(l.split(":")[9] for l in listing.splitlines() if l.startswith("fpr:"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._gpg_home_owner.cleanup()

    def setUp(self) -> None:
        self._saved_env = {k: os.environ.get(k) for k in self.gpg_env}
        os.environ.update(self.gpg_env)
        self.addCleanup(self._restore_env)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        yueto = self.dir / "yueto"
        (yueto / "scripts").mkdir(parents=True)
        (yueto / "release").mkdir()
        self.marker = self.dir / "recorded"
        self.set_ledger("1.3.204")
        # The recorder writes whatever RECORDER_SETS names (default: the live version).
        recorder = yueto / "scripts/record-yuelink-ledger.sh"
        recorder.write_text(
            '#!/bin/bash\nprintf "%s" "$YUELINK_CI" > "$MARKER"\n'
            'rc="${RECORDER_RC:-0}"\n'
            'if [ "$rc" = 0 ] && [ -n "${RECORDER_SETS:-}" ]; then\n'
            '  printf "schema: 2\\nyuelink:\\n  version: %s\\n" "$RECORDER_SETS" > "$YUETO_ROOT/release.yaml"\n'
            '  cp "$YUETO_ROOT/release.yaml" "$YUETO_ROOT/release/yuelink.yaml"\n'
            '  if [ -z "${RECORDER_NOCOMMIT:-}" ]; then\n'
            '    git -C "$YUETO_ROOT" add -- release.yaml release/yuelink.yaml\n'
            '    git -C "$YUETO_ROOT" commit -q -S ${RECORDER_NOSIGN:+--no-gpg-sign} -m ledger\n'
            '  fi\n'
            'fi\n'
            'exit "$rc"\n'
        )
        recorder.chmod(0o755)
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        self.git("config", "gpg.format", "openpgp")
        self.git("config", "user.signingkey", self.fingerprint)
        self.commit_ledger()
        self.git("branch", "-M", "master")
        self.origin_yueto = self.dir / "origin-yueto.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(self.origin_yueto)], check=True)
        self.git("remote", "add", "origin", str(self.origin_yueto))
        self.git("push", "-q", "origin", "master")
        yt = yueto / "scripts/yt-push"
        # Stand-in for signed yt-push: records the call and fast-forwards origin master.
        yt.write_text(
            '#!/bin/bash\nwt=""\nwhile [ $# -gt 0 ]; do [ "$1" = --worktree ] && wt="$2"; shift; done\n'
            'echo "$wt" >> "$YT_LOG"\n[ -z "${YT_PUSH_REFUSE:-}" ] || { echo REFUSED >&2; exit 1; }\n'
            '[ -z "${YT_PUSH_NOOP:-}" ] || exit 0\n'
            'git -C "$wt" push -q origin HEAD:master\n'
            '[ -z "${YT_PUSH_REWIND:-}" ] || git -C "$wt" push -q origin +HEAD~1:master\n'
        )
        yt.chmod(0o755)
        self.yt_log = self.dir / "yt.log"
        self.make_ci_clone()

    def _restore_env(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def g(self, repo: Path, *args: str, check: bool = True) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=check,
                              capture_output=True, text=True).stdout.strip()

    def make_ci_clone(self) -> None:
        """Throwaway yuelink-ci clone on master with a bare origin, floor at 1.3.210."""
        self.origin_ci = self.dir / "origin-yuelink-ci.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(self.origin_ci)], check=True)
        self.ci = self.dir / "ci"
        subprocess.run(["git", "clone", "-q", str(self.origin_ci), str(self.ci)], check=True, capture_output=True)
        for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"),
                     ("gpg.format", "openpgp"), ("user.signingkey", self.fingerprint)):
            self.g(self.ci, "config", k, v)
        (self.ci / "scripts/lib").mkdir(parents=True)
        for rel in ("scripts/record-ledger-after-golive.sh", "scripts/advance-replay-floor.py",
                    "scripts/verify-update-manifest.py", "scripts/brand_literals.py", "scripts/release_drift.py",
                    "scripts/lib/client_support_policy.py", "scripts/constants.py"):
            shutil.copy2(ROOT / rel, self.ci / rel)
        # Recreate the archive as of 1.3.210. Later archives imply a rollback.
        fx = self.ci / "tests/fixtures"
        fx.mkdir(parents=True)
        (fx / "update-manifest-v1.3.173.json").write_bytes(self.signed("1.3.173"))
        (fx / "update-manifest-v1.json").write_bytes(self.signed("1.3.210"))
        self.g(self.ci, "checkout", "-q", "-b", "master")
        self.g(self.ci, "add", "-A")
        self.g(self.ci, "commit", "-q", "-S", "-m", "ci base")
        self.g(self.ci, "push", "-q", "origin", "master")
        self.script = self.ci / "scripts/record-ledger-after-golive.sh"

    def origin_ledger(self) -> str:
        out = self.g(self.dir / "yueto", "show", "origin/master:release/yuelink.yaml")
        return [l.split(":", 1)[1].strip() for l in out.splitlines() if l.strip().startswith("version:")][0]

    def origin_floor(self) -> str:
        return json.loads(self.g(self.ci, "show", "origin/master:tests/fixtures/update-manifest-v1.json"))["version"]

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.dir / "yueto"), *args], check=True,
                       capture_output=True)

    def commit_ledger(self, sign: bool = True) -> None:
        self.git("add", "--", "release.yaml", "release/yuelink.yaml")
        self.git("commit", "-q", "--allow-empty", "-S" if sign else "--no-gpg-sign", "-m", "ledger")

    def set_ledger(self, version: str, commit: bool = True) -> None:
        (self.dir / "yueto/release.yaml").write_text(ledger_text(version))
        (self.dir / "yueto/release/yuelink.yaml").write_text(ledger_text(version))
        if commit and (self.dir / "yueto/.git").exists():
            self.commit_ledger()

    def run_script(self, live: str, raw: bytes | None = None, arg: str = "1.3.205",
                   **extra: str) -> subprocess.CompletedProcess[str]:
        manifest = self.dir / "update.json"
        if raw is None:
            manifest.write_text(json.dumps({"version": live}))
        else:
            manifest.write_bytes(raw)
        env = {
            **os.environ,
            "YUETO_ROOT": str(self.dir / "yueto"),
            "YUELINK_CHECKOUT": str(self.dir),
            "LEDGER_MANIFEST_URL": manifest.as_uri(),
            "LEDGER_WAIT_SECONDS": "1",
            "LEDGER_POLL_SECONDS": "1",
            "MARKER": str(self.marker),
            "RECORDER_SETS": arg,
            "YT_LOG": str(self.yt_log),
            **extra,
        }
        return subprocess.run(
            ["bash", str(self.script), arg], env=env, capture_output=True, text=True, timeout=30
        )

    def test_records_once_live_matches_and_reads_back(self) -> None:
        ran = self.run_script("1.3.205")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(self.marker.read_text(), str(self.ci))
        self.assertIn("ledger readback OK", ran.stdout)

    def test_stale_live_version_never_records_and_fails_closed(self) -> None:
        ran = self.run_script("1.3.204")
        self.assertNotEqual(ran.returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertIn("::error::ledger", ran.stderr)

    def test_superseded_release_never_moves_the_ledger_backwards(self) -> None:
        self.set_ledger("1.3.206")
        ran = self.run_script("1.3.206")
        self.assertNotEqual(ran.returncode, 0)
        self.assertFalse(self.marker.exists())
        self.assertIn("never moves the ledger", ran.stderr)

    def test_recorder_failure_fails_closed(self) -> None:
        ran = self.run_script("1.3.205", RECORDER_RC="3")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("ledger recorder failed", ran.stderr)

    def test_recorder_success_without_ledger_change_fails_readback(self) -> None:
        ran = self.run_script("1.3.205", RECORDER_SETS="1.3.204")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("older than released", ran.stderr)

    def test_ledger_written_backwards_fails_readback(self) -> None:
        self.set_ledger("1.3.205")
        ran = self.run_script("1.3.205", RECORDER_SETS="1.3.203")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("backwards", ran.stderr)

    def test_newer_ledger_is_kept_forward_only(self) -> None:
        ran = self.run_script("1.3.205", RECORDER_SETS="1.3.206")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn("records 1.3.206", ran.stdout)

    def test_unsigned_ledger_commit_fails_readback(self) -> None:
        ran = self.run_script("1.3.205", RECORDER_NOSIGN="1")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("no good signature", ran.stderr)

    def test_uncommitted_ledger_write_fails_readback(self) -> None:
        ran = self.run_script("1.3.205", RECORDER_NOCOMMIT="1")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("uncommitted changes", ran.stderr)

    def test_fragment_disagreeing_with_aggregate_fails(self) -> None:
        (self.dir / "yueto/release/yuelink.yaml").write_text(ledger_text("1.3.200"))
        ran = self.run_script("1.3.205")
        self.assertNotEqual(ran.returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_missing_roots_fail_closed(self) -> None:
        ran = subprocess.run(["bash", str(SCRIPT), "1.3.205"], env={**os.environ, "YUETO_ROOT": "", "YUELINK_CHECKOUT": ""},
                             capture_output=True, text=True)
        self.assertNotEqual(ran.returncode, 0)

    def signed(self, version: str) -> bytes:
        return (ROOT / f"tests/fixtures/update-manifest-v{version}.json").read_bytes()

    def run_signed(self, version: str, **extra: str) -> subprocess.CompletedProcess[str]:
        self.set_ledger(".".join(str(int(x) - d) for x, d in zip(version.split("."), (0, 0, 1))))
        self.git("push", "-q", "origin", "master")
        return self.run_script(version, raw=self.signed(version), arg=version, **extra)

    def test_unsigned_live_root_never_moves_the_floor_and_fails_closed(self) -> None:
        self.set_ledger("1.3.210")
        self.git("push", "-q", "origin", "master")
        ran = self.run_script("1.3.211", arg="1.3.211")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("advance-replay-floor refused", ran.stderr)
        self.assertEqual(self.origin_floor(), "1.3.210")
        # The ledger itself was recorded and landed before the floor refused.
        self.assertEqual(self.origin_ledger(), "1.3.211")

    def test_signed_newer_live_root_advances_lands_and_reads_back_the_floor(self) -> None:
        ran = self.run_signed("1.3.211")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(self.origin_floor(), "1.3.211")
        self.assertFalse((self.ci / "tests/fixtures/update-manifest-v1.3.210.json").exists())
        self.assertNotIn(
            "tests/fixtures/update-manifest-v1.3.210.json",
            self.g(self.ci, "ls-tree", "--name-only", "-r", "origin/master"),
        )
        self.assertEqual(self.origin_ledger(), "1.3.211")
        self.assertIn("replay floor readback OK", ran.stdout)

    def test_ledger_commit_lands_on_yueto_origin_master(self) -> None:
        ran = self.run_signed("1.3.211")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(self.origin_ledger(), "1.3.211")
        self.assertIn("ledger readback OK: signed yueto origin/master ledger records 1.3.211", ran.stdout)

    def test_refused_ledger_land_fails_closed(self) -> None:
        ran = self.run_signed("1.3.211", YT_PUSH_REFUSE="1")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("signed yt-push of", ran.stderr)
        self.assertEqual(self.origin_ledger(), "1.3.210")

    def test_land_that_does_not_reach_origin_fails_the_origin_readback(self) -> None:
        ran = self.run_signed("1.3.211", YT_PUSH_NOOP="1")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("origin/master", ran.stderr)
        self.assertEqual(self.origin_ledger(), "1.3.210")

    def test_origin_ledger_behind_after_land_fails_readback(self) -> None:
        ran = self.run_signed("1.3.211", YT_PUSH_REWIND="1")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("ledger: ", ran.stderr)
        self.assertIn("is not on origin/master after yt-push", ran.stderr)

    def test_origin_floor_behind_after_land_fails_readback(self) -> None:
        stub = self.dir / "yueto/scripts/yt-push"
        text = stub.read_text().replace('"$wt" push -q origin HEAD:master\n',
                                        '"$wt" push -q origin HEAD:master\ncase "$wt" in */ci) git -C "$wt" push -q origin +HEAD~1:master;; esac\n')
        stub.write_text(text)
        ran = self.run_signed("1.3.211")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("replay floor: ", ran.stderr)
        self.assertIn("is not on origin/master after yt-push", ran.stderr)
        self.assertEqual(self.origin_floor(), "1.3.210")

    def advance_origin(self, bare: Path, name: str) -> None:
        """Another writer lands an unrelated signed commit on origin master."""
        other = self.dir / f"other-{name}"
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
        for k, v in (("user.email", "t@example.invalid"), ("user.name", "t"),
                     ("gpg.format", "openpgp"), ("user.signingkey", self.fingerprint)):
            self.g(other, "config", k, v)
        (other / f"{name}.txt").write_text("x")
        self.g(other, "add", "-A")
        self.g(other, "commit", "-q", "-S", "-m", "other writer")
        self.g(other, "push", "-q", "origin", "master")

    def test_ledger_replays_onto_moved_yueto_master(self) -> None:
        failed = self.run_signed("1.3.211", YT_PUSH_REFUSE="1")
        self.assertNotEqual(failed.returncode, 0)
        self.advance_origin(self.origin_yueto, "yueto")
        again = self.run_script("1.3.211", raw=self.signed("1.3.211"), arg="1.3.211")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.origin_ledger(), "1.3.211")
        yueto = self.dir / "yueto"
        self.assertEqual(self.g(yueto, "show", "origin/master:yueto.txt"), "x")
        self.assertEqual(self.g(yueto, "log", "-1", "--format=%G?", "origin/master"), "G")

    def test_floor_replays_onto_moved_ci_master(self) -> None:
        stub = self.dir / "yueto/scripts/yt-push"
        stub.write_text(stub.read_text().replace('[ -z "${YT_PUSH_REFUSE:-}" ]', 'case "$wt" in */ci) echo REFUSED >&2; exit 1;; esac\n[ -z "${YT_PUSH_REFUSE:-}" ]'))
        failed = self.run_signed("1.3.211")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.origin_ledger(), "1.3.211")
        self.assertEqual(self.origin_floor(), "1.3.210")
        self.advance_origin(self.origin_ci, "ci")
        stub.write_text(stub.read_text().replace('case "$wt" in */ci) echo REFUSED >&2; exit 1;; esac\n', ''))
        again = self.run_script("1.3.211", raw=self.signed("1.3.211"), arg="1.3.211")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.origin_floor(), "1.3.211")
        self.assertEqual(self.g(self.ci, "show", "origin/master:ci.txt"), "x")

    def test_rerun_after_success_is_idempotent(self) -> None:
        first = self.run_signed("1.3.211")
        self.assertEqual(first.returncode, 0, first.stderr)
        heads = (self.g(self.dir / "yueto", "rev-parse", "origin/master"),
                 self.g(self.ci, "rev-parse", "origin/master"))
        again = self.run_script("1.3.211", raw=self.signed("1.3.211"), arg="1.3.211")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("already records", again.stdout)
        self.assertEqual(heads, (self.g(self.dir / "yueto", "rev-parse", "origin/master"),
                                 self.g(self.ci, "rev-parse", "origin/master")))

    def test_rerun_lands_a_recorded_but_unlanded_ledger(self) -> None:
        failed = self.run_signed("1.3.211", YT_PUSH_REFUSE="1")
        self.assertNotEqual(failed.returncode, 0)
        again = self.run_script("1.3.211", raw=self.signed("1.3.211"), arg="1.3.211")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.origin_ledger(), "1.3.211")
        self.assertEqual(self.origin_floor(), "1.3.211")

    def test_unlanded_changes_outside_ledger_paths_are_not_landed(self) -> None:
        (self.dir / "yueto/other.txt").write_text("x")
        self.git("add", "--", "other.txt")
        self.git("commit", "-q", "-S", "-m", "unrelated")
        self.set_ledger("1.3.210")
        ran = self.run_script("1.3.211", raw=self.signed("1.3.211"), arg="1.3.211")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("outside the ledger paths", ran.stderr)
        self.assertEqual(self.origin_ledger(), "1.3.204")

    def test_origin_ledger_never_moves_backwards_on_rerun_of_older_release(self) -> None:
        ran = self.run_signed("1.3.211")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        older = self.run_script("1.3.211", raw=self.signed("1.3.211"), arg="1.3.211")
        self.assertEqual(older.returncode, 0, older.stderr)
        self.assertEqual(self.origin_ledger(), "1.3.211")
        self.assertEqual(self.origin_floor(), "1.3.211")

    def test_bad_version_is_refused(self) -> None:
        for version in ("v1.3", "01.3.205", "1.03.205", "1.3.0205"):
            with self.subTest(version=version):
                ran = subprocess.run(["bash", str(SCRIPT), version], capture_output=True, text=True)
                self.assertEqual(ran.returncode, 2)

    def test_large_patch_components_cannot_collapse_to_the_same_integer(self) -> None:
        ran = self.run_script("1.3.10000000000000000000", arg="1.3.9999999999999999999")
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("never moves the ledger", ran.stderr)
        self.assertFalse(self.marker.exists())

    def test_live_version_must_match_before_shell_newline_trimming(self) -> None:
        ran = self.run_script("1.3.205\n")
        self.assertNotEqual(ran.returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_duplicate_live_version_never_reaches_recorder(self) -> None:
        ran = self.run_script("1.3.205", raw=b'{"version":"1.3.206","version":"1.3.205"}')
        self.assertNotEqual(ran.returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_release_sh_requires_ledger_roots_before_tagging(self) -> None:
        source = RELEASE.read_text()
        pre = source.index("for ledger_var in YUETO_ROOT YUELINK_CHECKOUT")
        self.assertLess(pre, source.index("git tag -s "))
        self.assertIn("YUETO_ROOT/scripts/record-yuelink-ledger.sh", source)

    def test_release_sh_hook_is_mandatory_and_fail_closed(self) -> None:
        source = RELEASE.read_text()
        hook = source[source.index("# Mandatory: wait for go-live"):]
        hook = hook.split("\nfi", 1)[0]
        self.assertIn("record-ledger-after-golive.sh", hook)
        self.assertIn("if ! bash", hook)
        self.assertIn("exit 1", hook)
        self.assertNotIn("YUETO_ROOT:-}", hook)

    def test_commit_graph_missing_link_fails_land_ancestry_check(self) -> None:
        yueto = self.dir / "yueto"
        self.g(yueto, "config", "gc.auto", "0")
        self.set_ledger("1.3.209")
        self.git("push", "-q", "origin", "master")
        origin_head = self.g(yueto, "rev-parse", "origin/master")
        self.set_ledger("1.3.210")
        middle = self.g(yueto, "rev-parse", "HEAD")
        self.set_ledger("1.3.211")
        tip = self.g(yueto, "rev-parse", "HEAD")
        self.g(yueto, "commit-graph", "write", "--reachable")
        obj = yueto / ".git" / "objects" / middle[:2] / middle[2:]
        self.assertTrue(obj.is_file(), obj)
        obj.unlink()
        gone = subprocess.run(
            ["git", "-C", str(yueto), "cat-file", "-e", f"{middle}^{{commit}}"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(gone.returncode, 0, gone.stderr)
        lied = subprocess.run(
            ["git", "-C", str(yueto), "merge-base", "--is-ancestor", origin_head, tip],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(lied.returncode, 0, lied.stderr)
        ran = self.run_script("1.3.211", raw=self.signed("1.3.211"), arg="1.3.211", RECORDER_SETS="")
        self.assertNotEqual(ran.returncode, 0)
        self.assertEqual(self.origin_ledger(), "1.3.209")
        self.assertFalse(self.yt_log.exists())

    def test_commit_graph_missing_link_fails_post_push_readback(self) -> None:
        yueto = self.dir / "yueto"
        self.g(yueto, "config", "gc.auto", "0")
        self.set_ledger("1.3.210")
        self.git("push", "-q", "origin", "master")
        stub = yueto / "scripts/yt-push"
        stub.write_text(
            '#!/bin/bash\nset -euo pipefail\nwt=""\n'
            'while [ $# -gt 0 ]; do [ "$1" = --worktree ] && wt="$2"; shift; done\n'
            'echo "$wt" >> "$YT_LOG"\n'
            'git -C "$wt" push -q origin HEAD:master\n'
            'case "$wt" in\n'
            '  */yueto)\n'
            '    other="$(mktemp -d)"\n'
            '    git clone -q "$ORIGIN_YUETO" "$other"\n'
            '    git -C "$other" config user.email t@example.invalid\n'
            '    git -C "$other" config user.name t\n'
            '    git -C "$other" config gpg.format openpgp\n'
            '    git -C "$other" config user.signingkey "$TEST_FPR"\n'
            '    printf "m\\n" > "$other/m.txt"\n'
            '    git -C "$other" add -- m.txt\n'
            '    git -C "$other" commit -q -S -m middle\n'
            '    mid="$(git -C "$other" rev-parse HEAD)"\n'
            '    printf "t\\n" > "$other/t.txt"\n'
            '    git -C "$other" add -- t.txt\n'
            '    git -C "$other" commit -q -S -m tip\n'
            '    git -C "$other" push -q origin HEAD:master\n'
            '    git -C "$wt" fetch -q --no-tags origin master\n'
            '    git -C "$wt" commit-graph write --reachable\n'
            '    rm -f "$wt/.git/objects/${mid:0:2}/${mid:2}"\n'
            '    rm -rf "$other"\n'
            '    ;;\n'
            'esac\n'
        )
        stub.chmod(0o755)
        ran = self.run_script(
            "1.3.211",
            raw=self.signed("1.3.211"),
            arg="1.3.211",
            ORIGIN_YUETO=str(self.origin_yueto),
            TEST_FPR=self.fingerprint,
        )
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("is not on origin/master after yt-push", ran.stderr)
        lied = subprocess.run(
            ["git", "-C", str(yueto), "merge-base", "--is-ancestor", "HEAD", "origin/master"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(lied.returncode, 0, lied.stderr)

    def test_all_merge_base_calls_disable_commit_graph(self) -> None:
        lines = [
            line.strip()
            for line in SCRIPT.read_text(encoding="utf-8").splitlines()
            if "merge-base" in line and not line.lstrip().startswith("#")
        ]
        self.assertTrue(lines)
        for line in lines:
            self.assertIn("-c core.commitGraph=false", line)


if __name__ == "__main__":
    unittest.main()
