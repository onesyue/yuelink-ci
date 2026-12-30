#!/usr/bin/env python3
"""Gate YueLink packaging icon inputs, --compare-artifacts wiring, and retired hashes.

This gate operates on two layers:
1. Public builder surfaces in yuelink-ci (.github/workflows/build-matrix.yml,
   .github/workflows/publish.yml, scripts/stable_preflight.py, and first-party
   builder docs/scripts):
   - No fail-open icon existence checks in packaging workflows.
   - Packaging workflows and preflight wire scripts/check_brand_parity.py
     --compare-artifacts with valid <platform>__<name>.png sample names.
   - No inline data:image/ icon payloads, unversioned icon/logo URLs, or
     retired old-logo SHA-256 digests in builder surfaces.
2. Source packaging inputs in a YueLink checkout (--source-root):
   - Every icon/artwork path referenced by build-matrix.yml, stable_preflight.py,
     windows/installer.iss, windows/runner/Runner.rc, scripts/build_linux.sh,
     and AppIcon.appiconset/Contents.json must be declared in
     brand/brand-assets.manifest.json with matching SHA-256 bytes.
   - No manifest digest or file digest may match RETIRED_LOGO_SHA256.
   - Packaging PNGs (>=32px) and embedded .ico PNG frames (>=32px) stage cleanly
     under <platform>__<variant>__<stem>.png for --compare-artifacts verification.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import plistlib
import re
import stat
import struct
import subprocess
import sys
import tempfile
import zlib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

BUILDER_ROOT = Path(__file__).resolve().parents[1]
BRAND_MANIFEST_REL = "brand/brand-assets.manifest.json"
BRAND_CHECKER_REL = "scripts/check_brand_parity.py"

BUILDER_ICON_FLOOR = 9
COMPARE_WIRING_FLOOR = 8
BUILDER_FILE_FLOOR = 40
COMPARE_SAMPLE_PX = 32
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}

ALLOWED_COMPARE_PLATFORMS = frozenset(
    {
        "ios",
        "macos",
        "windows",
        "linux",
        "desktop",
        "android",
        "android-round",
        "android-fg",
    }
)
ALLOWED_COMPARE_VARIANTS = frozenset(
    {
        "fg",
        "full",
        "mark-black",
        "mark-white",
        "round",
        "rounded",
        "squircle",
    }
)
TEXT_SUFFIXES = frozenset(
    {
        ".css",
        ".dart",
        ".html",
        ".js",
        ".json",
        ".mjs",
        ".plist",
        ".svg",
        ".ts",
        ".tsx",
        ".xml",
    }
)
ARTWORK_SUFFIXES = frozenset({".png", ".ico", ".icns", ".bmp", ".svg", ".webp"})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# Split halves so scanning builder text never self-matches a retired 64-hex digest.
_RETIRED_HALVES: tuple[tuple[str, str, str], ...] = (
    (
        "5b477ab94316eb6c7161731cfa5c1a4f",
        "9e07b427cbfb5e1521922e71b67e8359",
        "retired-yueboard-favicon-ico",
    ),
    (
        "78eecac154f0ac5c8fb167d42edb2283",
        "d01042d79aa56874da38bc699f0ce7eb",
        "retired-202607-portal-favicon-ico",
    ),
    (
        "11db04ac2b60a15432a62a647708b96a",
        "cefbd3150769239c6334b86cf7f06efb",
        "retired-202603-indigo-icon-png",
    ),
    (
        "515db70036bc5dff79a42a3f6bb54210",
        "f1c4c251118c5dd17ada064c43a06d62",
        "retired-202604-yuelink-icon-png",
    ),
    (
        "3356424e2767fb589968c79d4478c9e5",
        "3e84cf1454600000db2349bbcc4b3205",
        "retired-202604-yuelink-icon-desktop-png",
    ),
    (
        "c9960df3e1e4f8d791af7c6d9fd77074",
        "531a03aedcb3fe2948fd73083edd80fc",
        "retired-20260406-yuelink-icon-desktop-png",
    ),
    (
        "71760910e84bf83c52c902950098e54c",
        "14683859adfc310f7562a7abda7aed97",
        "retired-202604-yuelink-icon-macos-png",
    ),
    (
        "7b9fe115804f582809a97b42653ca3ff",
        "4beaf7196f9bde7dcf7bbeadb7169e59",
        "retired-20260412-macos-app-icon-1024-png",
    ),
    (
        "1e3de1c2e4defcb7c19cea3c34b25e20",
        "56995d0041b6f2c27ceea2dca8f419df",
        "retired-20260411-macos-app-icon-1024-png",
    ),
    (
        "61496d4fac186d71ecce40cadaf37aaa",
        "61c574fd3d49d0f2e4d67ab6b44c9aa2",
        "retired-20260407-macos-app-icon-1024-png",
    ),
    (
        "d097a12fd7c9dd1ec774a80daa0b1a8a",
        "167aa54a033b5002c50c8da35b02a55e",
        "retired-202606-windows-app-icon-ico",
    ),
    (
        "2d617525f4d59487bba62c90c0fb66f3",
        "530216675259e1d1185c68c6309df44d",
        "retired-20260415-windows-app-icon-ico",
    ),
    (
        "467555fa140b9941a076c7f0606c32fe",
        "dad8a8c27c2ef1daf2c650f20b2bfa70",
        "retired-20260414-tray-icon-ico",
    ),
    (
        "1071bbee4ce0593c581c864df1a0318c",
        "cea17f2c4ef485ea8591b4e64a6886ce",
        "retired-20260407-windows-app-icon-ico",
    ),
    (
        "72d22e8cf8edc88310cdaea5ba804e83",
        "90accd497c7e1b257bbe0116966f846d",
        "retired-20260407b-windows-app-icon-ico",
    ),
    (
        "ebe40b411b0f688f8d0c9b8989f174b6",
        "7cba05afe960445dac9745e8a63b46c0",
        "retired-20260406-windows-app-icon-ico",
    ),
    (
        "3906220c021cb4593118ecbd8a02176d",
        "ef04557787aa14c6ad853ae375280de6",
        "retired-202606-dmg-background-png",
    ),
    (
        "89bd3c923014375dae1a62c4c412c631",
        "c8f11947701d96015f5be67c6fb35eb7",
        "retired-20260411-dmg-background-png",
    ),
    (
        "71d5b461d8c839234ee13dc1a7335117",
        "e9ff59bb06fd565d5c7201addd48123c",
        "retired-20260406-dmg-background-png",
    ),
    (
        "62b8ea1ee97b6fe943e3a7e7d1c2bbd0",
        "bf805b799c0b141bd068e34a2c8f96b9",
        "retired-202606-installer-logo-bmp",
    ),
    (
        "2a80168a4636256823c514c0e23f4598",
        "79640503bc04da4d8e134075e0e3c6ca",
        "retired-202604-wizard-image-bmp",
    ),
    (
        "029e47999515b20dbdb56d25febdb9b0",
        "2f369969f3b42561864100d5bb4c7c13",
        "retired-202604-wizard-small-bmp",
    ),
    (
        "031a202b903353bce6ad52aed1f924a9",
        "4a15133369058c38843e7cc560815d07",
        "retired-unprojected-app-icon-ico",
    ),
    (
        "bbc57ba21c3fe1c2f3aebd3b6132504f",
        "692e1fd2404bea4e5996442d2551ba17",
        "retired-unprojected-icon-desktop-png",
    ),
    (
        "c702b200f455eb794753663fe052bc55",
        "8e882d872e832818e70379106bbe401a",
        "retired-unprojected-dmg-background-png",
    ),
    (
        "c7a53f2e6a44aa58add49d5cce6273f3",
        "c12c0eb6e8c97dfff017664f252aba56",
        "retired-unprojected-installer-logo-bmp",
    ),
    (
        "f246f2e6d7f763904817bd3847568683",
        "c1f8c3829c1b1f48c186b63e43cfcf56",
        "retired-unprojected-wizard-image-bmp",
    ),
    (
        "05d103c8b602c838013d722458bbd948",
        "6227a14c3bab9ce99d495c50bc69268e",
        "retired-unprojected-wizard-small-bmp",
    ),
    (
        "ac1f86753ffc34e28328449e9aa7224c",
        "a4f2274da09c638a2ca44002522353f7",
        "retired-unprojected-site-icon-png",
    ),
)
RETIRED_LOGO_SHA256: dict[str, str] = {
    left + right: label for left, right, label in _RETIRED_HALVES
}

FAIL_OPEN_ICON_RE = re.compile(
    r"""if\s+\[\s+-[ef]\s+["']?[^"'\n\]]*(?:icon|logo|favicon|dmg_background|wizard)[^"'\n\]]*""",
    re.IGNORECASE,
)
SHELL_VAR_ASSIGN_RE = re.compile(
    r"^[ \t]*([A-Z_][A-Z0-9_]*)=([A-Za-z0-9_./-]+)[ \t]*$",
    re.MULTILINE,
)
COMPARE_DEST_RE = re.compile(
    r'^[ \t]*cp[ \t]+\S+[ \t]+"\$BRAND_ARTIFACTS/([A-Za-z0-9_.@-]+\.png)"[ \t]*$',
    re.MULTILINE,
)
COMPARE_CALL_RE = re.compile(
    r'^[ \t]*python3 scripts/check_brand_parity\.py --root \. --compare-artifacts "\$BRAND_ARTIFACTS"[ \t]*$',
    re.MULTILINE,
)
WORKFLOW_ASSET_TOKEN_RE = re.compile(
    r"""(?:\$\{?[A-Z_][A-Z0-9_]*\}?/)?[A-Za-z0-9_./@-]+\.(?:png|ico|icns|bmp|svg)\b"""
)
ICON_URL_RE = re.compile(
    r"""https?://[^\s"'`<>]+(?:\.(?:png|ico|svg|icns|bmp|webp)|/og/|favicon)[^\s"'`<>]*""",
    re.IGNORECASE,
)
VERSIONED_QUERY_RE = re.compile(r"(?:[?&])v=[0-9a-f]{8,64}\b")
ISS_KEY_RE = re.compile(
    r"^\s*(WizardImageFile|WizardSmallImageFile|SetupIconFile)\s*=\s*(.+?)\s*$",
    re.IGNORECASE,
)
ISS_SOURCE_RE = re.compile(r'^\s*Source:\s*"([^"]+)"', re.IGNORECASE)
RC_ICON_RE = re.compile(
    r'^\s*\w+\s+ICON\s+(?:(?:DISCARDABLE|PRELOAD|LOADONCALL|FIXED|MOVEABLE|PURE|IMPURE)\s+)*"([^"]+)"',
    re.IGNORECASE,
)
LINUX_CP_RE = re.compile(
    r"""^\s*cp\s+(?:-\S+\s+)*("[^"]+"|'[^']+'|[^"'\s]+)\s+"""
    r"""["']?\$(?:\{APPDIR\}|APPDIR)(?=/|["'\s]|$)""",
)

