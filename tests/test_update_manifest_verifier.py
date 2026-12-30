from __future__ import annotations

import base64
import importlib.util
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/update-manifest-v1.json"
MANIFEST_HEALTH = ROOT / ".github/workflows/nightly.yml"
PRUNE_R2 = ROOT / ".github/workflows/nightly.yml"
# 归档的旧签名根，用来证明「签名合法但版本更旧」会被单调地板拒绝。
# 指向**最近**的那一个而不是最老的：上一版真正在 CDN 上服役过的根
# 是最现实的回放样本。更早的那些仍留在仓里。
_FLOOR_SPEC = importlib.util.spec_from_file_location(
    "advance_replay_floor_for_tests", ROOT / "scripts/advance-replay-floor.py"
)
assert _FLOOR_SPEC and _FLOOR_SPEC.loader
_FLOOR_TOOL = importlib.util.module_from_spec(_FLOOR_SPEC)
_FLOOR_SPEC.loader.exec_module(_FLOOR_TOOL)
# Derived, never hand-edited: scripts/advance-replay-floor.py archives the
# previous floor as update-manifest-v<old>.json when it advances.
OLDER_FIXTURE = _FLOOR_TOOL.newest_archive()
# 1.3.6 是最后一个没有可选 `notesEn` 的真实签名根。它单独覆盖旧 schema
# 兼容性；不能复用紧邻 replay fixture，因为 1.3.7 起该字段已经存在。
LEGACY_WITHOUT_OPTIONAL_FIXTURE = (
    ROOT / "tests/fixtures/update-manifest-v1.3.6.json"
)
# 当前生产根覆盖 release-only 证据字段；与 legacy 真签名根一起防止 schema
# 前滚时把已安装客户端或公开 manifest-health 夜巡锁死。
CURRENT_PROMOTED_FIXTURE = (
    ROOT / "tests/fixtures/update-manifest-v1.3.24.json"
)
SPEC = importlib.util.spec_from_file_location(
    "verify_update_manifest", ROOT / "scripts/verify-update-manifest.py"
)
assert SPEC and SPEC.loader
verifier = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verifier)
_BRAND_SPEC = importlib.util.spec_from_file_location(
    "brand_literals_for_manifest_tests", ROOT / "scripts/brand_literals.py"
)
assert _BRAND_SPEC and _BRAND_SPEC.loader
BRAND = importlib.util.module_from_spec(_BRAND_SPEC)
_BRAND_SPEC.loader.exec_module(BRAND)


