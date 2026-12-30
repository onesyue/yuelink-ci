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
import urllib.parse
import subprocess
import sys
import tempfile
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
if _POLICY_SPEC is None or _POLICY_SPEC.loader is None:
    raise RuntimeError("client support policy is unavailable")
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
    "expires_at",
    "force",
    "forceDeadline",
    "forcePlatforms",
    "forceReason",
    "generation",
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


def read_manifest_bytes(path: Path) -> bytes:
    with path.open("rb") as stream:
        return stream.read(_LIMITS["MAX_UPDATE_MANIFEST_BYTES"] + 1)


def decode_manifest(raw: bytes) -> dict[str, Any]:
    """Decode bounded, unambiguous JSON. This does not authenticate a root."""
    if len(raw) > _LIMITS["MAX_UPDATE_MANIFEST_BYTES"]:
        raise ManifestError("manifest exceeds size limit")
    try:
        decoded = raw.decode("utf-8")
        manifest = json.loads(decoded, object_pairs_hook=_reject_duplicate_keys)
    except ManifestError:
        raise
    except UnicodeDecodeError as exc:
        raise ManifestError("manifest is not valid UTF-8") from exc
    except (ValueError, RecursionError) as exc:
        raise ManifestError("manifest is not valid JSON") from exc
    if not isinstance(manifest, dict):
        raise ManifestError("manifest must be a JSON object")
    return manifest


def _verify_signed_manifest(raw: bytes) -> dict[str, Any]:
    manifest = decode_manifest(raw)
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
    if manifest.get("keyId") != CURRENT_KEY_ID:
        raise ManifestError("manifest signing key is not trusted")

    signature_wire = manifest.get("sig")
    if not isinstance(signature_wire, str) or not signature_wire.startswith(
        "ed25519:"
    ):
        raise ManifestError("manifest signature is missing")
    encoded = signature_wire.removeprefix("ed25519:")
    try:
        signature = base64.b64decode(encoded, validate=True)
        public_key = base64.b64decode(CURRENT_PUBLIC_KEY_B64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ManifestError("manifest signature encoding is invalid") from exc
    if len(signature) != 64 or len(public_key) != 32:
        raise ManifestError("manifest Ed25519 key or signature length is invalid")
    if base64.b64encode(signature).decode("ascii") != encoded:
        raise ManifestError("manifest signature encoding is not canonical")

    payload = dict(manifest)
    payload.pop("sig")
    try:
        signed_bytes = SIGNATURE_DOMAIN + _canonical_json(payload).encode("utf-8")
    except (UnicodeEncodeError, RecursionError) as exc:
        raise ManifestError("manifest cannot be encoded as canonical JSON") from exc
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
    return tuple(int(part) for part in parts)  # type: ignore[return-value]


_UTC_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)


def _utc_timestamp(raw: Any, field: str) -> datetime:
    if not isinstance(raw, str) or _UTC_TIMESTAMP.fullmatch(raw) is None:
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


def _generation(raw: Any, field: str = "generation") -> int:
    if type(raw) is not int or isinstance(raw, bool) or raw < 1:
        raise ManifestError(f"{field} must be a positive integer")
    return raw

_ROLLOUT_SALT = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FORCE_DEADLINE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_EVIDENCE_KEYS = frozenset({"sourceCommit", "sha256SumsSha256", "promotionEvidence"})


