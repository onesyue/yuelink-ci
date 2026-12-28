#!/usr/bin/env python3
"""Read-only iOS App Store static preflight gate for YueLink source trees.

Checks the static invariants required for US App Store submission (Guideline 2.5.2,
2.5.4, 5.1.1, 5.4, ATS, ITMS-90046, Privacy Manifest, and i18n accuracy) without
making any network requests or mutating the checkout.

Usage:
    python3 scripts/ios_appstore_preflight.py <yuelink-repo-root>
"""

from __future__ import annotations

import json
import plistlib
import re
import sys
from pathlib import Path


def _load_plist(path: Path) -> dict:
    with path.open("rb") as fh:
        data = plistlib.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} did not decode to a plist dict")
    return data


def check_repo(repo_root: Path) -> list[str]:
    errors: list[str] = []
    ios_dir = repo_root / "ios"
    lib_dir = repo_root / "lib"

    # 1. ios/Runner/Info.plist
    runner_plist_path = ios_dir / "Runner/Info.plist"
    if not runner_plist_path.exists():
        return [f"Missing {runner_plist_path}"]
    runner = _load_plist(runner_plist_path)

    bg_modes = runner.get("UIBackgroundModes", [])
    if isinstance(bg_modes, list) and "audio" in bg_modes:
        errors.append(
            "Guideline 2.5.4: ios/Runner/Info.plist declares UIBackgroundModes=audio"
        )

    if runner.get("ITSAppUsesNonExemptEncryption") is not True:
        errors.append(
            "Export compliance: ios/Runner/Info.plist must set ITSAppUsesNonExemptEncryption=true"
        )

    ats = runner.get("NSAppTransportSecurity", {})
    if isinstance(ats, dict) and ats.get("NSAllowsArbitraryLoads") is True:
        errors.append(
            "ATS: ios/Runner/Info.plist sets global NSAllowsArbitraryLoads=true; "
            "narrow to NSAllowsLocalNetworking=true"
        )

    # 2. ios/PacketTunnel/PacketTunnel.entitlements (ITMS-90046)
    pt_ent_path = ios_dir / "PacketTunnel/PacketTunnel.entitlements"
    if not pt_ent_path.exists():
        errors.append(f"Missing {pt_ent_path}")
    else:
        pt_ent = _load_plist(pt_ent_path)
        forbidden_macos_keys = {
            "com.apple.security.network.client",
            "com.apple.security.network.server",
            "com.apple.security.app-sandbox",
        }
        bad_keys = sorted(forbidden_macos_keys.intersection(pt_ent.keys()))
        if bad_keys:
            errors.append(
                f"ITMS-90046: ios/PacketTunnel/PacketTunnel.entitlements contains macOS sandbox keys: {bad_keys}"
            )

    # 3. ios/PacketTunnel/Info.plist CFBundleIdentifier
    pt_info_path = ios_dir / "PacketTunnel/Info.plist"
    if not pt_info_path.exists():
        errors.append(f"Missing {pt_info_path}")
    else:
        pt_info = _load_plist(pt_info_path)
        if pt_info.get("CFBundleIdentifier") != "$(PRODUCT_BUNDLE_IDENTIFIER)":
            errors.append(
                "ios/PacketTunnel/Info.plist must set CFBundleIdentifier=$(PRODUCT_BUNDLE_IDENTIFIER)"
            )

    # 4. PrivacyInfo.xcprivacy across all 3 iOS targets
    for rel in (
        "Runner/PrivacyInfo.xcprivacy",
        "PacketTunnel/PrivacyInfo.xcprivacy",
        "YueLinkWidget/PrivacyInfo.xcprivacy",
    ):
        p = ios_dir / rel
        if not p.exists():
            errors.append(f"Privacy Manifest: missing ios/{rel}")
            continue
        try:
            manifest = _load_plist(p)
        except Exception as exc:  # pragma: no cover
            errors.append(f"Privacy Manifest: invalid plist ios/{rel}: {exc}")
            continue
        if manifest.get("NSPrivacyTracking") is not False:
            errors.append(
                f"Privacy Manifest: ios/{rel} must declare NSPrivacyTracking=false"
            )

    # 5. Guideline 2.5.2 STANDALONE=false iOS updater gating
    for rel in (
        "lib/main_launch_checks.dart",
        "lib/modules/settings/widgets/update_tiles.dart",
    ):
        p = repo_root / rel
        if not p.exists():
            continue
        for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if ("!EnvConfig.isStandalone" in line and "Platform.isIOS" in line) or (
                "EnvConfig.isStandalone" in line and "|| Platform.isIOS" in line
            ):
                errors.append(
                    f"Guideline 2.5.2: {rel}:{idx} bypasses STANDALONE=false on iOS: {line.strip()}"
                )

    # 6. Guideline 5.4 pre-connect / pre-purchase privacy consent flow
    has_54 = False
    if lib_dir.exists():
        for dart_file in lib_dir.rglob("*.dart"):
            txt = dart_file.read_text(encoding="utf-8", errors="ignore")
            if re.search(
                r"vpnPrivacyConsent|preConnectPrivacy|guideline54|dataCollectionDisclosure",
                txt,
                re.I,
            ):
                has_54 = True
                break
    if not has_54:
        errors.append(
            "Guideline 5.4: missing dedicated pre-connect / pre-purchase VPN privacy consent screen in lib/"
        )

    # 7. i18n copy parity — no stale "anonymous" diagnostics claim in strings.i18n.json
    i18n_en = lib_dir / "i18n/strings.i18n.json"
    if i18n_en.exists():
        try:
            strings = json.loads(i18n_en.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON in lib/i18n/strings.i18n.json: {exc}")
        else:
            for key, val in strings.items():
                if isinstance(val, str) and "anonymous" in val.lower():
                    errors.append(
                        f"Guideline 5.4 copy drift: lib/i18n/strings.i18n.json key {key!r} still says 'anonymous'"
                    )

    return errors


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("Usage: ios_appstore_preflight.py <yuelink-repo-root>", file=sys.stderr)
        return 2
    repo_root = Path(argv[1]).resolve()
    errors = check_repo(repo_root)
    if errors:
        print("iOS App Store static preflight FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(f"iOS App Store static preflight PASSED ({repo_root})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
