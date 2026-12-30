#!/usr/bin/env python3
"""Report source/channel drift and checked core-submodule pin ancestry.

Core pin ancestry is read from local git history only. This command does not
contact submodule remotes and does not fail because upstream master is newer.
"""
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

# Checked core gitlinks. Ancestry uses local objects only; remotes are not contacted.
CORE_TREE = "core"
EXPECTED_CORE_SUBMODULES = ("core/mihomo",)
PARENT_HISTORY_REF = "refs/remotes/origin/master"
UPSTREAM_MASTER_REF = "refs/remotes/origin/master"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
GITLINK_LINE = re.compile(r"^160000 commit ([0-9a-f]{40})\t(core/[A-Za-z0-9._/-]+)$")
_CORE_PIN_GIT_TIMEOUT_SECONDS = _LIMITS["RELEASE_VERIFY_GIT_TIMEOUT_SECONDS"]
PIN_STATUS_CURRENT = "current"
PIN_STATUS_BEHIND = "behind"
PIN_STATUS_NOT_ANCESTOR = "not_ancestor"
PIN_STATUS_PIN_MISSING = "pin_missing"
PIN_STATUS_HISTORY_MISSING = "history_missing"
PIN_STATUS_AVAILABLE_MISSING = "available_missing"
PIN_STATUS_UNRECORDED = "unrecorded"
PIN_STATUS_UNKNOWN = "unknown"
CORE_PIN_ACTIONS = {
    PIN_STATUS_CURRENT: "pin matches checked upstream master",
    PIN_STATUS_BEHIND: (
        "pin is an ancestor of checked upstream master; "
        "review newer commits before bumping; "
        "a newer upstream commit does not block release"
    ),
    PIN_STATUS_NOT_ANCESTOR: (
        "pin is in the checked history but is not an ancestor of upstream master"
    ),
    PIN_STATUS_PIN_MISSING: "pinned SHA is missing from the checked submodule history",
    PIN_STATUS_HISTORY_MISSING: (
        "submodule history is not in the checkout; pinned SHA was not compared"
    ),
    PIN_STATUS_AVAILABLE_MISSING: (
        "upstream master is missing from the checked submodule history"
    ),
    PIN_STATUS_UNRECORDED: "core submodule gitlink is missing from the checked parent history",
    PIN_STATUS_UNKNOWN: "core pin ancestry could not be read from the checked history",
}
CORE_PIN_REASONS = {
    PIN_STATUS_BEHIND: "core_pin_behind",
    PIN_STATUS_NOT_ANCESTOR: "core_pin_not_ancestor",
    PIN_STATUS_PIN_MISSING: "core_pin_missing",
    PIN_STATUS_HISTORY_MISSING: "core_pin_history_missing",
    PIN_STATUS_AVAILABLE_MISSING: "core_pin_available_missing",
    PIN_STATUS_UNRECORDED: "core_pin_unrecorded",
    PIN_STATUS_UNKNOWN: "core_pin_unknown",
}
NONBLOCKING_DRIFT_REASONS = frozenset({"untagged_recent", *CORE_PIN_REASONS.values()})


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


def blocking_drift_reasons(reasons: list[str]) -> list[str]:
    """Version and channel failures. Core-pin notes stay visible and non-blocking."""
    return [reason for reason in reasons if reason not in NONBLOCKING_DRIFT_REASONS]


def core_pin_reason(status: str) -> str | None:
    return CORE_PIN_REASONS.get(status)


def _safe_core_path(path: str) -> bool:
    parts = path.split("/")
    if len(parts) < 2 or parts[0] != CORE_TREE:
        return False
    return all(part not in ("", ".", "..") for part in parts)


def _full_sha(value: object) -> str | None:
    if isinstance(value, str) and FULL_SHA.fullmatch(value):
        return value
    return None


def _pin_row(path: str, *, pinned: str | None, available: str | None,
             ancestor: bool | None, status: str) -> dict:
    if status not in CORE_PIN_ACTIONS:
        status = PIN_STATUS_UNKNOWN
    safe = path if _safe_core_path(path) else EXPECTED_CORE_SUBMODULES[0]
    return {
        "path": safe,
        "pinned": pinned,
        "available": available,
        "ancestor": ancestor,
        "status": status,
        "action": CORE_PIN_ACTIONS[status],
        # A newer upstream commit is a review signal. It does not block a release.
        "blocks_release": False,
    }


