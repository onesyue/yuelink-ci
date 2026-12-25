"""Gate packaging icon inputs, --compare-artifacts wiring, and retired logo hashes."""

from __future__ import annotations

import hashlib
import json
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

import scripts.check_packaging_icons as gate

ROOT = Path(__file__).resolve().parents[1]
RETIRED_FAVICON_SHA = (
    "5b477ab94316eb6c7161731cfa5c1a4f" + "9e07b427cbfb5e1521922e71b67e8359"
)


def make_png(width: int, height: int, rgba: tuple[int, int, int, int] = (20, 150, 255, 255)) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I4s", len(payload), tag) + payload + struct.pack(">I", crc)

    row = b"\x00" + bytes(rgba) * width
    raw = row * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def make_ico_with_png_frames(sizes: tuple[int, ...] = (16, 32, 256)) -> bytes:
    frames = [make_png(size, size) for size in sizes]
    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = []
    for size, frame in zip(sizes, frames):
        dim_byte = 0 if size == 256 else size
        entries.append(struct.pack("<BBBBHHII", dim_byte, dim_byte, 0, 0, 1, 32, len(frame), offset))
        offset += len(frame)
    return header + b"".join(entries) + b"".join(frames)


def make_bmp(width: int, height: int) -> bytes:
    row_stride = (width * 3 + 3) & ~3
    pixel_bytes = b"\xff\x96\x14" * width
    padded_row = pixel_bytes + b"\x00" * (row_stride - len(pixel_bytes))
    body = padded_row * height
    file_size = 54 + len(body)
    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    dib_header = struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(body), 2835, 2835, 0, 0)
    return file_header + dib_header + body


