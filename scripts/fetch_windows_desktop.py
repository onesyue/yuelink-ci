"""Stage the exact signed Windows media in a fresh runner directory."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.parse
import zipfile
import zlib
from contextlib import redirect_stderr, redirect_stdout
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
    unix_mode = stat.S_IFMT(item.external_attr >> 16)
    if (
        unix_mode not in (0, stat.S_IFREG, stat.S_IFDIR)
        or item.external_attr & 0x400
    ):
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


def extract_verified(archive: Path, target: Path, *, quiet: bool = False) -> None:
    """Reject aliases and file/directory collisions before creating the tree."""
    if target.is_symlink() or target.exists():
        raise ValueError("Windows extraction target already exists")
    max_total = 4 * LIMITS["DESKTOP_PACKAGE_MAX_BYTES"]
    chunk_size = LIMITS["DESKTOP_EXTRACT_CHUNK_BYTES"]
    with zipfile.ZipFile(archive) as source:
        seen: set[str] = set()
        files: set[str] = set()
        directories: set[str] = set()
        payload: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        for item in source.infolist():
            parts = checked_name(item)
            is_dir = item.is_dir() or item.orig_filename.endswith("\\")
            unix_mode = stat.S_IFMT(item.external_attr >> 16)
            if is_dir and (item.file_size != 0 or unix_mode == stat.S_IFREG):
                raise ValueError("invalid Windows directory entry")
            if not is_dir and unix_mode == stat.S_IFDIR:
                raise ValueError("invalid Windows file entry")
            key = "/".join(parts).casefold()
            parents = {"/".join(parts[:i]).casefold() for i in range(1, len(parts))}
            if (
                key in seen
                or files & parents
                or (key in directories and not is_dir)
            ):
                raise ValueError("ambiguous Windows archive paths")
            seen.add(key)
            directories.update(parents)
            if is_dir:
                directories.add(key)
            else:
                files.add(key)
                payload.append((item, parts))
        if not REQUIRED <= files:
            raise ValueError("incomplete Windows payload")
        if sum(item.file_size for item, _ in payload) > max_total:
            raise ValueError("unexpected Windows payload size")
        staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=".yuelink-portable-"))
        total_written = 0
        try:
            for item, parts in payload:
                path = staging.joinpath(*parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                entry_written = 0
                with source.open(item) as data, path.open("xb") as output:
                    while chunk := data.read(chunk_size):
                        entry_written += len(chunk)
                        total_written += len(chunk)
                        if entry_written > item.file_size or total_written > max_total:
                            raise ValueError("unexpected Windows payload size")
                        output.write(chunk)
                if entry_written != item.file_size:
                    raise ValueError("Windows payload size mismatch")
            staging.rename(target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        if not quiet:
            print(f"Validated portable tree files={len(files)}")


def _require_asset_url(url: str) -> None:
    asset_host = runpy.run_path(str(HERE / "brand_literals.py"))["ASSET_HOST"]
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != asset_host
        or parsed.username
        or parsed.password
        or parsed.port is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
    ):
        raise ValueError("response redirected outside the reviewed CDN origin")


def fetch(url: str, path: Path, cap: int) -> None:
    if path.is_symlink():
        raise ValueError("unsafe Windows media destination")
    completed = subprocess.run(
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
            "--write-out",
            "%{url_effective}",
            "--output",
            str(path),
            "--",
            url,
        ],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    _require_asset_url(completed.stdout.strip())
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= cap:
        raise ValueError("invalid Windows media length")


def artifact(package: dict[str, str], path: Path, *, quiet: bool = False) -> None:
    fetch(package["url"], path, LIMITS["DESKTOP_PACKAGE_MAX_BYTES"])
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != package["sha256"]:
        raise ValueError("Windows package digest mismatch")
    if not quiet:
        print(f"{path.name} sha256={digest} bytes={path.stat().st_size}")


def _runner_directory() -> Path:
    if os.name != "nt" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("expected a disposable hosted Windows runner")
    temp = os.environ.get("RUNNER_TEMP")
    if not temp or not Path(temp).is_absolute():
        raise ValueError("missing runner directory")
    work = Path(temp) / "YueLinkDesktop"
    work.mkdir()
    return work


def _packages(work: Path, variant: str, *, quiet: bool) -> dict:
    live = work / "update.json"
    brand = runpy.run_path(str(HERE / "brand_literals.py"))
    fetch(brand["URL_UPDATE_MANIFEST"], live, LIMITS["MAX_UPDATE_MANIFEST_BYTES"])
    raw = live.read_bytes()
    policy = runpy.run_path(str(HERE / "verify-update-manifest.py"))
    manifest = policy["verify"](raw, valid_at=datetime.now(timezone.utc))
    floor_path = Path(policy["MINIMUM_MANIFEST"])
    if floor_path.is_symlink() or not floor_path.is_file():
        raise ValueError("reviewed release fixture is missing or unsafe")
    with floor_path.open("rb") as floor_stream:
        floor_raw = floor_stream.read(LIMITS["MAX_UPDATE_MANIFEST_BYTES"] + 1)
    if len(floor_raw) > LIMITS["MAX_UPDATE_MANIFEST_BYTES"] or raw != floor_raw:
        raise ValueError("live manifest differs from the reviewed release")
    if not isinstance(manifest, dict) or not isinstance(
        manifest.get("platforms"), dict
    ):
        raise TypeError("missing platform packages")
    source = manifest.get("sourceCommit")
    if not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{40}", source):
        raise ValueError("missing source commit")
    packages = manifest["platforms"]
    # Check both required entries before fetching any media for a setup run.
    for kind in ("portable", "setup") if variant == "setup" else ("portable",):
        package = packages.get(f"windows-amd64-{kind}")
        if (
            not isinstance(package, dict)
            or not isinstance(package.get("url"), str)
            or not package["url"]
            or not isinstance(package.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", package["sha256"])
        ):
            raise ValueError("invalid Windows package")
    if not quiet:
        print(f"update.json sha256={hashlib.sha256(raw).hexdigest()} source={source}")
    return packages


def _summary(stage: str, code: int) -> int:
    summary = {
        "check": "fetch-windows-desktop",
        "stage": stage,
        "ok": code == 0,
        "exit_code": code,
    }
    print(json.dumps(summary, sort_keys=True))
    return code


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("variant", choices=("portable", "setup"))
    parser.add_argument(
        "--json", action="store_true", help="emit only a diagnostic summary"
    )
    if "--json" in argv:
        try:
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                args = parser.parse_args(argv)
        except SystemExit as exc:
            return _summary("usage", 0 if exc.code == 0 else 2)
    else:
        args = parser.parse_args(argv)
    stage = "runner"
    try:
        work = _runner_directory()
        stage = "manifest"
        packages = _packages(work, args.variant, quiet=args.json)
        stage = "portable"
        archive = work / "portable.zip"
        artifact(packages["windows-amd64-portable"], archive, quiet=args.json)
        extract_verified(archive, work / "portable", quiet=args.json)
        if args.variant == "setup":
            stage = "setup"
            artifact(
                packages["windows-amd64-setup"], work / "setup.exe", quiet=args.json
            )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        EOFError,
        subprocess.SubprocessError,
        zipfile.BadZipFile,
        zlib.error,
    ):
        if args.json:
            return _summary(stage, 1)
        print(f"Windows media staging failed at {stage}", file=sys.stderr)
        return 1
    if args.json:
        return _summary(stage, 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