def resolve_core_pin(path: str, *, parent_readable: bool, pinned: str | None,
                     submodule_found: bool, available: str | None,
                     pin_in_history: bool | None, ancestor: bool | None) -> dict:
    """Map already-read git facts to a pin report. This function does not run git."""
    pinned_sha = _full_sha(pinned)
    available_sha = _full_sha(available)
    if not parent_readable or (pinned is not None and pinned_sha is None):
        return _pin_row(path, pinned=None, available=None, ancestor=None, status=PIN_STATUS_UNKNOWN)
    if pinned_sha is None:
        return _pin_row(path, pinned=None, available=None, ancestor=None, status=PIN_STATUS_UNRECORDED)
    if not submodule_found:
        return _pin_row(path, pinned=pinned_sha, available=None, ancestor=None,
                        status=PIN_STATUS_HISTORY_MISSING)
    if pin_in_history is None:
        return _pin_row(path, pinned=pinned_sha, available=available_sha, ancestor=None,
                        status=PIN_STATUS_UNKNOWN)
    if pin_in_history is False:
        return _pin_row(path, pinned=pinned_sha, available=available_sha, ancestor=None,
                        status=PIN_STATUS_PIN_MISSING)
    if available is not None and available_sha is None:
        return _pin_row(path, pinned=pinned_sha, available=None, ancestor=None,
                        status=PIN_STATUS_UNKNOWN)
    if available_sha is None:
        return _pin_row(path, pinned=pinned_sha, available=None, ancestor=None,
                        status=PIN_STATUS_AVAILABLE_MISSING)
    if pinned_sha == available_sha:
        return _pin_row(path, pinned=pinned_sha, available=available_sha, ancestor=True,
                        status=PIN_STATUS_CURRENT)
    if ancestor is True:
        return _pin_row(path, pinned=pinned_sha, available=available_sha, ancestor=True,
                        status=PIN_STATUS_BEHIND)
    if ancestor is False:
        return _pin_row(path, pinned=pinned_sha, available=available_sha, ancestor=False,
                        status=PIN_STATUS_NOT_ANCESTOR)
    return _pin_row(path, pinned=pinned_sha, available=available_sha, ancestor=None,
                    status=PIN_STATUS_UNKNOWN)


def _unknown_core_pins() -> list[dict]:
    return [
        resolve_core_pin(
            path,
            parent_readable=False,
            pinned=None,
            submodule_found=False,
            available=None,
            pin_in_history=None,
            ancestor=None,
        )
        for path in EXPECTED_CORE_SUBMODULES
    ]


def _run_git(args: tuple[str, ...], *, repo: Path | None = None,
             git_dir: Path | None = None) -> subprocess.CompletedProcess[str] | None:
    command = ["git"]
    if git_dir is not None:
        command.extend(["--git-dir", str(git_dir)])
    elif repo is not None:
        command.extend(["-C", str(repo)])
    else:
        return None
    command.extend(args)
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=_CORE_PIN_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None