BUILDER_SCAN_ENTRIES = (
    Path(".github"),
    Path("docs"),
    Path("policy"),
    Path("scripts"),
    Path("README.md"),
    Path("FINDINGS.md"),
    Path("release.sh"),
    Path("sync-build.sh"),
)
BUILDER_SCAN_EXCLUDES = frozenset({"fixtures", "release-proofs", "__pycache__"})
BUILDER_SCAN_SUFFIXES = frozenset(
    {
        ".py",
        ".sh",
        ".yml",
        ".yaml",
        ".md",
        ".json",
        ".txt",
        ".toml",
        ".png",
        ".ico",
        ".icns",
        ".bmp",
        ".svg",
        ".webp",
    }
)


class PackagingIconError(ValueError):
    """Raised when packaging icon inputs, wiring, or hashes violate brand policy."""


@dataclass(frozen=True)
class BuilderAudit:
    packaging_paths: tuple[str, ...]
    compare_filenames: tuple[str, ...]
    scanned_files: int
    problems: tuple[str, ...]


@dataclass(frozen=True)
class PackagingReport:
    checked_paths: tuple[str, ...]
    manifest_targets: int


def file_digest(path: Path) -> str:
    data = path.read_bytes()
    if path.suffix.lower() in TEXT_SUFFIXES and b"\0" not in data:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def _normalize_rel(raw: str) -> str:
    cleaned = raw.replace("\\", "/").strip().strip("\"'")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or ":" in cleaned or not cleaned.isprintable():
        raise PackagingIconError("PACKAGING-PATH-INVALID: invalid relative path")
    parts: list[str] = []
    for part in cleaned.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PackagingIconError("PACKAGING-PATH-INVALID: parent traversal")
        parts.append(part)
    if not parts:
        raise PackagingIconError("PACKAGING-PATH-INVALID: empty path")
    return "/".join(parts)


