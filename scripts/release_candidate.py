"""Compute the next stable tag and require its hosted pre-tag receipt."""

import re
import runpy
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from brand_literals import ASSET_HOST, URL_UPDATE_MANIFEST
from constants import (
    ABANDONED_TAGS_MAX_BYTES,
    CHANNEL_FETCH_TIMEOUT_SECONDS,
    CURL_CONNECT_TIMEOUT_SECONDS,
    MAX_UPDATE_MANIFEST_BYTES,
    PAGE_LIMIT,
)
from release_drift import STABLE_TAG as TAG_PATTERN
from release_drift import STABLE_VERSION, ReleaseParser, diagnostic, parse_object
from source_attestation_dispatch import PAGE_SIZE, REPOSITORY

SCRIPTS = Path(__file__).resolve().parent
WORKFLOW = "release-dry-run.yml"
ABANDONED = SCRIPTS / "abandoned_tags.json"


def next_tag(version: object) -> str:
    if not isinstance(version, str) or not STABLE_VERSION.fullmatch(version):
        raise ValueError("invalid live stable version")
    major, minor, patch = version.split(".")
    return f"v{major}.{minor}.{int(patch) + 1}"


def abandoned_tags(path: Path = ABANDONED) -> frozenset[str]:
    """Tags that can never publish, each recorded with its reason, evidence and owner decision."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("invalid abandoned tag registry")
    with path.open("rb") as stream:
        raw = stream.read(ABANDONED_TAGS_MAX_BYTES + 1)
    if len(raw) > ABANDONED_TAGS_MAX_BYTES:
        raise ValueError("abandoned tag registry exceeds size limit")
    document = parse_object(raw)
    if (type(document.get("schema")) is not int or document["schema"] != 1
            or not isinstance(document.get("abandoned"), list)):
        raise ValueError("invalid abandoned tag registry")
    tags = []
    for entry in document["abandoned"]:
        if not isinstance(entry, dict) or set(entry) != {"tag", "reason", "evidence", "decision"}:
            raise ValueError("invalid abandoned tag entry")
        if not isinstance(entry["tag"], str) or not TAG_PATTERN.fullmatch(entry["tag"]):
            raise ValueError("invalid abandoned tag entry")
        if not all(isinstance(entry[key], str) and entry[key].strip() for key in ("reason", "evidence", "decision")):
            raise ValueError("abandoned tag needs a reason, evidence and owner decision")
        tags.append(entry["tag"])
    if len(set(tags)) != len(tags):
        raise ValueError("duplicate abandoned tag")
    return frozenset(tags)


def allocate_tag(version: object, abandoned: frozenset[str] | None = None) -> str:
    """The live patch + 1, passing only over recorded abandoned tags."""
    skipped = abandoned_tags() if abandoned is None else abandoned
    tag = next_tag(version)
    while tag in skipped:
        tag = next_tag(tag[1:])
    return tag


def read_live_manifest() -> bytes:
    with tempfile.TemporaryDirectory(prefix="yuelink-live-root-") as tmp:
        dest = Path(tmp) / "update.json"
        result = subprocess.run(
            ["curl", "--disable", "--fail", "--silent", "--show-error", "--location",
             "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2",
             "--connect-timeout", str(CURL_CONNECT_TIMEOUT_SECONDS),
             "--max-time", str(CHANNEL_FETCH_TIMEOUT_SECONDS),
             "--max-filesize", str(MAX_UPDATE_MANIFEST_BYTES),
             "--header", "Cache-Control: no-cache",
             "--write-out", "%{url_effective}",
             "--output", str(dest),
             "--", URL_UPDATE_MANIFEST],
            check=True, capture_output=True, text=True,
        )
        parsed = urlsplit(result.stdout.strip())
        if (
            parsed.scheme != "https"
            or parsed.hostname != ASSET_HOST
            or parsed.username
            or parsed.password
            or parsed.port is not None
            or parsed.query
            or parsed.fragment
            or not parsed.path.startswith("/")
        ):
            raise ValueError("live update manifest redirected outside the reviewed CDN origin")
        if dest.is_symlink() or not dest.is_file():
            raise ValueError("live update manifest is missing")
        with dest.open("rb") as stream:
            raw = stream.read(MAX_UPDATE_MANIFEST_BYTES + 1)
        if not raw or len(raw) > MAX_UPDATE_MANIFEST_BYTES:
            raise ValueError("live update manifest exceeds size limit")
        return raw


def live_tag() -> str:
    raw = read_live_manifest()
    if len(raw) > MAX_UPDATE_MANIFEST_BYTES:
        raise ValueError("live update manifest exceeds size limit")
    verify = runpy.run_path(str(SCRIPTS / "verify-update-manifest.py"))["verify"]
    manifest = verify(raw)
    verify(raw, valid_at=datetime.now(timezone.utc))
    return allocate_tag(manifest["version"])


def github(endpoint: str) -> dict:
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "gh-read-retry.py"), "gh", "api",
         f"repos/{REPOSITORY}/actions/{endpoint}"],
        check=True, capture_output=True, text=True,
    )
    return parse_object(result.stdout)


def pages(endpoint: str, field: str):
    separator = "&" if "?" in endpoint else "?"
    for page in range(1, PAGE_LIMIT + 1):
        rows = github(f"{endpoint}{separator}per_page={PAGE_SIZE}&page={page}")[field]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("invalid Actions receipt page")
        yield from rows
        if len(rows) < PAGE_SIZE:
            return
    raise ReceiptError("Actions receipt pagination exhausted")


class ReceiptError(ValueError):
    """A local admission decision safe to show without echoing external evidence."""

    def __init__(self, message: str, issue: str = "invalid_receipt"):
        super().__init__(message)
        self.issue = issue


def _positive_integer(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ReceiptError("演练或证明记录的序号无效")
    return value


def require_receipt(tag: str, source: str, builder: str, attestation: str) -> None:
    if not isinstance(tag, str) or not TAG_PATTERN.fullmatch(tag):
        raise ReceiptError("release tag must be live + 1 patch", "invalid_tag")
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (source, builder)):
        raise ReceiptError("invalid receipt commit")
    if not re.fullmatch("[1-9][0-9]*", attestation):
        raise ReceiptError("invalid attestation run")
    expected = live_tag()
    if tag != expected:
        raise ReceiptError(f"release tag must be live + 1 patch ({expected})", "not_next_patch")

    endpoint = f"workflows/{WORKFLOW}/runs?event=workflow_dispatch&branch=master&head_sha={builder}"
    runs = (r for r in pages(endpoint, "workflow_runs")
            if r["display_title"] == f"Release dry run {source}"
            and r["path"] == f".github/workflows/{WORKFLOW}" and r["event"] == "workflow_dispatch"
            and r["head_branch"] == "master" and r["head_sha"] == builder
            and r["repository"]["full_name"] == REPOSITORY)
    run = None
    seen = set()
    for record in runs:
        number = _positive_integer(record["run_number"])
        if number in seen:
            raise ReceiptError("演练记录序号重复")
        seen.add(number)
        if run is None or number > run["run_number"]:
            run = record
    if run is None:
        raise ReceiptError("missing release dry-run receipt for this source and builder", "missing_receipt")
    if (run["status"], run["conclusion"]) != ("completed", "success"):
        raise ReceiptError("latest release dry run is not green", "dry_run_failed")

    run_id = _positive_integer(run["id"])
    attempt = _positive_integer(run["run_attempt"])
    proof_run = github(f"runs/{attestation}")
    if (proof_run["status"], proof_run["conclusion"]) != ("completed", "success"):
        raise ReceiptError("source attestation is not green", "attestation_failed")
    proof_attempt = _positive_integer(proof_run["run_attempt"])
    name = f"Pre-tag receipt {tag} {attestation}/{proof_attempt}"
    jobs = pages(f"runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    if not any(j["name"] == name and j["status"] == "completed" and j["conclusion"] == "success"
               for j in jobs):
        raise ReceiptError("missing successful receipt job for the intended tag and attestation attempt",
                           "missing_receipt_job")


def main() -> int:
    parser = ReleaseParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("next-tag")
    receipt = commands.add_parser("require")
    for field in ("tag", "source", "builder", "attestation"):
        receipt.add_argument(field)
    args = parser.parse_cli("release_candidate")
    if isinstance(args, int):
        return args
    try:
        if args.command == "next-tag":
            tag = live_tag()
            if args.json:
                return diagnostic("release_candidate", 0, command=args.command, tag=tag)
            print(tag)
        else:
            require_receipt(args.tag, args.source, args.builder, args.attestation)
    except ReceiptError as exc:
        if args.json:
            return diagnostic("release_candidate", 1, exc.issue, command=args.command)
        print(f"NOT-READY release candidate: {exc}", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        if args.json:
            return diagnostic("release_candidate", 1, "unverified_candidate", command=args.command)
        print("NOT-READY release candidate: 无法确认签名清单、候选版本或演练回执", file=sys.stderr)
        return 1
    if args.json:
        return diagnostic("release_candidate", 0, command=args.command)
    return 0


if __name__ == "__main__":
    sys.exit(main())