def _parse_gitlinks(stdout: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in (stdout or "").splitlines():
        match = GITLINK_LINE.fullmatch(line)
        if match is None:
            continue
        sha, path = match.group(1), match.group(2)
        if _safe_core_path(path):
            found[path] = sha
    return found


def _absolute_git_dir(repo: Path) -> Path | None:
    result = _run_git(("rev-parse", "--absolute-git-dir"), repo=repo)
    if result is None or result.returncode != 0:
        return None
    raw = (result.stdout or "").strip()
    if not raw or "\n" in raw or raw.startswith("-"):
        return None
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def _locate_submodule(parent: Path, path: str) -> tuple[Path, bool] | None:
    """Return a submodule worktree or git dir. An empty core directory is not one.

    `git -C core/mihomo` walks up into the parent when that directory has no
    repository of its own. The parent git dir must not be read as submodule history.
    """
    parent_git = _absolute_git_dir(parent)
    if parent_git is None:
        return None
    worktree = parent / path
    probe = _run_git(("rev-parse", "--is-inside-work-tree"), repo=worktree)
    if probe is not None and probe.returncode == 0 and probe.stdout.strip() == "true":
        worktree_git = _absolute_git_dir(worktree)
        if worktree_git is not None and worktree_git != parent_git:
            return worktree, False
    located = _run_git(("rev-parse", "--git-path", f"modules/{path}"), repo=parent)
    if located is None or located.returncode != 0:
        return None
    raw = (located.stdout or "").strip()
    if not raw or "\n" in raw or raw.startswith("-"):
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = parent / candidate
    if candidate.is_dir() and (candidate / "HEAD").is_file():
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved == parent_git:
            return None
        return candidate, True
    return None


def _resolve_commit(location: Path, use_git_dir: bool, rev: str) -> str | None:
    args = ("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    result = _run_git(args, git_dir=location) if use_git_dir else _run_git(args, repo=location)
    if result is None or result.returncode != 0:
        return None
    return _full_sha((result.stdout or "").strip())


def _commit_present(location: Path, use_git_dir: bool, sha: str) -> bool | None:
    args = ("cat-file", "-e", f"{sha}^{{commit}}")
    result = _run_git(args, git_dir=location) if use_git_dir else _run_git(args, repo=location)
    if result is None:
        return None
    if result.returncode == 0:
        return True
    # 1 and 128 are git's missing-object statuses. Any other failure is unreadable.
    if result.returncode in (1, 128):
        return False
    return None


def _is_ancestor(location: Path, use_git_dir: bool, pin: str, available: str) -> bool | None:
    # A commit-graph can answer --is-ancestor after the linking object is gone.
    args = ("-c", "core.commitGraph=false", "merge-base", "--is-ancestor", pin, available)
    result = _run_git(args, git_dir=location) if use_git_dir else _run_git(args, repo=location)
    if result is None:
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def _inspect_core_path(repo: Path, path: str, pinned: str | None) -> dict:
    if pinned is None:
        return resolve_core_pin(
            path,
            parent_readable=True,
            pinned=None,
            submodule_found=False,
            available=None,
            pin_in_history=None,
            ancestor=None,
        )
    located = _locate_submodule(repo, path)
    if located is None:
        return resolve_core_pin(
            path,
            parent_readable=True,
            pinned=pinned,
            submodule_found=False,
            available=None,
            pin_in_history=None,
            ancestor=None,
        )
    location, use_git_dir = located
    available = _resolve_commit(location, use_git_dir, UPSTREAM_MASTER_REF)
    present = _commit_present(location, use_git_dir, pinned)
    ancestor = None
    if present is True and available is not None and pinned != available:
        ancestor = _is_ancestor(location, use_git_dir, pinned, available)
    elif present is True and available is not None:
        ancestor = True
    return resolve_core_pin(
        path,
        parent_readable=True,
        pinned=pinned,
        submodule_found=True,
        available=available,
        pin_in_history=present,
        ancestor=ancestor,
    )


def read_core_pins(repo: Path) -> list[dict]:
    """Report each core gitlink against checked upstream master. Never contacts a remote."""
    try:
        listed = _run_git(("ls-tree", "-r", PARENT_HISTORY_REF, "--", CORE_TREE), repo=repo)
        if listed is None or listed.returncode != 0:
            return _unknown_core_pins()
        found = _parse_gitlinks(listed.stdout or "")
        paths = sorted(set(EXPECTED_CORE_SUBMODULES) | set(found))
        return [_inspect_core_path(repo, path, found.get(path)) for path in paths]
    except Exception:
        return _unknown_core_pins()


def emit_core_pin_report(core_pins: list[dict]) -> None:
    for pin in core_pins:
        path = pin["path"]
        pinned = pin["pinned"] or "missing"
        available = pin["available"] or "missing"
        if pin["ancestor"] is True:
            ancestor = "yes"
        elif pin["ancestor"] is False:
            ancestor = "no"
        else:
            ancestor = "unknown"
        print(f"{path} pinned: {pinned}")
        print(f"{path} available: {available}")
        print(f"{path} ancestor: {ancestor}")
        print(f"{path} status: {pin['status']}")
        print(f"{path} action: {pin['action']}")
        if pin["status"] != PIN_STATUS_CURRENT:
            print(f"release drift: NOTE: {path} {pin['status']}", file=sys.stderr)


def main():
    parser = ReleaseParser(description=__doc__)
    parser.add_argument('repo', type=Path, nargs='?', default=Path(__file__).resolve().parents[2] / 'yuelink')
    parser.add_argument('--no-fetch', action='store_true', help='use existing origin/master and tags (offline tests)')
    parser.add_argument('--manifest-file', type=Path, help='inspect a saved channel response instead of the live URL')
    args = parser.parse_cli("release_drift")
    if isinstance(args, int):
        return args
    stage = "source_history"
    core_pins: list[dict] = []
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
        core_pins = read_core_pins(args.repo)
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
        for pin in core_pins:
            reason = core_pin_reason(pin["status"])
            if reason is not None:
                reasons.append(reason)
        if args.json:
            failures = blocking_drift_reasons(reasons)
            return diagnostic(
                "release_drift",
                int(bool(failures)),
                *failures,
                reasons=reasons,
                status="fail" if failures else "warn" if reasons else "pass",
                core_pins=core_pins,
            )
        print(f"yuelink master sha: {data['sha']}")
        print(f"latest reachable tag: {data['tag']}")
        print(f"pubspec version: {data['version']}")
        print(f'update channel version: {channel}')
        emit_core_pin_report(core_pins)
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
        if not core_pins:
            core_pins = read_core_pins(args.repo)
        if args.json:
            return diagnostic("release_drift", 1, stage, status="unknown", core_pins=core_pins)
        emit_core_pin_report(core_pins)
        if stage == "source_history":
            detail = "unable to read source history"
        else:
            detail = "unable to read update channel"
        print(f'release drift: UNKNOWN: {detail}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
