#!/usr/bin/env python3
"""Report source/channel drift. Requires the version-gate-enabled source checkout."""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import math
import re
import runpy
import subprocess
import sys
import time
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPException
from pathlib import Path


# lib/modules/updater/update_checker.dart: _primaryHost + /update.json.
def _load_brand_literals():
    spec = importlib.util.spec_from_file_location(
        'brand_literals',
        Path(__file__).resolve().parent / 'brand_literals.py',
    )
    if spec is None or spec.loader is None:
        raise RuntimeError('brand_literals.py is missing')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_BRAND = _load_brand_literals()
CHANNEL_URL = _BRAND.URL_UPDATE_MANIFEST
_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
MAX_MANIFEST_BYTES = _LIMITS["MAX_UPDATE_MANIFEST_BYTES"]
STABLE_VERSION = re.compile(_LIMITS["STABLE_VERSION_PATTERN"])
STABLE_TAG = re.compile(_LIMITS["STABLE_TAG_PATTERN"])


def diagnostic(check: str, code: int, *issues: str, **details: object) -> int:
    """Only pass local reason codes and reviewed fields, never exception text."""
    print(json.dumps({"check": check, "ok": code == 0, "exit_code": code,
                      "issues": sorted(issues), **details}, sort_keys=True))
    return code


class ReleaseParser(argparse.ArgumentParser):
    """Accept --json on either side of a subcommand without echoing bad arguments."""

    def __init__(self, **kwargs):
        super().__init__(allow_abbrev=False, **kwargs)
        self.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                          help="emit only a redacted diagnostic summary")

    def parse_cli(self, check: str) -> argparse.Namespace | int:
        self.set_defaults(json=False)
        if "--json" not in sys.argv[1:]:
            return self.parse_args()
        try:
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                if sys.argv[1:].count("--json") > 1:
                    self.error("duplicate --json")
                return self.parse_args()
        except SystemExit as exc:
            return diagnostic(check, 2, "usage") if exc.code else diagnostic(check, 0)


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("JSON 字段重复")
        fields[key] = value
    return fields


def _invalid_number(_value):
    raise ValueError("JSON 数值无效")


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON 数值无效")
    return number


def parse_object(raw: str | bytes) -> dict:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    data = json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_number,
                      parse_float=_finite_float)
    if type(data) is not dict:
        raise ValueError("需要 JSON 对象")
    return data


def read_manifest(stream) -> dict:
    raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError("清单超过大小限制")
    return parse_object(raw)


def _source_reasons(tag, first, now) -> list[str]:
    if not isinstance(tag, str) or not STABLE_TAG.fullmatch(tag):
        raise ValueError("发布标签无效")
    if first is None:
        return []
    if type(first) is not int or type(now) not in (int, float) or not 0 <= first <= now < float("inf"):
        raise ValueError("发布变更时间无效")
    if now - first > _LIMITS["UNTAGGED_SHIPPED_SOURCE_SECONDS"]:
        return ["untagged_overdue"]
    return ["untagged_recent"]


def _channel_reasons(tag, channel) -> list[str]:
    if not isinstance(channel, str) or not STABLE_VERSION.fullmatch(channel):
        raise ValueError("渠道版本无效")
    return [] if channel == tag[1:] else ["channel_mismatch"]


def drift_reasons(tag, channel, first, now) -> list[str]:
    """Compare the channel with the reachable tag in either direction."""
    source = _source_reasons(tag, first, now)
    return _channel_reasons(tag, channel) + source


def main():
    parser = ReleaseParser(description=__doc__)
    parser.add_argument('repo', type=Path, nargs='?', default=Path(__file__).resolve().parents[2] / 'yuelink')
    parser.add_argument('--no-fetch', action='store_true', help='use existing origin/master and tags (offline tests)')
    parser.add_argument('--manifest-file', type=Path, help='inspect a saved channel response instead of the live URL')
    args = parser.parse_cli("release_drift")
    if isinstance(args, int):
        return args
    stage = "source_history"
    try:
        if not args.no_fetch:
            subprocess.run(
                [
                    'git',
                    '-c', f"http.connectTimeout={_LIMITS['GIT_HTTP_CONNECT_TIMEOUT_SECONDS']}",
                    '-c', f"http.lowSpeedLimit={_LIMITS['GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND']}",
                    '-c', f"http.lowSpeedTime={_LIMITS['GIT_HTTP_LOW_SPEED_TIME_SECONDS']}",
                    'fetch', '--quiet', '--tags', 'origin',
                    'refs/heads/master:refs/remotes/origin/master',
                ],
                cwd=args.repo,
                check=True,
                capture_output=True,
                timeout=_LIMITS['GIT_NETWORK_TIMEOUT_SECONDS'],
            )
        result = subprocess.run(['bash', str(args.repo.resolve() / 'scripts/check-version-bump.sh'),
                                 '--ref', 'refs/remotes/origin/master', '--report-json'],
                                cwd=args.repo, check=True, text=True, capture_output=True)
        data = parse_object(result.stdout)
        if not re.fullmatch(r"[0-9a-f]{40}", data["sha"]) or not STABLE_VERSION.fullmatch(data["version"]):
            raise ValueError("源码版本报告无效")
        source = _source_reasons(data["tag"], data["first_shipped_at"], time.time())
        regressed = tuple(map(int, data["version"].split("."))) < tuple(map(int, data["tag"][1:].split(".")))
        missing_bump = data["first_shipped_at"] is not None and data["version"] == data["tag"][1:]
        stage = "channel_manifest"
        if args.manifest_file:
            with args.manifest_file.open("rb") as stream:
                manifest = read_manifest(stream)
        else:
            with urllib.request.urlopen(CHANNEL_URL, timeout=_LIMITS["CHANNEL_FETCH_TIMEOUT_SECONDS"]) as response:
                manifest = read_manifest(response)
        channel = manifest['version']
        reasons = _channel_reasons(data["tag"], channel) + source
        if regressed:
            reasons.append("source_regression")
        if missing_bump:
            reasons.append("source_version_unchanged")
        if args.json:
            failures = [reason for reason in reasons if reason != "untagged_recent"]
            return diagnostic("release_drift", int(bool(failures)), *failures,
                              reasons=reasons, status="fail" if failures else "warn" if reasons else "pass")
        print(f"yuelink master sha: {data['sha']}")
        print(f"latest reachable tag: {data['tag']}")
        print(f"pubspec version: {data['version']}")
        print(f'update channel version: {channel}')
        failures = []
        if "channel_mismatch" in reasons:
            failures.append('update channel differs from latest release tag')
        if "untagged_overdue" in reasons:
            failures.append('master has shipped-source changes untagged for more than 24h')
        if regressed:
            failures.append('pubspec version is older than the latest release tag')
        if missing_bump:
            failures.append('shipped source changed without a pubspec version bump')
        for failure in failures:
            print('release drift: FAIL: ' + failure, file=sys.stderr)
        if not failures and 'untagged_recent' in reasons:
            print(
                'release drift: WARN: shipped source changed and remains untagged within 24h',
                file=sys.stderr,
            )
        return int(bool(failures))
    except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        # Do not print transport exceptions, which can contain credential URLs.
        if args.json:
            return diagnostic("release_drift", 1, stage, status="unknown")
        print('release drift: UNKNOWN: unable to read source history or update channel', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
