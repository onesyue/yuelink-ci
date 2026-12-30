#!/usr/bin/env python3
"""Offline behavioral tests; also loaded by the repository policy suite."""

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "reconcile_pin", ROOT / "scripts/reconcile-yuelink-pin.py"
)
assert SPEC and SPEC.loader
pin = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pin)


def _run(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def make_checkout(
    root: Path,
    version: str = "1.2.3",
    *,
    lightweight: bool = False,
    dirty: bool = False,
    extra_commit: bool = False,
    tag_message: str = "release\n",
) -> tuple[Path, str]:
    """Build a local YueLink-shaped checkout. Returns (repo, tagged commit)."""
    repo = root / "yuelink"
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "master"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    _run(repo, "config", "user.email", "lane@example.com")
    _run(repo, "config", "user.name", "Lane Test")
    _run(repo, "config", "commit.gpgsign", "false")
    _run(repo, "config", "core.hooksPath", "/dev/null")
    (repo / "pubspec.yaml").write_text(
        f"name: yuelink\nversion: {version}+7\n", encoding="utf-8"
    )
    _run(repo, "add", "pubspec.yaml")
    _run(repo, "commit", "-q", "-m", "release")
    tagged = "HEAD"
    if extra_commit:
        (repo / "README").write_text("later\n", encoding="utf-8")
        _run(repo, "add", "README")
        _run(repo, "commit", "-q", "-m", "later")
        tagged = "HEAD~1"
    if lightweight:
        _run(repo, "tag", f"v{version}", tagged)
    else:
        _run(repo, "tag", "-a", f"v{version}", "-m", tag_message, tagged)
    if dirty:
        (repo / "pubspec.yaml").write_text(
            "name: yuelink\nversion: 9.9.9\n", encoding="utf-8"
        )
    sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", f"v{version}^{{commit}}"],
        text=True,
    ).strip()
    return repo, sha


