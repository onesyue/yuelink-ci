#!/usr/bin/env python3
"""Prefer a reachable official HTTPS archive in the hosted Ubuntu mirror list."""

import json
import re
import subprocess
import sys
from pathlib import Path

# The Ubuntu jobs check out this script on its own.
MIRROR_LIST_PATH = Path("/etc/apt/apt-mirrors.txt")
PROBE_TIMEOUT_SECONDS = "8"
# Match a complete archive URL, leaving the trailing slash and apt fields intact.
ARCHIVE_PATH = r"/ubuntu(?=/?(?:[ \t]|\r?$))"
HTTP_ARCHIVE = re.compile(
    r"^([ \t]*)http://(?=[a-z0-9.-]{1,253}/)"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*"
    r"(?:archive|security)\.ubuntu\.com" + ARCHIVE_PATH, re.MULTILINE,
)
ARCHIVES = ("azure.archive.ubuntu.com", "archive.ubuntu.com")
HTTPS_ARCHIVE = re.compile(
    r"^([ \t]*)https://((?:azure\.)?archive\.ubuntu\.com)" + ARCHIVE_PATH,
    re.MULTILINE,
)


def _read_list(path):
    if path.is_symlink() or not path.is_file():
        return ""
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return "" if "\x00" in text else text


def _select(path, *, rotating, diagnostic=False):
    pattern = HTTPS_ARCHIVE if rotating else HTTP_ARCHIVE
    original = _read_list(path)
    match = pattern.search(original)
    current = match[2] if rotating and match else None
    ranking = [{"url": f"https://{host}/ubuntu", "reachable": None}
               for host in ARCHIVES if match and host != current]
    selected = None
    for candidate in ranking:
        base = candidate["url"]
        # Keep the fixed preference order and stop at the first reachable archive.
        probe = subprocess.run(["curl", "--fail", "--silent", "--show-error",
                                "--max-time", PROBE_TIMEOUT_SECONDS, "--output", "/dev/null",
                                f"{base}/dists/noble/InRelease"],
                               stdout=subprocess.DEVNULL if diagnostic else None,
                               stderr=subprocess.DEVNULL if diagnostic else None, check=False)
        candidate["reachable"] = probe.returncode == 0
        if candidate["reachable"]:
            selected = base
            break
    if diagnostic:
        print(json.dumps({"rotate": rotating, "matched": bool(match),
                          "current": current, "ranking": ranking, "selected": selected},
                         sort_keys=True))
    elif selected:
        updated = pattern.sub(lambda m: m[1] + selected, original)
        subprocess.run(["sudo", "tee", str(path)], input=updated.encode("utf-8"),
                       stdout=subprocess.DEVNULL, check=True)
        if rotating:
            print(f"Rotated Ubuntu package downloads to {selected}")
        else:
            print(f"Selected {selected} for Ubuntu package downloads")
    return selected is not None


def configure(path=MIRROR_LIST_PATH):
    _select(path, rotating=False)


def rotate(path=MIRROR_LIST_PATH):
    """Switch the selected official HTTPS archive to the other one (bounded, once).

    Used between two bounded apt attempts: a mirror that is reachable but slow
    (a 1 MB package took 20 s) is not detected by the reachability probe, so the
    retry moves to the other official archive. Only a probe-verified host is
    written; if the other host does not answer the list stays untouched.
    """
    return _select(path, rotating=True)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    diagnostic = "--json" in args
    if diagnostic:
        args.remove("--json")
    if args not in ([], ["--rotate"]):
        if diagnostic:
            print(json.dumps({"error": "仅支持 --rotate 和 --json 参数"}, ensure_ascii=False))
            return 1
        raise SystemExit("usage: select-ubuntu-https-mirror.py [--rotate]")
    try:
        _select(MIRROR_LIST_PATH, rotating=bool(args), diagnostic=diagnostic)
    except OSError:
        if not diagnostic:
            raise
        print(json.dumps({"error": "无法读取镜像列表或运行探测"}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
