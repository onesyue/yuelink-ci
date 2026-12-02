"""Compute the next stable tag and require its hosted pre-tag receipt."""

import argparse
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys

from brand_literals import URL_UPDATE_MANIFEST
from constants import CHANNEL_FETCH_TIMEOUT_SECONDS, CURL_CONNECT_TIMEOUT_SECONDS, MAX_UPDATE_MANIFEST_BYTES
from source_attestation_dispatch import PAGE_SIZE, REPOSITORY

SCRIPTS = Path(__file__).resolve().parent
WORKFLOW = "release-dry-run.yml"


def next_tag(version: object) -> str:
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError("invalid live stable version")
    major, minor, patch = version.split(".")
    return f"v{major}.{minor}.{int(patch) + 1}"


def read_live_manifest() -> bytes:
    result = subprocess.run(
        ["curl", "--disable", "--fail", "--silent", "--show-error", "--location",
         "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2",
         "--connect-timeout", str(CURL_CONNECT_TIMEOUT_SECONDS),
         "--max-time", str(CHANNEL_FETCH_TIMEOUT_SECONDS),
         "--max-filesize", str(MAX_UPDATE_MANIFEST_BYTES),
         "--header", "Cache-Control: no-cache", URL_UPDATE_MANIFEST],
        check=True, capture_output=True,
    )
    return result.stdout


def live_tag() -> str:
    raw = read_live_manifest()
    if len(raw) > MAX_UPDATE_MANIFEST_BYTES:
        raise ValueError("live update manifest exceeds size limit")
    verify = runpy.run_path(str(SCRIPTS / "verify-update-manifest.py"))["verify"]
    return next_tag(verify(raw)["version"])


def github(endpoint: str) -> dict:
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "gh-read-retry.py"), "gh", "api",
         f"repos/{REPOSITORY}/actions/{endpoint}"],
        check=True, capture_output=True, text=True,
    )
    return json.loads(result.stdout)


def pages(endpoint: str, field: str):
    separator = "&" if "?" in endpoint else "?"
    page = 1
    while True:
        rows = github(f"{endpoint}{separator}per_page={PAGE_SIZE}&page={page}")[field]
        if not isinstance(rows, list):
            raise ValueError("invalid Actions receipt page")
        yield from rows
        if len(rows) < PAGE_SIZE:
            return
        page += 1


def require_receipt(tag: str, source: str, builder: str, attestation: str) -> None:
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (source, builder)):
        raise ValueError("invalid receipt commit")
    if not re.fullmatch("[1-9][0-9]*", attestation):
        raise ValueError("invalid attestation run")
    expected = live_tag()
    if tag != expected:
        raise ValueError(f"release tag must be live + 1 patch ({expected})")

    endpoint = f"workflows/{WORKFLOW}/runs?event=workflow_dispatch&branch=master&head_sha={builder}"
    runs = (r for r in pages(endpoint, "workflow_runs")
            if r["display_title"] == f"Release dry run {source}"
            and r["path"] == f".github/workflows/{WORKFLOW}" and r["event"] == "workflow_dispatch"
            and r["head_branch"] == "master" and r["head_sha"] == builder
            and r["repository"]["full_name"] == REPOSITORY)
    run = max(runs, key=lambda r: r["run_number"], default=None)
    if run is None:
        raise ValueError("missing release dry-run receipt for this source and builder")
    if (run["status"], run["conclusion"]) != ("completed", "success"):
        raise ValueError("latest release dry run is not green")

    proof_run = github(f"runs/{attestation}")
    if (proof_run["status"], proof_run["conclusion"]) != ("completed", "success"):
        raise ValueError("source attestation is not green")
    name = f"Pre-tag receipt {tag} {attestation}/{proof_run['run_attempt']}"
    jobs = pages(f"runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")
    if not any(j["name"] == name and j["status"] == "completed" and j["conclusion"] == "success"
               for j in jobs):
        raise ValueError("missing successful receipt job for the intended tag and attestation attempt")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("next-tag")
    receipt = commands.add_parser("require")
    for field in ("tag", "source", "builder", "attestation"):
        receipt.add_argument(field)
    args = parser.parse_args()
    try:
        if args.command == "next-tag":
            print(live_tag())
        else:
            require_receipt(args.tag, args.source, args.builder, args.attestation)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, json.JSONDecodeError):
        print("NOT-READY release candidate: unable to read verified live root or Actions evidence",
              file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"NOT-READY release candidate: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
