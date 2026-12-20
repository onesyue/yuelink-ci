"""The candidate generator attaches rollout keys only when asked."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/apply-update-rollout.py"


def load():
    spec = importlib.util.spec_from_file_location("apply_update_rollout", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


APPLY = load()


class ApplyUpdateRolloutTest(unittest.TestCase):
    def manifest(self) -> dict:
        raw = json.loads(
            (ROOT / "tests/fixtures/update-manifest-v1.json").read_text()
        )
        raw.pop("sig", None)
        return raw

    def test_unset_values_do_not_rewrite_the_candidate(self) -> None:
        original = {"schemaVersion": 1, "platforms": {"ios": {}}}
        self.assertFalse(
            APPLY.apply_rollout(
                original, salt=None, percent=None, force_platforms=None
            )
        )
        self.assertNotIn("rollout", original)
        self.assertNotIn("forcePlatforms", original)

    def test_percent_and_platforms_are_attached_and_checked(self) -> None:
        manifest = self.manifest()
        self.assertTrue(
            APPLY.apply_rollout(
                manifest,
                salt="cohort",
                percent="0",
                force_platforms=["ios"],
            )
        )
        APPLY.load_verifier(ROOT / "scripts/verify-update-manifest.py")._validate_rollout_extension(
            manifest
        )
        self.assertEqual(manifest["rollout"], {"salt": "cohort", "percent": 0})
        self.assertEqual(manifest["forcePlatforms"], ["ios"])
        with self.assertRaises(ValueError):
            APPLY.apply_rollout(
                self.manifest(), salt="cohort", percent=None, force_platforms=None
            )
        with self.assertRaises(ValueError):
            APPLY.apply_rollout(
                self.manifest(), salt="cohort", percent="101", force_platforms=None
            )
        with self.assertRaisesRegex(ValueError, "forcePlatforms"):
            bad = self.manifest()
            APPLY.apply_rollout(
                bad, salt="cohort", percent="10", force_platforms=["missing"]
            )
            APPLY.load_verifier(
                ROOT / "scripts/verify-update-manifest.py"
            )._validate_rollout_extension(bad)

    def run_cli(
        self, overrides: dict[str, str], *args: str, before: bytes | None = None,
    ) -> tuple[subprocess.CompletedProcess, bytes, bytes]:
        env = {key: value for key, value in os.environ.items() if key not in {
            "YUELINK_UPDATE_ROLLOUT_SALT", "YUELINK_UPDATE_ROLLOUT_PERCENT",
            "YUELINK_UPDATE_FORCE_PLATFORMS",
        }}
        env.update(overrides)
        if before is None:
            before = (ROOT / "tests/fixtures/update-manifest-v1.json").read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candidate.json"
            path.write_bytes(before)
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--manifest", str(path), *args],
                env=env, capture_output=True, text=True, check=False,
            )
            return completed, before, path.read_bytes()

    def test_cli_leaves_bytes_alone_without_environment(self) -> None:
        with mock.patch.dict(os.environ, {
            "YUELINK_UPDATE_ROLLOUT_SALT": "ambient",
            "YUELINK_UPDATE_ROLLOUT_PERCENT": "25",
            "YUELINK_UPDATE_FORCE_PLATFORMS": "ios",
        }):
            completed, before, after = self.run_cli({})
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((completed.stdout, completed.stderr), ("", ""))
        self.assertEqual(before, after)

    def test_json_reports_actual_changes_and_percent_without_salt(self) -> None:
        candidate = b'{ "version": "1.0.0", "platforms": {"ios": {}} }'
        for percent in (None, "0", "100", "100"):
            args = ["--salt", "private-cohort", "--percent", percent] if percent else []
            run, before, after = self.run_cli({}, "--json", *args, before=candidate)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(run.stderr, "")
            self.assertNotIn("private-cohort", run.stdout)
            self.assertEqual(json.loads(run.stdout), {
                "ok": True, "issues": [], "version": "1.0.0",
                "percent": int(percent or 100), "changed": before != after,
            })
            if percent is None:
                self.assertEqual(before, after)
            else:
                self.assertEqual(json.loads(after)["rollout"]["percent"], int(percent))
            candidate = after

    def test_json_refuses_bad_candidate_or_rollout_without_writes(self) -> None:
        for raw in (
            b"{", b"[]", b"{}", b'{"version":false}', b'{"version":"1.2.3-beta"}',
            b'{"version":"01.0.0"}', b'{"version":"1.2"}', b'{"version":"1.2.3","x":NaN}',
            b'{"version":"1.2.3","version":"1.2.4"}', b'{"version":"1.2.3","x":"\\ud800"}',
            b'{"version":"1.2.3","rollout":{"salt":"x"}}',
        ):
            with self.subTest(raw=raw):
                run, before, after = self.run_cli(
                    {}, "--json", "--salt", "cohort", "--percent", "20", before=raw,
                )
                self.assertEqual(run.returncode, 1, run.stderr)
                self.assertEqual(run.stderr, "")
                self.assertFalse(json.loads(run.stdout)["ok"])
                self.assertTrue(json.loads(run.stdout)["issues"])
                self.assertEqual(before, after)

    def test_json_usage_error(self) -> None:
        run = subprocess.run([sys.executable, str(SCRIPT), "--json"], capture_output=True, check=False)
        self.assertEqual(run.returncode, 2)
        self.assertEqual(run.stderr, b"")
        self.assertEqual(json.loads(run.stdout)["issues"], ["invalid_arguments"])

    def test_json_incomplete_verifier_leaves_candidate_unchanged(self) -> None:
        run, before, after = self.run_cli(
            {}, "--json", "--verifier", str(ROOT / "scripts/constants.py"),
            "--salt", "cohort", "--percent", "1",
        )
        self.assertEqual(run.returncode, 1)
        self.assertEqual(run.stderr, "")
        self.assertEqual(json.loads(run.stdout)["issues"], ["verifier_unavailable"])
        self.assertEqual(before, after)

    def test_cli_applies_explicit_environment(self) -> None:
        completed, before, after = self.run_cli({
            "YUELINK_UPDATE_ROLLOUT_SALT": "cohort",
            "YUELINK_UPDATE_ROLLOUT_PERCENT": "10",
            "YUELINK_UPDATE_FORCE_PLATFORMS": "ios",
        })
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotEqual(before, after)
        manifest = json.loads(after)
        self.assertEqual(manifest["rollout"], {"salt": "cohort", "percent": 10})
        self.assertEqual(manifest["forcePlatforms"], ["ios"])

    def test_cli_invalid_environment_never_rewrites_candidate(self) -> None:
        for overrides in (
            {"YUELINK_UPDATE_ROLLOUT_SALT": "cohort"},
            {"YUELINK_UPDATE_ROLLOUT_SALT": "cohort", "YUELINK_UPDATE_ROLLOUT_PERCENT": "101"},
            {"YUELINK_UPDATE_FORCE_PLATFORMS": "missing"},
            {"YUELINK_UPDATE_FORCE_PLATFORMS": "ios,ios"},
        ):
            with self.subTest(overrides=overrides):
                completed, before, after = self.run_cli(overrides)
                self.assertNotEqual(completed.returncode, 0)
                self.assertEqual(before, after)


class ForcePolicyTest(unittest.TestCase):
    def manifest(self, version: str) -> dict:
        raw = json.loads(
            (ROOT / "tests/fixtures/update-manifest-v1.json").read_text()
        )
        raw.pop("sig", None)
        raw.pop("force", None)
        raw.pop("forceReason", None)
        raw["version"] = version
        return raw

    def write_policy(self, directory: str, value) -> Path:
        path = Path(directory) / "update-force.json"
        path.write_text(json.dumps(value))
        return path

    def test_no_committed_force_policy(self) -> None:
        # Owner rule 2026-11-13: releases are never forced on any platform.
        # A forced release needs a reviewed policy file added back explicitly.
        self.assertFalse((ROOT / "policy/update-force.json").exists())
        self.assertIsNone(APPLY.load_force_policy(ROOT / "policy/update-force.json"))

    def test_missing_policy_changes_nothing(self) -> None:
        manifest = self.manifest("1.3.176")
        self.assertIsNone(APPLY.load_force_policy(Path("/nonexistent/x.json")))
        self.assertFalse(APPLY.apply_force_policy(manifest, None))
        self.assertNotIn("force", manifest)

    def test_policy_applies_only_to_its_version(self) -> None:
        policy = {"version": "1.3.176", "force": "hard", "forceReason": "security"}
        other = self.manifest("1.3.177")
        self.assertFalse(APPLY.apply_force_policy(other, policy))
        self.assertNotIn("force", other)
        same = self.manifest("1.3.176")
        self.assertTrue(APPLY.apply_force_policy(same, policy))
        self.assertEqual((same["force"], same["forceReason"]), ("hard", "security"))
        self.assertNotIn("forcePlatforms", same)
        APPLY.load_verifier(
            ROOT / "scripts/verify-update-manifest.py"
        )._validate_rollout_extension(same)

    def test_invalid_policy_is_rejected(self) -> None:
        bad_values = (
            [],
            {"version": "1.3.176", "force": "hard"},
            {"version": "1.3.176", "force": "hard", "forceReason": "重要修复"},
            {"version": "1.3.176", "force": "always", "forceReason": "security"},
            {"version": "v1.3.176", "force": "hard", "forceReason": "security"},
            {"version": "1.03.176", "force": "hard", "forceReason": "security"},
            {"version": "1.3.176", "force": [], "forceReason": "security"},
            {"version": "1.3.176", "force": "hard", "forceReason": {}},
            {"version": "1.3.176", "force": "hard", "forceReason": "security", "x": 1},
        )
        with tempfile.TemporaryDirectory() as directory:
            for value in bad_values:
                with self.subTest(value=value), self.assertRaises(ValueError):
                    APPLY.load_force_policy(self.write_policy(directory, value))

    def test_existing_force_keys_are_not_overwritten(self) -> None:
        manifest = self.manifest("1.3.176")
        manifest["force"] = "soft"
        with self.assertRaises(ValueError):
            APPLY.apply_force_policy(
                manifest,
                {"version": "1.3.176", "force": "hard", "forceReason": "security"},
            )

    def test_duplicate_policy_key_is_not_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "force.json"
            path.write_text('{"version":"1.2.3","force":"soft","force":"hard","forceReason":"security"}')
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                APPLY.load_force_policy(path)

    def run_cli(self, version: str, policy) -> tuple[subprocess.CompletedProcess, bytes, bytes]:
        env = {key: value for key, value in os.environ.items() if not key.startswith(
            "YUELINK_UPDATE_"
        )}
        before_value = self.manifest(version)
        before = json.dumps(before_value).encode()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candidate.json"
            path.write_bytes(before)
            policy_path = self.write_policy(directory, policy)
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--manifest", str(path),
                 "--force-policy", str(policy_path)],
                env=env, capture_output=True, text=True, check=False,
            )
            return completed, before, path.read_bytes()

    def test_cli_attaches_global_hard_for_matching_version(self) -> None:
        policy = {"version": "1.3.176", "force": "hard", "forceReason": "security"}
        completed, before, after = self.run_cli("1.3.176", policy)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        manifest = json.loads(after)
        self.assertEqual(manifest["force"], "hard")
        self.assertEqual(manifest["forceReason"], "security")
        self.assertNotIn("forcePlatforms", manifest)
        completed, before, after = self.run_cli("1.3.177", policy)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(before, after)

    def test_cli_invalid_policy_never_rewrites_candidate(self) -> None:
        completed, before, after = self.run_cli(
            "1.3.176", {"version": "1.3.176", "force": "hard", "forceReason": "x"}
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(before, after)
