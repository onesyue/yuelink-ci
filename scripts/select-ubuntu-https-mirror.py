#!/usr/bin/env python3
"""Prefer a reachable official HTTPS archive in the hosted Ubuntu mirror list."""

import re
import subprocess
import sys
from pathlib import Path

# The Ubuntu jobs check out this script on its own.
MIRROR_LIST_PATH = Path("/etc/apt/apt-mirrors.txt")
PROBE_TIMEOUT_SECONDS = "8"
HTTP_ARCHIVE = re.compile(
    r"^([ \t]*)http://(?:[a-z0-9.-]+\.)?(?:archive|security)\.ubuntu\.com"
    r"/ubuntu(?=/|[ \t\r\n]|$)", re.MULTILINE,
)
ARCHIVES = ("azure.archive.ubuntu.com", "archive.ubuntu.com")
HTTPS_ARCHIVE = re.compile(
    r"^([ \t]*)https://(?:azure\.)?archive\.ubuntu\.com/ubuntu(?=/|[ \t\r\n]|$)",
    re.MULTILINE,
)


def configure(path=MIRROR_LIST_PATH):
    if path.is_symlink() or not path.is_file():
        return
    original = path.read_bytes().decode("utf-8")
    if not HTTP_ARCHIVE.search(original):
        return
    for host in ARCHIVES:
        base = f"https://{host}/ubuntu"
        # Both affected jobs run on ubuntu-24.04. apt verifies signed metadata
        # against the runner keyring after the ordinary update.
        probe = subprocess.run(["curl", "--fail", "--silent", "--show-error",
                                "--max-time", PROBE_TIMEOUT_SECONDS, "--output", "/dev/null",
                                f"{base}/dists/noble/InRelease"])
        if probe.returncode:
            continue
        updated = HTTP_ARCHIVE.sub(lambda match: match[1] + base, original)
        subprocess.run(["sudo", "tee", str(path)], input=updated.encode("utf-8"),
                       stdout=subprocess.DEVNULL, check=True)
        print(f"Selected {base} for Ubuntu package downloads")
        return


def rotate(path=MIRROR_LIST_PATH):
    """Switch the selected official HTTPS archive to the other one (bounded, once).

    Used between two bounded apt attempts: a mirror that is reachable but slow
    (a 1 MB package took 20 s) is not detected by the reachability probe, so the
    retry moves to the other official archive. Only a probe-verified host is
    written; if the other host does not answer the list stays untouched.
    """
    if path.is_symlink() or not path.is_file():
        return False
    original = path.read_bytes().decode("utf-8")
    current = next((host for host in ARCHIVES if f"https://{host}/ubuntu" in original), None)
    if current is None or not HTTPS_ARCHIVE.search(original):
        return False
    for host in ARCHIVES:
        if host == current:
            continue
        base = f"https://{host}/ubuntu"
        probe = subprocess.run(["curl", "--fail", "--silent", "--show-error",
                                "--max-time", PROBE_TIMEOUT_SECONDS, "--output", "/dev/null",
                                f"{base}/dists/noble/InRelease"])
        if probe.returncode:
            continue
        updated = HTTPS_ARCHIVE.sub(lambda match: match[1] + base, original)
        subprocess.run(["sudo", "tee", str(path)], input=updated.encode("utf-8"),
                       stdout=subprocess.DEVNULL, check=True)
        print(f"Rotated Ubuntu package downloads to {base}")
        return True
    return False


if __name__ == "__main__":
    if sys.argv[1:] == ["--rotate"]:
        rotate()
    elif sys.argv[1:]:
        raise SystemExit("usage: select-ubuntu-https-mirror.py [--rotate]")
    else:
        configure()
