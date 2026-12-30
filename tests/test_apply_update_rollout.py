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

    def test_validate_candidate_accepts_optional_tuf_lite_fields_and_rejects_bad_values(self) -> None:
        valid = self.manifest()
        APPLY.validate_candidate(valid)
        valid_tuf = {
            **valid,
            "generation": 12,
            "expires_at": valid["expiresAt"],
        }
        APPLY.validate_candidate(valid_tuf)
        for bad_gen in (0, -1, True, "1", None):
            with self.subTest(bad_gen=bad_gen), self.assertRaisesRegex(ValueError, "generation"):
                APPLY.validate_candidate({**valid, "generation": bad_gen})
        for bad_exp in (
            valid["publishedAt"],
            "2026-01-01T00:00:00Z",
            "2027-01-01",
            "2027-W02-3T00:00:00Z",
            "2027-01-15 00:00:00Z",
            "2027-06-01T00:00:00Z",
            123,
        ):
            with self.subTest(bad_exp=bad_exp), self.assertRaisesRegex(ValueError, "expires_at"):
                APPLY.validate_candidate({**valid, "expires_at": bad_exp})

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
        with self.assertRaises(ValueError):
            bad = self.manifest()
            APPLY.apply_rollout(
                bad, salt="cohort", percent="10", force_platforms=["missing"]
            )
            APPLY.load_verifier(
                ROOT / "scripts/verify-update-manifest.py"
            )._validate_rollout_extension(bad)

    def run_cli(self, overrides: dict[str, str], *args: str, raw: bytes | None = None,
                policy: bytes | None = None) -> tuple[subprocess.CompletedProcess, bytes, bytes]:
        env = {key: value for key, value in os.environ.items() if key not in {
            "YUELINK_UPDATE_ROLLOUT_SALT", "YUELINK_UPDATE_ROLLOUT_PERCENT",
            "YUELINK_UPDATE_FORCE_PLATFORMS",
        }}
        env.update(overrides)
        before = json.dumps(self.manifest()).encode() if raw is None else raw
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "candidate.json"
            path.write_bytes(before)
            if policy is not None:
                policy_path = Path(directory) / "private-marker.json"
                policy_path.write_bytes(policy)
                args = (*args, "--force-policy", str(policy_path))
            completed = subprocess.run(
                [sys.executable, str(SCRIPT), "--manifest", str(path), *args],
                env=env, capture_output=True, text=True, check=False,
            )
            return completed, before, path.read_bytes()

    def test_percent_requires_a_canonical_integer_within_bounds(self) -> None:
        for number in range(101):
            candidate = {}
            self.assertTrue(APPLY.apply_rollout(
                candidate, salt="cohort", percent=str(number), force_platforms=None
            ))
            self.assertEqual(candidate["rollout"], {"salt": "cohort", "percent": number})
        for value in (None, "", " ", "-1", "-0", "+1", "01", "00", "1.0", "1e1", "１", "101", "1000"):
            with self.subTest(value=value):
                candidate = {}
                with self.assertRaises(ValueError):
                    APPLY.apply_rollout(candidate, salt="cohort", percent=value, force_platforms=["ios"])
                self.assertEqual(candidate, {})

    def test_ramp_pause_resume_and_explicit_partial_rollback(self) -> None:
        raw = json.dumps(self.manifest()).encode()
        for percent, extra in ((5, ()), (50, ()), (100, ()), (10, ("--allow-rollback",)), (0, ()), (5, ())):
            with self.subTest(percent=percent, extra=extra):
                result, _, raw = self.run_cli(
                    {}, "--json", "--salt", "fixed", "--percent", str(percent), *extra, raw=raw
                )
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertTrue(json.loads(result.stdout)["changed"])
                self.assertEqual(json.loads(raw)["rollout"], {"salt": "fixed", "percent": percent})

    def test_rollback_and_salt_guards_precede_all_writes(self) -> None:
        raw = json.dumps(dict(self.manifest(), rollout={"salt": "private-marker", "percent": 50})).encode()
        for salt, percent, flags in (
            ("private-marker", "49", ()), ("other", "50", ()), ("other", "90", ()),
            ("other", "0", ("--allow-rollback",)), ("private-marker", "101", ("--allow-rollback",)),
        ):
            for mode in ((), ("--dry-run",)):
                with self.subTest(salt=salt, percent=percent, mode=mode):
                    result, before, after = self.run_cli(
                        {"YUELINK_UPDATE_ROLLOUT_SALT": salt, "YUELINK_UPDATE_ROLLOUT_PERCENT": percent},
                        "--json", "--force-platforms", "ios", *flags, *mode, raw=raw,
                    )
                    self.assertEqual((result.returncode, result.stderr), (1, ""))
                    self.assertNotIn("private-marker", result.stdout)
                    report = json.loads(result.stdout)
                    self.assertEqual((report["issues"], report["changed"]), (["invalid_rollout"], False))
                    self.assertEqual(after, before)

    def test_identical_rollout_and_reordered_platforms_are_byte_preserving(self) -> None:
        candidate = dict(self.manifest(), rollout={"salt": "fixed", "percent": 5},
                         forcePlatforms=["ios", "macos-universal"])
        raw = json.dumps(candidate, indent=4).encode()
        for mode in ((), ("--dry-run",)):
            result, before, after = self.run_cli(
                {}, "--json", "--salt", "fixed", "--percent", "5",
                "--force-platforms", "macos-universal,ios", *mode, raw=raw,
            )
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            report = json.loads(result.stdout)
            self.assertFalse(report["changed"])
            if mode:
                self.assertFalse(report["would_change"])
                self.assertEqual(report["diff"]["fields"], [])
            self.assertEqual(after, before)

    def test_dry_run_redacts_and_matches_the_applied_diff(self) -> None:
        candidate = self.manifest()
        policy = json.dumps({"version": candidate["version"], "force": "hard", "forceReason": "security"}).encode()
        args = ("--salt", "private-marker", "--percent", "10", "--force-platforms", "ios")
        previews = []
        for flags, raw in (
            (("--dry-run",), json.dumps(candidate, indent=2).encode()),
            (("--json", "--dry-run"), json.dumps(candidate, sort_keys=True).encode()),
        ):
            result, before, after = self.run_cli({}, *flags, *args, raw=raw, policy=policy)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(after, before)
            self.assertNotIn("private-marker", result.stdout)
            self.assertNotIn("https://", result.stdout)
            previews.append(result.stdout)
        self.assertEqual(*previews)
        report = json.loads(previews[0])
        self.assertTrue(report["dry_run"] and report["would_change"])
        self.assertFalse(report["changed"] or report["force_policy_applied"])
        result, _, applied = self.run_cli({}, "--json", *args, raw=json.dumps(candidate).encode(), policy=policy)
        self.assertEqual(result.returncode, 0, result.stderr)
        updated = json.loads(applied)
        self.assertEqual(report["diff"], {
            "fields": sorted(key for key in updated if candidate.get(key) != updated[key]),
            "percent_before": 100, "percent_after": updated["rollout"]["percent"],
        })

    def test_dry_run_checks_existing_rollout_policy_and_output_limit(self) -> None:
        candidate = dict(self.manifest(), rollout={"salt": "fixed", "percent": 20})
        raw = json.dumps(candidate).encode()
        args = ("--dry-run", "--json", "--salt", "fixed", "--percent", "0")
        result, before, after = self.run_cli({}, *args, raw=raw)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, after)
        self.assertEqual(json.loads(result.stdout)["diff"], {
            "fields": ["rollout"], "percent_before": 20, "percent_after": 0,
        })
        large = dict(self.manifest(), notes="")
        size = len(json.dumps(large, ensure_ascii=False, separators=(",", ":")).encode())
        large["notes"] = "x" * (APPLY.release_drift.MAX_MANIFEST_BYTES - size)
        full = json.dumps(large, ensure_ascii=False, separators=(",", ":")).encode()
        for data, policy, issue in (
            (json.dumps(dict(candidate, rollout=None)).encode(), None, "invalid_manifest"),
            (raw, b'{"private-marker":1}', "invalid_force_policy"),
            (full, None, "write_failed"),
        ):
            with self.subTest(issue=issue):
                result, before, after = self.run_cli({}, *args, raw=data, policy=policy)
                self.assertEqual((result.returncode, result.stderr), (1, ""))
                self.assertEqual(json.loads(result.stdout)["issues"], [issue])
                self.assertNotIn("private-marker", result.stdout)
                self.assertEqual(before, after)

    def test_dry_run_redacts_usage_and_untrusted_percentages_without_json_flag(self) -> None:
        result, before, after = self.run_cli({}, "--dry-run", "--private-marker")
        self.assertEqual((result.returncode, result.stderr), (2, ""))
        self.assertEqual(json.loads(result.stdout)["issues"], ["usage"])
        self.assertNotIn("private-marker", result.stdout)
        self.assertEqual(before, after)
        with tempfile.TemporaryDirectory() as directory:
            verifier = Path(directory) / "verifier.py"
            verifier.write_text('def _validate_rollout_extension(manifest):\n    print("private-marker")\n')
            for rollout in (None, {"salt": "fixed", "percent": "private-marker"}):
                with self.subTest(rollout=rollout):
                    raw = json.dumps(dict(self.manifest(), rollout=rollout)).encode()
                    result, before, after = self.run_cli(
                        {}, "--dry-run", "--verifier", str(verifier), raw=raw
                    )
                    self.assertEqual((result.returncode, result.stderr), (1, ""))
                    self.assertEqual(json.loads(result.stdout)["issues"], ["invalid_manifest"])
                    self.assertNotIn("private-marker", result.stdout)
                    self.assertEqual(before, after)

    def test_json_applies_requested_rollout_and_keeps_unset_bytes(self) -> None:
        raw = json.dumps(self.manifest(), indent=2).encode()
        for overrides in ({}, {"YUELINK_UPDATE_ROLLOUT_SALT": "private-marker",
                               "YUELINK_UPDATE_ROLLOUT_PERCENT": "0"}):
            completed, before, after = self.run_cli(overrides, "--json", raw=raw)
            self.assertEqual((completed.returncode, completed.stderr), (0, ""))
            self.assertNotIn("private-marker", completed.stdout)
            report = json.loads(completed.stdout)
            self.assertEqual((report["changed"], report["issues"]), (bool(overrides), []))
            if overrides:
                self.assertEqual(json.loads(after)["rollout"], {"percent": 0, "salt": "private-marker"})
            else:
                self.assertEqual(before, after)

    def test_json_isolates_verifier_output_and_exit_messages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            verifier = Path(directory) / "verifier.py"
            verifier.write_text(
                'import sys\nprint("private-marker")\n'
                'def _validate_rollout_extension(manifest):\n'
                '    print("private-marker", file=sys.stderr)\n'
                '    raise SystemExit("private-marker")\n'
            )
            completed, before, after = self.run_cli({}, "--json", "--verifier", str(verifier))
            self.assertEqual((completed.returncode, completed.stderr), (1, ""))
            self.assertNotIn("private-marker", completed.stdout)
            self.assertFalse(json.loads(completed.stdout)["ok"])
            self.assertEqual(before, after)

    def test_invalid_candidates_and_policies_do_not_rewrite_or_echo(self) -> None:
        candidate = self.manifest()
        raw = json.dumps(candidate).encode()
        malformed = [
            b"[]", b"\xff", b"{", raw + b" " * APPLY.release_drift.MAX_MANIFEST_BYTES,
            b'{"private-marker":1,"private-marker":2}',
            b'{"version":"1.2.3","platforms":{},"private-marker":NaN}',
            json.dumps(dict(candidate, version="01.0.0")).encode(),
            json.dumps(dict(candidate, schemaVersion=True)).encode(),
            json.dumps(dict(candidate, schemaVersion=1.0)).encode(),
            json.dumps(dict(candidate, platforms={})).encode(),
            json.dumps(dict(candidate, platforms={" ": candidate["platforms"]["ios"]})).encode(),
            json.dumps(dict(candidate, forcePlatforms=["ios", "ios"])).encode(),
            json.dumps(dict(candidate, rollout={"salt": "private-marker", "percent": True})).encode(),
            json.dumps(dict(candidate, rollout={"salt": "private-marker", "percent": 1.0})).encode(),
            json.dumps(dict(candidate, rollout={"salt": "private-marker", "percent": -1})).encode(),
            json.dumps(dict(candidate, rollout={"salt": "private-marker", "percent": 101})).encode(),
        ]
        for field in ("url", "sha256"):
            manifest = self.manifest()
            del manifest["platforms"]["ios"][field]
            malformed.append(json.dumps(manifest).encode())
        for index, data in enumerate(malformed):
            with self.subTest(index=index):
                self.assert_refused(data, "invalid_manifest")
        self.assert_refused(raw, "invalid_force_policy", policy=b'{"force":[],"forceReason":"security","version":"1.2.3"}')
        self.assert_refused(raw, "invalid_force_policy", policy=(
            b'{"force":"hard","force":"soft","forceReason":"security","version":"1.2.3"}'
        ))
        self.assert_refused(raw, "invalid_rollout", percent="101")

    def assert_refused(self, raw, issue, policy=None, percent="1"):
        env = {"YUELINK_UPDATE_ROLLOUT_SALT": "private-marker", "YUELINK_UPDATE_ROLLOUT_PERCENT": percent}
        completed, before, after = self.run_cli(env, "--json", raw=raw, policy=policy)
        self.assertEqual((completed.returncode, completed.stderr), (1, ""))
        self.assertNotIn("private-marker", completed.stdout)
        report = json.loads(completed.stdout)
        self.assertEqual((report["issues"], report["changed"]), ([issue], False))
        self.assertEqual(before, after)

    def test_cli_leaves_bytes_alone_without_environment(self) -> None:
        with mock.patch.dict(os.environ, {
            "YUELINK_UPDATE_ROLLOUT_SALT": "ambient",
            "YUELINK_UPDATE_ROLLOUT_PERCENT": "25",
            "YUELINK_UPDATE_FORCE_PLATFORMS": "ios",
        }):
            completed, before, after = self.run_cli({})
        self.assertEqual(completed.returncode, 0, completed.stderr)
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
