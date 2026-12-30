"""Regression tests for EVO-185 release script, ledger, and manifest review."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


verifier = _load("evo185_verify_update_manifest", "scripts/verify-update-manifest.py")
closure = _load("evo185_verify_release_closure", "scripts/verify-release-closure.py")
released = _load("evo185_verify_released_version", "scripts/verify-released-version.py")
reconcile = _load("evo185_reconcile_yuelink_pin", "scripts/reconcile-yuelink-pin.py")
gh_retry = _load("evo185_gh_read_retry", "scripts/gh-read-retry.py")

if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import release_candidate as candidate  # noqa: E402


def _extract_shell_function(script_text: str, name: str) -> str:
    start = script_text.index(f"{name}() {{")
    line_end = script_text.index("\n", start)
    first_line = script_text[start:line_end]
    if first_line.rstrip().endswith("}"):
        return first_line + "\n"
    end = script_text.index("\n}\n", start) + len("\n}\n")
    return script_text[start:end]


class RecordLedgerLaneAndSignatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        gpg = shutil.which("gpg")
        if gpg is None:
            raise AssertionError("gpg is required for signed ledger tests")
        cls._gpg_owner = tempfile.TemporaryDirectory()
        home = Path(cls._gpg_owner.name) / "gnupg"
        home.mkdir(mode=0o700)
        cls.gpg_env = {"GNUPGHOME": str(home)}
        subprocess.run(
            [
                gpg, "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
                "--quick-generate-key", "EVO185 Test <evo185@example.invalid>",
                "ed25519", "sign", "0",
            ],
            env={**os.environ, **cls.gpg_env},
            check=True,
            capture_output=True,
            text=True,
        )
        listing = subprocess.run(
            [gpg, "--batch", "--with-colons", "--list-secret-keys"],
            env={**os.environ, **cls.gpg_env},
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        cls.fingerprint = next(
            line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:")
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._gpg_owner.cleanup()

    def _git(self, repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
        run_env = {**os.environ, **self.gpg_env, **(env or {})}
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            env=run_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_wait_lane_checks_waits_for_in_progress_runs_and_fails_on_red(self) -> None:
        script_text = (ROOT / "scripts/record-ledger-after-golive.sh").read_text(encoding="utf-8")
        wait_fn = _extract_shell_function(script_text, "wait_lane_checks")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            self._git(repo, "init", "-q", "-b", "master")
            self._git(repo, "remote", "add", "origin", "https://github.com/onesyue/yuelink-ci.git")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            state_file = root / "poll.count"
            state_file.write_text("0", encoding="utf-8")
            fake_gh = bin_dir / "gh"
            fake_gh.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, subprocess, sys\n"
                "from pathlib import Path\n"
                "p = Path(os.environ['STATE_FILE'])\n"
                "n = int(p.read_text()) + 1\n"
                "p.write_text(str(n))\n"
                "mode = os.environ['MODE']\n"
                "if mode == 'mixed_then_green':\n"
                "    runs = [\n"
                "        {'status': 'completed', 'conclusion': 'success'},\n"
                "        {'status': 'in_progress' if n == 1 else 'completed', 'conclusion': '' if n == 1 else 'success'},\n"
                "    ]\n"
                "elif mode == 'mixed_with_failure':\n"
                "    runs = [\n"
                "        {'status': 'completed', 'conclusion': 'failure'},\n"
                "        {'status': 'in_progress', 'conclusion': ''},\n"
                "    ]\n"
                "else:\n"
                "    runs = []\n"
                "jq_expr = sys.argv[sys.argv.index('--jq') + 1]\n"
                "out = subprocess.check_output(['jq', '-r', jq_expr], input=json.dumps(runs), text=True)\n"
                "sys.stdout.write(out)\n",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            harness = f"set -euo pipefail\n{wait_fn}\nwait_lane_checks \"$1\" \"$2\" \"$3\"\n"

            env_base = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "STATE_FILE": str(state_file),
                "LANE_CHECK_WAIT_SECONDS": "2",
                "LANE_CHECK_POLL_SECONDS": "0",
            }
            # 1. Mixed completed+in_progress MUST NOT return early on poll 1; must poll twice.
            res = subprocess.run(
                ["bash", "-c", harness, "_", str(repo), "lane/replay-floor-v1.3.287", "a" * 40],
                env={**env_base, "MODE": "mixed_then_green"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(int(state_file.read_text()), 2)

            # 2. Mixed failure+in_progress fails immediately on poll 1.
            state_file.write_text("0", encoding="utf-8")
            res = subprocess.run(
                ["bash", "-c", harness, "_", str(repo), "lane/replay-floor-v1.3.287", "a" * 40],
                env={**env_base, "MODE": "mixed_with_failure"},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(int(state_file.read_text()), 1)

    def test_land_switches_to_sha_scoped_lane_after_replay_without_deadlock(self) -> None:
        script_text = (ROOT / "scripts/record-ledger-after-golive.sh").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "github.com/onesyue/yuelink-ci.git"
            bare.parent.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(bare)], check=True)
            ci = root / "ci"
            subprocess.run(["git", "clone", "-q", str(bare), str(ci)], check=True, capture_output=True)
            for k, v in (
                ("user.email", "evo185@example.invalid"),
                ("user.name", "EVO185 Test"),
                ("gpg.format", "openpgp"),
                ("user.signingkey", self.fingerprint),
            ):
                self._git(ci, "config", k, v)
            (ci / "tests/fixtures").mkdir(parents=True)
            (ci / "tests/fixtures/update-manifest-v1.json").write_text('{"version":"1.3.210"}\n')
            self._git(ci, "checkout", "-q", "-b", "master")
            self._git(ci, "add", "-A")
            self._git(ci, "commit", "-q", "-S", "-m", "base")
            self._git(ci, "push", "-q", "origin", "master")

            # Commit floor bump locally and push stale lane/replay-floor-v1.3.211.
            (ci / "tests/fixtures/update-manifest-v1.json").write_text('{"version":"1.3.211"}\n')
            self._git(ci, "add", "tests/fixtures/update-manifest-v1.json")
            self._git(ci, "commit", "-q", "-S", "-m", "floor 1.3.211")
            stale_sha = self._git(ci, "rev-parse", "HEAD")
            self._git(ci, "push", "-q", "origin", f"{stale_sha}:refs/heads/lane/replay-floor-v1.3.211")

            # Advance origin/master independently so land() must replay.
            other = root / "other"
            subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True, capture_output=True)
            for k, v in (
                ("user.email", "evo185@example.invalid"),
                ("user.name", "EVO185 Test"),
                ("gpg.format", "openpgp"),
                ("user.signingkey", self.fingerprint),
            ):
                self._git(other, "config", k, v)
            (other / "other.txt").write_text("concurrent\n")
            self._git(other, "add", "other.txt")
            self._git(other, "commit", "-q", "-S", "-m", "concurrent")
            self._git(other, "push", "-q", "origin", "master")

            # origin URL contains github.com/onesyue/yuelink-ci.git so land() enters the GitHub lane check path.

            bin_dir = root / "bin"
            bin_dir.mkdir()
            lane_log = root / "lane.log"
            fake_gh = bin_dir / "gh"
            fake_gh.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "with open(os.environ['LANE_LOG'], 'a') as f:\n"
                "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
                "print('success')\n",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            yt_push = root / "yt-push"
            yt_push.write_text(
                "#!/bin/bash\n"
                "wt=\"\"\n"
                "while [ $# -gt 0 ]; do [ \"$1\" = --worktree ] && wt=\"$2\"; shift; done\n"
                "git -C \"$wt\" push -q origin HEAD:master\n",
                encoding="utf-8",
            )
            yt_push.chmod(0o755)

            harness = "\n".join([
                "set -euo pipefail",
                "GIT_HTTP_CONNECT_TIMEOUT_SECONDS=15",
                "GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND=1024",
                "GIT_HTTP_LOW_SPEED_TIME_SECONDS=20",
                f"yt_push={yt_push}",
                _extract_shell_function(script_text, "fail"),
                _extract_shell_function(script_text, "fetch_master"),
                _extract_shell_function(script_text, "only_paths_changed"),
                _extract_shell_function(script_text, "all_signed"),
                _extract_shell_function(script_text, "wait_lane_checks"),
                _extract_shell_function(script_text, "land"),
                'land "$1" "replay floor" "lane/replay-floor-v1.3.211" floor',
            ])
            res = subprocess.run(
                ["bash", "-c", harness, "_", str(ci)],
                env={
                    **os.environ,
                    **self.gpg_env,
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "LANE_LOG": str(lane_log),
                },
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            replayed_sha = self._git(ci, "rev-parse", "HEAD")
            self.assertNotEqual(replayed_sha, stale_sha)
            # Original stale lane ref was preserved untouched (no force push).
            self.assertEqual(
                self._git(bare, "rev-parse", "refs/heads/lane/replay-floor-v1.3.211"),
                stale_sha,
            )
            # SHA-scoped lane ref was pushed and checked.
            scoped_branch = f"lane/replay-floor-v1.3.211-{replayed_sha[:12]}"
            self.assertEqual(
                self._git(bare, "rev-parse", f"refs/heads/{scoped_branch}"),
                replayed_sha,
            )
            self.assertIn(f"--branch {scoped_branch} --commit {replayed_sha}", lane_log.read_text())
            self.assertEqual(self._git(bare, "rev-parse", "refs/heads/master"), replayed_sha)

    def test_unsigned_release_yaml_or_deleted_fragment_fails_closed(self) -> None:
        script_text = (ROOT / "scripts/record-ledger-after-golive.sh").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True)
            yueto = root / "yueto"
            yueto.mkdir()
            self._git(yueto, "init", "-q", "-b", "master")
            for k, v in (
                ("user.email", "evo185@example.invalid"),
                ("user.name", "EVO185 Test"),
                ("gpg.format", "openpgp"),
                ("user.signingkey", self.fingerprint),
            ):
                self._git(yueto, "config", k, v)
            (yueto / "release").mkdir()
            text = "schema: 2\nyuelink:\n  version: 1.3.286\n"
            (yueto / "release.yaml").write_text(text)
            (yueto / "release/yuelink.yaml").write_text(text)
            self._git(yueto, "add", "--", "release.yaml", "release/yuelink.yaml")
            self._git(yueto, "commit", "-q", "-S", "-m", "signed base")
            self._git(yueto, "remote", "add", "origin", str(origin))
            self._git(yueto, "push", "-q", "origin", "master")

            harness = "\n".join([
                "set -euo pipefail",
                f"YUETO_ROOT={yueto}",
                "GIT_HTTP_CONNECT_TIMEOUT_SECONDS=15",
                "GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND=1024",
                "GIT_HTTP_LOW_SPEED_TIME_SECONDS=20",
                _extract_shell_function(script_text, "fail"),
                _extract_shell_function(script_text, "fetch_master"),
                _extract_shell_function(script_text, "ledger_version_from_files"),
                _extract_shell_function(script_text, "local_ledger"),
                _extract_shell_function(script_text, "origin_ledger"),
                '"$1"',
            ])

            # 1. Uncommitted deletion of release/yuelink.yaml must fail local_ledger.
            (yueto / "release/yuelink.yaml").unlink()
            res = subprocess.run(
                ["bash", "-c", harness, "_", "local_ledger"],
                env={**os.environ, **self.gpg_env},
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("uncommitted changes", res.stderr)
            self._git(yueto, "checkout", "--", "release/yuelink.yaml")

            # 2. Unsigned commit touching ONLY release.yaml (not release/yuelink.yaml) must fail both.
            (yueto / "release.yaml").write_text(text + "# unsigned tamper\n")
            self._git(yueto, "add", "--", "release.yaml")
            self._git(yueto, "commit", "-q", "--no-gpg-sign", "-m", "unsigned release.yaml")
            self._git(yueto, "push", "-q", "origin", "master")
            for fn in ("local_ledger", "origin_ledger"):
                with self.subTest(fn=fn):
                    res = subprocess.run(
                        ["bash", "-c", harness, "_", fn],
                        env={**os.environ, **self.gpg_env},
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(res.returncode, 0)
                    self.assertIn("no good signature", res.stderr)


class ReleaseShAndManifestReviewTests(unittest.TestCase):
    def test_release_sh_preflight_requires_yt_push_git_dir_and_master_attestation(self) -> None:
        source = (ROOT / "release.sh").read_text(encoding="utf-8")
        tag_pos = source.index("git tag -s ")
        self.assertLess(source.index('"$YUETO_ROOT/scripts/yt-push"'), tag_pos)
        self.assertLess(source.index('git -C "$YUETO_ROOT" rev-parse --git-dir'), tag_pos)
        self.assertIn('.head_branch == \\"master\\"', source)
        self.assertIn('.path == \\".github/workflows/source-attestation.yml\\"', source)
        self.assertNotIn("并归档旧根", source)

    def test_reconcile_pin_rejects_expired_tuf_expires_at(self) -> None:
        raw = (ROOT / "tests/fixtures/update-manifest-v1.json").read_bytes()
        manifest = json.loads(raw)
        published_dt = datetime.fromisoformat(manifest["publishedAt"].replace("Z", "+00:00"))
        short_expiry = (published_dt + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest_with_tuf = {**manifest, "expires_at": short_expiry}

        with (
            mock.patch.object(reconcile, "derive_release_facts", return_value=(manifest["version"], manifest["sourceCommit"])),
            mock.patch.object(reconcile.verifier, "verify", return_value=manifest_with_tuf) as mock_verify,
            mock.patch.object(reconcile, "datetime", wraps=datetime) as clock,
        ):
            # At short_expiry (well before expiresAt), plan() must refuse.
            clock.now.return_value = published_dt + timedelta(days=2)
            with self.assertRaisesRegex(ValueError, "expires_at has expired"):
                reconcile.plan(raw, Path("/checkout"))
            self.assertEqual(mock_verify.call_args.kwargs.get("valid_at"), published_dt + timedelta(days=2))

            # Before short_expiry, plan() succeeds.
            clock.now.return_value = published_dt + timedelta(days=1)
            planned = reconcile.plan(raw, Path("/checkout"))
            self.assertEqual(planned["status"], "PLAN_ONLY")

    def test_manifest_utc_timestamp_rejects_non_canonical_iso_variants(self) -> None:
        for bad in (
            "2026-12-30 18:25:27Z",
            "20261230T182527Z",
            "2026-12-30Z",
            "2026-12-30T18:25:27,500Z",
            "2026-W53-3T18:25:27Z",
            "2026-12-30T18:25:27+00:00Z",
        ):
            with self.subTest(bad=bad), self.assertRaises(verifier.ManifestError):
                verifier._utc_timestamp(bad, "publishedAt")
        self.assertEqual(
            verifier._utc_timestamp("2026-12-30T18:25:27Z", "publishedAt"),
            datetime(2026, 12, 30, 18, 25, 27, tzinfo=timezone.utc),
        )
        self.assertEqual(
            verifier._utc_timestamp("2026-12-30T18:25:27.123456Z", "publishedAt"),
            datetime(2026, 12, 30, 18, 25, 27, 123456, tzinfo=timezone.utc),
        )

    def test_release_closure_rejects_off_origin_redirect_and_oversized_payload(self) -> None:
        asset_url = f"https://{verifier.ASSET_HOST}/v1.3.286/YueLink-1.3.286-SHA256SUMS"

        class FakeResp(io.BytesIO):
            def __init__(self, final_url: str) -> None:
                super().__init__(b"ok")
                self._final_url = final_url
                self.closed_called = False

            def geturl(self) -> str:
                return self._final_url

            def close(self) -> None:
                self.closed_called = True
                super().close()

        for bad_redirect in (
            f"http://{verifier.ASSET_HOST}/v1.3.286/YueLink-1.3.286-SHA256SUMS",
            "https://evil.example/payload.bin",
            f"https://{verifier.ASSET_HOST}:8443/v1.3.286/file",
            f"https://{verifier.ASSET_HOST}/v1.3.286/file?sig=1",
        ):
            fake = FakeResp(bad_redirect)
            with (
                self.subTest(bad_redirect=bad_redirect),
                mock.patch.object(closure.urllib.request, "urlopen", return_value=fake),
                self.assertRaisesRegex(ValueError, "redirect target"),
            ):
                closure._open(asset_url)
            self.assertTrue(fake.closed_called)

        with self.assertRaisesRegex(ValueError, "size limit"):
            closure._sha256_of_stream(io.BytesIO(b"x" * 17), max_bytes=16)

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(closure, "MAX_PAYLOAD_BYTES", 16),
            mock.patch.object(closure, "_open", return_value=io.BytesIO(b"x" * 17)),
            self.assertRaisesRegex(ValueError, "size limit"),
        ):
            closure._stream_url_to_path(asset_url, Path(tmp) / "out.bin")

    def test_verify_released_version_enforces_floor_generation_and_unique_path_flags(self) -> None:
        base = json.loads((ROOT / "tests/fixtures/update-manifest-v1.json").read_bytes())
        prev_with_gen = {**base, "generation": 5}
        floor_regressed = {**base, "generation": 4}
        floor_omitted = dict(base)
        floor_omitted.pop("generation", None)

        for candidate_floor in (floor_regressed, floor_omitted):
            with self.subTest(gen=candidate_floor.get("generation")):
                with self.assertRaises(released.ReleaseVerificationError) as ctx:
                    released.floor_did_not_regress(candidate_floor, prev_with_gen)
                self.assertEqual(ctx.exception.code, "floor_regressed")

        # Forward or equal generation passes.
        released.floor_did_not_regress({**base, "generation": 5}, prev_with_gen)
        released.floor_did_not_regress({**base, "generation": 6}, prev_with_gen)

        # Duplicate path flags are refused as usage errors.
        for dup in (
            ["--version", "1.3.286", "--manifest", "a", "--manifest", "b", "--artifact-root", "d"],
            ["--version", "1.3.286", "--manifest", "a", "--artifact-root", "d", "--artifact-root", "e"],
            ["--version", "1.3.286", "--live", "--floor", "a", "--floor", "b"],
            ["--version", "1.3.286", "--live", "--previous-floor", "a", "--previous-floor", "b"],
        ):
            with self.subTest(dup=dup), mock.patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(released._parse(dup), 2)

    def test_gh_read_retry_rejects_api_path_traversal(self) -> None:
        for bad_endpoint in (
            "repos/onesyue/yuelink-ci/../../other/repo/secrets",
            "repos/onesyue/yuelink-ci/actions/../secrets",
            "repos/onesyue/yuelink-ci/./actions/runs",
            "repos/onesyue/yuelink-ci//actions/runs",
            "repos/onesyue/yuelink-ci/%2e%2e/other/repo",
            "repos/onesyue/yuelink-ci/actions%2fruns",
        ):
            with self.subTest(bad_endpoint=bad_endpoint), self.assertRaises(ValueError):
                gh_retry.validate(["gh", "api", bad_endpoint])
        self.assertIsNone(
            gh_retry.validate([
                "gh", "api",
                "repos/onesyue/yuelink-ci/actions/workflows/source-attestation.yml/runs?event=workflow_dispatch&per_page=100",
            ])
        )

    def test_release_candidate_pages_is_bounded(self) -> None:
        full_page = {"workflow_runs": [{"id": 1}] * candidate.PAGE_SIZE}
        with (
            mock.patch.object(candidate, "PAGE_LIMIT", 2),
            mock.patch.object(candidate, "github", return_value=full_page) as mock_gh,
            self.assertRaises(candidate.ReceiptError) as ctx,
        ):
            list(candidate.pages("workflows/release-dry-run.yml/runs", "workflow_runs"))
        self.assertEqual(ctx.exception.issue, "pagination_exceeded")
        self.assertEqual(mock_gh.call_count, 2)

    def test_r2_lock_attestation_rejects_leading_zero_version(self) -> None:
        for bad_version in ("01.3.287", "1.03.287", "1.3.0287"):
            with self.subTest(bad_version=bad_version):
                res = subprocess.run(
                    [
                        "bash",
                        str(ROOT / "scripts/create-r2-lock-attestation.sh"),
                        bad_version,
                        "a" * 40,
                        "b" * 64,
                        "c" * 40,
                        "12345",
                        "d" * 64,
                        "/tmp/nonexistent-r2-lock-proof.json",
                    ],
                    env={
                        **os.environ,
                        "GH_TOKEN": "stub",
                        "CLOUDFLARE_R2_CONFIG_TOKEN": "stub",
                        "GITHUB_REPOSITORY": "onesyue/yuelink-ci",
                        "GITHUB_SHA": "c" * 40,
                        "GITHUB_REF": "refs/heads/master",
                        "GITHUB_RUN_ID": "99",
                        "GITHUB_RUN_ATTEMPT": "1",
                    },
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(res.returncode, 2)


if __name__ == "__main__":
    unittest.main()