def validate_compare_artifact_filename(filename: str) -> tuple[str, str]:
    """Validate <platform>__<name>.png against check_brand_parity.py's grammar."""
    if "/" in filename or "\\" in filename or not filename.lower().endswith(".png"):
        raise PackagingIconError(
            f"COMPARE-ARTIFACTS-WIRING: {filename} must be a flat .png filename"
        )
    stem = filename[:-4]
    platform, sep, name = stem.lower().partition("__")
    if not sep or not platform or not name:
        raise PackagingIconError(
            f"COMPARE-ARTIFACTS-WIRING: {filename} must match <platform>__<name>.png"
        )
    first_token = name.split("__")[0]
    if first_token in ALLOWED_COMPARE_VARIANTS:
        if platform not in ALLOWED_COMPARE_PLATFORMS and platform not in ALLOWED_COMPARE_VARIANTS:
            raise PackagingIconError(
                f"COMPARE-ARTIFACTS-WIRING: {filename} uses unknown platform {platform!r}"
            )
        return platform, first_token
    if platform == "android":
        if "foreground" in name:
            return platform, "fg"
        if "round" in name:
            return platform, "round"
        if "splash_logo" in name:
            return platform, "mark-white"
    if platform == "macos" and "tray" in name:
        return platform, ("mark-white" if "white" in name else "mark-black")
    if platform in ALLOWED_COMPARE_VARIANTS:
        return platform, platform
    if platform not in ALLOWED_COMPARE_PLATFORMS:
        raise PackagingIconError(
            f"COMPARE-ARTIFACTS-WIRING: {filename} uses unknown platform {platform!r}"
        )
    default_variants = {
        "ios": "full",
        "macos": "squircle",
        "windows": "squircle",
        "linux": "squircle",
        "desktop": "squircle",
        "android": "rounded",
        "android-round": "round",
        "android-fg": "fg",
    }
    return platform, default_variants[platform]


def _extract_workflow_packaging_paths(workflow_text: str) -> set[str]:
    variables = dict(SHELL_VAR_ASSIGN_RE.findall(workflow_text))
    found: set[str] = set()
    ignored_prefixes = (
        "$ICONSET/",
        "${ICONSET}/",
        "$APPDIR/",
        "${APPDIR}/",
        "$BRAND_ARTIFACTS/",
        "${BRAND_ARTIFACTS}/",
        "$RUNNER_TEMP/",
        "${RUNNER_TEMP}/",
        "tmp/",
        "build/",
        "dist/",
        "dmg_source/",
        "scripts/native_tests/",
    )
    for raw_token in WORKFLOW_ASSET_TOKEN_RE.findall(workflow_text):
        token = raw_token.lstrip("/")
        if raw_token.startswith("/tmp/") or token.startswith(ignored_prefixes):
            continue
        if token.startswith("$"):
            var_part, _, tail = token.partition("/")
            var_name = var_part.lstrip("$").strip("{}")
            resolved = variables.get(var_name)
            if not resolved or not tail:
                continue
            token = f"{resolved}/{tail}"
        normalized = _normalize_rel(token)
        if normalized.startswith(("build/", "dist/", "scripts/native_tests/")):
            continue
        found.add(normalized)
    return found


def _extract_preflight_packaging_paths(preflight_text: str) -> set[str]:
    found: set[str] = set()
    for literal in re.findall(
        r"""Path\(\s*["']([^"']+\.(?:png|ico|icns|bmp|svg))["']\s*\)""",
        preflight_text,
    ):
        found.add(_normalize_rel(literal))
    iconset_match = re.search(
        r"""iconset\s*=\s*Path\(\s*["']([^"']+)["']\s*\)""",
        preflight_text,
    )
    sizes_match = re.search(
        r"""app_icon_\{size\}\.png["']\s+for\s+size\s+in\s*\(([^)]+)\)""",
        preflight_text,
    )
    if iconset_match and sizes_match:
        base = _normalize_rel(iconset_match.group(1))
        for item in sizes_match.group(1).split(","):
            digits = item.strip()
            if digits.isdigit():
                found.add(f"{base}/app_icon_{digits}.png")
    return found


def _iter_builder_files(builder_root: Path) -> list[Path]:
    files: list[Path] = []
    for entry in BUILDER_SCAN_ENTRIES:
        target = builder_root / entry
        if target.is_symlink() or target.is_file():
            files.append(target)
            continue
        if not target.is_dir():
            continue
        for child in target.rglob("*"):
            if not child.is_symlink() and not child.is_file():
                continue
            rel = child.relative_to(builder_root)
            if any(part in BUILDER_SCAN_EXCLUDES for part in rel.parts):
                continue
            if child.suffix.lower() not in BUILDER_SCAN_SUFFIXES and child.name not in {
                "release.sh",
                "sync-build.sh",
            }:
                continue
            files.append(child)
    return sorted(files)


def _compare_samples(matrix_text: str, problems: list[str]) -> list[str]:
    # Match the builder's literal shell steps without requiring PyYAML in stable preflight.
    filenames: list[str] = []
    for step in re.split(r"(?m)^      - ", matrix_text):
        scope = re.search(r"(?m)^        if: matrix\.platform == '(macos|linux)'$", step)
        _, _, script = step.partition("\n        run: |\n")
        call = COMPARE_CALL_RE.search(script)
        if not scope or not call:
            continue
        platform = scope.group(1)
        for name in COMPARE_DEST_RE.findall(script, 0, call.start()):
            if not name.startswith(platform + "__") or name in filenames:
                problems.append(f"COMPARE-ARTIFACTS-WIRING: wrong platform or repeated {platform} sample")
            filenames.append(name)
    return filenames