class BuilderPackagingSurfaceTests(unittest.TestCase):
    def test_builder_summary_groups_failures_without_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp)
            args = [sys.executable, str(ROOT / "scripts/check_packaging_icons.py"),
                    "--builder-root", tmp, "--summary-json"]
            result = subprocess.run(args, capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "")
            self.assertNotIn(tmp, result.stdout)
            self.assertEqual(json.loads(result.stdout)["counts"]["BUILDER-SURFACE-MISSING"], 3)
            self._copy_builder_fixture(fixture)
            (fixture / "scripts/stable_preflight.py").write_bytes(b"\xff")
            result = subprocess.run(args, capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout)["counts"]["BUILDER-SURFACE-ENCODING"], 1)

    def test_live_builder_surfaces_are_clean_and_wired(self) -> None:
        audit = gate.audit_builder_surfaces(ROOT)
        self.assertEqual(audit.problems, ())
        self.assertGreaterEqual(audit.scanned_files, gate.BUILDER_FILE_FLOOR)
        self.assertGreaterEqual(len(audit.packaging_paths), gate.BUILDER_ICON_FLOOR)
        self.assertGreaterEqual(len(audit.compare_filenames), gate.COMPARE_WIRING_FLOOR)
        self.assertIn("assets/dmg_background.png", audit.packaging_paths)
        self.assertIn("assets/icon.png", audit.packaging_paths)
        self.assertIn("assets/icon_desktop.png", audit.packaging_paths)
        self.assertIn(
            "macos/Runner/Assets.xcassets/AppIcon.appiconset/app_icon_1024.png",
            audit.packaging_paths,
        )
        self.assertIn("linux__hicolor_yuelink.png", audit.compare_filenames)
        self.assertIn("macos__volicon_1024.png", audit.compare_filenames)
        self.assertIn(RETIRED_FAVICON_SHA, gate.RETIRED_LOGO_SHA256)

        cli = subprocess.run(
            [sys.executable, str(ROOT / "scripts/check_packaging_icons.py"), "--builder-root", str(ROOT)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertIn("packaging-icons builder gate:", cli.stdout)

    def _copy_builder_fixture(self, dest: Path) -> None:
        for rel in (
            ".github/workflows/build-matrix.yml",
            ".github/workflows/publish.yml",
            "scripts/stable_preflight.py",
            "scripts/check_packaging_icons.py",
            "README.md",
            "release.sh",
            "sync-build.sh",
        ):
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, target)

    def test_rejects_fail_open_icon_check_and_broken_compare_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp)
            self._copy_builder_fixture(fixture)
            matrix = fixture / ".github/workflows/build-matrix.yml"
            original = matrix.read_text(encoding="utf-8")

            matrix.write_text(
                original + '\n          if [ -f "assets/icon_desktop.png" ]; then echo bad; fi\n',
                encoding="utf-8",
            )
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertTrue(any(p.startswith("PACKAGING-ICON-FAIL-OPEN:") for p in audit.problems), audit.problems)

            matrix.write_text(
                original.replace("linux__hicolor_yuelink.png", "darwin__hicolor_yuelink.png"),
                encoding="utf-8",
            )
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertTrue(any("COMPARE-ARTIFACTS-WIRING:" in p for p in audit.problems), audit.problems)

            matrix.write_text(
                original.replace("linux__hicolor_yuelink.png", "linux_single_underscore.png"),
                encoding="utf-8",
            )
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertTrue(any("COMPARE-ARTIFACTS-WIRING:" in p for p in audit.problems), audit.problems)

            matrix.write_text(original, encoding="utf-8")
            preflight = fixture / "scripts/stable_preflight.py"
            preflight.write_text(
                preflight.read_text(encoding="utf-8").replace("--compare-artifacts", "--noop"),
                encoding="utf-8",
            )
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertTrue(any("COMPARE-ARTIFACTS-WIRING:" in p for p in audit.problems), audit.problems)

    def test_compare_requires_live_commands_and_distinct_samples_in_each_platform_step(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp)
            self._copy_builder_fixture(fixture)
            matrix = fixture / ".github/workflows/build-matrix.yml"
            original = matrix.read_text()
            call = 'python3 scripts/check_brand_parity.py --root . --compare-artifacts "$BRAND_ARTIFACTS"'
            for before, after in (
                (call, "# " + call),
                (call, call + " || true"),
                (call, call.replace("BRAND_ARTIFACTS", "RUNNER_TEMP")),
                ("linux__appdir_yuelink.png", "linux__hicolor_yuelink.png"),
                ("linux__appdir_yuelink.png", "macos__appdir_yuelink.png"),
                ('cp "$ICONSET/icon_512x512.png"', '# cp "$ICONSET/icon_512x512.png"'),
            ):
                with self.subTest(after=after):
                    matrix.write_text(original.replace(before, after, 1))
                    audit = gate.audit_builder_surfaces(fixture, file_floor=5)
                    self.assertTrue(any("COMPARE-ARTIFACTS-WIRING:" in p for p in audit.problems))

    def test_rejects_inline_datauri_unversioned_icon_url_and_retired_hash_in_builder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp)
            self._copy_builder_fixture(fixture)
            publish = fixture / ".github/workflows/publish.yml"
            base = publish.read_text(encoding="utf-8")

            publish.write_text(
                base + '\n# <img src="data:image/svg+xml,%3Csvg/%3E">\n',
                encoding="utf-8",
            )
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertTrue(any(p.startswith("INLINE-ICON-DATAURI:") for p in audit.problems), audit.problems)

            publish.write_text(
                base + "\n# https://yue.to/favicon.ico\n",
                encoding="utf-8",
            )
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertTrue(any(p.startswith("UNVERSIONED-ICON-URL:") for p in audit.problems), audit.problems)

            versioned_sha = "071be88906b6318d551389b5056fdb0a087a12c6a5f99805c83513eb8db39895"
            publish.write_text(
                base + f"\n# https://yue.to/favicon.ico?v={versioned_sha}\n",
                encoding="utf-8",
            )
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertEqual(audit.problems, ())

            publish.write_text(base + f"\n# {RETIRED_FAVICON_SHA}\n", encoding="utf-8")
            audit = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertTrue(any(p.startswith("RETIRED-LOGO-HASH:") for p in audit.problems), audit.problems)

    def test_short_walk_and_symlink_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside_tmp:
            fixture = Path(tmp)
            self._copy_builder_fixture(fixture)
            short = gate.audit_builder_surfaces(fixture, file_floor=999)
            self.assertTrue(any("PACKAGING-SCAN-EMPTY: scanned only" in p for p in short.problems))

            outside_file = Path(outside_tmp) / "outside.md"
            outside_file.write_text("ok\n", encoding="utf-8")
            (fixture / "docs").mkdir(exist_ok=True)
            (fixture / "docs/linked.md").symlink_to(outside_file)
            linked = gate.audit_builder_surfaces(fixture, file_floor=5)
            self.assertIn("BUILDER-SURFACE-SYMLINK: docs/linked.md", linked.problems)


class IconBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = self.root / gate.BRAND_MANIFEST_REL
        self.manifest.parent.mkdir(parents=True)
        self.png = {"path": "icon.png", "variant": "full", "size": 32, "sha256": "a" * 64}

    def write_targets(self, targets: list[dict]) -> None:
        self.manifest.write_text(
            json.dumps({"schema": 1, "repo": "yuelink", "targets": targets}),
            encoding="utf-8",
        )

    def test_empty_targets_and_invalid_dimensions(self) -> None:
        missing = {k: v for k, v in self.png.items() if k != "size"}
        ico = dict(missing, path="icon.ico")
        for targets in (
            [],
            [missing],
            [ico],
            [dict(ico, sizes=[])],
            [dict(ico, sizes=[32, 0])],
            *([dict(self.png, size=size)] for size in (0, True, -1, [], [32], [32, None], [32, 0])),
        ):
            with self.subTest(targets=targets):
                self.write_targets(targets)
                with self.assertRaisesRegex(gate.PackagingIconError, "BRAND-MANIFEST-INVALID"):
                    gate.load_brand_manifest(self.root)
        self.write_targets([dict(ico, sizes=[16, 32, 256]), dict(self.png, size=[32, 64])])
        _, by_path = gate.load_brand_manifest(self.root)
        self.assertEqual(sorted(by_path), ["icon.ico", "icon.png"])

    def test_bad_catalog_reports_the_catalog_path(self) -> None:
        self.write_targets([self.png])
        catalog = self.root / "ios/Runner/Assets.xcassets/AppIcon.appiconset/Contents.json"
        catalog.parent.mkdir(parents=True)
        for data in ('{"images":[]}', "[]", "{"):
            with self.subTest(data=data):
                catalog.write_text(data, encoding="utf-8")
                with self.assertRaisesRegex(
                    gate.PackagingIconError,
                    r"PACKAGING-CATALOG-INVALID: ios/Runner/Assets\.xcassets/AppIcon\.appiconset/Contents\.json",
                ):
                    gate.collect_packaging_inputs(self.root)

    def test_rejects_corrupt_png_even_with_another_valid_sample(self) -> None:
        valid = make_png(32, 32)
        (self.root / "other.png").write_bytes(valid)
        manifest = {"targets": [dict(self.png, path="other.png"), self.png]}
        bad_depth_ihdr = struct.pack(">IIBBBBB", 32, 32, 3, 6, 0, 0, 0)
        bad_depth = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13)
            + b"IHDR"
            + bad_depth_ihdr
            + struct.pack(">I", gate.zlib.crc32(b"IHDR" + bad_depth_ihdr))
        )
        for label, payload in (
            ("signature", b"!" + valid[1:]),
            ("truncated", valid[:24]),
            ("length", valid[:8] + struct.pack(">I", 12) + valid[12:]),
            ("type", valid[:12] + b"IDAT" + valid[16:]),
            ("CRC", valid[:29] + bytes(4) + valid[33:]),
            ("bad depth", bad_depth),
            ("width", make_png(0, 32)),
            ("height", make_png(32, 0)),
            ("wrong size", make_png(64, 32)),
        ):
            with self.subTest(label=label):
                (self.root / "icon.png").write_bytes(payload)
                with self.assertRaisesRegex(gate.PackagingIconError, "BRAND-ARTIFACT-MISMATCH: icon.png"):
                    gate.stage_compare_artifacts(self.root, manifest, self.root / "stage")

    def test_ico_frame_header_and_directory_must_agree(self) -> None:
        ico = make_ico_with_png_frames((32, 256))
        target = {"path": "icon.ico", "variant": "full", "sizes": [32, 256]}
        offset = ico.index(b"\x89PNG")
        for label, payload in (
            ("directory width", ico[:6] + b"\x40" + ico[7:]),
            ("short frame", ico[:14] + struct.pack("<I", 4) + ico[18:]),
            ("header type", ico[: offset + 12] + b"IDAT" + ico[offset + 16 :]),
        ):
            with self.subTest(label=label):
                (self.root / "icon.ico").write_bytes(payload)
                with self.assertRaisesRegex(gate.PackagingIconError, "BRAND-ARTIFACT-MISMATCH: icon.ico"):
                    gate.stage_compare_artifacts(self.root, {"targets": [target]}, self.root / "stage")

    def test_first_invalid_path_is_independent_of_manifest_order(self) -> None:
        targets = [dict(self.png, path=name) for name in ("z.png", "a.png")]
        for name in ("z.png", "a.png"):
            (self.root / name).write_bytes(b"bad")
        for order in (targets, targets[::-1]):
            with self.subTest(first=order[0]["path"]):
                with self.assertRaisesRegex(gate.PackagingIconError, "BRAND-ARTIFACT-MISMATCH: a.png"):
                    gate.stage_compare_artifacts(self.root, {"targets": order}, self.root / "stage")
                self.write_targets([dict(target, size=None) for target in order])
                with self.assertRaisesRegex(gate.PackagingIconError, "BRAND-MANIFEST-INVALID: a.png"):
                    gate.load_brand_manifest(self.root)


