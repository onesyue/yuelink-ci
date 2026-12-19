#!/usr/bin/env python3
"""Report source/channel drift. Requires the version-gate-enabled source checkout."""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import runpy
import subprocess
import sys
import time
import urllib.request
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
STABLE_VERSION = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
STABLE_TAG = re.compile("v" + STABLE_VERSION.pattern)


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("JSON 字段重复")
        fields[key] = value
    return fields


def _invalid_number(_value):
    raise ValueError("JSON 数值无效")


def parse_object(raw: str | bytes) -> dict:
    data = json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
    if type(data) is not dict:
        raise ValueError("需要 JSON 对象")
    return data


def read_manifest(stream) -> dict:
    limit = _LIMITS["MAX_UPDATE_MANIFEST_BYTES"]
    raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("清单超过大小限制")
    return parse_object(raw)


def drift_reasons(tag, channel, first, now) -> list[str]:
    """Compare the channel with the reachable tag in either direction."""
    if not isinstance(tag, str) or not STABLE_TAG.fullmatch(tag):
        raise ValueError("发布标签无效")
    if not isinstance(channel, str) or not STABLE_VERSION.fullmatch(channel):
        raise ValueError("渠道版本无效")
    reasons = [] if channel == tag[1:] else ["channel_mismatch"]
    if first is not None:
        if type(first) is not int or type(now) not in (int, float) or not 0 <= first <= now < float("inf"):
            raise ValueError("发布变更时间无效")
        if now - first > _LIMITS["UNTAGGED_SHIPPED_SOURCE_SECONDS"]:
            reasons.append("untagged_overdue")
        else:
            reasons.append("untagged_recent")
    return reasons


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repo', type=Path, nargs='?', default=Path(__file__).resolve().parents[2] / 'yuelink')
    parser.add_argument('--no-fetch', action='store_true', help='use existing origin/master and tags (offline tests)')
    parser.add_argument('--manifest-file', type=Path, help='inspect a saved channel response instead of the live URL')
    args = parser.parse_args()
    try:
        if not args.no_fetch:
            subprocess.run(['git', 'fetch', '--quiet', '--tags', 'origin',
                            'refs/heads/master:refs/remotes/origin/master'],
                           cwd=args.repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result = subprocess.run(['bash', str(args.repo.resolve() / 'scripts/check-version-bump.sh'),
                                 '--ref', 'refs/remotes/origin/master', '--report-json'],
                                cwd=args.repo, check=True, text=True, capture_output=True)
        data = parse_object(result.stdout)
        if not re.fullmatch(r"[0-9a-f]{40}", data["sha"]) or not STABLE_VERSION.fullmatch(data["version"]):
            raise ValueError("源码版本报告无效")
        if args.manifest_file:
            with args.manifest_file.open("rb") as stream:
                manifest = read_manifest(stream)
        else:
            with urllib.request.urlopen(CHANNEL_URL, timeout=_LIMITS["CHANNEL_FETCH_TIMEOUT_SECONDS"]) as response:
                manifest = read_manifest(response)
        channel = manifest['version']
        reasons = drift_reasons(data["tag"], channel, data["first_shipped_at"], time.time())
        print(f"yuelink master sha: {data['sha']}")
        print(f"latest reachable tag: {data['tag']}")
        print(f"pubspec version: {data['version']}")
        print(f'update channel version: {channel}')
        failures = []
        if "channel_mismatch" in reasons:
            failures.append('update channel differs from latest release tag')
        if "untagged_overdue" in reasons:
            failures.append('master has shipped-source changes untagged for more than 24h')
        for failure in failures:
            print('release drift: FAIL: ' + failure, file=sys.stderr)
        return int(bool(failures))
    except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        # Do not print transport exceptions, which can contain credential URLs.
        print('release drift: UNKNOWN: unable to read source history or update channel', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