def audit_builder_surfaces(
    builder_root: Path = BUILDER_ROOT,
    *,
    file_floor: int = BUILDER_FILE_FLOOR,
) -> BuilderAudit:
    problems: list[str] = []
    matrix_path = builder_root / ".github/workflows/build-matrix.yml"
    publish_path = builder_root / ".github/workflows/publish.yml"
    preflight_path = builder_root / "scripts/stable_preflight.py"

    for required in (matrix_path, publish_path, preflight_path):
        rel = required.relative_to(builder_root).as_posix()
        if required.is_symlink() or not required.resolve().is_relative_to(builder_root.resolve()):
            problems.append(f"BUILDER-SURFACE-SYMLINK: {rel}")
        elif not required.is_file():
            problems.append(f"BUILDER-SURFACE-MISSING: {rel}")

    if problems:
        return BuilderAudit((), (), 0, tuple(problems))

    try:
        matrix_text = matrix_path.read_text(encoding="utf-8")
        preflight_text = preflight_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return BuilderAudit((), (), 0, ("BUILDER-SURFACE-ENCODING: 构建配置不是有效的 UTF-8 文本",))

    for match in FAIL_OPEN_ICON_RE.finditer(matrix_text):
        line = matrix_text.count("\n", 0, match.start()) + 1
        problems.append(
            f"PACKAGING-ICON-FAIL-OPEN: .github/workflows/build-matrix.yml (line {line})"
        )

    packaging_paths = sorted(
        _extract_workflow_packaging_paths(matrix_text)
        | _extract_preflight_packaging_paths(preflight_text)
    )
    if len(packaging_paths) < BUILDER_ICON_FLOOR:
        problems.append(
            f"PACKAGING-SCAN-EMPTY: extracted {len(packaging_paths)} packaging icon paths; "
            f"need at least {BUILDER_ICON_FLOOR}"
        )

    compare_filenames = _compare_samples(matrix_text, problems)
    if len(compare_filenames) < COMPARE_WIRING_FLOOR:
        problems.append(
            f"COMPARE-ARTIFACTS-WIRING: found {len(compare_filenames)} staged PNGs in "
            f"build-matrix.yml; need at least {COMPARE_WIRING_FLOOR}"
        )
    compare_platforms: set[str] = set()
    for filename in compare_filenames:
        try:
            platform, _ = validate_compare_artifact_filename(filename)
            compare_platforms.add(platform)
        except PackagingIconError as exc:
            problems.append(str(exc))
    for expected_platform in ("macos", "linux"):
        if expected_platform not in compare_platforms:
            problems.append(
                f"COMPARE-ARTIFACTS-WIRING: build-matrix.yml missing {expected_platform} "
                "--compare-artifacts samples"
            )

    if (
        not re.search(r"""(?m)^[ \t]*["']--compare-artifacts["'],""", preflight_text)
        or "check_packaging_icons" not in preflight_text
    ):
        problems.append(
            "COMPARE-ARTIFACTS-WIRING: scripts/stable_preflight.py must enforce "
            "check_packaging_icons and --compare-artifacts"
        )

    scanned = 0
    for file_path in _iter_builder_files(builder_root):
        rel = file_path.relative_to(builder_root).as_posix()
        scanned += 1
        if file_path.is_symlink():
            problems.append(f"BUILDER-SURFACE-SYMLINK: {rel}")
            continue
        raw = file_path.read_bytes()
        raw_sha = hashlib.sha256(raw).hexdigest()
        if raw_sha in RETIRED_LOGO_SHA256:
            label = RETIRED_LOGO_SHA256[raw_sha]
            problems.append(f"RETIRED-LOGO-HASH: {rel} matches {label} ({raw_sha})")
            continue
        if file_path.suffix.lower() in ARTWORK_SUFFIXES and b"\0" in raw:
            continue
        if rel == "scripts/check_packaging_icons.py":
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"BUILDER-SURFACE-ENCODING: {rel} is not valid UTF-8")
            continue
        lowered = text.lower()
        if "data:image/" in lowered:
            problems.append(f"INLINE-ICON-DATAURI: {rel}")
        for url in ICON_URL_RE.findall(text):
            trimmed = url.rstrip(".,;:)")
            if VERSIONED_QUERY_RE.search(trimmed) is None:
                problems.append(f"UNVERSIONED-ICON-URL: {rel}")
        for digest, label in RETIRED_LOGO_SHA256.items():
            if digest in lowered:
                problems.append(f"RETIRED-LOGO-HASH: {rel} embeds {label} ({digest})")

    if scanned < file_floor:
        problems.append(
            f"PACKAGING-SCAN-EMPTY: scanned only {scanned} builder files; "
            f"need at least {file_floor}"
        )

    return BuilderAudit(
        tuple(packaging_paths),
        tuple(compare_filenames),
        scanned,
        tuple(problems),
    )


def _read_json_object(path: Path, category: str) -> dict:
    def invalid_constant(value: str) -> None:
        raise ValueError("non-finite number")

    def unique_object(pairs: list[tuple[str, object]]) -> dict:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("重复字段")
        return obj

    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                          parse_constant=invalid_constant)
    except (OSError, ValueError, RecursionError) as exc:
        raise PackagingIconError(f"{category}: 无法读取有效的 JSON 对象") from exc
    if not isinstance(data, dict):
        raise PackagingIconError(f"{category}: 顶层必须是 JSON 对象")
    return data


def _source_path(root: Path, relative: str) -> Path:
    current = root
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise PackagingIconError(f"PACKAGING-ICON-SYMLINK: {relative}")
    path = root / relative
    if not path.resolve().is_relative_to(root.resolve()):
        raise PackagingIconError(f"PACKAGING-PATH-INVALID: {relative} escapes root")
    return path