def _validate_ios_store_url(raw: Any) -> None:
    # urlparse silently strips leading spaces and some ASCII controls.
    if not isinstance(raw, str) or re.search(r"[\x00-\x20\x7f]", raw):
        raise ManifestError(
            "iosStoreUrl must be an App Store or TestFlight HTTPS link"
        )
    try:
        parsed = urllib.parse.urlparse(raw)
        invalid = (
            parsed.scheme != "https"
            or parsed.netloc.lower() not in {"apps.apple.com", "testflight.apple.com"}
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
    if "generation" in manifest:
        _generation(manifest["generation"], "generation")
    if "expires_at" in manifest:
        tuf_expires = _utc_timestamp(manifest.get("expires_at"), "expires_at")
        if tuf_expires <= published:
            raise ManifestError("expires_at must be later than publishedAt")
        if tuf_expires - published > MAX_MANIFEST_LIFETIME:
            raise ManifestError("expires_at lifetime exceeds 45 days")
    effective_now = now or datetime.now(timezone.utc)
    if published > effective_now + MAX_PUBLISH_CLOCK_SKEW:
        raise ManifestError("publishedAt is implausibly far in the future")

    _validate_platforms(manifest)
    _validate_rollout_extension(manifest)


def macos_version(value: object) -> tuple[int, int, int]:
    """Normalize the reviewed macOS grammar for comparison, preserving signed text."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,2}", value):
        raise ManifestError("platform macos-universal has invalid minimumSystemVersion")
    major, minor, patch = (value.split(".") + ["0", "0"])[:3]
    return int(major), int(minor), int(patch)


def _validate_platforms(manifest: dict[str, Any]) -> None:
    version = manifest["version"]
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
            macos_version(asset["minimumSystemVersion"])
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


def _enforce_minimum(
    manifest: dict[str, Any],
    floor: dict[str, Any],
    *,
    floor_generation: int | None = None,
) -> None:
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
    floor_has_evidence = _EVIDENCE_KEYS <= set(floor)
    candidate_has_evidence = _EVIDENCE_KEYS <= set(manifest)
    if floor_has_evidence and not candidate_has_evidence:
        raise ManifestError(
            "manifest cannot omit release evidence once established by the reviewed floor"
        )
    if candidate_version == floor_version:
        if _canonical_json(manifest.get("platforms")) != _canonical_json(
            floor.get("platforms")
        ):
            raise ManifestError(
                "same-version manifest cannot alter reviewed platform artifacts"
            )
        if floor_has_evidence and any(
            _canonical_json(manifest.get(field)) != _canonical_json(floor.get(field))
            for field in _EVIDENCE_KEYS
        ):
            raise ManifestError(
                "same-version manifest cannot alter reviewed release evidence"
            )
    candidate_gen = (
        _generation(manifest["generation"], "generation")
        if "generation" in manifest
        else None
    )
    if "generation" in floor:
        reviewed_floor_gen = _generation(floor["generation"], "floor generation")
        if candidate_gen is None:
            raise ManifestError(
                "manifest cannot omit generation once established by the reviewed floor"
            )
        if candidate_gen < reviewed_floor_gen:
            raise ManifestError("manifest generation is below the reviewed minimum")
    if floor_generation is not None:
        required_gen = _generation(floor_generation, "floor_generation")
        if candidate_gen is None:
            raise ManifestError(
                "manifest generation is missing for explicit floor_generation"
            )
        if candidate_gen < required_gen:
            raise ManifestError("manifest generation is below floor_generation")


def _enforce_live_expiry(manifest: dict[str, Any], valid_at: datetime) -> None:
    if _utc_timestamp(manifest["expiresAt"], "expiresAt") <= valid_at:
        raise ManifestError("live update manifest has expired")
    if (
        "expires_at" in manifest
        and _utc_timestamp(manifest["expires_at"], "expires_at") <= valid_at
    ):
        raise ManifestError("live update manifest expires_at has expired")


def verify(
    raw: bytes,
    *,
    minimum_raw: bytes | None = None,
    valid_at: datetime | None = None,
    floor_generation: int | None = None,
    enforce_expiry: bool = False,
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

    manifest = _verify_signed_manifest(raw)
    expiry_instant = (
        valid_at
        if valid_at is not None
        else (datetime.now(timezone.utc) if enforce_expiry else None)
    )
    _validate_manifest_policy(manifest, now=expiry_instant)
    if expiry_instant is not None:
        _enforce_live_expiry(manifest, expiry_instant)
    try:
        floor_raw = minimum_raw if minimum_raw is not None else read_manifest_bytes(MINIMUM_MANIFEST)
    except OSError as exc:
        raise ManifestError("reviewed minimum manifest is unavailable") from exc
    floor = _verify_signed_manifest(floor_raw)
    _enforce_minimum(manifest, floor, floor_generation=floor_generation)
    return manifest


def verify_historical_archive(raw: bytes) -> dict[str, Any]:
    """Verify an immutable archived root without applying today's replay floor.

    Rollback archives are expected to become older than the live updater's
    reviewed minimum. They still must be authentic roots from the pinned
    Ed25519 key and satisfy the complete manifest policy before an R2 pruning
    decision may treat their installer prefix as recoverable.
    """

    manifest = _verify_signed_manifest(raw)
    _validate_manifest_policy(manifest)
    return manifest


def _failure(reason: str) -> int:
    print(f"FATAL: untrusted YueLink update manifest: {reason}", file=sys.stderr)
    return 2


def _usage() -> int:
    print(
        f"usage: {Path(sys.argv[0]).name} "
        "[--historical-archive] [--enforce-expiry] [--floor-generation N] MANIFEST",
        file=sys.stderr,
    )
    return 2


def main() -> int:
    args = sys.argv[1:]
    historical_archive = False
    enforce_expiry = False
    floor_generation: int | None = None
    positional: list[str] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--historical-archive":
            historical_archive = True
            idx += 1
        elif token == "--enforce-expiry":
            enforce_expiry = True
            idx += 1
        elif token == "--floor-generation" or token.startswith("--floor-generation="):
            if token == "--floor-generation":
                if idx + 1 >= len(args):
                    return _usage()
                raw_gen = args[idx + 1]
                idx += 2
            else:
                raw_gen = token.partition("=")[2]
                idx += 1
            if re.fullmatch(r"[1-9][0-9]*", raw_gen) is None:
                return _failure("floor_generation must be a positive integer")
            floor_generation = int(raw_gen)
        elif token.startswith("-"):
            return _usage()
        else:
            positional.append(token)
            idx += 1
    if len(positional) != 1 or (
        historical_archive and (enforce_expiry or floor_generation is not None)
    ):
        return _usage()
    try:
        raw = read_manifest_bytes(Path(positional[0]))
    except OSError:
        return _failure("cannot read manifest input")
    try:
        manifest = (
            verify_historical_archive(raw)
            if historical_archive
            else verify(
                raw,
                valid_at=datetime.now(timezone.utc),
                floor_generation=floor_generation,
                enforce_expiry=enforce_expiry,
            )
        )
    except OSError as exc:
        return _failure("cannot run openssl" if exc.filename == "openssl" else "verification I/O error")
    except ManifestError as exc:
        return _failure(str(exc))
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
