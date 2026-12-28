"""Unit and mutation tests for scripts/ios_appstore_preflight.py."""

from __future__ import annotations

import json
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ios_appstore_preflight as mod  # noqa: E402


def _write_plist(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        plistlib.dump(data, fh)


def _seed_valid_repo(root: Path) -> None:
    _write_plist(
        root / "ios/Runner/Info.plist",
        {
            "ITSAppUsesNonExemptEncryption": True,
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        },
    )
    _write_plist(
        root / "ios/PacketTunnel/PacketTunnel.entitlements",
        {
            "com.apple.security.application-groups": ["group.com.yueto.yuelink"],
            "com.apple.developer.networking.networkextension": [
                "packet-tunnel-provider"
            ],
        },
    )
    _write_plist(
        root / "ios/PacketTunnel/Info.plist",
        {"CFBundleIdentifier": "$(PRODUCT_BUNDLE_IDENTIFIER)"},
    )
    for rel in (
        "Runner/PrivacyInfo.xcprivacy",
        "PacketTunnel/PrivacyInfo.xcprivacy",
        "YueLinkWidget/PrivacyInfo.xcprivacy",
    ):
        _write_plist(root / "ios" / rel, {"NSPrivacyTracking": False})

    (root / "lib/modules/settings/widgets").mkdir(parents=True, exist_ok=True)
    (root / "lib/main_launch_checks.dart").write_text(
        "if (!EnvConfig.isStandalone) return;\n", encoding="utf-8"
    )
    (root / "lib/modules/settings/widgets/update_tiles.dart").write_text(
        "const showDownloads = EnvConfig.isStandalone;\n", encoding="utf-8"
    )
    (root / "lib/modules/settings/widgets/vpn_privacy_consent_sheet.dart").write_text(
        "class VpnPrivacyConsentPage {}\n", encoding="utf-8"
    )
    (root / "lib/i18n").mkdir(parents=True, exist_ok=True)
    (root / "lib/i18n/strings.i18n.json").write_text(
        json.dumps({"onboardingDiagnosticsBody": "Client diagnostics may be associated with your account."}),
        encoding="utf-8",
    )


class TestIosAppstorePreflight(unittest.TestCase):
    def test_valid_tree_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_valid_repo(root)
            self.assertEqual(mod.check_repo(root), [])

    def test_mutations_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_valid_repo(root)

            # Break Guideline 2.5.4 + ATS + export compliance
            _write_plist(
                root / "ios/Runner/Info.plist",
                {
                    "UIBackgroundModes": ["audio"],
                    "NSAppTransportSecurity": {"NSAllowsArbitraryLoads": True},
                },
            )
            # Break ITMS-90046
            _write_plist(
                root / "ios/PacketTunnel/PacketTunnel.entitlements",
                {"com.apple.security.network.client": True},
            )
            # Break STANDALONE=false gating
            (root / "lib/main_launch_checks.dart").write_text(
                "if (!EnvConfig.isStandalone && !Platform.isIOS) return;\n",
                encoding="utf-8",
            )
            # Break i18n anonymous copy
            (root / "lib/i18n/strings.i18n.json").write_text(
                json.dumps({"onboardingDiagnosticsBody": "collects anonymous diagnostics"}),
                encoding="utf-8",
            )
            errors = mod.check_repo(root)
            joined = "\n".join(errors)
            self.assertIn("Guideline 2.5.4", joined)
            self.assertIn("ITSAppUsesNonExemptEncryption", joined)
            self.assertIn("NSAllowsArbitraryLoads", joined)
            self.assertIn("ITMS-90046", joined)
            self.assertIn("Guideline 2.5.2", joined)
            self.assertIn("anonymous", joined)

    def test_validate_workflow_wires_preflight(self) -> None:
        wf = (ROOT / ".github/workflows/validate.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/ios_appstore_preflight.py", wf)


if __name__ == "__main__":
    unittest.main()
