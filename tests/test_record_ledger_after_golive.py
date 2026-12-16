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
            '    git -C "$YUETO_ROOT" add -A\n'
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

    def _restore_env(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.dir / "yueto"), *args], check=True,
                       capture_output=True)

    def commit_ledger(self, sign: bool = True) -> None:
        self.git("add", "-A")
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
            **extra,
        }
        return subprocess.run(
            ["bash", str(SCRIPT), arg], env=env, capture_output=True, text=True, timeout=30
        )

    def test_records_once_live_matches_and_reads_back(self) -> None:
        ran = self.run_script("1.3.205")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(self.marker.read_text(), str(ROOT))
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

    def test_unsigned_live_root_never_moves_the_floor(self) -> None:
        fixtures = ROOT / "tests/fixtures"
        before = {p.name: p.read_bytes() for p in fixtures.glob("update-manifest-v1*.json")}
        ran = self.run_script("1.3.205")
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn("advance-replay-floor refused", ran.stderr)
        self.assertEqual({p.name: p.read_bytes() for p in fixtures.glob("update-manifest-v1*.json")}, before)

    def test_signed_newer_live_root_advances_the_floor(self) -> None:
        fixtures = self.dir / "fixtures"
        fixtures.mkdir()
        v210 = (ROOT / "tests/fixtures/update-manifest-v1.3.210.json").read_bytes()
        v211 = (ROOT / "tests/fixtures/update-manifest-v1.3.211.json").read_bytes()
        (fixtures / "update-manifest-v1.json").write_bytes(v210)
        self.set_ledger("1.3.210")
        ran = self.run_script("1.3.211", raw=v211, arg="1.3.211",
                              REPLAY_FLOOR_FIXTURES_DIR=str(fixtures))
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual((fixtures / "update-manifest-v1.json").read_bytes(), v211)
        self.assertEqual((fixtures / "update-manifest-v1.3.210.json").read_bytes(), v210)

    def test_bad_version_is_refused(self) -> None:
        ran = subprocess.run(["bash", str(SCRIPT), "v1.3"], capture_output=True, text=True)
        self.assertEqual(ran.returncode, 2)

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


if __name__ == "__main__":
    unittest.main()
