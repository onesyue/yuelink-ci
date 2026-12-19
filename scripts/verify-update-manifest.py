#!/usr/bin/env python3
"""Verify the YueLink stable update manifest against its pinned Ed25519 key.

The trust anchor is intentionally repository-local and is never discovered
from the network.  Key rotation must update this file and the YueLink client
in the same reviewed release train.
"""

from __future__ import annotations

import base64
import binascii
import importlib.util
import json
import re
import runpy
import subprocess
import sys
import tempfile
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SIGNATURE_DOMAIN = b"yueto:update-manifest:v1\n"
CURRENT_KEY_ID = "update-manifest-2026-01"
CURRENT_PUBLIC_KEY_B64 = "cE530BJZ2rpNcn5bNAduC/uaCfgU6JLJoGZdYV7uypE="
# RFC 8410 SubjectPublicKeyInfo prefix for a 32-byte Ed25519 raw public key.
ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
_POLICY_SPEC = importlib.util.spec_from_file_location(
    "manifest_client_support_policy", Path(__file__).parent / "lib/client_support_policy.py"
)
assert _POLICY_SPEC and _POLICY_SPEC.loader
_COMPATIBILITY = importlib.util.module_from_spec(_POLICY_SPEC)
_POLICY_SPEC.loader.exec_module(_COMPATIBILITY)


def _validate_compatibility(manifest):
    if "compatibility" in manifest:
        try:
            _COMPATIBILITY.validate(manifest["compatibility"], published_at=manifest["publishedAt"])
        except (ValueError, TypeError, KeyError) as exc:
            raise ManifestError(str(exc)) from exc


REQUIRED_TOP_LEVEL_KEYS = {
    "schemaVersion",
    "keyId",
    "version",
    "channel",
    "publishedAt",
    "expiresAt",
    "releaseUrl",
    "notes",
    "platforms",
    "sig",
}
# 显式登记的可选顶层键。
#
# 这里必须是**白名单**而不是「随便多什么都行」：这个检查的价值在于「未知顶层字段
# 一律拒绝」，那是防止有人往已签名的清单里塞东西。放开成任意扩展等于把这条看门狗
# 拆了。
#
# 但也不能维持成精确集合。2026-08-19 全项目国际化：`notes` 是**单一中文** Markdown
# 串，被应用内更新弹窗逐字渲染——英文用户每次更新都看到中文发版说明，而这是 R2 独家
# 分发渠道，任何应用内 i18n 都够不着它。加 `notesEn` 是唯一的修法。
#
# 🚨 与之配套的两条硬约束（都是历史踩过的坑）：
#   1. **不许动 schemaVersion。** 客户端 update_manifest_verifier.dart 对
#      `schemaVersion != 1` 是硬拒绝的；为了「标记现在有多语言了」而把它 +1，会让
#      **所有已装机的版本从此停止更新**，而且表现是静默的「已是最新版本」。
#   2. 客户端那侧对已签名清单用的是**子集**校验（它自己的注释写明了：精确相等会让
#      每一个存量安装拒收清单）。所以加键对老客户端是安全的；不安全的是这里——
#      这个精确集合会让公开的 manifest-health 夜巡当场变红。
#
# 新增可选键时：加进这个集合、更新 tests/test_update_manifest_verifier.py 的
# test_unknown_top_level_key_is_rejected，并确认客户端 _candidateTopLevelKeys 也认它。
# `sourceCommit` 与晋级证据来自新稳定根；真实旧根没有这些键，因此仍是可选，
# 但 policy 会要求三键全有或全无并严格交叉绑定，不能把“前向兼容”误写成任意扩展。
OPTIONAL_TOP_LEVEL_KEYS = {
    "compatibility",
    "force",
    "forceDeadline",
    "forcePlatforms",
    "forceReason",
    "iosStoreUrl",
    "notesEn",
    "promotionEvidence",
    "rollout",
    "sha256SumsSha256",
    "sourceCommit",
}
# `rollout` and `forcePlatforms` are optional cohort controls. Absence means
# percent 100 and a global force tier. Lowering percent to 0 or removing hard
# takes effect on the next client check. Already-upgraded clients are not
# downgraded; a rollback build must ship as a higher version. `force`,
# `forceReason`, `forceDeadline` and `iosStoreUrl` are the same optional keys
# the 1.3.165+ client already accepts; the night check has to allow them or a
# signed hard manifest is rejected as an unknown key.
TOP_LEVEL_KEYS = REQUIRED_TOP_LEVEL_KEYS | OPTIONAL_TOP_LEVEL_KEYS
EXPECTED_PLATFORM_ARTIFACTS = {
    "android-arm64-v8a": "android-arm64-v8a.apk",
    "android-armeabi-v7a": "android-armeabi-v7a.apk",
    "android-x86_64": "android-x86_64.apk",
    "android-universal": "android-universal.apk",
    "ios": "ios.ipa",
    "macos-universal": "macos-universal.dmg",
    "windows-amd64-setup": "windows-amd64-setup.exe",
    "windows-amd64-portable": "windows-amd64-portable.zip",
    "linux-amd64-appimage": "linux-amd64.AppImage",
}