def _later_than(iso: str) -> str:
    """比给定 ISO 时间晚一天 —— 供「更高版本不能洗白更早发布时间」那条用。"""
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    return (dt + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _days_after(iso: str, days: int) -> str:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    return (dt + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


class UpdateManifestVerifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.raw = FIXTURE.read_bytes()
        self.manifest = json.loads(self.raw)

    def assert_untrusted(self, raw: bytes) -> None:
        with self.assertRaises(verifier.ManifestError):
            verifier.verify(raw)

    def test_real_dart_release_fixture_is_valid(self) -> None:
        """A production manifest signed by the YueLink release plane is the contract."""
        verified = verifier.verify(self.raw)
        self.assertEqual(verified["version"], self.manifest["version"])

    def test_cli_enforces_live_expiry_and_preserves_historical_verification(self) -> None:
        expiry = datetime.fromisoformat(self.manifest["expiresAt"].replace("Z", "+00:00"))
        cases = (
            (expiry - timedelta(microseconds=1), [], 0),
            (expiry, [], 2),
            (expiry + timedelta(hours=5), [], 2),
            (expiry + timedelta(days=1), ["--historical-archive"], 0),
        )
        for instant, flags, expected in cases:
            with self.subTest(instant=instant, flags=flags):
                errors = io.StringIO()
                with (
                    mock.patch.object(verifier, "datetime", wraps=datetime) as clock,
                    mock.patch.object(verifier.sys, "argv", ["verify", *flags, str(FIXTURE)]),
                    redirect_stdout(io.StringIO()), redirect_stderr(errors),
                ):
                    clock.now.return_value = instant
                    self.assertEqual(verifier.main(), expected)
                if expected:
                    self.assertIn("expired", errors.getvalue())

    def test_payload_tamper_is_rejected(self) -> None:
        tampered = dict(self.manifest)
        tampered["version"] = "9.9.9"
        self.assert_untrusted(json.dumps(tampered, ensure_ascii=False).encode())

    def test_signature_tamper_is_rejected(self) -> None:
        tampered = dict(self.manifest)
        signature = bytearray(base64.b64decode(tampered["sig"].removeprefix("ed25519:")))
        signature[0] ^= 0x01
        tampered["sig"] = "ed25519:" + base64.b64encode(signature).decode("ascii")
        with self.assertRaisesRegex(verifier.ManifestError, "signature is invalid"):
            verifier.verify(json.dumps(tampered, ensure_ascii=False).encode())

    def test_signature_requires_canonical_base64_even_for_identical_bytes(self) -> None:
        wire = self.manifest["sig"].removeprefix("ed25519:")
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        alias = wire[:-3] + alphabet[alphabet.index(wire[-3]) + 1] + "=="
        self.assertEqual(base64.b64decode(alias, validate=True), base64.b64decode(wire))
        self.manifest["sig"] = "ed25519:" + alias
        with self.assertRaisesRegex(verifier.ManifestError, "signature encoding"):
            verifier.verify(json.dumps(self.manifest).encode())

    def test_manifest_byte_limit_applies_to_live_archive_and_floor(self) -> None:
        exact = self.raw.ljust(verifier._LIMITS["MAX_UPDATE_MANIFEST_BYTES"])
        self.assertEqual(verifier.verify(exact), self.manifest)
        for check in (verifier.verify, verifier.verify_historical_archive):
            with self.subTest(check=check.__name__), self.assertRaisesRegex(
                verifier.ManifestError, "size limit"
            ):
                check(exact + b" ")
        with self.assertRaisesRegex(verifier.ManifestError, "size limit"):
            verifier.verify(self.raw, minimum_raw=exact + b" ")

    def test_invalid_unicode_and_deep_json_fail_as_manifest_errors(self) -> None:
        for raw in (
            json.dumps(dict(self.manifest, notes="\ud800")).encode(),
            b"[" * 2000 + b"]" * 2000,
        ):
            self.assert_untrusted(raw)

    def test_valid_signed_older_root_is_rejected_as_replay(self) -> None:
        older = OLDER_FIXTURE.read_bytes()
        # Prove this reaches the monotonic floor rather than failing signature
        # verification: it is an authentic archived production root.
        signed = verifier._verify_signed_manifest(older)
        # 期望值从夹具派生，不写死版本号 —— 换夹具时不必再改这一行，
        # 也就不会出现「改了夹具、忘了改断言」的假红/假绿。
        self.assertEqual(signed["version"], json.loads(older)["version"])
        # 但必须真的比当前地板旧，否则这条测试会在某次换夹具后悄悄变成空转。
        self.assertLess(
            tuple(int(x) for x in signed["version"].split(".")),
            tuple(int(x) for x in self.manifest["version"].split(".")),
        )
        # A floor that first introduces policy rejects a policy-less replay
        # before the independent version comparison. Keep that reason exact.
        expected = (
            "compatibility: cannot silently remove existing policy"
            if "compatibility" in self.manifest and "compatibility" not in signed
            else "manifest version is below the reviewed minimum"
        )
        with self.assertRaisesRegex(verifier.ManifestError, expected):
            verifier.verify(older)

    def test_older_version_with_same_policy_is_rejected(self) -> None:
        # Exercise the version gate independently of policy transition. This
        # in-memory candidate is not represented as a valid signed manifest.
        candidate = dict(self.manifest)
        candidate["version"] = json.loads(OLDER_FIXTURE.read_bytes())["version"]
        with self.assertRaisesRegex(
            verifier.ManifestError, "manifest version is below the reviewed minimum"
        ):
            verifier._enforce_minimum(candidate, self.manifest)

    def test_authentic_older_root_remains_valid_as_a_historical_archive(self) -> None:
        older = OLDER_FIXTURE.read_bytes()
        verified = verifier.verify_historical_archive(older)
        self.assertEqual(verified["version"], json.loads(older)["version"])

    def test_historical_archive_still_rejects_signature_tampering(self) -> None:
        tampered = json.loads(OLDER_FIXTURE.read_bytes())
        signature = bytearray(base64.b64decode(tampered["sig"].removeprefix("ed25519:")))
        signature[-1] ^= 0x01
        tampered["sig"] = "ed25519:" + base64.b64encode(signature).decode("ascii")
        with self.assertRaisesRegex(verifier.ManifestError, "signature is invalid"):
            verifier.verify_historical_archive(
                json.dumps(tampered, ensure_ascii=False).encode()
            )

    def test_newer_version_with_older_publication_time_is_rejected(self) -> None:
        # Exercise the independent timestamp half of the floor directly. A
        # higher version cannot legitimize an older source/publication epoch.
        candidate = dict(self.manifest)
        floor = dict(self.manifest)
        # 🚨 两个值都从夹具**派生**，不写死。写死会随发版腐烂：原先钉的
        # publishedAt 是 2026-08-16，等夹具换成更新的根之后，候选反而比"地板"
        # 还新，`publishedAt is below` 永远不会触发 —— 断言看着在，其实空转。
        floor["version"] = "0.0.1"                      # 版本一定更低
        floor["publishedAt"] = _later_than(self.manifest["publishedAt"])  # 时间一定更晚
        with self.assertRaisesRegex(verifier.ManifestError, "publishedAt is below"):
            verifier._enforce_minimum(candidate, floor)

    def test_duplicate_top_level_key_is_rejected(self) -> None:
        duplicated = self.raw.replace(b"{", b'{"schemaVersion":1,', 1)
        self.assert_untrusted(duplicated)

    def test_duplicate_nested_key_is_rejected(self) -> None:
        needle = b'"android-arm64-v8a": {'
        duplicated = self.raw.replace(
            needle, needle + b'"url":"https://invalid.example/duplicate",', 1
        )
        self.assert_untrusted(duplicated)

    def test_unknown_top_level_key_is_rejected(self) -> None:
        """未登记的顶层字段必须被 **schema 门** 拒掉。

        🚨 2026-08-19 变异测试发现：这条原先只断言 `assert_untrusted`，而往已签名的
        清单里加任何字段都会让**签名**先对不上——于是把 schema 门整个短路掉
        （`unknown = set()`），这条测试**照样全绿**。也就是说「未知顶层字段一律拒绝」
        这个安全属性此前从未被真正测到，它一直是被签名检查顺带挡住的。

        判据因此必须落在异常**文案**上：确认是 schema 门说的话，不是签名门说的。
        """
        tampered = dict(self.manifest)
        tampered["unreviewedTrustHint"] = True
        raw = json.dumps(tampered, ensure_ascii=False).encode()
        with self.assertRaises(verifier.ManifestError) as caught:
            verifier.verify(raw)
        self.assertIn("unknown top-level", str(caught.exception))

    def test_allowlisted_optional_key_passes_the_schema_gate(self) -> None:
        """`notesEn`（英文发版说明）必须能过顶层 schema 这一关。

        判据刻意做成「**哪一道门拦下的**」而不是「有没有报错」：往已签名的清单里加
        任何字段都会让签名对不上，所以「加了 notesEn 之后 verify() 抛异常」这个观测
        对「schema 是否接受它」**完全没有信息量**——白名单删掉它，这个观测一模一样。
        所以断言必须落在异常**文案**上：被签名门拦下 = schema 放行了。
        """
        with_optional = dict(self.manifest)
        with_optional["notesEn"] = "- English release notes\n"
        raw = json.dumps(with_optional, ensure_ascii=False).encode()
        with self.assertRaises(verifier.ManifestError) as caught:
            verifier.verify(raw)
        self.assertNotIn("unknown top-level", str(caught.exception))
        self.assertIn("signature", str(caught.exception))

    def test_optional_key_absence_is_fine(self) -> None:
        """可选键缺席不算错——1.3.6 真实签名根里没有 notesEn。"""
        raw = LEGACY_WITHOUT_OPTIONAL_FIXTURE.read_bytes()
        manifest = json.loads(raw)
        self.assertNotIn("notesEn", manifest)
        self.assertEqual(
            verifier._verify_signed_manifest(raw)["version"], manifest["version"]
        )

    def test_rollout_keys_pass_the_schema_gate_and_stay_signed(self) -> None:
        """New optional keys are allowlisted, so a bad signature is the failure.

        An unknown key still fails the schema gate. `rollout` and
        `forcePlatforms` must not: they are inside the signed payload, and
        old clients ignore them. Lowering percent or removing hard is a
        later manifest, not a downgrade of clients that already updated.
        """
        with_optional = dict(self.manifest)
        with_optional["rollout"] = {"salt": "cohort", "percent": 10}
        with_optional["forcePlatforms"] = ["ios"]
        with_optional["force"] = "hard"
        with_optional["forceReason"] = "security"
        raw = json.dumps(with_optional, ensure_ascii=False).encode()
        with self.assertRaises(verifier.ManifestError) as caught:
            verifier.verify(raw)
        self.assertNotIn("unknown top-level", str(caught.exception))
        self.assertIn("signature", str(caught.exception))

    def test_rollout_percent_bounds_and_platform_names(self) -> None:
        for percent in (0, 100):
            candidate = json.loads(self.raw)
            candidate["rollout"] = {"salt": "cohort", "percent": percent}
            verifier._validate_manifest_policy(candidate)
        self.assert_policy_rejects(
            "percent",
            lambda candidate: candidate.__setitem__(
                "rollout", {"salt": "cohort", "percent": 101}
            ),
        )
        self.assert_policy_rejects(
            "percent",
            lambda candidate: candidate.__setitem__(
                "rollout", {"salt": "cohort", "percent": True}
            ),
        )
        self.assert_policy_rejects(
            "forcePlatforms",
            lambda candidate: candidate.__setitem__(
                "forcePlatforms", ["not-a-platform"]
            ),
        )
        self.assert_policy_rejects(
            "forcePlatforms",
            lambda candidate: candidate.__setitem__("forcePlatforms", ["ios", "ios"]),
        )
        listed = json.loads(self.raw)
        listed["force"] = "hard"
        listed["forceReason"] = "security"
        listed["forcePlatforms"] = ["ios", "windows-amd64-setup"]
        verifier._validate_manifest_policy(listed)

    def test_optional_force_fields_reject_invalid_types_consistently(self) -> None:
        for field in ("force", "forceReason"):
            for value in ([], {}, None, True, 1):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(verifier.ManifestError):
                        verifier._validate_rollout_extension({field: value})

    def test_ios_store_url_rejects_malformed_authority_consistently(self) -> None:
        for url in (
            "https://apps.apple.com:invalid/app/example",
            "https://apps.apple.com:99999/app/example",
            "https://@apps.apple.com/app/example",
            "https://testflight.apple.com:/join/example",
            "https://apps.app\nle.com/app/example",
            "https://apps.apple.com/app/\texample",
            " https://apps.apple.com/app/example",
            "https://[apps.apple.com/app/example",
        ):
            with self.subTest(url=url):
                with self.assertRaises(verifier.ManifestError):
                    verifier._validate_rollout_extension({"iosStoreUrl": url})
        for url in ("https://apps.apple.com/app/example", "https://testflight.apple.com/join/example"):
            verifier._validate_rollout_extension({"iosStoreUrl": url})

    def test_current_promoted_production_root_is_valid(self) -> None:
        raw = CURRENT_PROMOTED_FIXTURE.read_bytes()
        manifest = json.loads(raw)
        self.assertEqual(manifest["version"], "1.3.24")
        self.assertEqual(
            {
                "sourceCommit",
                "sha256SumsSha256",
                "promotionEvidence",
            },
            set(manifest) & {
                "sourceCommit",
                "sha256SumsSha256",
                "promotionEvidence",
            },
        )
        verified = verifier.verify_historical_archive(raw)
        self.assertEqual(verified["version"], manifest["version"])

    def test_legacy_production_root_without_release_evidence_remains_valid(self) -> None:
        raw = (ROOT / "tests/fixtures/update-manifest-v1.3.4.json").read_bytes()
        manifest = json.loads(raw)
        self.assertFalse(
            {"sourceCommit", "sha256SumsSha256", "promotionEvidence"} & set(manifest)
        )
        self.assertEqual(
            verifier.verify_historical_archive(raw)["version"], manifest["version"]
        )

    def test_release_evidence_fields_are_allowlisted_at_schema_gate(self) -> None:
        values = {
            "sourceCommit": "a" * 40,
            "sha256SumsSha256": "b" * 64,
            "promotionEvidence": {
                "schemaVersion": 1,
                "candidateSha256": "c" * 64,
                "sha256SumsSha256": "b" * 64,
                "payloadBundleSha256": "d" * 64,
                "payloadCount": 19,
            },
        }
        tampered = dict(self.manifest)
        tampered.update(values)
        raw = json.dumps(tampered, ensure_ascii=False).encode()
        with self.assertRaises(verifier.ManifestError) as caught:
            verifier.verify(raw)
        self.assertNotIn("unknown top-level", str(caught.exception))
        self.assertIn("signature", str(caught.exception))

    def test_release_evidence_policy_is_exact_and_cross_bound(self) -> None:
        promoted = json.loads(CURRENT_PROMOTED_FIXTURE.read_bytes())
        verifier._validate_manifest_policy(promoted)

        bad_source = dict(promoted)
        bad_source["sourceCommit"] = "A" * 40
        with self.assertRaisesRegex(verifier.ManifestError, "canonical lowercase Git"):
            verifier._validate_manifest_policy(bad_source)

        evidence_keys = {"sourceCommit", "sha256SumsSha256", "promotionEvidence"}
        for missing_key in evidence_keys:
            with self.subTest(missing_key=missing_key):
                partial = json.loads(CURRENT_PROMOTED_FIXTURE.read_bytes())
                del partial[missing_key]
                with self.assertRaisesRegex(verifier.ManifestError, "complete bundle"):
                    verifier._validate_manifest_policy(partial)

        legacy = json.loads(
            (ROOT / "tests/fixtures/update-manifest-v1.3.4.json").read_bytes()
        )
        for present_key in evidence_keys:
            with self.subTest(present_key=present_key):
                partial = dict(legacy)
                partial[present_key] = None
                with self.assertRaisesRegex(verifier.ManifestError, "complete bundle"):
                    verifier._validate_manifest_policy(partial)

        all_null = dict(legacy)
        all_null.update({key: None for key in evidence_keys})
        with self.assertRaisesRegex(verifier.ManifestError, "canonical lowercase Git"):
            verifier._validate_manifest_policy(all_null)

        bad_evidence = json.loads(CURRENT_PROMOTED_FIXTURE.read_bytes())
        bad_evidence["promotionEvidence"]["sha256SumsSha256"] = "0" * 64
        with self.assertRaisesRegex(verifier.ManifestError, "must match"):
            verifier._validate_manifest_policy(bad_evidence)

        extra_evidence_key = json.loads(CURRENT_PROMOTED_FIXTURE.read_bytes())
        extra_evidence_key["promotionEvidence"]["unreviewed"] = True
        with self.assertRaisesRegex(verifier.ManifestError, "reviewed exact schema"):
            verifier._validate_manifest_policy(extra_evidence_key)

        bad_payload_count = json.loads(CURRENT_PROMOTED_FIXTURE.read_bytes())
        bad_payload_count["promotionEvidence"]["payloadCount"] = True
        with self.assertRaisesRegex(verifier.ManifestError, "integer 19"):
            verifier._validate_manifest_policy(bad_payload_count)

    def test_required_key_removal_is_rejected(self) -> None:
        """放宽成「必需子集 + 白名单」之后，必需键少一个仍然必须拒。"""
        stripped = dict(self.manifest)
        del stripped["releaseUrl"]
        raw = json.dumps(stripped, ensure_ascii=False).encode()
        with self.assertRaises(verifier.ManifestError) as caught:
            verifier.verify(raw)
        self.assertIn("missing required keys", str(caught.exception))

    def test_wrong_key_id_is_rejected(self) -> None:
        tampered = dict(self.manifest)
        tampered["keyId"] = "network-discovered-key"
        self.assert_untrusted(json.dumps(tampered, ensure_ascii=False).encode())

    def test_noncanonical_wire_format_verifies_same_canonical_payload(self) -> None:
        reordered = dict(reversed(list(self.manifest.items())))
        reformatted = json.dumps(
            reordered, ensure_ascii=False, indent=7, separators=(",", ": ")
        ).encode()
        self.assertNotEqual(reformatted, self.raw)
        self.assertEqual(
            verifier.verify(reformatted)["version"], self.manifest["version"]
        )

    def assert_policy_rejects(self, message: str, mutate) -> None:
        candidate = json.loads(self.raw)
        mutate(candidate)
        with self.assertRaisesRegex(verifier.ManifestError, message):
            verifier._validate_manifest_policy(candidate)

    def test_platform_set_is_exact(self) -> None:
        self.assert_policy_rejects(
            "exactly the reviewed 9 targets",
            lambda candidate: candidate["platforms"].pop("ios"),
        )

    def test_platform_record_cannot_gain_an_unreviewed_field(self) -> None:
        self.assert_policy_rejects(
            "invalid asset schema",
            lambda candidate: candidate["platforms"]["ios"].update(
                {"installCommand": "curl | sh"}
            ),
        )

    def test_actual_link_producer_floor_is_signed_under_only_the_isolated_test_key(self) -> None:
        fixture = ROOT / "tests/fixtures/macos-system-floor-20261008"
        raw = (fixture / "manifest.json").read_bytes()
        key = json.loads((fixture / "test-public-key.json").read_text())
        self.assertIs(key["test_only"], True)
        with mock.patch.object(verifier, "CURRENT_PUBLIC_KEY_B64", key["public_key_b64"]):
            verified = verifier.verify(raw, minimum_raw=raw)
            self.assertEqual(len(verified["platforms"]), 9)
            self.assertEqual(verified["platforms"]["macos-universal"]["minimumSystemVersion"], "13.0")
            with self.assertRaisesRegex(verifier.ManifestError, "signature is invalid"):
                verifier.verify(raw.replace(b'"13.0"', b'"12.0"'), minimum_raw=raw)
        with self.assertRaisesRegex(verifier.ManifestError, "signature is invalid"):
            verifier.verify(raw, minimum_raw=raw)

    def test_optional_mac_floor_accepts_only_reviewed_ascii_version_shape(self) -> None:
        for minimum in ("13", "13.0", "13.0.1", "123.456.789"):
            with self.subTest(minimum=minimum):
                candidate = json.loads(self.raw)
                candidate["platforms"]["macos-universal"]["minimumSystemVersion"] = minimum
                verifier._validate_manifest_policy(candidate)

    def test_mac_floor_rejects_invalid_values_even_in_authentic_policy(self) -> None:
        for minimum in (13, True, None, "", "13.", ".13", "13.0.0.1", "1000.0", "13.0000", "13\n", " 13.0", "13.0-beta", "<script>", "１３.０", ["13.0"]):
            with self.subTest(minimum=minimum):
                self.assert_policy_rejects("minimumSystemVersion", lambda candidate, minimum=minimum:
                    candidate["platforms"]["macos-universal"].update({"minimumSystemVersion": minimum}))

    def test_mac_floor_is_not_allowed_on_any_other_platform(self) -> None:
        for platform in verifier.EXPECTED_PLATFORM_ARTIFACTS:
            if platform == "macos-universal":
                continue
            with self.subTest(platform=platform):
                self.assert_policy_rejects("asset schema", lambda candidate, platform=platform:
                    candidate["platforms"][platform].update({"minimumSystemVersion": "13.0"}))

    def test_mac_floor_does_not_allow_unknown_keys_or_missing_hash(self) -> None:
        self.assert_policy_rejects("asset schema", lambda candidate:
            candidate["platforms"]["macos-universal"].update({"minimumSystemVersion": "13.0", "minimumMacOS": "13.0"}))
        self.assert_policy_rejects("asset schema", lambda candidate:
            candidate["platforms"]["macos-universal"].pop("sha256"))

    def test_asset_url_host_path_and_extension_are_exact(self) -> None:
        host = BRAND.ASSET_HOST
        for bad_url in (
            f"http://{host}/v1.3.7/YueLink-1.3.7-ios.ipa",
            "https://evil.example/v1.3.7/YueLink-1.3.7-ios.ipa",
            f"https://{host}/v1.3.7/YueLink-1.3.7-ios.zip",
            f"https://{host}/v1.3.7/YueLink-1.3.7-ios.ipa?next=evil",
            f" https://{host}/v1.3.7/YueLink-1.3.7-ios.ipa",
            f"https://{host}/v1.3.7/YueLink-1.3.7-ios.ipa\t",
            f"https://{host}:bad/v1.3.7/YueLink-1.3.7-ios.ipa",
            f"https://[{host}/v1.3.7/YueLink-1.3.7-ios.ipa",
        ):
            with self.subTest(url=bad_url):
                self.assert_policy_rejects(
                    "outside the reviewed CDN path",
                    lambda candidate, url=bad_url: candidate["platforms"]["ios"].update(
                        {"url": url}
                    ),
                )

    def test_sha256_is_canonical_lowercase_hex(self) -> None:
        self.assert_policy_rejects(
            "invalid SHA-256",
            lambda candidate: candidate["platforms"]["ios"].update(
                {"sha256": "A" * 64}
            ),
        )

    def test_release_url_is_pinned(self) -> None:
        self.assert_policy_rejects(
            "reviewed release page",
            lambda candidate: candidate.update({"releaseUrl": "https://evil.example/"}),
        )

    def test_manifest_lifetime_is_bounded(self) -> None:
        self.assert_policy_rejects(
            "lifetime exceeds 45 days",
            lambda candidate: candidate.update(
                {"expiresAt": _days_after(candidate["publishedAt"], 46)}
            ),
        )

    def test_future_publication_is_bounded(self) -> None:
        candidate = json.loads(self.raw)
        published = datetime.fromisoformat(
            candidate["publishedAt"].replace("Z", "+00:00")
        )
        with self.assertRaisesRegex(verifier.ManifestError, "far in the future"):
            verifier._validate_manifest_policy(
                candidate, now=published - timedelta(hours=7)
            )

    def test_verify_wires_the_signed_payload_into_policy_validation(self) -> None:
        candidate = json.loads(self.raw)
        candidate["platforms"]["ios"]["sha256"] = "not-a-digest"
        floor = json.loads(self.raw)
        with mock.patch.object(
            verifier, "_verify_signed_manifest", side_effect=[candidate, floor]
        ):
            with self.assertRaisesRegex(verifier.ManifestError, "invalid SHA-256"):
                verifier.verify(b"candidate", minimum_raw=b"floor")

    def assert_manifest_health_compares_signed_sidecars(self, workflow: str) -> None:
        self.assertIn(
            "done < <(jq -r '.platforms[] | [.url, .sha256] | @tsv' \"$tmp\")",
            workflow,
        )
        self.assertIn('"${url}.sha256"', workflow)
        self.assertIn('if [ "$sidecar" != "$expected" ]; then', workflow)
        self.assertIn("checksum sidecar disagrees with signed root", workflow)

    def assert_manifest_health_uses_bounded_get(self, workflow: str) -> None:
        self.assertNotRegex(workflow, r"(?m)^\s*--head(?:\s|$)")
        self.assertIn(
            f'health_url="{BRAND.URL_DOWNLOAD_HEALTH}"', workflow
        )
        self.assertIn("python3 scripts/verify-release-page-health.py", workflow)
        self.assertNotIn("command -v google-chrome", workflow)
        self.assertNotIn("--headless=new", workflow)
        self.assertNotIn("--dump-dom", workflow)
        self.assertNotIn("setup-chrome", workflow)
        self.assertNotIn("apt-get", workflow)
        self.assertIn('done < <(jq -r \'.platforms[].url\' "$tmp")', workflow)
        self.assertIn("--range 0-0 --output /dev/null --write-out '%{http_code}' \"$url\"", workflow)
        self.assertIn("release asset probe: $url HTTP $asset_code", workflow)
        self.assertIn("manifest references an unreachable release URL", workflow)

    def manifest_transport_markers(self) -> tuple[str, ...]:
        return (
            'manifest_url="$(python3 scripts/brand_literals.py URL_UPDATE_MANIFEST)"',
            '"http://${manifest_url#https://}"',
            '[ "$http_code" != 301 ]',
            r'"^location:[[:space:]]*${manifest_url//./\\.}[[:space:]]*$"',
            "--tlsv1.1 --tls-max 1.1",
            f"{BRAND.ASSET_HOST} still accepts obsolete TLS 1.1",
            "--tls-max 1.2",
            "^strict-transport-security:[[:space:]]*max-age=15552000;",
            "includeSubDomains",
            "^x-content-type-options:[[:space:]]*nosniff",
        )

    def assert_manifest_health_enforces_transport_security(self, workflow: str) -> None:
        for marker in self.manifest_transport_markers():
            self.assertIn(marker, workflow)

    def test_manifest_health_compares_every_signed_checksum_sidecar(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        self.assert_manifest_health_compares_signed_sidecars(workflow)

    def test_manifest_health_probes_urls_with_bounded_get(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        self.assert_manifest_health_uses_bounded_get(workflow)

    def test_manifest_health_enforces_https_hsts_nosniff_and_tls_floor(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        self.assert_manifest_health_enforces_transport_security(workflow)

    def test_manifest_transport_security_contract_is_mutation_sensitive(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        for marker in self.manifest_transport_markers():
            with self.subTest(marker=marker):
                mutated = workflow.replace(marker, "", 1)
                self.assertNotEqual(mutated, workflow)
                with self.assertRaises(AssertionError):
                    self.assert_manifest_health_enforces_transport_security(mutated)

    def test_manifest_health_rejects_unbounded_get_mutation(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        mutated = workflow.replace(
            '--range 0-0 --output /dev/null --write-out \'%{http_code}\' "$url"',
            '--output /dev/null --write-out \'%{http_code}\' "$url"',
            1,
        )
        self.assertNotEqual(mutated, workflow)
        with self.assertRaises(AssertionError):
            self.assert_manifest_health_uses_bounded_get(mutated)

    def test_manifest_health_rejects_release_page_probe_mutations(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        for required in (
            f'health_url="{BRAND.URL_DOWNLOAD_HEALTH}"',
            "python3 scripts/verify-release-page-health.py",
        ):
            with self.subTest(required=required):
                mutated = workflow.replace(required, "", 1)
                self.assertNotEqual(mutated, workflow)
                with self.assertRaises(AssertionError):
                    self.assert_manifest_health_uses_bounded_get(mutated)

    def test_manifest_health_rejects_sidecar_comparison_mutation(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        mutated = workflow.replace(
            'if [ "$sidecar" != "$expected" ]; then',
            'if false; then',
            1,
        )
        self.assertNotEqual(mutated, workflow)
        with self.assertRaises(AssertionError):
            self.assert_manifest_health_compares_signed_sidecars(mutated)

    def assert_r2_archive_audit_is_immutable(self, workflow: str) -> None:
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("Checkout pinned manifest verifier", workflow)
        self.assertIn(
            'python3 scripts/verify-update-manifest.py "$root_manifest"', workflow
        )
        self.assertIn('--historical-archive "$archive_manifest"', workflow)
        for marker in (
            "name: Audit immutable R2 releases",
            "CLOUDFLARE_R2_CONFIG_TOKEN",
            "LOCK_RULE_ID: yuelink-release-versioned-indefinite",
            '.enabled == true and .prefix == "v"',
            '.condition.type == "Indefinite"',
            '--max-redirs 0 --max-filesize 262144',
            'cmp -s "$root_manifest" "$archive_manifest"',
            "all \\`v*/\\` release evidence is retained permanently",
            "no release object was mutated",
        ):
            self.assertIn(marker, workflow)

        # The legacy filename is retained, but it is now a read-only audit.
        # Reject every AWS mutation primitive that could defeat permanent
        # version retention (or simply 403 forever under the live lock).
        for forbidden in (
            "aws s3 rm",
            "aws s3 mv",
            "aws s3 sync",
            "aws s3api delete-object",
            "aws s3api delete-objects",
            "aws s3api put-object",
        ):
            self.assertNotIn(forbidden, workflow)

    def test_r2_archive_audit_authenticates_lock_and_manifest_roots(self) -> None:
        self.assert_r2_archive_audit_is_immutable(
            PRUNE_R2.read_text(encoding="utf-8")
        )

    def test_r2_archive_audit_contract_is_mutation_sensitive(self) -> None:
        workflow = PRUNE_R2.read_text(encoding="utf-8")
        for marker in (
            'python3 scripts/verify-update-manifest.py "$root_manifest"',
            '--historical-archive "$archive_manifest"',
            "LOCK_RULE_ID: yuelink-release-versioned-indefinite",
            '.condition.type == "Indefinite"',
            'cmp -s "$root_manifest" "$archive_manifest"',
        ):
            with self.subTest(marker=marker):
                mutated = workflow.replace(marker, "", 1)
                self.assertNotEqual(mutated, workflow)
                with self.assertRaises(AssertionError):
                    self.assert_r2_archive_audit_is_immutable(mutated)

        destructive = workflow + "\n# regression\naws s3 rm s3://yuelink-dist/v1.0.0 --recursive\n"
        with self.assertRaises(AssertionError):
            self.assert_r2_archive_audit_is_immutable(destructive)

    def _sign_ephemeral_manifest(self, payload: dict) -> tuple[bytes, str]:
        """Sign an arbitrary manifest payload with a disposable Ed25519 key via openssl."""
        import subprocess
        import tempfile

        unsigned = dict(payload)
        unsigned.pop("sig", None)
        signed_bytes = verifier.SIGNATURE_DOMAIN + verifier._canonical_json(unsigned).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            priv = tmp_dir / "priv.pem"
            pub_der = tmp_dir / "pub.der"
            msg = tmp_dir / "msg.bin"
            sig = tmp_dir / "sig.bin"
            msg.write_bytes(signed_bytes)
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(priv)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["openssl", "pkey", "-in", str(priv), "-pubout", "-outform", "DER", "-out", str(pub_der)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            der_bytes = pub_der.read_bytes()
            self.assertTrue(der_bytes.startswith(verifier.ED25519_SPKI_PREFIX))
            raw_pub = der_bytes[len(verifier.ED25519_SPKI_PREFIX) :]
            self.assertEqual(len(raw_pub), 32)
            subprocess.run(
                ["openssl", "pkeyutl", "-sign", "-inkey", str(priv), "-rawin", "-in", str(msg), "-out", str(sig)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            sig_b64 = base64.b64encode(sig.read_bytes()).decode("ascii")
            pub_b64 = base64.b64encode(raw_pub).decode("ascii")
        signed_obj = {**unsigned, "sig": f"ed25519:{sig_b64}"}
        return json.dumps(signed_obj, ensure_ascii=False, sort_keys=True).encode("utf-8"), pub_b64

    def test_tuf_lite_optional_keys_are_allowlisted_at_schema_gate(self) -> None:
        tampered = dict(self.manifest)
        tampered["generation"] = 42
        tampered["expires_at"] = tampered["expiresAt"]
        raw = json.dumps(tampered, ensure_ascii=False).encode("utf-8")
        with self.assertRaises(verifier.ManifestError) as caught:
            verifier.verify(raw)
        self.assertNotIn("unknown top-level", str(caught.exception))
        self.assertIn("signature", str(caught.exception))

    def test_tuf_lite_generation_accepts_positive_integers_and_rejects_bad_types(self) -> None:
        for valid_gen in (1, 2, 802):
            candidate = json.loads(self.raw)
            candidate["generation"] = valid_gen
            verifier._validate_manifest_policy(candidate)

        for bad_gen in (0, -1, -99, True, False, "1", "01", 1.5, None, [], {}):
            with self.subTest(bad_gen=bad_gen):
                self.assert_policy_rejects(
                    "generation must be a positive integer",
                    lambda candidate, val=bad_gen: candidate.update({"generation": val}),
                )

    def test_tuf_lite_monotonic_generation_floor_and_anti_strip(self) -> None:
        floor_without_gen = json.loads(self.raw)
        candidate_without_gen = json.loads(self.raw)
        verifier._enforce_minimum(candidate_without_gen, floor_without_gen)

        candidate_with_gen = dict(candidate_without_gen, generation=10)
        verifier._enforce_minimum(candidate_with_gen, floor_without_gen)
        verifier._enforce_minimum(candidate_with_gen, floor_without_gen, floor_generation=10)
        verifier._enforce_minimum(candidate_with_gen, floor_without_gen, floor_generation=9)
        with self.assertRaisesRegex(verifier.ManifestError, "below floor_generation"):
            verifier._enforce_minimum(candidate_with_gen, floor_without_gen, floor_generation=11)
        with self.assertRaisesRegex(verifier.ManifestError, "missing for explicit floor_generation"):
            verifier._enforce_minimum(candidate_without_gen, floor_without_gen, floor_generation=1)

        floor_with_gen = dict(floor_without_gen, generation=10)
        verifier._enforce_minimum(dict(candidate_without_gen, generation=10), floor_with_gen)
        verifier._enforce_minimum(dict(candidate_without_gen, generation=11), floor_with_gen)
        with self.assertRaisesRegex(verifier.ManifestError, "generation is below the reviewed minimum"):
            verifier._enforce_minimum(dict(candidate_without_gen, generation=9), floor_with_gen)
        with self.assertRaisesRegex(verifier.ManifestError, "cannot omit generation"):
            verifier._enforce_minimum(candidate_without_gen, floor_with_gen)

    def test_tuf_lite_expires_at_ordering_lifetime_and_live_enforcement(self) -> None:
        published_iso = self.manifest["publishedAt"]
        published_dt = datetime.fromisoformat(published_iso.replace("Z", "+00:00"))
        valid_expires_iso = _days_after(published_iso, 14)
        candidate = json.loads(self.raw)
        candidate["expires_at"] = valid_expires_iso
        verifier._validate_manifest_policy(candidate, now=published_dt + timedelta(hours=1))

        # Strictly after publishedAt: equal and earlier both fail closed.
        for bad_expires in (
            published_iso,
            (published_dt - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        ):
            with self.subTest(bad_expires=bad_expires):
                self.assert_policy_rejects(
                    "expires_at must be later than publishedAt",
                    lambda c, val=bad_expires: c.update({"expires_at": val}),
                )

        # Lifetime cap applies to expires_at as well.
        self.assert_policy_rejects(
            "expires_at lifetime exceeds 45 days",
            lambda c: c.update({"expires_at": _days_after(published_iso, 46)}),
        )

        # Non-UTC / malformed timestamps fail closed.
        for malformed in ("2027-01-10T00:00:00+08:00", "2027-01-10", "not-a-timestamp", 123, None, True):
            with self.subTest(malformed=malformed):
                self.assert_policy_rejects(
                    "expires_at",
                    lambda c, val=malformed: c.update({"expires_at": val}),
                )

    def test_tuf_lite_signed_end_to_end_cli_enforce_expiry_and_floor_generation(self) -> None:
        import tempfile

        published_dt = datetime.fromisoformat(self.manifest["publishedAt"].replace("Z", "+00:00"))
        short_tuf_expiry = (published_dt + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        floor_payload = {
            **self.manifest,
            "generation": 7,
            "expires_at": short_tuf_expiry,
        }
        signed_floor, pub_b64 = self._sign_ephemeral_manifest(floor_payload)

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(verifier, "CURRENT_PUBLIC_KEY_B64", pub_b64),
            mock.patch.object(verifier, "MINIMUM_MANIFEST", Path(tmp) / "floor.json"),
        ):
            floor_file = Path(tmp) / "floor.json"
            floor_file.write_bytes(signed_floor)

            # Offline verify without valid_at or enforce_expiry succeeds even past expires_at.
            verified = verifier.verify(signed_floor, floor_generation=7)
            self.assertEqual(verified["generation"], 7)

            # enforce_expiry=True rejects once clock reaches expires_at (even though expiresAt is 35d later).
            expired_clock = published_dt + timedelta(days=3)
            fresh_clock = published_dt + timedelta(days=2)
            with mock.patch.object(verifier, "datetime", wraps=datetime) as clock:
                clock.now.return_value = fresh_clock
                self.assertEqual(
                    verifier.verify(signed_floor, enforce_expiry=True, floor_generation=7)["generation"],
                    7,
                )
                clock.now.return_value = expired_clock
                with self.assertRaisesRegex(verifier.ManifestError, "expires_at has expired"):
                    verifier.verify(signed_floor, enforce_expiry=True)

                # CLI --enforce-expiry and --floor-generation
                for argv_flags, now_val, expected_rc in (
                    (["--enforce-expiry", "--floor-generation", "7"], fresh_clock, 0),
                    (["--enforce-expiry", "--floor-generation=8"], fresh_clock, 2),
                    (["--enforce-expiry"], expired_clock, 2),
                    (["--historical-archive"], expired_clock, 0),
                    (["--historical-archive", "--enforce-expiry"], expired_clock, 2),
                    (["--historical-archive", "--floor-generation", "7"], fresh_clock, 2),
                ):
                    with self.subTest(argv_flags=argv_flags, now_val=now_val):
                        clock.now.return_value = now_val
                        with (
                            mock.patch.object(
                                verifier.sys,
                                "argv",
                                ["verify-update-manifest.py", *argv_flags, str(floor_file)],
                            ),
                            redirect_stdout(io.StringIO()),
                            redirect_stderr(io.StringIO()),
                        ):
                            self.assertEqual(verifier.main(), expected_rc)

    def test_utc_timestamp_rejects_noncanonical_iso8601_variants(self) -> None:
        published = self.manifest["publishedAt"]
        expires = self.manifest["expiresAt"]
        for bad in (
            "2026-W52-3T00:00:00Z",
            "20261230T182527Z",
            "2026-12-30 18:25:27Z",
            "2026-12-30t18:25:27Z",
            "2026-12-30T18:25Z",
            "２０２６-12-30T18:25:27Z",
            "2026-12-30T18:25:27.1234567Z",
        ):
            for field in ("publishedAt", "expiresAt", "expires_at"):
                with self.subTest(field=field, bad=bad):
                    candidate = json.loads(self.raw)
                    candidate.pop("compatibility", None)
                    candidate[field] = bad
                    with self.assertRaisesRegex(
                        verifier.ManifestError,
                        f"{field} must be an ISO-8601 UTC timestamp",
                    ):
                        verifier._validate_manifest_policy(candidate)
        # Canonical fractional UTC seconds up to microseconds remain valid.
        candidate = json.loads(self.raw)
        candidate["expires_at"] = expires[:-1] + ".123456Z"
        verifier._validate_manifest_policy(
            candidate,
            now=datetime.fromisoformat(published.replace("Z", "+00:00")),
        )

    def test_enforce_minimum_prevents_evidence_stripping_and_same_version_substitution(self) -> None:
        floor = json.loads(self.raw)
        # Removing the release-evidence bundle on a newer version fails once established by the floor.
        stripped = json.loads(self.raw)
        stripped["version"] = "9.9.9"
        for key in ("sourceCommit", "sha256SumsSha256", "promotionEvidence"):
            stripped.pop(key, None)
        with self.assertRaisesRegex(verifier.ManifestError, "cannot omit release evidence"):
            verifier._enforce_minimum(stripped, floor)

        # Same-version manifest cannot substitute platform digests or release evidence.
        swapped_asset = json.loads(self.raw)
        swapped_asset["platforms"]["ios"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(verifier.ManifestError, "same-version manifest cannot alter reviewed platform"):
            verifier._enforce_minimum(swapped_asset, floor)

        swapped_source = json.loads(self.raw)
        swapped_source["sourceCommit"] = "0" * 40
        with self.assertRaisesRegex(verifier.ManifestError, "same-version manifest cannot alter reviewed release evidence"):
            verifier._enforce_minimum(swapped_source, floor)

        # Same-version rollout or expiry re-stamp with unchanged artifacts/evidence remains valid.
        restamped = json.loads(self.raw)
        restamped["rollout"] = {"salt": "cohort-1", "percent": 25}
        restamped["generation"] = 2
        restamped["expiresAt"] = _days_after(restamped["publishedAt"], 35)
        verifier._enforce_minimum(restamped, floor)

    def test_manifest_health_checks_tuf_lite_expires_at_freshness_window(self) -> None:
        workflow = MANIFEST_HEALTH.read_text(encoding="utf-8")
        self.assertIn('tuf_expires="$(jq -r \'.expires_at // empty\' "$tmp")"', workflow)
        self.assertIn('if [ "$tuf_days_left" -lt 7 ]; then', workflow)


if __name__ == "__main__":
    unittest.main()