class SourcePackagingManifestGateTests(unittest.TestCase):
    def source_json(self, root: Path, issue: str | None = None) -> dict:
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/check_packaging_icons.py"), "--json", "--source-root", str(root)],
            text=True, capture_output=True, timeout=15, check=False,
        )
        self.assertEqual(result.returncode, int(issue is not None))
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-fixture", result.stdout)
        self.assertNotIn(str(root), result.stdout)
        data = json.loads(result.stdout)
        self.assertEqual(data["exit_code"], result.returncode)
        self.assertIs(data["ok"], issue is None)
        self.assertEqual(data["issues"], [issue] if issue else [])
        return data

    def test_source_json_missing_asset_catalog_and_malformed_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.source_json(root, "BRAND-MANIFEST-MISSING")
            manifest = self._build_source_fixture(root)
            asset = root / "assets/icon_desktop.png"
            asset.unlink()
            self.source_json(root, "MISSING-PACKAGING-ICON")
            (root / "ios/Runner/Assets.xcassets/AppIcon.appiconset/Contents.json").unlink()
            self.source_json(root, "PACKAGING-CATALOG-MISSING")
            manifest["extra"] = float("nan")
            (root / gate.BRAND_MANIFEST_REL).write_text(json.dumps(manifest))
            self.source_json(root, "BRAND-MANIFEST-INVALID")

    def test_plist_errors_and_checker_output_are_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_source_fixture(root)
            ios = root / "ios/Runner/Info.plist"
            mac = root / "macos/Runner/Info.plist"
            ios.write_bytes(plistlib.dumps({"CFBundleIconFiles": ["Icon"]}))
            mac.write_bytes(plistlib.dumps({"CFBundleIconFile": ""}, fmt=plistlib.FMT_BINARY))
            self.assertGreater(self.source_json(root)["counts"]["compare_samples"], 0)
            original = ios.read_bytes()
            for bad in (b"<plist><dict>private-fixture", plistlib.dumps(["private-fixture"]),
                        b"<plist><dict><key>x</key><date>bad</date></dict></plist>",
                        plistlib.dumps({"CFBundleIcons": "private-fixture"}),
                        plistlib.dumps({"CFBundleIconFiles": [1]})):
                ios.write_bytes(bad)
                self.source_json(root, "PACKAGING-PLIST-INVALID")
            ios.write_bytes(original)
            (root / gate.BRAND_CHECKER_REL).write_text("raise SystemExit('private-fixture')\n")
            self.source_json(root, "BRAND-ARTIFACT-MISMATCH")
            plain = subprocess.run(
                [sys.executable, str(ROOT / "scripts/check_packaging_icons.py"), "--source-root", tmp],
                text=True, capture_output=True, timeout=15, check=False,
            )
            self.assertEqual(plain.returncode, 1)
            self.assertIn("BRAND-ARTIFACT-MISMATCH", plain.stderr)
            self.assertNotIn("private-fixture", plain.stderr)

    def test_staging_never_overwrites_an_earlier_sample(self) -> None:
        for suffix, data in [(".png", make_png(32, 32)), (".ico", make_ico_with_png_frames((32,)))]:
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                entries = []
                for folder in ("a", "b"):
                    rel = f"ios/{folder}/icons/x{suffix}"
                    (root / rel).parent.mkdir(parents=True)
                    (root / rel).write_bytes(data)
                    entries.append({"path": rel, "variant": "full"})
                with self.assertRaisesRegex(gate.PackagingIconError, "COMPARE-ARTIFACTS-COLLISION"):
                    gate.stage_compare_artifacts(root, {"targets": entries}, root / "stage")

    def test_manifest_schema_and_catalog_malformed_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / gate.BRAND_MANIFEST_REL
            path.parent.mkdir()
            target = {"path": "icon.png", "variant": "full", "sha256": "a" * 64}
            for schema in (True, 1.0):
                path.write_text(json.dumps({"repo": "yuelink", "schema": schema, "targets": [target]}))
                with self.assertRaisesRegex(gate.PackagingIconError, "BRAND-MANIFEST-INVALID"):
                    gate.load_brand_manifest(root)
            catalog = root / "Contents.json"
            for raw in (b"[]", b"{", b"\xff", b'{"images":[null,{"filename":"a.png"}]}',
                        b'{"images":[{"filename":false},{"filename":"a.png"}]}',
                        b'{"images":[],"images":[{"filename":"a.png"}]}'):
                catalog.write_bytes(raw)
                with self.assertRaisesRegex(gate.PackagingIconError, "PACKAGING-CATALOG-INVALID"):
                    gate._parse_appiconset_catalog(catalog, "icons")
            catalog.write_text('{"images":[{},{"filename":"a.png"}]}')
            self.assertEqual(gate._parse_appiconset_catalog(catalog, "icons"), {"icons/a.png"})

    def test_ico_frame_must_start_after_directory_and_have_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = {"targets": [{"path": "test.ico", "variant": "full"}]}
            for length, offset in ((0, 38), (1, 37)):
                blob = bytearray(make_ico_with_png_frames((32, 32)))
                struct.pack_into("<II", blob, 14, length, offset)
                (root / "test.ico").write_bytes(blob)
                with self.assertRaisesRegex(gate.PackagingIconError, "out of bounds"):
                    gate.stage_compare_artifacts(root, manifest, root / "stage")

    def test_source_summary_retains_compare_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            manifest = self._build_source_fixture(src)
            args = [sys.executable, str(ROOT / "scripts/check_packaging_icons.py"),
                    "--source-root", tmp, "--require-all-targets", "--summary-json"]
            result = subprocess.run(args, capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            summary = json.loads(result.stdout)
            self.assertEqual(summary["check"], "packaging_icons")
            self.assertEqual(summary["exit_code"], 0)
            self.assertEqual(summary["counts"]["manifest_targets"], len(manifest["targets"]))
            self.assertGreater(summary["counts"]["compare_samples"], 0)
            (src / gate.BRAND_CHECKER_REL).write_text("raise SystemExit('private-detail')\n")
            result = subprocess.run(args, capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "")
            self.assertNotIn("private-detail", result.stdout)
            self.assertEqual(json.loads(result.stdout)["counts"]["BRAND-ARTIFACT-MISMATCH"], 1)

    def _build_source_fixture(self, root: Path) -> dict:
        iconset = root / "macos/Runner/Assets.xcassets/AppIcon.appiconset"
        iconset.mkdir(parents=True)
        ios_iconset = root / "ios/Runner/Assets.xcassets/AppIcon.appiconset"
        ios_iconset.mkdir(parents=True)
        (root / "assets").mkdir(parents=True)
        (root / "windows/runner/resources").mkdir(parents=True)
        (root / "scripts").mkdir(parents=True)
        (root / "brand").mkdir(parents=True)

        targets_spec: list[tuple[str, str, object, bytes]] = [
            ("assets/dmg_background.png", "dmg", [660, 400], make_png(660, 400)),
            ("assets/icon.png", "full", 1024, make_png(1024, 1024)),
            ("assets/icon_desktop.png", "squircle", 1024, make_png(1024, 1024)),
            ("assets/app_icon_tray.ico", "squircle", [16, 32, 256], make_ico_with_png_frames()),
            ("windows/runner/resources/app_icon.ico", "squircle", [16, 32, 256], make_ico_with_png_frames()),
            ("windows/installer_logo.bmp", "squircle", 120, make_bmp(120, 120)),
            ("windows/wizard_image.bmp", "wizard", [164, 314], make_bmp(164, 314)),
            ("windows/wizard_small.bmp", "squircle", [55, 58], make_bmp(55, 58)),
            (
                "ios/Runner/Assets.xcassets/AppIcon.appiconset/Icon-App-1024x1024@1x.png",
                "full",
                1024,
                make_png(1024, 1024),
            ),
        ]
        mac_images = []
        for size in (16, 32, 64, 128, 256, 512, 1024):
            rel = f"macos/Runner/Assets.xcassets/AppIcon.appiconset/app_icon_{size}.png"
            targets_spec.append((rel, "squircle", size, make_png(size, size)))
            mac_images.append({"filename": f"app_icon_{size}.png"})
        (iconset / "Contents.json").write_text(json.dumps({"images": mac_images}), encoding="utf-8")
        (ios_iconset / "Contents.json").write_text(
            json.dumps({"images": [{"filename": "Icon-App-1024x1024@1x.png"}]}),
            encoding="utf-8",
        )

        targets = []
        for rel, variant, size, payload in targets_spec:
            file_path = root / rel
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(payload)
            targets.append(
                {
                    "path": rel,
                    "variant": variant,
                    "size": size,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            )

        manifest = {"schema": 1, "repo": "yuelink", "targets": targets}
        (root / "brand/brand-assets.manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n",
            encoding="utf-8",
        )
        (root / "windows/installer.iss").write_text(
            "[Setup]\n"
            "WizardImageFile=wizard_image.bmp\n"
            "WizardSmallImageFile=wizard_small.bmp\n"
            "SetupIconFile=runner\\resources\\app_icon.ico\n\n"
            "[Files]\n"
            'Source: "..\\build\\windows\\x64\\runner\\Release\\*"; DestDir: "{app}"\n'
            'Source: "installer_logo.bmp"; Flags: dontcopy\n'
            'Source: "runner\\resources\\app_icon.ico"; Flags: dontcopy\n',
            encoding="utf-8",
        )
        (root / "windows/runner/Runner.rc").write_text(
            'IDI_APP_ICON ICON "resources\\\\app_icon.ico"\n',
            encoding="utf-8",
        )
        (root / "scripts/build_linux.sh").write_text(
            '#!/usr/bin/env bash\ncp assets/icon_desktop.png "${APPDIR}/yuelink.png"\n',
            encoding="utf-8",
        )
        # Minimal deterministic --compare-artifacts stub verifying <platform>__<name>.png PNGs.
        (root / "scripts/check_brand_parity.py").write_text(
            "import argparse, json, struct, sys\n"
            "from pathlib import Path\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--root', type=Path)\n"
            "p.add_argument('--compare-artifacts', type=Path, required=True)\n"
            "p.add_argument('--json', action='store_true')\n"
            "args = p.parse_args()\n"
            "pngs = sorted(args.compare_artifacts.glob('*.png'))\n"
            "if not pngs:\n"
            "    sys.exit(1)\n"
            "for item in pngs:\n"
            "    if '__' not in item.stem or item.read_bytes()[:8] != b'\\x89PNG\\r\\n\\x1a\\n':\n"
            "        sys.exit(1)\n"
            "    if b'POISON' in item.read_bytes():\n"
            "        print(json.dumps({'failures': [{'code': 'BRAND-ARTIFACT-MISMATCH', 'path': item.name}]}))\n"
            "        sys.exit(1)\n"
            "print(json.dumps({'failures': [], 'artifacts': [{'path': i.name} for i in pngs]}))\n",
            encoding="utf-8",
        )
        return manifest

    def test_valid_source_fixture_passes_manifest_and_compare_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source"
            src.mkdir()
            self._build_source_fixture(src)
            report, manifest = gate.verify_packaging_inputs(src, builder_root=ROOT, require_all_manifest_targets=True)
            self.assertIn("windows/wizard_image.bmp", report.checked_paths)
            self.assertIn("windows/installer_logo.bmp", report.checked_paths)
            self.assertIn("windows/runner/resources/app_icon.ico", report.checked_paths)
            self.assertIn("assets/dmg_background.png", report.checked_paths)
            self.assertIn("assets/icon_desktop.png", report.checked_paths)

            staged = gate.run_compare_artifacts(src, manifest)
            self.assertTrue(any(name.startswith("windows__squircle__") for name in staged), staged)
            self.assertTrue(any(name.startswith("linux__squircle__") for name in staged), staged)
            self.assertTrue(any(name.startswith("macos__squircle__") for name in staged), staged)
            self.assertTrue(any(name.startswith("ios__full__") for name in staged), staged)

            cli = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts/check_packaging_icons.py"),
                    "--builder-root",
                    str(ROOT),
                    "--source-root",
                    str(src),
                    "--require-all-targets",
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertIn("compare_samples=", cli.stdout)

    def test_installer_bom_does_not_hide_first_setup_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_source_fixture(root)
            installer = root / "windows/installer.iss"
            installer.write_text(
                '[Setup]\nSetupIconFile=extra.ico\n[Files]\nSource: "installer_logo.bmp"\n',
                encoding="utf-8-sig",
            )
            self.source_json(root, "UNMANAGED-PACKAGING-ICON")

    def test_optional_descriptors_distinguish_absent_invalid_and_non_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_source_fixture(root)
            linux = root / "scripts/build_linux.sh"
            linux.unlink()
            self.source_json(root)
            linux.mkdir()
            self.source_json(root, "PACKAGING-DESCRIPTOR-UNREADABLE")
            linux.rmdir()
            for relative, data in (
                ("windows/installer.iss", b"private-fixture\xff"),
                ("windows/runner/Runner.rc", b"private-fixture\x00"),
                ("scripts/build_linux.sh", b"private-fixture\xff"),
            ):
                with self.subTest(relative=relative):
                    path = root / relative
                    original = path.read_bytes() if path.exists() else b""
                    path.write_bytes(data)
                    self.source_json(root, "PACKAGING-DESCRIPTOR-ENCODING")
                    with self.assertRaisesRegex(gate.PackagingIconError, relative):
                        gate.collect_packaging_inputs(root)
                    path.write_bytes(original)

    def test_desktop_icon_scan_cannot_ignore_extra_sources_or_empty_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._build_source_fixture(root)
            rc = root / "windows/runner/Runner.rc"
            linux = root / "scripts/build_linux.sh"
            linux.write_text('cp assets/icon_desktop.png "$APPDIR"\ncp assets/other.png "$APPDIR_TEMP"\n')
            self.assertEqual(gate._parse_linux_script_icons(linux), {"assets/icon_desktop.png"})
            for file, extra in (
                (rc, 'IDI_EXTRA ICON DISCARDABLE "resources\\\\extra.ico"\n'),
                (linux, 'cp -f -- "assets/extra.png" "$APPDIR/extra.png"\n'),
                (linux, 'cp -f -- "assets/extra.png" "${APPDIR}"\n'),
                (linux, 'cp "assets/extra icon.PNG" "$APPDIR"\n'),
                (linux, "cp 'assets/extra icon.svg' ${APPDIR}/icon.svg\n"),
                (linux, 'cp assets/extra/.png "$APPDIR"\n'),
            ):
                original = file.read_text()
                file.write_text(original + extra)
                with self.subTest(file=file.name), self.assertRaisesRegex(
                    gate.PackagingIconError, "UNMANAGED-PACKAGING-ICON: .*extra"
                ):
                    gate.verify_packaging_inputs(root)
                file.write_text(original)
            rc.write_text("// no icon\n")
            with self.assertRaisesRegex(gate.PackagingIconError, "PACKAGING-SCAN-EMPTY: .*Runner.rc"):
                gate.verify_packaging_inputs(root)

    def test_unmanaged_packaging_inputs_fail_across_all_descriptors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source"
            src.mkdir()
            self._build_source_fixture(src)

            # 1. Inno Setup references an unmanaged wizard bitmap.
            iss = src / "windows/installer.iss"
            iss_orig = iss.read_text(encoding="utf-8")
            (src / "windows/hand_copied_logo.bmp").write_bytes(make_bmp(64, 64))
            iss.write_text(
                iss_orig + 'Source: "hand_copied_logo.bmp"; Flags: dontcopy\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                gate.PackagingIconError,
                "UNMANAGED-PACKAGING-ICON: windows/hand_copied_logo.bmp",
            ):
                gate.verify_packaging_inputs(src, builder_root=ROOT)
            iss.write_text(iss_orig, encoding="utf-8")

            # 2. Windows Runner.rc references an unmanaged .ico.
            rc = src / "windows/runner/Runner.rc"
            rc_orig = rc.read_text(encoding="utf-8")
            rc.write_text('IDI_APP_ICON ICON "resources\\\\legacy.ico"\n', encoding="utf-8")
            with self.assertRaisesRegex(
                gate.PackagingIconError,
                "UNMANAGED-PACKAGING-ICON: windows/runner/resources/legacy.ico",
            ):
                gate.verify_packaging_inputs(src, builder_root=ROOT)
            rc.write_text(rc_orig, encoding="utf-8")

            # 3. Linux AppImage script copies an unmanaged icon.
            linux_sh = src / "scripts/build_linux.sh"
            linux_orig = linux_sh.read_text(encoding="utf-8")
            linux_sh.write_text(
                '#!/usr/bin/env bash\ncp assets/unmanaged_linux.png "${APPDIR}/yuelink.png"\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                gate.PackagingIconError,
                "UNMANAGED-PACKAGING-ICON: assets/unmanaged_linux.png",
            ):
                gate.verify_packaging_inputs(src, builder_root=ROOT)
            linux_sh.write_text(linux_orig, encoding="utf-8")

            # 4. iOS AppIcon catalog lists an unmanaged icon.
            ios_contents = src / "ios/Runner/Assets.xcassets/AppIcon.appiconset/Contents.json"
            ios_contents.write_text(
                json.dumps({"images": [{"filename": "Unmanaged-60@2x.png"}]}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(
                gate.PackagingIconError,
                "UNMANAGED-PACKAGING-ICON: ios/Runner/Assets.xcassets/AppIcon.appiconset/Unmanaged-60@2x.png",
            ):
                gate.verify_packaging_inputs(src, builder_root=ROOT)

    def test_retired_hash_in_manifest_or_bytes_and_compare_mismatch_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source"
            src.mkdir()
            manifest = self._build_source_fixture(src)
            manifest_path = src / "brand/brand-assets.manifest.json"
            orig_manifest = manifest_path.read_text(encoding="utf-8")

            # Tamper manifest with retired favicon hash -> rejected before file comparison.
            tampered = json.loads(orig_manifest)
            tampered["targets"][0]["sha256"] = RETIRED_FAVICON_SHA
            manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaisesRegex(gate.PackagingIconError, "RETIRED-LOGO-HASH"):
                gate.verify_packaging_inputs(src, builder_root=ROOT)
            manifest_path.write_text(orig_manifest, encoding="utf-8")

            # Drift bytes without updating manifest -> PACKAGING-ICON-HASH-DRIFT.
            desktop_icon = src / "assets/icon_desktop.png"
            orig_bytes = desktop_icon.read_bytes()
            desktop_icon.write_bytes(orig_bytes + b"POISON")
            with self.assertRaisesRegex(gate.PackagingIconError, "PACKAGING-ICON-HASH-DRIFT: assets/icon_desktop.png"):
                gate.verify_packaging_inputs(src, builder_root=ROOT)

            # Even if manifest matches poisoned PNG, --compare-artifacts catches BRAND-ARTIFACT-MISMATCH.
            poisoned_manifest = json.loads(orig_manifest)
            for row in poisoned_manifest["targets"]:
                if row["path"] == "assets/icon_desktop.png":
                    row["sha256"] = hashlib.sha256(desktop_icon.read_bytes()).hexdigest()
            with self.assertRaisesRegex(gate.PackagingIconError, "BRAND-ARTIFACT-MISMATCH"):
                gate.run_compare_artifacts(src, poisoned_manifest)
            desktop_icon.write_bytes(orig_bytes)

            # Empty >=32px sample selection -> COMPARE-ARTIFACTS-EMPTY.
            with (
                tempfile.TemporaryDirectory() as empty_stage,
                self.assertRaisesRegex(gate.PackagingIconError, "COMPARE-ARTIFACTS-EMPTY"),
            ):
                gate.stage_compare_artifacts(
                    src,
                    manifest,
                    Path(empty_stage),
                    paths=["macos/Runner/Assets.xcassets/AppIcon.appiconset/app_icon_16.png"],
                )


if __name__ == "__main__":
    unittest.main()