def _ico_sizes(entry: dict, path: str) -> list[int]:
    sizes = entry.get("sizes", entry.get("size"))
    if not isinstance(sizes, list) or not sizes or any(
        type(size) is not int or not 1 <= size <= 256 for size in sizes
    ):
        raise PackagingIconError(
            f"BRAND-MANIFEST-INVALID: {path} needs a non-empty list of ICO sizes (1-256)"
        )
    return sizes


def _parse_ico_frames(blob: bytes, rel_path: str) -> list[tuple[int, int, bytes | None]]:
    if len(blob) < 6:
        raise PackagingIconError(f"BRAND-ARTIFACT-MISMATCH: {rel_path} truncated ICO header")
    reserved, ico_type, count = struct.unpack_from("<HHH", blob, 0)
    if (reserved, ico_type) != (0, 1) or count < 1 or len(blob) < 6 + count * 16:
        raise PackagingIconError(f"BRAND-ARTIFACT-MISMATCH: {rel_path} invalid ICO directory")
    frames: list[tuple[int, int, bytes | None]] = []
    for idx in range(count):
        w, h, _, _, _, _, length, offset = struct.unpack_from(
            "<BBBBHHII", blob, 6 + idx * 16
        )
        if not length or offset < 6 + count * 16 or offset + length > len(blob):
            raise PackagingIconError(
                f"BRAND-ARTIFACT-MISMATCH: {rel_path} ICO frame {idx} out of bounds"
            )
        dim_w = w or 256
        dim_h = h or 256
        frame = blob[offset : offset + length]
        if frame.startswith(PNG_SIGNATURE):
            if _png_dimensions(frame, f"{rel_path} ICO frame {idx}", require_crc=True) != (dim_w, dim_h):
                raise PackagingIconError(
                    f"BRAND-ARTIFACT-MISMATCH: {rel_path} ICO frame {idx} dimensions disagree"
                )
            frames.append((dim_w, dim_h, frame))
            continue
        header_size = int.from_bytes(frame[:4], "little") if len(frame) >= 4 else 0
        if not (12 <= header_size <= len(frame)):
            raise PackagingIconError(
                f"BRAND-ARTIFACT-MISMATCH: {rel_path} ICO frame {idx} has an invalid header"
            )
        if header_size >= 40:
            dib_w, dib_h = struct.unpack_from("<ii", frame, 4)
            if dib_w != dim_w or abs(dib_h) != dim_h * 2:
                raise PackagingIconError(
                    f"BRAND-ARTIFACT-MISMATCH: {rel_path} ICO DIB frame {idx} dimensions disagree"
                )
        elif header_size == 12:
            dib_w, dib_h = struct.unpack_from("<HH", frame, 4)
            if dib_w != dim_w or dib_h != dim_h * 2:
                raise PackagingIconError(
                    f"BRAND-ARTIFACT-MISMATCH: {rel_path} ICO DIB frame {idx} dimensions disagree"
                )
        frames.append((dim_w, dim_h, None))
    return frames


def _verify_ico_sizes(frames: list[tuple[int, int, bytes | None]], entry: dict, rel_path: str) -> None:
    declared = _ico_sizes(entry, rel_path)
    if any(dim_w != dim_h for dim_w, dim_h, _ in frames) or sorted(
        dim_w for dim_w, _, _ in frames
    ) != sorted(declared):
        raise PackagingIconError(
            f"BRAND-ARTIFACT-MISMATCH: {rel_path} ICO sizes differ from manifest"
        )


def _png_size(entry: dict, path: str) -> tuple[int, int]:
    size = entry.get("size")
    width, height = size if isinstance(size, list) and len(size) == 2 else (size, size)
    if (
        type(width) is not int or type(height) is not int
        or not 0 < width < 2**31 or not 0 < height < 2**31
    ):
        raise PackagingIconError(f"BRAND-MANIFEST-INVALID: {path} needs a positive size or [width, height]")
    return width, height


def _png_dimensions(raw: bytes, label: str, *, require_crc: bool = False) -> tuple[int, int]:
    # Preflight can supply just the dimension header. The CLI requires a complete IHDR.
    error = f"BRAND-ARTIFACT-MISMATCH: {label}"
    if len(raw) < 24 or not raw.startswith(PNG_SIGNATURE + b"\x00\x00\x00\x0dIHDR"):
        raise PackagingIconError(f"{error} invalid PNG header")
    width, height = struct.unpack_from(">II", raw, 16)
    if not 0 < width < 2**31 or not 0 < height < 2**31:
        raise PackagingIconError(f"{error} invalid PNG dimensions")
    if require_crc or len(raw) > 24:
        if len(raw) < 33 or zlib.crc32(raw[12:29]) != int.from_bytes(raw[29:33], "big"):
            raise PackagingIconError(f"{error} invalid PNG IHDR checksum")
        depth, color, compression, filtering, interlace = struct.unpack_from(">BBBBB", raw, 24)
        if depth not in PNG_DEPTHS.get(color, ()) or compression or filtering or interlace > 1:
            raise PackagingIconError(f"{error} invalid PNG IHDR fields")
    return width, height


