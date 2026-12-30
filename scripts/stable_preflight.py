"""Run the source-owned stable release gates on a tag or its hosted rehearsal."""

import importlib.util
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

BUILDER_ROOT = Path(__file__).resolve().parents[1]


def check_desktop_signing() -> None:
    """Validate the presence markers from validate.yml before invoking source tools."""
    def configured(label: str, *names: str) -> bool:
        values = [os.environ.get(name, "") for name in names]
        if not any(values):
            return False
        if not all(value.strip() for value in values):
            raise ValueError(f"incomplete {label} configuration")
        return True

    configured("Windows signing", "WINDOWS_CERT_BASE64", "WINDOWS_CERT_PASSWORD")
    signing = configured("macOS signing", "APPLE_CERTIFICATE_BASE64",
                         "APPLE_CERTIFICATE_PASSWORD", "APPLE_SIGNING_IDENTITY")
    if os.environ.get("APPLE_SIGNING_IDENTITY", "").strip() == "-":
        raise ValueError("macOS signing requires a Developer ID identity")
    if configured("macOS notarization", "APPLE_ID", "APPLE_PASSWORD", "APPLE_TEAM_ID") and not signing:
        raise ValueError("macOS notarization requires signing")


def _load_packaging_gate():
    gate_path = Path(__file__).resolve().with_name("check_packaging_icons.py")
    spec = importlib.util.spec_from_file_location("check_packaging_icons", gate_path)
    if spec is None or spec.loader is None:
        raise ValueError("missing packaging icon gate: check_packaging_icons.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_strict_json_object(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or symlinked JSON input: {path}")

    def reject_constant(_value: str) -> None:
        raise ValueError(f"non-standard JSON constant in {path}")

    def unique_object(pairs: list[tuple[str, object]]) -> dict:
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key in {path}")
            result[key] = value
        return result

    loaded = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
    )
    if not isinstance(loaded, dict):
        raise ValueError(f"expected JSON object in {path}")
    return loaded


def check_packaging_assets() -> None:
    # Verify projected brand assets, --compare-artifacts samples and platform parity.
    iconset = Path("macos/Runner/Assets.xcassets/AppIcon.appiconset")
    if iconset.is_symlink() or not iconset.is_dir():
        raise ValueError("macOS icon catalog directory is missing or symlinked")
    required_icons = {f"app_icon_{size}.png" for size in (16, 32, 64, 128, 256, 512, 1024)}
    catalog = _load_strict_json_object(iconset / "Contents.json")
    images = catalog.get("images")
    if not isinstance(images, list) or any(
        not isinstance(image, dict) or not isinstance(image.get("filename"), str)
        for image in images
    ):
        raise ValueError("macOS icon catalog is malformed")
    if {image["filename"] for image in images} != required_icons:
        raise ValueError("macOS icon catalog differs from packaging sizes")
    source_icon = Path("assets/icon.png")
    if source_icon.is_symlink() or not source_icon.is_file() or not source_icon.stat().st_size:
        raise ValueError(f"missing packaging icon: {source_icon}")
    for name in sorted(required_icons):
        path = iconset / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"missing packaging icon: {path}")
        size = int(path.stem.removeprefix("app_icon_"))
        with path.open("rb") as icon:
            header = icon.read(24)
        expected = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", size, size)
        if header != expected:
            raise ValueError(f"packaging icon dimensions or format differ: {name}")
    gate = _load_packaging_gate()
    _, manifest = gate.verify_packaging_inputs(
        Path("."), builder_root=BUILDER_ROOT, require_png_crc=True
    )
    with tempfile.TemporaryDirectory(prefix="yuelink-preflight-icons-") as stage_root:
        stage_dir = Path(stage_root)
        gate.stage_compare_artifacts(Path("."), manifest, stage_dir)
        subprocess.run(
            [
                sys.executable,
                "scripts/check_brand_parity.py",
                "--root",
                ".",
                "--compare-artifacts",
                str(stage_dir),
            ],
            check=True,
        )
    subprocess.run(["dart", "run", "tool/round_appicon.dart"], check=True)


def main() -> int:
    tag = os.environ["RELEASE_TAG"]
    if not re.fullmatch(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", tag):
        raise ValueError("expected a canonical stable tag vX.Y.Z")
    ref = os.environ["GITHUB_REF"]
    tag_ref = f"refs/tags/{tag}"
    env = os.environ.copy()
    if ref != tag_ref:
        # Only the read-only gate subprocess rehearses tag context. Actions,
        # checkout, proof lookup and the protected environment keep the real ref.
        if not (ref == "refs/heads/master" and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
                and env["GITHUB_WORKFLOW"] == "Release dry run"):
            raise ValueError("stable rehearsal requires the release dry-run workflow on master")
        env["GITHUB_REF"] = tag_ref
    check_desktop_signing()
    subprocess.run(["bash", "scripts/ci/release_preflight.sh"], env=env, check=True)
    check_packaging_assets()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"NOT-READY stable preflight: {exc}")
