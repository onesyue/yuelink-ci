#!/usr/bin/env python3
"""Attach optional rollout and per-platform force keys to an unsigned candidate.

The release environment supplies the values. When they are unset this script
leaves the file bytes unchanged: a missing `rollout` means percent 100, and a
missing `forcePlatforms` keeps `force: hard` global.

--dry-run validates the proposed update without writing it. In --json mode
would_change describes the proposal, and changed records an actual write.

Lowering percent to 0, or publishing the next manifest without hard, takes
effect on the next client check. An already-upgraded client is not downgraded.
Version comparison only moves forward, so a rollback build must use a higher
version.

Environment (empty means absent):
  YUELINK_UPDATE_ROLLOUT_SALT
  YUELINK_UPDATE_ROLLOUT_PERCENT
  YUELINK_UPDATE_FORCE_PLATFORMS   comma-separated platform keys

Reviewed force policy (policy/update-force.json, optional):
  {"version": "X.Y.Z", "force": "soft"|"hard",
   "forceReason": "security"|"incompatible"}
It applies only to a candidate whose version equals `version`, so it never
carries over to a later release by accident. A missing file changes nothing.
Without `forcePlatforms`, `force: hard` applies to every platform.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tempfile
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Final

if __name__ == "__main__":
    import release_drift
else:
    from scripts import release_drift


ROLLOUT_SALT_DEFAULT: Final = None
ROLLOUT_PERCENT_DEFAULT: Final = None
FORCE_PLATFORMS_DEFAULT: Final = ""


def load_verifier(path: Path):
    spec = importlib.util.spec_from_file_location("verify_update_manifest", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load verifier at {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _present(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("rollout arguments must be strings")
    stripped = value.strip()
    return stripped or None


def parse_force_platforms(raw: str | None) -> list[str] | None:
    text = _present(raw)
    if text is None:
        return None
    names = [part.strip() for part in text.split(",")]
    if any(not name for name in names):
        raise ValueError("forcePlatforms contains an empty platform name")
    if len(names) != len(set(names)):
        raise ValueError("forcePlatforms contains a duplicate platform name")
    return names


FORCE_POLICY_KEYS = {"version", "force", "forceReason"}


def read_object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular JSON file")
    with path.open("rb") as stream:
        return release_drift.read_manifest(stream)


def load_force_policy(path: Path | None) -> dict | None:
    if path is None or (not path.is_symlink() and not path.exists()):
        return None
    value = read_object(path)
    if set(value) != FORCE_POLICY_KEYS:
        raise ValueError("force policy must have exactly version, force, forceReason")
    if not isinstance(value["version"], str) or not release_drift.STABLE_VERSION.fullmatch(value["version"]):
        raise ValueError("force policy version must be X.Y.Z")
    if value["force"] not in ("soft", "hard"):
        raise ValueError("force policy force must be soft or hard")
    if value["forceReason"] not in ("security", "incompatible"):
        raise ValueError("force policy forceReason must be security or incompatible")
    return value


def apply_force_policy(manifest: dict, policy: dict | None) -> bool:
    """Attach force/forceReason when the policy names this exact version."""
    if policy is None or manifest.get("version") != policy["version"]:
        return False
    if "force" in manifest or "forceReason" in manifest:
        raise ValueError("candidate already carries force keys")
    manifest["force"] = policy["force"]
    manifest["forceReason"] = policy["forceReason"]
    return True


def apply_rollout(
    manifest: dict,
    *,
    salt: str | None,
    percent: str | None,
    force_platforms: list[str] | None,
) -> bool:
    """Merge the optional keys. Returns whether the object changed."""
    changed = False
    salt_text = _present(salt)
    percent_text = _present(percent)
    if (salt_text is None) != (percent_text is None):
        raise ValueError("rollout salt and percent must be set together")
    if salt_text is not None and percent_text is not None:
        if re.fullmatch(r"(?:0|[1-9][0-9]?|100)", percent_text) is None:
            raise ValueError("rollout percent must be an integer from 0 to 100")
        rollout = {"salt": salt_text, "percent": int(percent_text)}
        if manifest.get("rollout") != rollout:
            manifest["rollout"] = rollout
            changed = True
    if force_platforms is not None and manifest.get("forcePlatforms") != force_platforms:
        manifest["forcePlatforms"] = list(force_platforms)
        changed = True
    return changed


def validate_candidate(manifest: dict) -> None:
    # The unsigned candidate does not yet carry promotionEvidence. Check the
    # inputs we are about to edit without applying signed-manifest policy.
    if not isinstance(manifest, dict) or "sig" in manifest:
        raise ValueError("expected an unsigned candidate")
    if type(manifest.get("schemaVersion")) is not int or manifest["schemaVersion"] != 1:
        raise ValueError("candidate schemaVersion must be integer 1")
    if manifest.get("channel") != "stable":
        raise ValueError("candidate channel must be stable")
    version = manifest.get("version")
    if not isinstance(version, str) or not release_drift.STABLE_VERSION.fullmatch(version):
        raise ValueError("candidate version must be canonical X.Y.Z")
    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict) or not platforms:
        raise ValueError("candidate platforms must be a non-empty object")
    for name, asset in platforms.items():
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
            raise ValueError("invalid candidate platform name")
        if (
            not isinstance(asset, dict)
            or not isinstance(asset.get("url"), str)
            or not re.fullmatch(r"https://[^\s/?#]+/\S+", asset["url"])
            or not isinstance(asset.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", asset["sha256"])
        ):
            raise ValueError("candidate artifact requires a URL and SHA-256")


def encode_candidate(manifest: dict) -> bytes:
    encoded = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    raw = (encoded + "\n").encode("utf-8")
    if len(raw) > release_drift.MAX_MANIFEST_BYTES:
        raise ValueError("updated manifest exceeds size limit")
    return raw


def write_candidate(path: Path, raw: bytes) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_bytes(raw)
        shutil.copymode(path, staged)
        staged.replace(path)


def main() -> int:
    parser = release_drift.ReleaseParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true", help="预览并校验变更，保留原文件")
    parser.add_argument(
        "--verifier",
        type=Path,
        default=Path(__file__).with_name("verify-update-manifest.py"),
    )
    parser.add_argument(
        "--salt", default=os.environ.get("YUELINK_UPDATE_ROLLOUT_SALT", ROLLOUT_SALT_DEFAULT)
    )
    parser.add_argument(
        "--percent",
        default=os.environ.get("YUELINK_UPDATE_ROLLOUT_PERCENT", ROLLOUT_PERCENT_DEFAULT),
    )
    parser.add_argument(
        "--force-platforms",
        default=os.environ.get("YUELINK_UPDATE_FORCE_PLATFORMS", FORCE_PLATFORMS_DEFAULT),
    )
    parser.add_argument(
        "--force-policy",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "policy/update-force.json",
    )
    args = parser.parse_cli("update_rollout")
    if isinstance(args, int):
        return args
    stage = "verifier"
    try:
        with ExitStack() as stack:
            if args.json:
                # A custom verifier can print on import as well as on validation.
                stack.enter_context(redirect_stdout(io.StringIO()))
                stack.enter_context(redirect_stderr(io.StringIO()))
            verifier = load_verifier(args.verifier)
            stage = "invalid_manifest"
            manifest = read_object(args.manifest)
            validate_candidate(manifest)
            verifier._validate_rollout_extension(manifest)
            stage = "invalid_rollout"
            rollout = apply_rollout(
                manifest,
                salt=args.salt,
                percent=args.percent,
                force_platforms=parse_force_platforms(args.force_platforms),
            )
            stage = "invalid_force_policy"
            forced = apply_force_policy(manifest, load_force_policy(args.force_policy))
            stage = "invalid_rollout"
            verifier._validate_rollout_extension(manifest)
            # Only expose bounded scalars, even with a custom verifier.
            percent = manifest["rollout"]["percent"] if "rollout" in manifest else 100
            platforms = manifest.get("forcePlatforms", [])
            if type(percent) is not int or not 0 <= percent <= 100 or not isinstance(platforms, list):
                raise ValueError("invalid rollout summary")
            platform_count = len(platforms)
            would_change = rollout or forced
            if would_change:
                raw = encode_candidate(manifest)
                if not args.dry_run:
                    stage = "write_failed"
                    write_candidate(args.manifest, raw)
    except (Exception, SystemExit) as exc:
        if args.json:
            return release_drift.diagnostic(
                "update_rollout", 1, stage, changed=False, dry_run=args.dry_run
            )
        if isinstance(exc, SystemExit):
            raise
        print(
            str(exc) if isinstance(exc, ValueError) else "cannot apply update rollout", file=sys.stderr
        )
        return 1
    if args.json:
        return release_drift.diagnostic(
            "update_rollout",
            0,
            dry_run=args.dry_run,
            would_change=would_change,
            changed=would_change and not args.dry_run,
            channel="stable",
            percent=percent,
            force_platforms_count=platform_count,
            force_policy_matched=forced,
            force_policy_applied=forced and not args.dry_run,
        )
    if args.dry_run:
        decision = "有变更" if would_change else "无变更"
        print(f"预演完成，稳定渠道灰度比例为 {percent}%，{decision}，未写入文件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