def load_brand_manifest(source_root: Path) -> tuple[dict, dict[str, dict]]:
    manifest_path = _source_path(source_root, BRAND_MANIFEST_REL)
    if not manifest_path.is_file():
        raise PackagingIconError(f"BRAND-MANIFEST-MISSING: missing brand manifest: {BRAND_MANIFEST_REL}")
    manifest = _read_json_object(manifest_path, "BRAND-MANIFEST-INVALID")
    if (
        type(manifest.get("schema")) is not int
        or manifest.get("schema") != 1
        or manifest.get("repo") != "yuelink"
        or not isinstance(manifest.get("targets"), list)
        or not manifest["targets"]
    ):
        raise PackagingIconError(
            f"BRAND-MANIFEST-INVALID: {BRAND_MANIFEST_REL} must declare schema=1, repo='yuelink', and non-empty targets"
        )
    by_path: dict[str, dict] = {}
    targets = manifest["targets"]
    if any(not isinstance(entry, dict) for entry in targets):
        raise PackagingIconError(f"BRAND-MANIFEST-INVALID: non-object target in {BRAND_MANIFEST_REL}")
    for entry in sorted(targets, key=lambda target: str(target.get("path"))):
        raw_path = entry.get("path")
        digest = entry.get("sha256")
        variant = entry.get("variant")
        if (
            not isinstance(raw_path, str)
            or not isinstance(digest, str)
            or SHA256_RE.fullmatch(digest) is None
            or not isinstance(variant, str)
            or not variant.strip()
            or variant.strip() != variant
            or not variant.isprintable()
        ):
            raise PackagingIconError(
                f"BRAND-MANIFEST-INVALID: malformed target in {BRAND_MANIFEST_REL}"
            )
        norm = _normalize_rel(raw_path)
        if raw_path != norm:
            raise PackagingIconError("BRAND-MANIFEST-INVALID: non-canonical target")
        if norm.lower().endswith(".png"):
            _png_size(entry, norm)
        elif norm.lower().endswith(".ico"):
            _ico_sizes(entry, norm)
        if norm in by_path:
            raise PackagingIconError(
                f"BRAND-MANIFEST-INVALID: duplicate target {norm} in {BRAND_MANIFEST_REL}"
            )
        if digest in RETIRED_LOGO_SHA256:
            label = RETIRED_LOGO_SHA256[digest]
            raise PackagingIconError(
                f"RETIRED-LOGO-HASH: {BRAND_MANIFEST_REL} target {norm} uses {label} ({digest})"
            )
        by_path[norm] = entry
    return manifest, by_path


