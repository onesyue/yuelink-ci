#!/usr/bin/env python3
"""Scan this repository with the pinned Gitleaks binary.

The current tree is always scanned. A pull request also scans commits
unique to that request. A push scans commits unique to that push when
GitHub names a real parent. This is not a full-history scan.

Set GITLEAKS_BIN to a version-matched binary to skip the download.
Set GITLEAKS_ROOT to scan a checkout other than the working directory.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import os
import platform
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NoReturn

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
_SHA = re.compile(r"^[0-9a-f]{40}$")
_SCAN_PREFIX = [
    "--config",
    ".gitleaks.toml",
    "--redact",
    "--verbose",
    "--no-banner",
    "--no-color",
    "--exit-code",
    "1",
]


class GateError(Exception):
    """The scan could not be run."""


class EventError(GateError):
    """The requested commit range cannot be established."""


def _die(message: str) -> NoReturn:
    raise GateError(message)


def _run(
    argv: list[str], cwd: Path | None, timeout: int
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _git(root: Path, *args: str) -> str:
    proc = _run(
        ["git", "-C", str(root), *args],
        cwd=None,
        timeout=_LIMITS["GH_COMMAND_TIMEOUT_SECONDS"],
    )
    if proc.returncode != 0:
        _die("git command failed")
    return proc.stdout.strip()


def _require_commit(root: Path, sha: str) -> None:
    proc = _run(
        ["git", "-C", str(root), "cat-file", "-e", f"{sha}^{{commit}}"],
        cwd=None,
        timeout=_LIMITS["GH_COMMAND_TIMEOUT_SECONDS"],
    )
    if proc.returncode != 0:
        raise EventError("git range parent is not in this checkout")


def _reject_json_constant(_value: str) -> NoReturn:
    raise EventError("GITHUB_EVENT_PATH contains a non-standard JSON constant")


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise EventError("GITHUB_EVENT_PATH has duplicate JSON keys")
        result[key] = value
    return result


def _event_payload() -> dict:
    raw = os.environ.get("GITHUB_EVENT_PATH", "")
    if not raw:
        raise EventError("GITHUB_EVENT_PATH is missing")
    path = Path(raw)
    if path.is_symlink() or not path.is_file():
        raise EventError("GITHUB_EVENT_PATH is not a file")
    cap = _LIMITS["MAX_BODY_BYTES"]
    try:
        with path.open("rb") as stream:
            data = stream.read(cap + 1)
        if len(data) > cap:
            raise EventError("GITHUB_EVENT_PATH exceeds size bound")
        loaded = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )
    except EventError:
        raise
    except (OSError, ValueError, RecursionError):
        raise EventError("GITHUB_EVENT_PATH is not readable JSON") from None
    if not isinstance(loaded, dict):
        raise EventError("GITHUB_EVENT_PATH is not an object")
    return loaded


def _ranges(root: Path) -> list[str]:
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if event not in {"pull_request", "push"}:
        return []
    head = _git(root, "rev-parse", "HEAD")
    if not _SHA.fullmatch(head):
        raise EventError("HEAD is not a commit")
    payload = _event_payload()
    if event == "pull_request":
        pull = payload.get("pull_request")
        base = ""
        if isinstance(pull, dict):
            base_obj = pull.get("base")
            if isinstance(base_obj, dict):
                base = base_obj.get("sha")
        if not isinstance(base, str) or not _SHA.fullmatch(base):
            raise EventError("pull request base sha is missing")
        _require_commit(root, base)
        return [f"{base}..{head}"]
    before = payload.get("before")
    if before == _LIMITS["GITLEAKS_ABSENT_PUSH_BEFORE"]:
        return []
    if not isinstance(before, str) or not _SHA.fullmatch(before):
        raise EventError("push before sha is not 40 hex")
    _require_commit(root, before)
    return [f"{before}..{head}"]


def _version_ok(prefix: list[str], cwd: Path | None) -> None:
    proc = _run(prefix + ["version"], cwd, _LIMITS["GH_COMMAND_TIMEOUT_SECONDS"])
    if proc.returncode != 0 or proc.stdout.strip() != _LIMITS["GITLEAKS_VERSION"]:
        _die("gitleaks version does not match the pin")


def _download(url: str, dest: Path) -> None:
    if dest.is_symlink():
        _die("gitleaks download destination must not be a symlink")
    connect = str(_LIMITS["CURL_CONNECT_TIMEOUT_SECONDS"])
    maximum = str(_LIMITS["GITLEAKS_DOWNLOAD_MAX_SECONDS"])
    attempts = str(_LIMITS["GITLEAKS_DOWNLOAD_ATTEMPTS"])
    cap = _LIMITS["DESKTOP_PACKAGE_MAX_BYTES"]
    budget = (
        _LIMITS["GITLEAKS_DOWNLOAD_MAX_SECONDS"] * _LIMITS["GITLEAKS_DOWNLOAD_ATTEMPTS"]
        + _LIMITS["CURL_CONNECT_TIMEOUT_SECONDS"]
    )
    proc = _run(
        [
            "curl",
            "--disable",
            "--fail",
            "--location",
            "--silent",
            "--show-error",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--tlsv1.2",
            "--connect-timeout",
            connect,
            "--max-time",
            maximum,
            "--retry",
            attempts,
            "--retry-all-errors",
            "--max-filesize",
            str(cap),
            "--output",
            str(dest),
            "--",
            url,
        ],
        cwd=None,
        timeout=budget,
    )
    if proc.returncode != 0:
        _die("gitleaks download failed")
    if dest.is_symlink() or not dest.is_file() or not 0 < dest.stat().st_size <= cap:
        _die("gitleaks download size is invalid")


def _sha256_bounded(path: Path, cap: int) -> str:
    if path.is_symlink() or not path.is_file():
        _die("gitleaks archive is not a regular file")
    chunk_bytes = _LIMITS["RELEASE_VERIFY_READ_CHUNK_BYTES"]
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        while block := stream.read(chunk_bytes):
            total += len(block)
            if total > cap:
                _die("gitleaks archive exceeds size bound")
            digest.update(block)
    if total == 0:
        _die("gitleaks archive is empty")
    return digest.hexdigest()


def _install(work: Path) -> Path:
    version = _LIMITS["GITLEAKS_VERSION"]
    archive_name = f"gitleaks_{version}_linux_x64.tar.gz"
    url = f"{_LIMITS['GITLEAKS_RELEASE_BASE']}/v{version}/{archive_name}"
    cap = _LIMITS["DESKTOP_PACKAGE_MAX_BYTES"]
    archive = work / archive_name
    _download(url, archive)
    digest = _sha256_bounded(archive, cap)
    if not hmac.compare_digest(digest, _LIMITS["GITLEAKS_LINUX_X64_SHA256"]):
        _die("gitleaks archive digest mismatch")
    binary = work / "gitleaks"
    if binary.is_symlink():
        _die("gitleaks binary destination must not be a symlink")
    with tarfile.open(archive, "r:gz") as bundle:
        chosen = None
        for member in bundle.getmembers():
            normalized = member.name.removeprefix("./")
            if normalized != "gitleaks":
                continue
            if not member.isfile():
                _die("gitleaks archive member is not a regular file")
            if chosen is not None:
                _die("gitleaks archive contains duplicate gitleaks entries")
            chosen = member
        if chosen is None:
            _die("gitleaks archive does not contain the gitleaks binary")
        payload = bundle.extractfile(chosen)
        if payload is None:
            _die("gitleaks archive member is empty")
        data = payload.read(cap + 1)
        if not data or len(data) > cap:
            _die("gitleaks archive member size is invalid")
        with binary.open("xb") as output:
            output.write(data)
    binary.chmod(0o755)
    return binary


def _linux_amd64() -> bool:
    return platform.system() == "Linux" and platform.machine() in {"x86_64", "amd64"}


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    proc = _run(
        ["docker", "image", "inspect", _LIMITS["GITLEAKS_DOCKER_IMAGE"]],
        cwd=None,
        timeout=_LIMITS["GH_COMMAND_TIMEOUT_SECONDS"],
    )
    return proc.returncode == 0


def _docker_prefix(binary: Path, root: Path) -> list[str]:
    return [
        "docker",
        "run",
        "--rm",
        "--platform",
        "linux/amd64",
        "-v",
        f"{binary}:{_LIMITS['GITLEAKS_CONTAINER_BIN']}:ro",
        "-v",
        f"{root}:/repo",
        "-w",
        "/repo",
        _LIMITS["GITLEAKS_DOCKER_IMAGE"],
        "gitleaks",
    ]


def _command(root: Path, work: Path) -> list[str]:
    override = os.environ.get("GITLEAKS_BIN", "")
    if override:
        prefix = [override]
        _version_ok(prefix, root)
        return prefix
    binary = _install(work)
    if _linux_amd64():
        prefix = [str(binary)]
        _version_ok(prefix, root)
        return prefix
    if _docker_ready():
        prefix = _docker_prefix(binary, root)
        _version_ok(prefix, None)
        return prefix
    host = shutil.which("gitleaks")
    if host:
        prefix = [host]
        _version_ok(prefix, root)
        return prefix
    _die("pinned gitleaks archive verified but this host cannot run it")


def _scan_once(prefix: list[str], root: Path, args: list[str], *, quiet: bool) -> int:
    proc = subprocess.run(
        [*prefix, *args],
        cwd=root,
        check=False,
        timeout=_LIMITS["GITLEAKS_SCAN_TIMEOUT_SECONDS"],
        stdout=subprocess.DEVNULL if quiet else None,
        stderr=subprocess.DEVNULL if quiet else None,
    )
    return proc.returncode


def scan(prefix: list[str], root: Path, *, quiet: bool = False) -> int:
    config = root / ".gitleaks.toml"
    if config.is_symlink() or not config.is_file():
        _die("missing .gitleaks.toml")
    code = _scan_once(prefix, root, ["dir", *_SCAN_PREFIX, "."], quiet=quiet)
    if code != 0:
        return code
    for spec in _ranges(root):
        if "--all" in spec.split():
            _die("refusing a full-history scan")
        code = _scan_once(
            prefix, root, ["git", *_SCAN_PREFIX, "--log-opts", spec, "."], quiet=quiet
        )
        if code != 0:
            return code
    return 0


def _summary(stage: str, code: int) -> int:
    summary = {
        "check": "gitleaks-scan",
        "stage": stage,
        "ok": code == 0,
        "exit_code": code,
    }
    print(json.dumps(summary, sort_keys=True))
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--json", action="store_true", help="emit only a diagnostic summary"
    )
    # Imported callers invoke main() without forwarding their own arguments.
    argv = [] if argv is None else argv
    if "--json" in argv:
        try:
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                args = parser.parse_args(argv)
        except SystemExit as exc:
            return _summary("usage", 0 if exc.code == 0 else 2)
    else:
        args = parser.parse_args(argv)
    stage = "setup"
    try:
        root = Path(os.environ.get("GITLEAKS_ROOT", ".")).resolve()
        with tempfile.TemporaryDirectory(prefix="gitleaks-pin-") as tmp:
            prefix = _command(root, Path(tmp))
            stage = "scan"
            code = scan(prefix, root, quiet=args.json)
    except GateError as exc:
        if args.json:
            return _summary("event" if isinstance(exc, EventError) else stage, 2)
        print(exc, file=sys.stderr)
        return 2
    except (
        OSError,
        ValueError,
        RuntimeError,
        tarfile.TarError,
        EOFError,
        subprocess.SubprocessError,
    ):
        if args.json:
            return _summary(stage, 2)
        print(f"gitleaks {stage} failed", file=sys.stderr)
        return 2
    if args.json:
        return _summary(stage, code)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