def _load_brand_literals():
    spec = importlib.util.spec_from_file_location(
        "brand_literals",
        Path(__file__).resolve().parent / "brand_literals.py",
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("brand_literals.py is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_BRAND = _load_brand_literals()
ASSET_HOST = _BRAND.ASSET_HOST
RELEASE_URL = _BRAND.URL_DOWNLOAD
_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
MAX_MANIFEST_LIFETIME = timedelta(seconds=_LIMITS["MAX_MANIFEST_LIFETIME_SECONDS"])
MAX_PUBLISH_CLOCK_SKEW = timedelta(seconds=_LIMITS["MAX_PUBLISH_CLOCK_SKEW_SECONDS"])
MINIMUM_MANIFEST = (
    Path(__file__).resolve().parents[1]
    / "tests/fixtures/update-manifest-v1.json"
)


class ManifestError(ValueError):
    """The manifest is ambiguous or is not signed by the pinned key."""


@contextmanager
def _check(checks: dict[str, bool | None] | None, name: str):
    """未执行的检查保留为 null，只有正常返回才记为通过。"""
    if checks is not None:
        checks[name] = False
    yield
    if checks is not None:
        checks[name] = True


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError("duplicate JSON key")
        result[key] = value
    return result


def _canonical_json(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, list):
        return "[" + ",".join(_canonical_json(item) for item in value) + "]"
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return "{" + ",".join(
            f"{_canonical_json(key)}:{_canonical_json(value[key])}"
            for key in sorted(value)
        ) + "}"
    raise ManifestError(f"unsupported canonical JSON value: {type(value).__name__}")


def _reject_constant(_: str) -> None:
    raise ManifestError("JSON 数值无效")


def _load_json_object(raw: bytes) -> dict[str, Any]:
    try:
        manifest = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except UnicodeDecodeError as exc:
        raise ManifestError("manifest is not valid UTF-8") from exc
    except ManifestError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ManifestError("manifest is not valid JSON") from exc
    if not isinstance(manifest, dict):
        raise ManifestError("manifest must be a JSON object")
    return manifest


def _parse_manifest(raw: bytes) -> dict[str, Any]:
    manifest = _load_json_object(raw)
    present = set(manifest)
    missing = REQUIRED_TOP_LEVEL_KEYS - present
    if missing:
        raise ManifestError(
            "manifest top-level schema is missing required keys: "
            + ", ".join(sorted(missing))
        )
    unknown = present - TOP_LEVEL_KEYS
    if unknown:
        raise ManifestError("manifest has unknown top-level keys")
    return manifest


def _verify_signature(manifest: dict[str, Any]) -> None:
    if manifest.get("keyId") != CURRENT_KEY_ID:
        raise ManifestError("manifest signing key is not trusted")

    signature_wire = manifest.get("sig")
    if not isinstance(signature_wire, str) or not signature_wire.startswith(
        "ed25519:"
    ):
        raise ManifestError("manifest signature is missing")
    try:
        signature = base64.b64decode(
            signature_wire.removeprefix("ed25519:"), validate=True
        )
        public_key = base64.b64decode(CURRENT_PUBLIC_KEY_B64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ManifestError("manifest signature encoding is invalid") from exc
    if len(signature) != 64 or len(public_key) != 32:
        raise ManifestError("manifest Ed25519 key or signature length is invalid")

    payload = dict(manifest)
    payload.pop("sig")
    try:
        signed_bytes = SIGNATURE_DOMAIN + _canonical_json(payload).encode("utf-8")
    except (UnicodeEncodeError, RecursionError) as exc:
        raise ManifestError("清单无法编码为规范的 JSON") from exc
    with tempfile.TemporaryDirectory(prefix="yuelink-manifest-") as tmp:
        tmp_path = Path(tmp)
        public_path = tmp_path / "public.der"
        signature_path = tmp_path / "signature.bin"
        payload_path = tmp_path / "payload.bin"
        public_path.write_bytes(ED25519_SPKI_PREFIX + public_key)
        signature_path.write_bytes(signature)
        payload_path.write_bytes(signed_bytes)
        completed = subprocess.run(
            [
                "openssl",
                "pkeyutl",
                "-verify",
                "-pubin",
                "-keyform",
                "DER",
                "-inkey",
                str(public_path),
                "-rawin",
                "-in",
                str(payload_path),
                "-sigfile",
                str(signature_path),
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    if completed.returncode != 0:
        raise ManifestError("manifest signature is invalid")


def _verify_signed_manifest(
    raw: bytes, *, checks: dict[str, bool | None] | None = None
) -> dict[str, Any]:
    with _check(checks, "schema"):
        manifest = _parse_manifest(raw)
    with _check(checks, "signature"):
        _verify_signature(manifest)
    return manifest


def _stable_version(raw: Any) -> tuple[int, int, int]:
    if not isinstance(raw, str):
        raise ManifestError("stable manifest version must be X.Y.Z")
    parts = raw.split(".")
    if (
        len(parts) != 3
        or any(not part.isascii() or not part.isdigit() for part in parts)
        or any(len(part) > 1 and part.startswith("0") for part in parts)
    ):
        raise ManifestError("stable manifest version must be canonical X.Y.Z")
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError as exc:
        raise ManifestError("版本号中的数字过长") from exc


def _utc_timestamp(raw: Any, field: str) -> datetime:
    if not isinstance(raw, str) or not raw.endswith("Z"):
        raise ManifestError(f"{field} must be an ISO-8601 UTC timestamp")
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00")
    except ValueError as exc:
        raise ManifestError(f"{field} is not a valid timestamp") from exc
    if parsed.tzinfo != timezone.utc:
        raise ManifestError(f"{field} must use UTC")
    return parsed


def _published_at(raw: Any) -> datetime:
    return _utc_timestamp(raw, "publishedAt")

_ROLLOUT_SALT = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FORCE_DEADLINE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _validate_ios_store_url(raw: Any) -> None:
    if not isinstance(raw, str):
        raise ManifestError(
            "iosStoreUrl must be an App Store or TestFlight HTTPS link"
        )
    try:
        parsed = urllib.parse.urlparse(raw)
        invalid = (
            parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.port is not None
            or parsed.hostname not in {"apps.apple.com", "testflight.apple.com"}
            or len(parsed.path) < 2
        )
    except ValueError as exc:
        raise ManifestError(
            "iosStoreUrl must be an App Store or TestFlight HTTPS link"
        ) from exc
    if invalid:
        raise ManifestError(
            "iosStoreUrl must be an App Store or TestFlight HTTPS link"
        )


def _validate_rollout_extension(manifest: dict[str, Any]) -> None:
    """Validate optional cohort keys without requiring them.

    A missing `rollout` is percent 100. A missing `forcePlatforms` keeps
    `force: hard` global. Changing either value on a later manifest takes
    effect on the next client check and does not downgrade an install that
    already updated. A rollback build must use a higher version number.
    """
    platforms = manifest.get("platforms")
    platform_names = set(platforms) if isinstance(platforms, dict) else set()

    if "rollout" in manifest:
        rollout = manifest["rollout"]
        if not isinstance(rollout, dict) or set(rollout) != {"salt", "percent"}:
            raise ManifestError("rollout must be an object with salt and percent")
        salt = rollout["salt"]
        percent = rollout["percent"]
        if not isinstance(salt, str) or _ROLLOUT_SALT.fullmatch(salt) is None:
            raise ManifestError("rollout salt must be a short non-empty token")
        if (
            isinstance(percent, bool)
            or not isinstance(percent, int)
            or not 0 <= percent <= 100
        ):
            raise ManifestError("rollout percent must be an integer from 0 to 100")

    if "forcePlatforms" in manifest:
        names = manifest["forcePlatforms"]
        if (
            not isinstance(names, list)
            or not names
            or any(not isinstance(name, str) for name in names)
            or len(names) != len(set(names))
            or any(name not in platform_names for name in names)
        ):
            raise ManifestError(
                "forcePlatforms must name distinct platforms on this manifest"
            )

    if "force" in manifest and (
        not isinstance(manifest["force"], str) or manifest["force"] not in {"soft", "hard"}
    ):
        raise ManifestError("force must be soft or hard")
    if "forceReason" in manifest and (
        not isinstance(manifest["forceReason"], str)
        or manifest["forceReason"] not in {"security", "incompatible"}
    ):
        raise ManifestError("forceReason must be security or incompatible")
    if "forceDeadline" in manifest:
        deadline = manifest["forceDeadline"]
        if not isinstance(deadline, str) or _FORCE_DEADLINE.fullmatch(deadline) is None:
            raise ManifestError("forceDeadline must be a UTC timestamp")
        try:
            parsed = datetime.fromisoformat(deadline[:-1] + "+00:00")
        except ValueError as exc:
            raise ManifestError("forceDeadline must be a UTC timestamp") from exc
        if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != deadline:
            raise ManifestError("forceDeadline must be a UTC timestamp")
    force = manifest.get("force", "soft")
    if (force == "hard" or "forceDeadline" in manifest) and (
        "forceReason" not in manifest
    ):
        raise ManifestError("hard enforcement requires forceReason")
    if "iosStoreUrl" in manifest:
        _validate_ios_store_url(manifest["iosStoreUrl"])

def _validate_manifest_policy(
    manifest: dict[str, Any], *, now: datetime | None = None
) -> None:
    _validate_compatibility(manifest)
    if manifest.get("schemaVersion") != 1 or isinstance(
        manifest.get("schemaVersion"), bool
    ):
        raise ManifestError("schemaVersion must be integer 1")
    if manifest.get("channel") != "stable":
        raise ManifestError("channel must be stable")
    version = manifest.get("version")
    _stable_version(version)
    if manifest.get("releaseUrl") != RELEASE_URL:
        raise ManifestError("releaseUrl is outside the reviewed release page")
    if not isinstance(manifest.get("notes"), str) or not manifest["notes"].strip():
        raise ManifestError("notes must be a non-empty string")
    if "notesEn" in manifest and (
        not isinstance(manifest["notesEn"], str) or not manifest["notesEn"].strip()
    ):
        raise ManifestError("notesEn must be a non-empty string when present")

    evidence_keys = {"sourceCommit", "sha256SumsSha256", "promotionEvidence"}
    present_evidence_keys = set(manifest) & evidence_keys
    if present_evidence_keys and present_evidence_keys != evidence_keys:
        raise ManifestError(
            "sourceCommit, sha256SumsSha256, and promotionEvidence "
            "must appear as one complete bundle"
        )

    source_commit = manifest["sourceCommit"] if present_evidence_keys else None
    if present_evidence_keys and (
        not isinstance(source_commit, str)
        or len(source_commit) != 40
        or any(character not in "0123456789abcdef" for character in source_commit)
    ):
        raise ManifestError("sourceCommit must be a canonical lowercase Git SHA-1")

    sums_digest = manifest["sha256SumsSha256"] if present_evidence_keys else None
    if present_evidence_keys and (
        not isinstance(sums_digest, str)
        or len(sums_digest) != 64
        or any(character not in "0123456789abcdef" for character in sums_digest)
    ):
        raise ManifestError("sha256SumsSha256 must be a canonical lowercase SHA-256")

    promotion_evidence = (
        manifest["promotionEvidence"] if present_evidence_keys else None
    )
    if present_evidence_keys:
        if not isinstance(promotion_evidence, dict) or set(promotion_evidence) != {
            "schemaVersion",
            "candidateSha256",
            "sha256SumsSha256",
            "payloadBundleSha256",
            "payloadCount",
        }:
            raise ManifestError("promotionEvidence must use the reviewed exact schema")
        if promotion_evidence.get("schemaVersion") != 1 or isinstance(
            promotion_evidence.get("schemaVersion"), bool
        ):
            raise ManifestError("promotionEvidence schemaVersion must be integer 1")
        for field in (
            "candidateSha256",
            "sha256SumsSha256",
            "payloadBundleSha256",
        ):
            digest = promotion_evidence.get(field)
            if (
                not isinstance(digest, str)
                or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
            ):
                raise ManifestError(
                    f"promotionEvidence {field} must be a canonical lowercase SHA-256"
                )
        if promotion_evidence["sha256SumsSha256"] != sums_digest:
            raise ManifestError(
                "promotionEvidence sha256SumsSha256 must match the signed top-level digest"
            )
        payload_count = promotion_evidence.get("payloadCount")
        if payload_count != 19 or isinstance(payload_count, bool):
            raise ManifestError("promotionEvidence payloadCount must be integer 19")

    published = _utc_timestamp(manifest.get("publishedAt"), "publishedAt")
    expires = _utc_timestamp(manifest.get("expiresAt"), "expiresAt")
    if expires <= published:
        raise ManifestError("expiresAt must be later than publishedAt")
    if expires - published > MAX_MANIFEST_LIFETIME:
        raise ManifestError("manifest lifetime exceeds 45 days")
    effective_now = now or datetime.now(timezone.utc)
    if published > effective_now + MAX_PUBLISH_CLOCK_SKEW:
        raise ManifestError("publishedAt is implausibly far in the future")

    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict) or set(platforms) != set(
        EXPECTED_PLATFORM_ARTIFACTS
    ):
        raise ManifestError("platforms must contain exactly the reviewed 9 targets")
    for platform, artifact_name in EXPECTED_PLATFORM_ARTIFACTS.items():
        asset = platforms[platform]
        required = {"url", "sha256"}
        allowed = required | ({"minimumSystemVersion"} if platform == "macos-universal" else set())
        if not isinstance(asset, dict) or not required <= set(asset) or not set(asset) <= allowed:
            raise ManifestError(f"platform {platform} has invalid asset schema")
        if "minimumSystemVersion" in asset:
            minimum = asset["minimumSystemVersion"]
            if not isinstance(minimum, str) or not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}", minimum):
                raise ManifestError(f"platform {platform} has invalid minimumSystemVersion")
        digest = asset.get("sha256")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest)
        ):
            raise ManifestError(f"platform {platform} has invalid SHA-256")
        expected_path = f"/v{version}/YueLink-{version}-{artifact_name}"
        url = asset.get("url")
        if not isinstance(url, str):
            raise ManifestError(f"platform {platform} URL is missing")
        if url != f"https://{ASSET_HOST}{expected_path}":
            raise ManifestError(f"platform {platform} URL is outside the reviewed CDN path")
    _validate_rollout_extension(manifest)


def _enforce_minimum(manifest: dict[str, Any], floor: dict[str, Any]) -> None:
    _validate_compatibility(floor)
    try:
        _COMPATIBILITY.validate_transition(manifest.get("compatibility"), floor.get("compatibility"))
    except (ValueError, TypeError, KeyError) as exc:
        raise ManifestError(str(exc)) from exc
    candidate_version = _stable_version(manifest.get("version"))
    floor_version = _stable_version(floor.get("version"))
    candidate_published = _published_at(manifest.get("publishedAt"))
    floor_published = _published_at(floor.get("publishedAt"))
    if candidate_version < floor_version:
        raise ManifestError("manifest version is below the reviewed minimum")
    if candidate_published < floor_published:
        raise ManifestError("manifest publishedAt is below the reviewed minimum")


def verify(
    raw: bytes,
    *,
    minimum_raw: bytes | None = None,
    valid_at: datetime | None = None,
    checks: dict[str, bool | None] | None = None,
) -> dict[str, Any]:
    """Verify signature/schema and reject roots older than the reviewed floor.

    The shared release promoter already forbids a decreasing root version. This
    repository-local, signed floor gives the independent public watchdog the
    same fail-closed property against replay of a still-unexpired old root.
    Updating the floor is an explicit reviewed release change; it is never
    learned from the CDN being authenticated. Live channel checks pass their
    UTC start time. Offline callers can still establish a signed release's
    version and floor when preparing its successor.
    """

    manifest = _verify_signed_manifest(raw, checks=checks)
    with _check(checks, "policy"):
        _validate_manifest_policy(manifest, now=valid_at)
    if valid_at is not None:
        with _check(checks, "expiry"):
            if _utc_timestamp(manifest["expiresAt"], "expiresAt") <= valid_at:
                raise ManifestError("live update manifest has expired")
    with _check(checks, "floor"):
        try:
            floor_raw = (
                minimum_raw
                if minimum_raw is not None
                else MINIMUM_MANIFEST.read_bytes()
            )
        except OSError as exc:
            raise ManifestError("reviewed minimum manifest is unavailable") from exc
        floor = _verify_signed_manifest(floor_raw)
        _enforce_minimum(manifest, floor)
    return manifest


def verify_historical_archive(
    raw: bytes, *, checks: dict[str, bool | None] | None = None
) -> dict[str, Any]:
    """Verify an immutable archived root without applying today's replay floor.

    Rollback archives are expected to become older than the live updater's
    reviewed minimum. They still must be authentic roots from the pinned
    Ed25519 key and satisfy the complete manifest policy before an R2 pruning
    decision may treat their installer prefix as recoverable.
    """

    manifest = _verify_signed_manifest(raw, checks=checks)
    with _check(checks, "policy"):
        _validate_manifest_policy(manifest)
    return manifest


def main() -> int:
    as_json = "--json" in sys.argv[1:]
    args = [arg for arg in sys.argv[1:] if arg != "--json"]
    historical_archive = False
    if args[:1] == ["--historical-archive"]:
        historical_archive = True
        args = args[1:]
    if len(args) != 1:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": "请指定一个清单文件"},
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
            return 2
        print(
            f"usage: {Path(sys.argv[0]).name} [--historical-archive] MANIFEST",
            file=sys.stderr,
        )
        return 2
    checks: dict[str, bool | None] = dict.fromkeys(
        ("schema", "signature", "policy", "expiry", "floor")
    )
    report: dict[str, Any] = {
        "checks": checks,
        "historical_archive": historical_archive,
    }
    try:
        raw = Path(args[0]).read_bytes()
        manifest = (
            verify_historical_archive(raw, checks=checks)
            if historical_archive
            else verify(raw, valid_at=datetime.now(timezone.utc), checks=checks)
        )
    except (OSError, ManifestError) as exc:
        if as_json:
            report.update(
                ok=False,
                error="无法读取清单" if isinstance(exc, OSError) else "清单校验失败",
            )
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        else:
            print(f"FATAL: untrusted YueLink update manifest: {exc}", file=sys.stderr)
        return 2
    if as_json:
        report.update(
            ok=True,
            version=manifest["version"],
            platforms=sorted(manifest["platforms"]),
        )
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0
    policy = (
        "historical-archive"
        if historical_archive
        else f"minimum={MINIMUM_MANIFEST.name}"
    )
    print(
        "verified YueLink update manifest "
        f"version={manifest['version']} keyId={manifest['keyId']} "
        f"policy={policy}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
