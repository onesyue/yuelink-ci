#!/usr/bin/env python3
"""Attach optional rollout and per-platform force keys to an unsigned candidate.

The release environment supplies the values. When they are unset this script
leaves the file bytes unchanged: a missing `rollout` means percent 100, and a
missing `forcePlatforms` keeps `force: hard` global.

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

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path
from typing import Final

ROLLOUT_SALT_DEFAULT: Final = None
ROLLOUT_PERCENT_DEFAULT: Final = None
FORCE_PLATFORMS_DEFAULT: Final = ""
DEFAULT_VERIFIER = Path(__file__).with_name("verify-update-manifest.py")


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


def load_force_policy(path: Path | None, *, verifier=None) -> dict | None:
    if path is None or not path.exists():
        return None
    if verifier is None:
        verifier = load_verifier(DEFAULT_VERIFIER)
    value = verifier._load_json_object(path.read_bytes())
    if set(value) != FORCE_POLICY_KEYS:
        raise ValueError("force policy must have exactly version, force, forceReason")
    verifier._stable_version(value["version"])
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
        manifest["rollout"] = {"salt": salt_text, "percent": int(percent_text)}
        changed = True
    if force_platforms is not None:
        manifest["forcePlatforms"] = list(force_platforms)
        changed = True
    return changed


def _report(**result: object) -> None:
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        if "--json" in sys.argv[1:]:
            _report(ok=False, error="命令行参数无效")
            self.exit(2)
        super().error(message)


def main() -> int:
    parser = _Parser(description=__doc__)
    parser.add_argument(
        "--json", action="store_true", help="以 JSON 输出灰度阶段和比例"
    )
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument(
        "--verifier",
        type=Path,
        default=DEFAULT_VERIFIER,
    )
    parser.add_argument(
        "--salt",
        default=os.environ.get("YUELINK_UPDATE_ROLLOUT_SALT", ROLLOUT_SALT_DEFAULT),
    )
    parser.add_argument(
        "--percent",
        default=os.environ.get(
            "YUELINK_UPDATE_ROLLOUT_PERCENT", ROLLOUT_PERCENT_DEFAULT
        ),
    )
    parser.add_argument(
        "--force-platforms",
        default=os.environ.get(
            "YUELINK_UPDATE_FORCE_PLATFORMS", FORCE_PLATFORMS_DEFAULT
        ),
    )
    parser.add_argument(
        "--force-policy",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "policy/update-force.json",
    )
    args = parser.parse_args()
    error = "无法加载清单校验脚本"
    try:
        verifier = load_verifier(args.verifier)
        # 旧版自定义校验器只提供灰度校验，读取和版本检查仍使用本地规则。
        reader = (
            verifier
            if hasattr(verifier, "_load_json_object")
            else load_verifier(DEFAULT_VERIFIER)
        )
        error = "候选清单格式或版本号无效"
        raw = args.manifest.read_bytes()
        manifest = reader._load_json_object(raw)
        reader._stable_version(manifest.get("version"))
        error = "灰度配置无效，比例须为 0 到 100 的整数"
        # 即使本次提供了覆盖值，也不能掩盖候选中已有的非法比例。
        if "rollout" in manifest:
            reader._validate_rollout_extension({"rollout": manifest["rollout"]})
        changed = apply_rollout(
            manifest,
            salt=args.salt,
            percent=args.percent,
            force_platforms=parse_force_platforms(args.force_platforms),
        )
        error = "强制更新策略无效"
        policy = load_force_policy(args.force_policy, verifier=reader)
        changed = apply_force_policy(manifest, policy) or changed
        # 未签名候选还没有晋级证据，只校验灰度和强制更新字段。
        error = "灰度或强制更新配置无效"
        verifier._validate_rollout_extension(manifest)
        if changed:
            error = "候选清单无法编码为有效的 JSON"
            encoded = json.dumps(
                manifest,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
            data = (encoded + os.linesep).encode("utf-8")
            args.manifest.write_bytes(data)
            changed = data != raw
    except (ValueError, OSError, RuntimeError) as exc:
        if isinstance(exc, OSError):
            error = "无法读写清单、策略或校验脚本"
        if args.json:
            _report(ok=False, error=error)
        else:
            print(exc if isinstance(exc, ValueError) else error, file=sys.stderr)
        return 1
    if args.json:
        percent = manifest.get("rollout", {}).get("percent", 100)
        stage = "暂停" if percent == 0 else "全量" if percent == 100 else "灰度"
        _report(
            ok=True,
            version=manifest["version"],
            stage=stage,
            percent=percent,
            changed=changed,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
