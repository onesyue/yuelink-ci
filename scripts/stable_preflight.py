"""Run the source-owned stable release gates on a tag or its hosted rehearsal."""

import json
import os
from pathlib import Path
import struct
import subprocess
import sys


def check_packaging_assets() -> None:
    # Desktop packaging refreshes these assets after the clean-tree release guard.
    iconset = Path("macos/Runner/Assets.xcassets/AppIcon.appiconset")
    required_icons = {f"app_icon_{size}.png" for size in (16, 32, 64, 128, 256, 512, 1024)}
    images = json.loads((iconset / "Contents.json").read_text())["images"]
    if {image["filename"] for image in images} != required_icons:
        raise ValueError("macOS icon catalog differs from packaging sizes")
    source_icon = Path("assets/icon.png")
    if not source_icon.is_file() or not source_icon.stat().st_size:
        raise ValueError(f"missing packaging icon: {source_icon}")
    for name in sorted(required_icons):
        path = iconset / name
        if not path.is_file():
            raise ValueError(f"missing packaging icon: {path}")
        size = int(path.stem.removeprefix("app_icon_"))
        with path.open("rb") as icon:
            header = icon.read(24)
        expected = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", size, size)
        if header != expected:
            raise ValueError(f"packaging icon dimensions or format differ: {name}")
    subprocess.run(["dart", "run", "tool/round_appicon.dart"], check=True)


def main() -> int:
    tag = os.environ["RELEASE_TAG"]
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
    subprocess.run(["bash", "scripts/ci/release_preflight.sh"], env=env, check=True)
    check_packaging_assets()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"NOT-READY stable preflight: {exc}")