def _descriptor_lines(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8-sig")
    if "\0" in text:
        raise UnicodeError("null byte in packaging descriptor")
    return text.splitlines()


def _parse_inno_setup_icons(iss_path: Path) -> set[str]:
    found: set[str] = set()
    section = ""
    for raw_line in _descriptor_lines(iss_path):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip().lower()
            continue
        if section == "setup":
            key_match = ISS_KEY_RE.match(raw_line)
            if key_match:
                rel_win = key_match.group(2).strip().strip('"').replace("\\", "/")
                if not rel_win.startswith("{"):
                    found.add(_normalize_rel(f"windows/{rel_win}"))
        elif section == "files":
            src_match = ISS_SOURCE_RE.match(raw_line)
            if src_match:
                rel_win = src_match.group(1).replace("\\", "/")
                if rel_win.startswith(("../build/", "{")):
                    continue
                suffix = Path(rel_win).suffix.lower()
                if suffix in ARTWORK_SUFFIXES:
                    if rel_win.startswith("../"):
                        found.add(_normalize_rel(rel_win[3:]))
                    else:
                        found.add(_normalize_rel(f"windows/{rel_win}"))
    return found


def _parse_runner_rc_icons(rc_path: Path) -> set[str]:
    found: set[str] = set()
    for raw_line in _descriptor_lines(rc_path):
        match = RC_ICON_RE.match(raw_line)
        if match:
            rel_rc = match.group(1).replace("\\", "/")
            found.add(_normalize_rel(f"windows/runner/{rel_rc}"))
    return found


def _parse_linux_script_icons(script_path: Path) -> set[str]:
    found: set[str] = set()
    for raw_line in _descriptor_lines(script_path):
        if raw_line.lstrip().startswith("#"):
            continue
        match = LINUX_CP_RE.match(raw_line)
        if match:
            source = match.group(1).strip("\"'")
            if source.lower().endswith(tuple(ARTWORK_SUFFIXES)):
                found.add(_normalize_rel(source))
    return found


def _parse_appiconset_catalog(contents_path: Path, prefix: str) -> set[str]:
    data = _read_json_object(contents_path, f"PACKAGING-CATALOG-INVALID: {prefix}/Contents.json")
    images = data.get("images")
    if not isinstance(images, list) or not images:
        raise PackagingIconError(f"PACKAGING-CATALOG-INVALID: {prefix}/Contents.json has no images")
    found: set[str] = set()
    for item in images:
        if not isinstance(item, dict):
            raise PackagingIconError("PACKAGING-CATALOG-INVALID: 图标条目必须是对象")
        if "filename" not in item:
            continue  # An unassigned catalog slot has no filename.
        filename = item["filename"]
        if (
            not isinstance(filename, str) or not filename.strip() or filename != filename.strip()
            or filename in {".", ".."} or "/" in filename or "\\" in filename
        ):
            raise PackagingIconError("PACKAGING-CATALOG-INVALID: 图标文件名无效")
        found.add(_normalize_rel(f"{prefix}/{filename}"))
    if not found:
        raise PackagingIconError(f"PACKAGING-CATALOG-INVALID: {prefix}/Contents.json lists no filenames")
    return found


def _validate_info_plist(path: Path) -> None:
    error = "PACKAGING-PLIST-INVALID: invalid Runner/Info.plist icon configuration"
    try:
        data = plistlib.loads(path.read_bytes())
    # plistlib can raise AttributeError for malformed XML dates.
    except (OSError, ValueError, TypeError, LookupError, OverflowError, RecursionError,
            AttributeError, ExpatError, plistlib.InvalidFileException) as exc:
        raise PackagingIconError(error) from exc
    if not isinstance(data, dict):
        raise PackagingIconError(error)
    # Catalog-based builds may omit icon keys or leave CFBundleIconFile empty.
    icons = [data]
    for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        group = data.get(key, {})
        if not isinstance(group, dict):
            raise PackagingIconError(error)
        if "CFBundlePrimaryIcon" in group:
            icons.append(group["CFBundlePrimaryIcon"])
    for icon in icons:
        if not isinstance(icon, dict):
            raise PackagingIconError(error)
        for key in ("CFBundleIconFile", "CFBundleIconName"):
            if key in icon and not isinstance(icon[key], str):
                raise PackagingIconError(error)
        files = icon.get("CFBundleIconFiles", [])
        if not isinstance(files, list) or any(not isinstance(item, str) or not item.strip() for item in files):
            raise PackagingIconError(error)


def collect_packaging_inputs(
    source_root: Path,
    *,
    builder_root: Path = BUILDER_ROOT,
) -> list[str]:
    audit = audit_builder_surfaces(builder_root)
    if audit.problems:
        raise PackagingIconError("\n".join(audit.problems))
    paths = set(audit.packaging_paths)

    for relative, parse in (
        ("windows/installer.iss", _parse_inno_setup_icons),
        ("windows/runner/Runner.rc", _parse_runner_rc_icons),
        ("scripts/build_linux.sh", _parse_linux_script_icons),
    ):
        try:
            descriptor = _source_path(source_root, relative)
            try:
                mode = descriptor.stat().st_mode
            except FileNotFoundError:
                continue  # Platform descriptors are optional until present.
            if not stat.S_ISREG(mode):
                raise PackagingIconError(f"PACKAGING-DESCRIPTOR-UNREADABLE: {relative} 必须是普通文件")
            icons = parse(descriptor)
        except UnicodeError as exc:
            raise PackagingIconError(
                f"PACKAGING-DESCRIPTOR-ENCODING: {relative} 必须是无空字节的 UTF-8 文本"
            ) from exc
        except OSError as exc:
            raise PackagingIconError(f"PACKAGING-DESCRIPTOR-UNREADABLE: 无法读取 {relative}") from exc
        if not icons:
            raise PackagingIconError(f"PACKAGING-SCAN-EMPTY: {relative} yielded no icons")
        paths |= icons

    for platform in ("macos", "ios"):
        plist = _source_path(source_root, f"{platform}/Runner/Info.plist")
        if plist.exists():
            _validate_info_plist(plist)
        catalog_prefix = f"{platform}/Runner/Assets.xcassets/AppIcon.appiconset"
        contents = _source_path(source_root, f"{catalog_prefix}/Contents.json")
        if contents.is_file():
            paths |= _parse_appiconset_catalog(contents, catalog_prefix)
        elif contents.parent.exists():
            raise PackagingIconError(f"PACKAGING-CATALOG-MISSING: {catalog_prefix}/Contents.json")

    return sorted(paths)


def _verify_file_within_root(source_root: Path, rel_path: str) -> Path:
    candidate = _source_path(source_root, rel_path)
    if not candidate.is_file():
        raise PackagingIconError(f"MISSING-PACKAGING-ICON: {rel_path}")
    return candidate


def verify_packaging_inputs(
    source_root: Path,
    *,
    builder_root: Path = BUILDER_ROOT,
    require_all_manifest_targets: bool = False,
    require_png_crc: bool = False,
) -> tuple[PackagingReport, dict]:
    manifest, by_path = load_brand_manifest(source_root)
    packaging_paths = collect_packaging_inputs(source_root, builder_root=builder_root)

    for rel_path in packaging_paths:
        if rel_path not in by_path:
            raise PackagingIconError(
                f"UNMANAGED-PACKAGING-ICON: {rel_path} is not produced by {BRAND_MANIFEST_REL}"
            )

    paths_to_hash = set(packaging_paths)
    for target_path in by_path:
        if require_all_manifest_targets or _source_path(source_root, target_path).exists():
            paths_to_hash.add(target_path)

    for rel_path in sorted(paths_to_hash):
        file_path = _verify_file_within_root(source_root, rel_path)
        raw = file_path.read_bytes()
        raw_digest = hashlib.sha256(raw).hexdigest()
        if raw_digest in RETIRED_LOGO_SHA256:
            label = RETIRED_LOGO_SHA256[raw_digest]
            raise PackagingIconError(
                f"RETIRED-LOGO-HASH: {rel_path} matches {label} ({raw_digest})"
            )
        actual_digest = file_digest(file_path) if file_path.suffix.lower() in TEXT_SUFFIXES else raw_digest
        if actual_digest in RETIRED_LOGO_SHA256:
            label = RETIRED_LOGO_SHA256[actual_digest]
            raise PackagingIconError(
                f"RETIRED-LOGO-HASH: {rel_path} matches {label} ({actual_digest})"
            )
        expected_digest = by_path[rel_path]["sha256"]
        if actual_digest != expected_digest:
            raise PackagingIconError(
                f"PACKAGING-ICON-HASH-DRIFT: {rel_path} sha256={actual_digest} "
                f"expected={expected_digest}"
            )
        if (
            file_path.suffix.lower() == ".png"
            and _png_dimensions(raw, rel_path, require_crc=require_png_crc) != _png_size(by_path[rel_path], rel_path)
        ):
            raise PackagingIconError(f"BRAND-ARTIFACT-MISMATCH: {rel_path} PNG size differs from manifest")
        if file_path.suffix.lower() == ".ico":
            _verify_ico_sizes(_parse_ico_frames(raw, rel_path), by_path[rel_path], rel_path)

    return PackagingReport(tuple(packaging_paths), len(by_path)), manifest


def _platform_for_target(rel_path: str) -> str:
    name = Path(rel_path).name.lower()
    if rel_path.startswith("macos/") or "tray_icon_macos" in name:
        return "macos"
    if rel_path.startswith("ios/"):
        return "ios"
    if rel_path.startswith("android/"):
        return "android"
    if rel_path.startswith("windows/"):
        return "windows"
    if "desktop" in name:
        return "linux"
    return "desktop"


def stage_compare_artifacts(
    source_root: Path,
    manifest: dict,
    stage_dir: Path,
    *,
    paths: Iterable[str] | None = None,
) -> list[str]:
    selected = None if paths is None else set(paths)
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []
    names: set[str] = set()

    def stage(name: str, payload: bytes) -> None:
        validate_compare_artifact_filename(name)
        if name.casefold() in names:
            raise PackagingIconError("COMPARE-ARTIFACTS-COLLISION: 比较样本文件名重复")
        try:
            with (stage_dir / name).open("xb") as sample:
                sample.write(payload)
        except FileExistsError as exc:
            raise PackagingIconError("COMPARE-ARTIFACTS-COLLISION: 比较样本已存在") from exc
        names.add(name.casefold())
        staged.append(name)

    for entry in sorted(manifest["targets"], key=lambda target: str(target.get("path"))):
        rel_path = _normalize_rel(entry["path"])
        if selected is not None and rel_path not in selected:
            continue
        candidate = _source_path(source_root, rel_path)
        if not candidate.is_file():
            continue
        variant = entry["variant"]
        if variant not in ALLOWED_COMPARE_VARIANTS:
            continue
        path_obj = Path(rel_path)
        suffix = path_obj.suffix.lower()
        stem_token = re.sub(r"[^A-Za-z0-9_.@-]+", "_", f"{path_obj.parent.name}_{path_obj.stem}")

        if suffix == ".png":
            raw_bytes = candidate.read_bytes()
            width, height = _png_dimensions(raw_bytes, rel_path, require_crc=True)
            if "size" in entry:
                expected_size = _png_size(entry, rel_path)
                if (width, height) != expected_size:
                    raise PackagingIconError(
                        f"BRAND-ARTIFACT-MISMATCH: {rel_path} PNG dimensions {width}x{height}, "
                        f"expected {expected_size[0]}x{expected_size[1]}"
                    )
            if width < COMPARE_SAMPLE_PX or height < COMPARE_SAMPLE_PX:
                continue
            platform = _platform_for_target(rel_path)
            out_name = f"{platform}__{variant}__{stem_token}.png"
            stage(out_name, raw_bytes)
        elif suffix == ".ico":
            frames = _parse_ico_frames(candidate.read_bytes(), rel_path)
            if "sizes" in entry or "size" in entry:
                _verify_ico_sizes(frames, entry, rel_path)
            for idx, (dim_w, dim_h, frame) in enumerate(frames):
                if frame is not None and dim_w >= COMPARE_SAMPLE_PX and dim_h >= COMPARE_SAMPLE_PX:
                    out_name = f"windows__{variant}__{stem_token}_{dim_w}_{idx}.png"
                    stage(out_name, frame)

    if not staged:
        raise PackagingIconError(
            "COMPARE-ARTIFACTS-EMPTY: zero >=32px PNG samples staged for --compare-artifacts"
        )
    return sorted(staged)


def run_compare_artifacts(
    source_root: Path,
    manifest: dict,
    *,
    paths: Iterable[str] | None = None,
) -> list[str]:
    checker = _source_path(source_root, BRAND_CHECKER_REL)
    if not checker.is_file():
        raise PackagingIconError(f"BRAND-CHECKER-MISSING: {BRAND_CHECKER_REL}")
    with tempfile.TemporaryDirectory(prefix="yuelink-compare-artifacts-") as temp_dir:
        stage_dir = Path(temp_dir)
        staged = stage_compare_artifacts(source_root, manifest, stage_dir, paths=paths)
        completed = subprocess.run(
            [
                sys.executable,
                str(checker),
                "--root",
                str(source_root),
                "--compare-artifacts",
                str(stage_dir),
                "--json",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if completed.returncode != 0:
            raise PackagingIconError(
                f"BRAND-ARTIFACT-MISMATCH: check_brand_parity.py --compare-artifacts failed ({completed.returncode})"
            )
    return staged


def _root_arg(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("expected a non-empty directory path")
    return Path(value)


class _Parser(argparse.ArgumentParser):
    json_errors = False

    def error(self, message):
        if self.json_errors:
            print(json.dumps({
                "check": "packaging_icons", "ok": False, "exit_code": 2, "counts": {},
                "issues": ["invalid arguments; see --help"],
            }, sort_keys=True))
            self.exit(2)
        super().error(message)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.json_errors = "--json" in argv
    parser.add_argument(
        "--builder-root",
        type=_root_arg,
        default=BUILDER_ROOT,
        help="Path to the yuelink-ci repository root",
    )
    parser.add_argument(
        "--source-root",
        type=_root_arg,
        default=None,
        help="Optional path to a YueLink source checkout for manifest and --compare-artifacts checks",
    )
    parser.add_argument(
        "--require-all-targets",
        action="store_true",
        help="Require every target listed in brand-assets.manifest.json to exist on disk",
    )
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Report counts and issue codes as JSON")
    output.add_argument("--summary-json", action="store_true",
                        help="离线输出分类计数，指定源码目录时仍运行本地品牌校验器")
    options = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
    if len(options) != len(set(options)):
        parser.error("duplicate option")
    args = parser.parse_args(argv)
    if args.require_all_targets and args.source_root is None:
        parser.error("--require-all-targets requires --source-root")
    counts: Counter[str] = Counter()
    message = ""
    try:
        builder = args.builder_root.resolve()
        audit = audit_builder_surfaces(builder)
        problems = audit.problems
        counts.update(builder_files=audit.scanned_files, packaging_paths=len(audit.packaging_paths),
                      compare_wiring=len(audit.compare_filenames))
        if not problems and args.source_root is not None:
            source_root = args.source_root.resolve()
            report, manifest = verify_packaging_inputs(
                source_root,
                builder_root=builder,
                require_all_manifest_targets=args.require_all_targets,
                require_png_crc=True,
            )
            counts.update(inputs=len(report.checked_paths), manifest_targets=report.manifest_targets)
            staged = run_compare_artifacts(source_root, manifest)
            counts["compare_samples"] = len(staged)
            message = (
                f"packaging-icons gate: builder={audit.scanned_files} files, "
                f"inputs={len(report.checked_paths)}, manifest_targets={report.manifest_targets}, "
                f"compare_samples={len(staged)}"
            )
        elif not problems:
            message = (
                f"packaging-icons builder gate: scanned {audit.scanned_files} files, "
                f"packaging_paths={len(audit.packaging_paths)}, "
                f"compare_wiring={len(audit.compare_filenames)}"
            )
    except PackagingIconError as exc:
        problems = (str(exc),)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        problems = ("PACKAGING-INPUT-INVALID: 无法读取或验证图标检查输入",)

    code = int(bool(problems))
    if args.summary_json or args.json:
        # Each problem starts with a gate-owned code. Never split the detail
        # into lines: checker output and paths can contain arbitrary text.
        issues = sorted(problem.partition(":")[0] for problem in problems)
        counts.update(issues)
        result = {"check": "packaging_icons", "counts": counts, "exit_code": code}
        if args.json:
            result.update(ok=not problems, issues=issues)
        print(json.dumps(result, sort_keys=True))
    elif problems:
        print("\n".join(problems), file=sys.stderr)
    else:
        print(message)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
