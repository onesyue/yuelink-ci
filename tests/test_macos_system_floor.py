"""Offline checks on synthetic bundles and copies of the isolated floor fixture."""

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "scripts/lib/macos_system_floor.py"
VERIFIER = ROOT / "scripts/verify-update-manifest.py"
FIXTURE = ROOT / "tests/fixtures/macos-system-floor-20261008/manifest.json"
INFO = {"CFBundleExecutable": "Runner", "LSMinimumSystemVersion": "13.0"}


class MacOSSystemFloorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / "manifest.json"
        self.manifest.write_bytes(FIXTURE.read_bytes())
        self.app = self.root / "Example.app"
        self.binary = self.app / "Contents/MacOS/Runner"
        self.binary.parent.mkdir(parents=True)
        self.binary.write_bytes(b"fixture only")
        self.plist = self.app / "Contents/Info.plist"
        self.plist.write_bytes(plistlib.dumps(INFO))

    def diagnostic(self, expected=1):
        result = subprocess.run(
            [sys.executable, CHECK, self.manifest, self.app],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertEqual(
            result.stdout, json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n"
        )
        self.assertIs(data["ok"], expected == 0)
        return data

    def test_numeric_floor_comparison(self):
        document = json.loads(self.manifest.read_bytes())
        for minimum, declared, relation in (
            ("13.0", "13", "equal"),
            ("13", "13.0.0", "equal"),
            ("013.00", "13.000.0", "equal"),
            ("0", "0.0.1", "higher"),
            ("13.9", "13.10", "higher"),
            ("13.10", "13.9.999", "lower"),
            ("13.0.10", "13.0.9", "lower"),
            ("99.999.999", "100", "higher"),
            ("999.999.999", "999.999.999", "equal"),
        ):
            with self.subTest(minimum=minimum, declared=declared):
                document["platforms"]["macos-universal"]["minimumSystemVersion"] = minimum
                self.manifest.write_text(json.dumps(document))
                info = {**INFO, "LSMinimumSystemVersion": declared}
                self.plist.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
                self.assertEqual(
                    self.diagnostic(0 if relation == "equal" else 1),
                    {
                        "ok": relation == "equal",
                        "manifestMinimum": minimum,
                        "plistMinimum": declared,
                        "plistComparedToManifest": relation,
                    },
                )

    def test_xml_matches_isolated_fixture_without_modification(self):
        files = (self.manifest, self.plist, self.binary)
        before = [path.read_bytes() for path in files]
        self.assertEqual(self.diagnostic(0)["plistComparedToManifest"], "equal")
        self.assertEqual([path.read_bytes() for path in files], before)

    def test_bad_plist_floor(self):
        for value in (True, 13, ["13"], "13.", "１３", "13.0\n", "1000", "1.2.3.4"):
            with self.subTest(value=value):
                self.plist.write_bytes(plistlib.dumps({**INFO, "LSMinimumSystemVersion": value}))
                self.assertEqual(self.diagnostic()["error"], "invalid LSMinimumSystemVersion")

    def test_malformed_plist(self):
        for raw, error in (
            (b"bplist00bad", "invalid Info.plist"),
            (b"<plist><dict>private-fixture", "invalid Info.plist"),
            (b"<plist><date>bad</date></plist>", "invalid Info.plist"),
            (
                b"<plist><dict><key>a</key><true/><key>a</key><false/></dict></plist>",
                "invalid Info.plist",
            ),
            (plistlib.dumps(INFO).replace(b"<dict>", b"<dict/><dict>"), "invalid Info.plist"),
            (plistlib.dumps([]), "invalid Info.plist"),
            (plistlib.dumps([], fmt=plistlib.FMT_BINARY), "invalid Info.plist"),
            (plistlib.dumps({"CFBundleExecutable": "Runner"}), "missing LSMinimumSystemVersion"),
            (plistlib.dumps({"LSMinimumSystemVersion": "13"}), "invalid CFBundleExecutable"),
            (
                plistlib.dumps({**INFO, "CFBundleExecutable": "../Info.plist"}),
                "invalid CFBundleExecutable",
            ),
        ):
            with self.subTest(raw=raw[:40], error=error):
                self.plist.write_bytes(raw)
                self.assertEqual(self.diagnostic(), {"ok": False, "error": error})

    def test_bad_manifest(self):
        for raw, error in (
            (b"\xff", "invalid manifest JSON"),
            (b'{"platforms":{},"platforms":{}}', "invalid manifest JSON"),
            (b'{"platforms":[]}', "missing macOS manifest floor"),
            (b'{"platforms":{"macos-universal":{}}}', "missing macOS manifest floor"),
            (
                b'{"platforms":{"macos-universal":{"minimumSystemVersion":false}}}',
                "platform macos-universal has invalid minimumSystemVersion",
            ),
        ):
            with self.subTest(raw=raw):
                self.manifest.write_bytes(raw)
                self.assertEqual(self.diagnostic(), {"ok": False, "error": error})

    def test_missing_input(self):
        for path, error in (
            (self.manifest, "cannot read manifest input"),
            (self.plist, "cannot read Info.plist"),
            (self.binary, "missing app binary"),
        ):
            with self.subTest(error=error):
                before = path.read_bytes()
                path.unlink()
                try:
                    self.assertEqual(self.diagnostic(), {"ok": False, "error": error})
                finally:
                    path.write_bytes(before)

    def test_verifier_failure_stays_closed_without_host_paths(self):
        for path, reason in (
            (self.root / "private-input", "cannot read manifest input"),
            (ROOT / "tests/fixtures/update-manifest-v1.json", "cannot run openssl"),
        ):
            with self.subTest(reason=reason):
                result = subprocess.run(
                    [sys.executable, VERIFIER, path],
                    cwd=self.root,
                    env={**os.environ, "PATH": str(self.root)},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(
                    result.stderr, f"FATAL: untrusted YueLink update manifest: {reason}\n"
                )
