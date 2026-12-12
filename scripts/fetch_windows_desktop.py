"""Stage the exact signed Windows media in a fresh runner directory."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import runpy
import shutil
import stat
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIMITS = runpy.run_path(str(HERE / "constants.py"))
REQUIRED = {
    "yuelink.exe",
    "yuelink-service-helper.exe",
    "yuelink-mihomo.exe",
    "flutter_windows.dll",
    "data/app.so",
}
DEVICE = re.compile(
    r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])(?:\.|$)", re.IGNORECASE
)


def checked_name(item: zipfile.ZipInfo) -> tuple[str, ...]:
    name = item.orig_filename.replace("\\", "/").removesuffix("/")
    parts = tuple(name.split("/"))
    if stat.S_ISLNK(item.external_attr >> 16) or item.external_attr & 0x400:
        raise ValueError("link or reparse point in Windows media")
    for part in parts:
        if (
            not part
            or part.endswith((" ", "."))
            or re.search(r'[<>:"|?*\x00-\x1f]', part)
            or DEVICE.match(part)
        ):
            raise ValueError("unsafe Windows archive entry")
    return parts


def extract_verified(archive: Path, target: Path) -> None:
    """Reject aliases and file/directory collisions before creating the tree."""
    with zipfile.ZipFile(archive) as source:
        seen: set[str] = set()
        files: set[str] = set()
        directories: set[str] = set()
        payload = []
        for item in source.infolist():
            parts = checked_name(item)
            key = "/".join(parts).casefold()
            parents = {"/".join(parts[:i]).casefold() for i in range(1, len(parts))}
            if (
                key in seen
                or files & parents
                or (key in directories and not item.is_dir())
            ):
                raise ValueError("ambiguous Windows archive paths")
            seen.add(key)
            directories.update(parents)
            if item.is_dir():
                directories.add(key)
            else:
                files.add(key)
                payload.append((item, target.joinpath(*parts)))
        if not REQUIRED <= files:
            raise ValueError("incomplete Windows payload")
        if (
            sum(item.file_size for item, _ in payload)
            > 4 * LIMITS["DESKTOP_PACKAGE_MAX_BYTES"]
        ):
            raise ValueError("unexpected Windows payload size")
        target.mkdir()
        for item, path in payload:
            path.parent.mkdir(parents=True, exist_ok=True)
            with source.open(item) as data, path.open("xb") as output:
                shutil.copyfileobj(data, output)
        print(f"Validated portable tree files={len(files)}")


def fetch(url: str, path: Path, cap: int) -> None:
    subprocess.run(
        [
            "curl.exe",
            "--disable",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--tlsv1.2",
            "--connect-timeout",
            str(LIMITS["CURL_CONNECT_TIMEOUT_SECONDS"]),
            "--max-time",
            str(LIMITS["DESKTOP_FETCH_TIMEOUT_SECONDS"]),
            "--retry",
            str(LIMITS["DESKTOP_FETCH_RETRIES"]),
            "--retry-max-time",
            str(LIMITS["DESKTOP_FETCH_RETRY_BUDGET_SECONDS"]),
            "--max-filesize",
            str(cap),
            "--output",
            str(path),
            "--",
            url,
        ],
        check=True,
    )
    if not 0 < path.stat().st_size <= cap:
        raise ValueError("invalid Windows media length")


def artifact(package: dict[str, str], path: Path) -> None:
    fetch(package["url"], path, LIMITS["DESKTOP_PACKAGE_MAX_BYTES"])
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != package["sha256"]:
        raise ValueError("Windows package digest mismatch")
    print(f"{path.name} sha256={digest} bytes={path.stat().st_size}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variant", choices=("portable", "setup"))
    args = parser.parse_args()
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("expected a disposable hosted Windows runner")
    work = Path(os.environ["RUNNER_TEMP"]) / "YueLinkDesktop"
    work.mkdir()
    live = work / "update.json"
    brand = runpy.run_path(str(HERE / "brand_literals.py"))
    fetch(brand["URL_UPDATE_MANIFEST"], live, LIMITS["MAX_UPDATE_MANIFEST_BYTES"])
    raw = live.read_bytes()
    policy = runpy.run_path(str(HERE / "verify-update-manifest.py"))
    manifest = policy["verify"](raw, valid_at=datetime.now(timezone.utc))
    if raw != policy["MINIMUM_MANIFEST"].read_bytes():
        raise ValueError("live manifest differs from the reviewed release")
    print(
        f"update.json sha256={hashlib.sha256(raw).hexdigest()} source={manifest['sourceCommit']}"
    )
    packages = manifest["platforms"]
    archive = work / "portable.zip"
    artifact(packages["windows-amd64-portable"], archive)
    extract_verified(archive, work / "portable")
    if args.variant == "setup":
        artifact(packages["windows-amd64-setup"], work / "setup.exe")


if __name__ == "__main__":
    main()