class PinPlanTests(unittest.TestCase):
    def setUp(self):
        self.raw = (ROOT / "tests/fixtures/update-manifest-v1.json").read_bytes()
        self.manifest = json.loads(self.raw)
        self.version = self.manifest["version"]
        self.source = self.manifest["sourceCommit"]
        self.checkout = Path("/derived-release-checkout")
        # Keep signed fixture tests reproducible after its normal expiry.
        self.clock = mock.patch.object(pin, "datetime", wraps=datetime)
        clock = self.clock.start()
        clock.now.return_value = datetime.fromisoformat(self.manifest["publishedAt"])
        self.addCleanup(self.clock.stop)
        self.identity = mock.patch.object(
            pin,
            "derive_release_facts",
            return_value=(self.version, self.source),
        )
        self.identity.start()
        self.addCleanup(self.identity.stop)

    def test_verified_exact_bytes_produce_native_command(self):
        result = pin.plan(self.raw, self.checkout)
        self.assertEqual(result["status"], "PLAN_ONLY")
        self.assertEqual(
            result["yuelink"],
            {
                "version": self.version,
                "source_commit": self.source,
                "update_manifest_sha256": hashlib.sha256(self.raw).hexdigest(),
            },
        )
        self.assertEqual(
            result["command_from_yueto_root"].split(),
            [
                "python3",
                "scripts/release-yaml.py",
                "write-yuelink",
                "--version",
                self.version,
                "--source-commit",
                self.source,
                "--update-manifest-sha256",
                hashlib.sha256(self.raw).hexdigest(),
            ],
        )

    def test_byte_hash_is_not_canonical_json_hash(self):
        alternate = json.dumps(self.manifest).encode()
        result = pin.plan(alternate, self.checkout)
        self.assertEqual(
            result["yuelink"]["update_manifest_sha256"],
            hashlib.sha256(alternate).hexdigest(),
        )
        self.assertNotEqual(
            hashlib.sha256(self.raw).hexdigest(),
            result["yuelink"]["update_manifest_sha256"],
        )

    def test_expected_identity_must_match(self):
        cases = [
            {"version": "0.0.0"},
            {"source_commit": "0" * 40},
            {"source_commit": "$(false)"},
            {"update_manifest_sha256": "0" * 64},
        ]
        for kwargs in cases:
            with (
                self.subTest(**kwargs),
                self.assertRaisesRegex(ValueError, "drifts"),
            ):
                pin.plan(self.raw, self.checkout, **kwargs)

    def test_tampering_and_malformed_input_fail(self):
        altered = dict(self.manifest, sourceCommit="0" * 40)
        for raw in [
            b"{}",
            b"not json",
            json.dumps(altered).encode(),
            b"x" * (pin.MAX_BYTES + 1),
        ]:
            with self.subTest(size=len(raw)), self.assertRaises(ValueError):
                pin.plan(raw, self.checkout)

    def test_expired_signed_manifest_fails(self):
        pin.datetime.now.return_value = datetime.fromisoformat(
            self.manifest["expiresAt"]
        )
        with self.assertRaisesRegex(ValueError, "expired"):
            pin.plan(self.raw, self.checkout)

    def test_expired_tuf_lite_expires_at_fails_even_when_expires_at_camel_is_fresh(self):
        manifest = {
            "version": self.version,
            "sourceCommit": self.source,
            "publishedAt": self.manifest["publishedAt"],
            "expiresAt": "2099-01-01T00:00:00Z",
            "expires_at": self.manifest["publishedAt"],
        }
        with (
            mock.patch.object(pin.verifier, "verify", return_value=manifest),
            self.assertRaisesRegex(ValueError, "expires_at has expired"),
        ):
            pin.plan(self.raw, self.checkout)

    def test_cli_rejects_symlink_manifest_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.json"
            real.write_bytes(self.raw)
            link = root / "link.json"
            link.symlink_to(real)
            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                code = pin.main([str(link), "--checkout", str(self.checkout)])
            self.assertEqual(code, 1)
            self.assertEqual(stdout.getvalue(), "")

    def test_future_signed_manifest_fails(self):
        pin.datetime.now.return_value = datetime(2020, 1, 1, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "future"):
            pin.plan(self.raw, self.checkout)

    def test_replay_floor_failure_propagates_without_plan(self):
        with (
            mock.patch.object(pin.verifier, "verify", side_effect=ValueError("replay")),
            self.assertRaisesRegex(ValueError, "replay"),
        ):
            pin.plan(self.raw, self.checkout)

    def test_missing_source_is_not_inferred(self):
        older = dict(self.manifest)
        older.pop("sourceCommit")
        with (
            mock.patch.object(pin.verifier, "verify", return_value=older),
            self.assertRaisesRegex(ValueError, "source"),
        ):
            pin.plan(self.raw, self.checkout)

    def test_cli_success_is_read_only_and_failure_has_no_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "stable.json"
            path.write_bytes(self.raw)
            cases = [
                ([str(path), "--checkout", str(self.checkout)], 0),
                (
                    [
                        str(path),
                        "--checkout",
                        str(self.checkout),
                        "--version",
                        "0.0.0",
                        "--source-commit",
                        self.source,
                    ],
                    1,
                ),
            ]
            for argv, code in cases:
                stdout = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                    result = pin.main(argv)
                self.assertEqual(result, code)
                if code:
                    self.assertEqual(stdout.getvalue(), "")
                else:
                    self.assertEqual(
                        json.loads(stdout.getvalue())["status"], "PLAN_ONLY"
                    )
                self.assertEqual(path.read_bytes(), self.raw)
                self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_missing_file_fails_without_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            stdout = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                code = pin.main(
                    [
                        str(Path(tmp) / "absent"),
                        "--checkout",
                        str(self.checkout),
                    ]
                )
            self.assertEqual(code, 1)
            self.assertEqual(stdout.getvalue(), "")

    def test_json_diagnostics_never_include_input_or_a_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private-manifest"
            argv = [str(path), "--checkout", str(self.checkout)]
            for raw, extra, stage, expected in (
                (None, [], "read", 1),
                (b'{"private":1,"private":2}', [], "plan", 1),
                (b"\xff", [], "plan", 1),
                (self.raw, ["--version", "private-value"], "plan", 1),
                (self.raw, ["--private-argument"], "usage", 2),
                (self.raw, [], "PLAN_ONLY", 0),
            ):
                if raw is not None:
                    path.write_bytes(raw)
                stdout, stderr = io.StringIO(), io.StringIO()
                with (
                    self.subTest(stage=stage, extra=extra),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    code = pin.main(["--json", *argv, *extra])
                    self.assertEqual(code, expected)
                    self.assertEqual(stderr.getvalue(), "")
                    self.assertEqual(
                        json.loads(stdout.getvalue()),
                        {
                            "check": "reconcile-yuelink-pin",
                            "stage": stage,
                            "ok": code == 0,
                            "exit_code": code,
                        },
                    )

    def test_incomplete_verified_manifest_cannot_generate_a_plan(self):
        for invalid in ([], {}, {**self.manifest, "publishedAt": None}):
            with (
                self.subTest(invalid=type(invalid)),
                mock.patch.object(pin.verifier, "verify", return_value=invalid),
                self.assertRaisesRegex(ValueError, "manifest fields"),
            ):
                pin.plan(self.raw, self.checkout)

    def test_checkout_derives_three_facts_without_hand_flags(self):
        self.identity.stop()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo, sha = make_checkout(Path(tmp))
                raw = b'{"schema":"derived"}\n'
                manifest = {
                    "version": "1.2.3",
                    "sourceCommit": sha,
                    "expiresAt": "2099-01-01T00:00:00Z",
                    "publishedAt": self.manifest["publishedAt"],
                }
                digest = hashlib.sha256(raw).hexdigest()
                with mock.patch.object(pin.verifier, "verify", return_value=manifest):
                    result = pin.plan(raw, repo)
                    matched = pin.plan(
                        raw,
                        repo,
                        version="1.2.3",
                        source_commit=sha,
                        update_manifest_sha256=digest,
                    )
                self.assertEqual(result["status"], "PLAN_ONLY")
                self.assertEqual(
                    result["yuelink"],
                    {
                        "version": "1.2.3",
                        "source_commit": sha,
                        "update_manifest_sha256": digest,
                    },
                )
                self.assertEqual(matched["yuelink"], result["yuelink"])
        finally:
            self.identity.start()

    def test_caller_supplied_copy_of_derived_fact_is_refused(self):
        self.identity.stop()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo, sha = make_checkout(Path(tmp))
                raw = b'{"schema":"derived"}\n'
                manifest = {
                    "version": "1.2.3",
                    "sourceCommit": sha,
                    "expiresAt": "2099-01-01T00:00:00Z",
                    "publishedAt": self.manifest["publishedAt"],
                }
                cases = [
                    {"version": "9.9.9"},
                    {"source_commit": "0" * 40},
                    {"update_manifest_sha256": "ab" * 32},
                ]
                for kwargs in cases:
                    with (
                        self.subTest(**kwargs),
                        mock.patch.object(
                            pin.verifier, "verify", return_value=manifest
                        ),
                        self.assertRaisesRegex(ValueError, "drifts"),
                    ):
                        pin.plan(raw, repo, **kwargs)
        finally:
            self.identity.start()

    def test_signed_fixture_must_match_derived_checkout(self):
        self.identity.stop()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                repo, _sha = make_checkout(Path(tmp), version="1.2.3")
                with self.assertRaisesRegex(ValueError, "version"):
                    pin.plan(self.raw, repo)
        finally:
            self.identity.start()

    def test_lightweight_tag_dirty_pubspec_and_moved_head_are_refused(self):
        self.identity.stop()
        try:
            manifest_for = {
                "expiresAt": "2099-01-01T00:00:00Z",
                "publishedAt": self.manifest["publishedAt"],
            }
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                light, light_sha = make_checkout(root / "light", lightweight=True)
                dirty, dirty_sha = make_checkout(root / "dirty", dirty=True)
                moved, moved_sha = make_checkout(root / "moved", extra_commit=True)
                attested, attested_sha = make_checkout(root / "attested")
                _run(attested, "tag", "-d", "v1.2.3")
                _run(
                    attested,
                    "tag",
                    "-a",
                    "v1.2.3",
                    "-m",
                    "note\n\nATTESTED_SOURCE_COMMIT=" + ("0" * 40) + "\n",
                    attested_sha,
                )
                cases = [
                    (light, light_sha, "annotated"),
                    (dirty, dirty_sha, "drifts"),
                    (moved, moved_sha, "drifts"),
                    (attested, attested_sha, "drifts"),
                ]
                for repo, sha, pattern in cases:
                    manifest = {
                        "version": "1.2.3",
                        "sourceCommit": sha,
                        **manifest_for,
                    }
                    with (
                        self.subTest(repo=repo.name),
                        mock.patch.object(
                            pin.verifier, "verify", return_value=manifest
                        ),
                        self.assertRaisesRegex(ValueError, pattern),
                    ):
                        pin.plan(b"{}", repo)
        finally:
            self.identity.start()


def _extract_shell_function(script_text: str, name: str) -> str:
    lines = script_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{name}() {{"))
    captured = [lines[start]]
    if lines[start].rstrip().endswith("}") and "{" in lines[start]:
        # Single-line function definition like `fail() { ...; }`
        if lines[start].count("{") == lines[start].count("}"):
            return lines[start]
    for line in lines[start + 1 :]:
        captured.append(line)
        if line == "}":
            break
    return "\n".join(captured)


class SyncMasterAndPolicyQuickTests(unittest.TestCase):
    GIT_ID = (
        "-c",
        "user.name=Lane",
        "-c",
        "user.email=lane@example.com",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
    )

    def _init_repo_with_origin(self, root: Path, name: str, filename: str) -> tuple[Path, Path]:
        origin = root / f"origin-{name}.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "master", str(origin)],
            check=True,
            capture_output=True,
            text=True,
        )
        clone = root / name
        clone.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "master", str(clone)], check=True)
        _run(clone, "remote", "add", "origin", str(origin))
        (clone / filename).write_text("base\n", encoding="utf-8")
        _run(clone, "add", filename)
        _run(clone, *self.GIT_ID, "commit", "-q", "-m", f"{name} base")
        _run(clone, "push", "-q", "-u", "origin", "master")
        return origin, clone

    def _advance_origin(self, root: Path, origin: Path, tag: str) -> str:
        writer = root / f"writer-{tag}"
        subprocess.run(
            ["git", "clone", "-q", "--local", str(origin), str(writer)],
            check=True,
            capture_output=True,
            text=True,
        )
        (writer / f"{tag}.txt").write_text(f"{tag}\n", encoding="utf-8")
        _run(writer, "add", f"{tag}.txt")
        _run(writer, *self.GIT_ID, "commit", "-q", "-m", f"advance {tag}")
        _run(writer, "push", "-q", "origin", "master")
        return subprocess.check_output(
            ["git", "-C", str(writer), "rev-parse", "HEAD"], text=True
        ).strip()

    def _invoke_sync_master(self, yueto_root: Path, target_repo: Path) -> subprocess.CompletedProcess[str]:
        script_text = (ROOT / "scripts/record-ledger-after-golive.sh").read_text(encoding="utf-8")
        harness = "\n".join(
            [
                "set -euo pipefail",
                _extract_shell_function(script_text, "fail"),
                _extract_shell_function(script_text, "fetch_master"),
                _extract_shell_function(script_text, "sync_master"),
                'sync_master "$1"',
            ]
        )
        return subprocess.run(
            ["bash", "-c", harness, "_", str(target_repo)],
            env={**os.environ, "YUETO_ROOT": str(yueto_root)},
            capture_output=True,
            text=True,
        )

    def test_sync_master_fast_forwards_disjoint_ci_repo_and_preserves_safety_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _origin_yueto, yueto = self._init_repo_with_origin(root, "yueto", "release.yaml")
            origin_ci, ci = self._init_repo_with_origin(root, "yuelink-ci", "README.md")
            new_ci_sha = self._advance_origin(root, origin_ci, "floor-bump")

            # Verify the CI commit SHA does NOT exist in YUETO_ROOT.
            missing_in_yueto = subprocess.run(
                ["git", "-C", str(yueto), "cat-file", "-e", f"{new_ci_sha}^{{commit}}"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(missing_in_yueto.returncode, 0)

            # 1. Dirty CI checkout behind origin/master must fail closed.
            (ci / "README.md").write_text("dirty\n", encoding="utf-8")
            dirty_res = self._invoke_sync_master(yueto, ci)
            self.assertNotEqual(dirty_res.returncode, 0)
            self.assertIn("with local changes", dirty_res.stderr)
            _run(ci, "checkout", "--", "README.md")

            # 2. Non-master CI checkout behind origin/master must fail closed.
            _run(ci, "checkout", "-q", "-b", "lane/side")
            branch_res = self._invoke_sync_master(yueto, ci)
            self.assertNotEqual(branch_res.returncode, 0)
            self.assertIn("not on master", branch_res.stderr)
            _run(ci, "checkout", "-q", "master")

            # 3. Clean master CI checkout behind origin/master fast-forwards cleanly.
            ok_res = self._invoke_sync_master(yueto, ci)
            self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
            head_after = subprocess.check_output(
                ["git", "-C", str(ci), "rev-parse", "HEAD"], text=True
            ).strip()
            self.assertEqual(head_after, new_ci_sha)

            # 4. Ahead local commit on CI master is left untouched.
            (ci / "local.txt").write_text("ahead\n", encoding="utf-8")
            _run(ci, "add", "local.txt")
            _run(ci, *self.GIT_ID, "commit", "-q", "-m", "ahead")
            ahead_sha = subprocess.check_output(
                ["git", "-C", str(ci), "rev-parse", "HEAD"], text=True
            ).strip()
            ahead_res = self._invoke_sync_master(yueto, ci)
            self.assertEqual(ahead_res.returncode, 0, ahead_res.stderr)
            self.assertEqual(
                subprocess.check_output(["git", "-C", str(ci), "rev-parse", "HEAD"], text=True).strip(),
                ahead_sha,
            )

    def test_check_policy_portable_yuelink_resolution_and_quick_git_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            workspace = base / "workspace"
            ci_repo = workspace / "yuelink-ci"
            (ci_repo / "scripts").mkdir(parents=True)
            (ci_repo / ".github/workflows").mkdir(parents=True)
            (ci_repo / "tests").mkdir(parents=True)
            shutil.copy2(ROOT / "scripts/check-policy.sh", ci_repo / "scripts/check-policy.sh")
            (ci_repo / ".github/workflows/policy-ci.yml").write_text("name: Policy\non: push\njobs: {}\n")
            (ci_repo / "scripts/sample.sh").write_text("#!/usr/bin/env bash\necho ok\n")
            (ci_repo / "tests/test_sample.py").write_text(
                "import unittest\nclass SampleTest(unittest.TestCase):\n"
                "    def test_ok(self):\n        self.assertTrue(True)\n"
            )

            bin_dir = base / "bin"
            bin_dir.mkdir()
            trace = base / "trace.jsonl"
            for tool in ("python3", "actionlint", "shellcheck", "sync-build.sh"):
                dest = (ci_repo if tool == "sync-build.sh" else bin_dir) / tool
                dest.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, sys\n"
                    "from pathlib import Path\n"
                    "cmd = [Path(sys.argv[0]).name, *sys.argv[1:]]\n"
                    "if cmd[0] == 'python3':\n"
                    "    if os.environ.get('STUB_PYTHON_CI') == '1':\n"
                    "        raise SystemExit(0)\n"
                    f"    os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n"
                    "if cmd == ['actionlint', '-version']:\n"
                    "    print('1.7.12')\n"
                    "    raise SystemExit(0)\n"
                    "if cmd[0] == 'sync-build.sh' and len(cmd) >= 3:\n"
                    "    cmd.append((Path(cmd[2]) / 'marker').read_text().strip())\n"
                    "with open(os.environ['TRACE'], 'a') as f:\n"
                    "    print(json.dumps(cmd), file=f)\n"
                )
                dest.chmod(0o755)
            (ci_repo / "scripts/check_bot_handle.py").write_text("raise SystemExit(0)\n")

            def make_yuelink(path: Path, label: str, seed: Path | None = None) -> Path:
                if seed is not None:
                    shutil.copytree(seed, path)
                else:
                    path.mkdir(parents=True)
                    subprocess.run(["git", "init", "-q", "-b", "master", str(path)], check=True)
                (path / "marker").write_text(label + "\n")
                _run(path, "add", "marker")
                _run(path, *self.GIT_ID, "commit", "-q", "-m", label)
                _run(path, "update-ref", "refs/remotes/origin/master", "HEAD")
                return path

            sibling_yl = make_yuelink(workspace / "yuelink", "sibling")
            explicit_yl = make_yuelink(base / "explicit-yuelink", "explicit", seed=sibling_yl)
            yueto_yl = make_yuelink(base / "umbrella/yuelink", "yueto-root", seed=sibling_yl)

            base_env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "TRACE": str(trace),
                "GITHUB_ACTIONS": "false",
                "HOME": str(base / "empty-home"),
            }
            base_env.pop("YUELINK_CHECKOUT", None)
            base_env.pop("YUETO_ROOT", None)

            ci_env = {**base_env, "STUB_PYTHON_CI": "1"}

            # 1. Explicit YUELINK_CHECKOUT wins over sibling ../yuelink.
            trace.write_text("")
            res = subprocess.run(
                ["bash", str(ci_repo / "scripts/check-policy.sh"), "ci"],
                cwd=ci_repo,
                env={**ci_env, "YUELINK_CHECKOUT": str(explicit_yl), "YUETO_ROOT": str(base / "umbrella")},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            cmds = [json.loads(line) for line in trace.read_text().splitlines()]
            self.assertTrue(any(c[0] == "sync-build.sh" and c[-1] == "explicit" for c in cmds), cmds)

            # 2. Sibling ../yuelink wins when YUELINK_CHECKOUT is unset.
            trace.write_text("")
            res = subprocess.run(
                ["bash", str(ci_repo / "scripts/check-policy.sh"), "ci"],
                cwd=ci_repo,
                env={**ci_env, "YUETO_ROOT": str(base / "umbrella")},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            cmds = [json.loads(line) for line in trace.read_text().splitlines()]
            self.assertTrue(any(c[0] == "sync-build.sh" and c[-1] == "sibling" for c in cmds), cmds)

            # 3. YUETO_ROOT/yuelink wins when running from an isolated worktree without sibling ../yuelink.
            shutil.rmtree(sibling_yl)
            trace.write_text("")
            res = subprocess.run(
                ["bash", str(ci_repo / "scripts/check-policy.sh"), "ci"],
                cwd=ci_repo,
                env={**ci_env, "YUETO_ROOT": str(yueto_yl.parent)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            cmds = [json.loads(line) for line in trace.read_text().splitlines()]
            self.assertTrue(any(c[0] == "sync-build.sh" and c[-1] == "yueto-root" for c in cmds), cmds)

            # 4. Git quick mode lints only changed shell scripts and runs targeted tests.
            subprocess.run(["git", "init", "-q", "-b", "master", str(ci_repo)], check=True)
            _run(ci_repo, "add", ".")
            _run(ci_repo, *self.GIT_ID, "commit", "-q", "-m", "base")
            _run(ci_repo, "update-ref", "refs/remotes/origin/master", "HEAD")
            (ci_repo / "scripts/sample.sh").write_text("#!/usr/bin/env bash\necho changed\n")
            (ci_repo / "tests/test_sample.py").write_text(
                "import unittest\nclass SampleTest(unittest.TestCase):\n"
                "    def test_changed(self):\n        self.assertEqual(1 + 1, 2)\n"
            )
            trace.write_text("")
            quick_res = subprocess.run(
                ["bash", str(ci_repo / "scripts/check-policy.sh"), "quick"],
                cwd=ci_repo,
                env=base_env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(quick_res.returncode, 0, quick_res.stderr)
            quick_cmds = [json.loads(line) for line in trace.read_text().splitlines()]
            self.assertIn(["shellcheck", "--severity=warning", "scripts/sample.sh"], quick_cmds)
            self.assertFalse(any(c[0] == "actionlint" for c in quick_cmds), quick_cmds)
            self.assertIn("Ran 1 test", quick_res.stderr)


if __name__ == "__main__":
    unittest.main()
