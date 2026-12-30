#!/usr/bin/env python3
"""Mihomo ledger and patch-preserving upgrade checks.

Default mode never writes, never fetches, and never treats a newer assessed
stable tag as an adopted runtime pin. Ancestry is judged only against the
ledger's declared base. When --source-root is used, a reviewed patch-id floor
shipped in this repository is applied even if --previous-ledger is omitted.
Forward-only commits on our fork that keep the same upstream.base as the
reviewed floor and preserve monotonic ancestry and the floor patch-id set pass
without a lockstep pinned_head bump in reviewed-patch-floor.json.
Source-ledger retired_backports alone cannot drop a floor patch-id.
CI uses --fetch-ci-history to acquire the declared tag from canonical upstream.

With --previous-ledger, optional config_keys arrays list supported dotted key
paths. The new ledger can declare config_key_renames as an old-to-new object.
Removing or renaming a key breaks compatibility. No rename is guessed.
--diff-json reports validated pins, commit IDs and key names. A null config_keys
diff means there was no comparable inventory. Use --json for counts only.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import stat
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

# CI checks out only this script and its patch floor. The checker owns both fetch URLs.
UPSTREAM_URL = "https://github.com/MetaCubeX/mihomo.git"
FORK_URL = "https://github.com/onesyue/mihomo.git"
FETCH_TIMEOUT_SECONDS = "120"
GIT_FETCH_HTTP_ARGS = (
    "-c",
    "http.connectTimeout=15",
    "-c",
    "http.lowSpeedLimit=1024",
    "-c",
    "http.lowSpeedTime=20",
)
# A commit-graph can answer ancestry after the linking object is gone.
GIT_NO_COMMIT_GRAPH = ("-c", "core.commitGraph=false")
LEDGER_RELATIVE = Path("docs/governance/mihomo-fork-ledger.json")
MIHOMO_RELATIVE = Path("core/mihomo")
DEFAULT_FLOOR = (
    Path(__file__).resolve().parents[1]
    / "tests/fixtures/mihomo-upgrade-compat/reviewed-patch-floor.json"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Mirror constants.STABLE_TAG_PATTERN in the standalone CI checkout.
TAG_RE = re.compile(r"v(0|[1-9][0-9]*)([.](0|[1-9][0-9]*)){2}")
CONFIG_KEY_RE = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
GITLINK_RE = re.compile(r"^160000 ([0-9a-f]{40}) 0\tcore/mihomo$")
REQUIRED_TOP = (
    "schema",
    "upstream",
    "fork",
    "commit_order",
    "runtime_commits",
    "assurance_commits",
    "backport_commits",
    "retired_backports",
)
REQUIRED_UPSTREAM = (
    "channel",
    "base",
    "assessed_meta_head",
)
REQUIRED_FORK = ("pinned_head", "ahead_by", "behind_by")


class CompatError(ValueError):
    """The ledger is inconsistent, or a rebase dropped unretired floor patches."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        # Only locally defined codes may be included in a redacted diagnostic.
        self.reason = reason


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CompatError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise CompatError("non-finite JSON number")


def _load_object(path: Path, label: str) -> dict[str, Any]:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise CompatError(f"{label} is unreadable: expected a regular file")
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except OSError as exc:
        raise CompatError(f"{label} is unreadable: {exc}") from exc
    except CompatError:
        raise
    except (ValueError, RecursionError) as exc:
        raise CompatError(f"{label} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise CompatError(f"{label} must be a JSON object")
    return value


def load_ledger(path: Path) -> dict[str, Any]:
    return _load_object(path, "ledger")


def _require(condition: bool, message: str, *, reason: str | None = None) -> None:
    if not condition:
        raise CompatError(message, reason=reason)


def _mapping(value: Any, label: str) -> dict[str, Any]:
    _require(isinstance(value, dict), f"{label} must be an object")
    return value


def _string(value: Any, label: str) -> str:
    _require(isinstance(value, str) and value.strip() != "", f"{label} must be a non-empty string")
    return value


def _sha(value: Any, label: str) -> str:
    text = _string(value, label)
    _require(
        bool(SHA_RE.fullmatch(text)) and text != "0" * 40,
        f"{label} must be a nonzero full lowercase commit SHA",
    )
    return text


def _tag(value: Any, label: str) -> str:
    if not isinstance(value, str) or not TAG_RE.fullmatch(value):
        raise CompatError(
            f"{label} must be a stable vX.Y.Z tag without leading zeroes",
            reason=f"invalid_{label.replace(' ', '_')}",
        )
    return value


def _version_key(tag: str) -> tuple[tuple[int, str], ...]:
    # Canonical decimal components sort numerically by length, then digits.
    # Avoid int()'s input-size limit on untrusted ledger strings.
    return tuple((len(part), part) for part in tag[1:].split("."))


def _version(tag: str) -> tuple[tuple[int, str], ...]:
    # Canonical decimal components sort numerically by length, then digits.
    return tuple((len(part), part) for part in tag[1:].split("."))


def _check_config_keys(ledger: dict[str, Any]) -> None:
    if "config_keys" not in ledger and "config_key_renames" not in ledger:
        return
    keys = ledger.get("config_keys")
    if not isinstance(keys, list):
        raise CompatError("config_keys must be an array")
    renames = _mapping(ledger.get("config_key_renames", {}), "config_key_renames")
    for key in [*keys, *renames, *renames.values()]:
        _require(isinstance(key, str) and bool(CONFIG_KEY_RE.fullmatch(key)), "invalid config key path")
    names = set(keys)
    _require(len(names) == len(keys), "duplicate config key")
    targets = set(renames.values())
    _require(len(targets) == len(renames), "duplicate config rename target")
    _require(not names.intersection(renames) and targets <= names, "inconsistent config_key_renames")


def _entries(value: Any, label: str) -> list[dict[str, Any]]:
    _require(isinstance(value, list), f"{label} must be an array")
    entries: list[dict[str, Any]] = []
    for item in value:
        _require(isinstance(item, dict), f"{label} items must be objects")
        entries.append(item)
    return entries


def classified_intents(ledger: dict[str, Any]) -> dict[str, str]:
    commits: dict[str, str] = {}
    for label in ("runtime_commits", "assurance_commits", "backport_commits"):
        for item in _entries(ledger.get(label), label):
            digest = _sha(item.get("sha"), f"{label} sha")
            intent = _string(item.get("intent"), f"{label} intent")
            _require(digest not in commits, f"duplicate fork commit {digest}")
            commits[digest] = intent
    return commits


def inspect(ledger: dict[str, Any]) -> None:
    for key in REQUIRED_TOP:
        _require(key in ledger, f"missing {key}")
    _require(type(ledger["schema"]) is int and ledger["schema"] == 1, "unsupported ledger schema")
    upstream = _mapping(ledger.get("upstream"), "upstream")
    fork = _mapping(ledger.get("fork"), "fork")
    stable = _tag(upstream.get("stable_tag"), "stable_tag")
    latest = _tag(upstream.get("latest_stable_tag"), "latest_stable_tag")
    for key in REQUIRED_UPSTREAM:
        _require(key in upstream, f"missing upstream.{key}")
    for key in REQUIRED_FORK:
        _require(key in fork, f"missing fork.{key}")
    _require(upstream.get("channel") == "Meta", "upstream channel must remain Meta",
             reason="unsupported_upstream_channel")
    _require(_version_key(stable) <= _version_key(latest),
             "latest_stable_tag must not precede stable_tag",
             reason="latest_stable_tag_older_than_stable")
    base = _sha(upstream.get("base"), "base")
    assessed = _sha(upstream.get("assessed_meta_head"), "assessed_meta_head")
    if "assessment_compare_url" in upstream:
        compare = upstream["assessment_compare_url"]
        expected = f"{UPSTREAM_URL.removesuffix('.git')}/compare/{stable}...{latest}"
        _require(
            isinstance(compare, str) and compare.partition("?")[0].partition("#")[0] == expected,
            "assessment_compare_url must compare the exact stable_tag...latest_stable_tag on upstream",
            reason="assessment_compare_url_mismatch",
        )
    pin = _sha(fork.get("pinned_head"), "pinned_head")
    ahead = fork.get("ahead_by")
    behind = fork.get("behind_by")
    _require(type(ahead) is int and ahead >= 0, "ahead_by must be a non-negative integer")
    _require(type(behind) is int and behind >= 0, "behind_by must be a non-negative integer")
    _require(behind == 0, "fork is behind its declared base", reason="fork_behind_base")
    order = ledger.get("commit_order")
    if not isinstance(order, list) or not all(isinstance(item, str) for item in order):
        raise CompatError("commit_order must be SHA strings")
    commits = classified_intents(ledger)
    _require(ahead == len(order), "ahead_by must match commit_order")
    _require(len(order) == len(set(order)), "commit_order contains duplicate SHAs")
    _require(set(order) == set(commits), "commit_order must equal classified fork commits")
    if ahead == 0 or pin == assessed:
        raise CompatError("upstream tag adopted without a patch-preserving rebase")
    _require(base not in commits, "declared base cannot be a fork commit")
    _require(order[-1] == pin, "commit_order must end at pinned_head")
    _check_config_keys(ledger)
    # Ledger behind_by is a claim only. Ancestry versus the declared base is
    # verified separately when history is available; missing history fails closed.


def git(
    repo: Path,
    *args: str,
    check: bool = True,
    git_options: tuple[str, ...] = (),
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *git_options, *args],
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CompatError(f"git {' '.join(args)} timed out after {timeout}s") from exc
    except (OSError, UnicodeError) as exc:
        raise CompatError(f"git unavailable: {exc}") from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        raise CompatError(f"git {' '.join(args)} failed: {detail}")
    return result


def read_gitlink(source_root: Path) -> str:
    result = git(source_root, "ls-files", "--stage", "--", "core/mihomo")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise CompatError("core/mihomo gitlink is missing")
    match = GITLINK_RE.fullmatch(lines[0])
    _require(match is not None, "core/mihomo must remain a gitlink")
    assert match is not None
    return match.group(1)


def _absolute_git_dir(repo: Path) -> Path | None:
    result = git(repo, "rev-parse", "--absolute-git-dir", check=False)
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    if not raw or "\n" in raw or raw.startswith("-"):
        return None
    try:
        return Path(raw).resolve()
    except OSError:
        return None


def mihomo_repository(source_root: Path) -> Path:
    path = source_root / MIHOMO_RELATIVE
    if not path.is_dir():
        raise CompatError(
            "mihomo history unavailable: core/mihomo is not checked out; "
            "cannot verify declared base ancestry or the patch-id floor",
            reason="history_unavailable",
        )
    # `git -C core/mihomo` walks up into the parent when that directory has no
    # repository of its own. The parent git dir is not mihomo history.
    parent_git = _absolute_git_dir(source_root)
    own_git = _absolute_git_dir(path)
    if own_git is None or (parent_git is not None and own_git == parent_git):
        raise CompatError(
            "mihomo history unavailable: core/mihomo is not a git repository; "
            "cannot verify declared base ancestry or the patch-id floor",
            reason="history_unavailable",
        )
    probe = git(path, "rev-parse", "--is-inside-work-tree", check=False)
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        raise CompatError(
            "mihomo history unavailable: core/mihomo is not a git repository; "
            "cannot verify declared base ancestry or the patch-id floor",
            reason="history_unavailable",
        )
    return path


def resolve_commit(repo: Path, rev: str, label: str, *, reason: str = "missing_commit") -> str:
    result = git(repo, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}", check=False)
    if result.returncode != 0 or not SHA_RE.fullmatch(result.stdout.strip()):
        raise CompatError(f"{label} {rev} is not present in the mihomo repository", reason=reason)
    return result.stdout.strip()


def verify_declared_base_ancestry(repo: Path, ledger: dict[str, Any]) -> None:
    """Judge ahead/behind only against the declared base, never latest_stable_tag."""
    upstream = _mapping(ledger.get("upstream"), "upstream")
    fork = _mapping(ledger.get("fork"), "fork")
    stable = _tag(upstream.get("stable_tag"), "stable_tag")
    base = _sha(upstream.get("base"), "base")
    pin = _sha(fork.get("pinned_head"), "pinned_head")
    tagged = resolve_commit(repo, f"refs/tags/{stable}", f"declared stable_tag {stable}",
                            reason="missing_stable_tag")
    _require(tagged == base, f"declared stable_tag {stable} does not point at the declared base",
             reason="stable_tag_base_mismatch")
    resolve_commit(repo, base, "declared base")
    resolve_commit(repo, pin, "pinned_head")
    ancestor = git(
        repo,
        "merge-base",
        "--is-ancestor",
        base,
        pin,
        check=False,
        git_options=GIT_NO_COMMIT_GRAPH,
    )
    if ancestor.returncode not in (0, 1):
        raise CompatError(
            "mihomo history unavailable: cannot verify declared base ancestry",
            reason="history_unavailable",
        )
    behind_result = git(
        repo,
        "rev-list",
        "--count",
        f"{pin}..{base}",
        check=False,
        git_options=GIT_NO_COMMIT_GRAPH,
    )
    if behind_result.returncode != 0:
        raise CompatError(
            "mihomo history unavailable: cannot count declared base ancestry",
            reason="history_unavailable",
        )
    behind = behind_result.stdout.strip()
    _require(behind.isascii() and behind.isdecimal(), "missing or malformed Git history count")
    if ancestor.returncode != 0 or behind != "0":
        raise CompatError(
            f"fork is behind its declared base {base} by {behind} commit(s)",
            reason="fork_behind_base",
        )
    order = list(ledger["commit_order"])
    actual_result = git(
        repo,
        "rev-list",
        "--reverse",
        f"{base}..{pin}",
        check=False,
        git_options=GIT_NO_COMMIT_GRAPH,
    )
    if actual_result.returncode != 0:
        raise CompatError(
            "mihomo history unavailable: cannot read declared base..pin history",
            reason="history_unavailable",
        )
    actual = actual_result.stdout.split()
    _require(
        actual == order,
        "commit_order must equal git rev-list of the declared base..pin range",
    )
    ahead = len(actual)
    _require(ahead == fork["ahead_by"], "ahead_by must equal declared base..pin history")
    _require(fork.get("behind_by") == 0, "ledger behind_by does not match declared-base ancestry")
    # Presence of a newer assessed tag is evidence only. Do not require it,
    # and do not treat pin..latest_stable as behind.


def patch_id_for(repo: Path, sha: str) -> str | None:
    """Return the stable patch-id for a non-empty commit, else None (e.g. merges)."""
    diff = git(repo, "show", "--format=", "-p", sha)
    if not diff.stdout:
        return None
    try:
        ident = subprocess.run(
            ["git", "patch-id", "--stable"],
            input=diff.stdout,
            capture_output=True,
            check=False,
            text=True,
            cwd=str(repo),
        )
    except (OSError, UnicodeError) as exc:
        raise CompatError("git patch-id unavailable") from exc
    if ident.returncode != 0:
        detail = (ident.stderr or ident.stdout).strip() or f"exit {ident.returncode}"
        raise CompatError(f"git patch-id failed for {sha}: {detail}")
    # A nonempty diff must produce one complete patch-id / commit pair.
    fields = ident.stdout.strip().split()
    _require(
        len(fields) == 2 and all(SHA_RE.fullmatch(field) for field in fields)
        and len(ident.stdout.splitlines()) == 1,
        f"malformed patch-id for {sha}",
    )
    return fields[0]


def non_merge_patch_ids(
    repo: Path, base: str, pin: str, *, expected_order: list[str] | None = None,
) -> dict[str, str]:
    # Compare the whole range before filtering merges. A truncated scan must
    # not pass just because the patches seen so far satisfy the reviewed floor.
    lines = git(
        repo,
        "rev-list",
        "--reverse",
        "--parents",
        f"{base}..{pin}",
        git_options=GIT_NO_COMMIT_GRAPH,
    ).stdout.splitlines()
    rows = [line.split() for line in lines]
    _require(
        all(row and all(SHA_RE.fullmatch(item) for item in row) for row in rows),
        "malformed patch history",
    )
    if expected_order is not None:
        _require([row[0] for row in rows] == expected_order, "incomplete patch history")
    result: dict[str, str] = {}
    for sha, *parents in rows:
        if len(parents) > 1:
            continue
        digest = patch_id_for(repo, sha)
        if digest is None:
            continue
        result[sha] = digest
    return result


def load_floor(path: Path) -> dict[str, Any]:
    value = _load_object(path, "reviewed patch floor")
    _require(type(value.get("schema")) is int and value["schema"] == 1, "unsupported patch floor schema")
    # Explicit patch-only fixtures are supported. A tag binding needs both
    # halves, and the shipped floor must always bind its reviewed base.
    if path == DEFAULT_FLOOR or "stable_tag" in value or "base" in value:
        _tag(value.get("stable_tag"), "floor stable_tag")
        _sha(value.get("base"), "floor base")
    ids = value.get("patch_ids")
    if not isinstance(ids, list) or not ids:
        raise CompatError("reviewed patch floor has no patch_ids")
    cleaned: list[str] = []
    for item in ids:
        digest = _sha(item, "floor patch_id")
        _require(digest not in cleaned, f"duplicate floor patch-id {digest}")
        cleaned.append(digest)
    if "pinned_head" in value:
        _sha(value.get("pinned_head"), "floor pinned_head")
    if "ahead_by" in value:
        _require(
            type(value["ahead_by"]) is int and value["ahead_by"] > 0,
            "floor ahead_by must be a positive integer",
        )
    if "non_merge_commits" in value:
        # Duplicate patch-ids are legal: two non-merge commits can share one
        # stable patch-id, so the commit count is a ceiling, not an equality.
        _require(
            type(value["non_merge_commits"]) is int and value["non_merge_commits"] >= len(cleaned),
            "floor non_merge_commits must be an integer >= patch_ids count",
        )
    value = dict(value)
    value["patch_ids"] = cleaned
    return value


def enforce_floor(computed: dict[str, str], floor: dict[str, Any]) -> None:
    have = set(computed.values())
    missing = [digest for digest in floor["patch_ids"] if digest not in have]
    if missing:
        raise CompatError(
            f"{len(missing)} reviewed floor patch-id(s) missing from declared base..pin",
            reason="missing_floor_patches",
        )


def _config_diff(current: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any] | None:
    renames = current.get("config_key_renames", {})
    if "config_keys" not in previous or "config_keys" not in current:
        _require(not renames, "config_key_renames requires a previous config_keys inventory")
        return None
    old, new = set(previous["config_keys"]), set(current["config_keys"])
    removed, added = old - new, new - old
    _require(
        set(renames) <= removed and set(renames.values()) <= added,
        "config_key_renames must map removed keys to new keys",
    )
    return {
        "added": sorted(added.difference(renames.values())),
        "removed": sorted(removed.difference(renames)),
        "renamed": renames,
    }


def validate_transition(
    current: dict[str, Any], previous: dict[str, Any], *, diff: dict[str, Any] | None = None,
) -> None:
    """Report all breaking changes together. Only the reviewed floor proves patch retention."""
    inspect(current)
    inspect(previous)
    old, new = previous["upstream"], current["upstream"]
    before, after = previous["commit_order"], current["commit_order"]
    breaking: dict[str, str] = {}
    if _version(new["stable_tag"]) < _version(old["stable_tag"]):
        breaking["stable_tag_downgrade"] = "stable_tag cannot move backwards"
    if old["stable_tag"] == new["stable_tag"]:
        if old["base"] != new["base"]:
            breaking["base_changed"] = "declared base changed for the same stable_tag"
    elif old["base"] == new["base"]:
        breaking["base_unchanged"] = "stable_tag changed without changing the rebase base"
    if old["base"] == new["base"] and before[-1] == after[-1] and set(before) != set(after):
        breaking["commit_range_changed"] = "commit set changed for the same base and pinned_head"

    keys = _config_diff(current, previous)
    if keys is None:
        if "config_keys" in previous:
            breaking["config_keys_missing"] = "missing current config_keys inventory"
    else:
        if keys["removed"]:
            breaking["config_keys_removed"] = "removed config keys: " + ", ".join(keys["removed"])
        if keys["renamed"]:
            pairs = (f"{src} -> {dst}" for src, dst in sorted(keys["renamed"].items()))
            breaking["config_keys_renamed"] = "renamed config keys: " + ", ".join(pairs)

    if diff is not None:
        common = set(before).intersection(after)
        diff.update(
            pins={
                field: {"before": previous[group][field], "after": current[group][field]}
                for group, fields in (
                    ("upstream", ("stable_tag", "base", "latest_stable_tag", "assessed_meta_head")),
                    ("fork", ("pinned_head",)),
                )
                for field in fields if previous[group][field] != current[group][field]
            },
            commits={
                "added": [sha for sha in after if sha not in common],
                "removed": [sha for sha in before if sha not in common],
                "reordered": [sha for sha in before if sha in common] != [sha for sha in after if sha in common],
            },
            config_keys=keys,
            breaking=list(breaking),
        )
    if breaking:
        reason_for = {
            "stable_tag_downgrade": "stable_tag_downgrade",
            "base_changed": "stable_tag_base_changed",
            "base_unchanged": "stable_tag_advanced_without_rebase",
        }
        reason = reason_for.get(next(iter(breaking))) if len(breaking) == 1 else None
        raise CompatError("; ".join(breaking.values()), reason=reason)


def check_source_root(
    source_root: Path,
    previous: dict[str, Any] | None = None,
    floor_path: Path | None = DEFAULT_FLOOR,
    *,
    fetch_ci_history: bool = False,
    counts: dict[str, int] | None = None,
    diff: dict[str, Any] | None = None,
) -> None:
    ledger = load_ledger(source_root / LEDGER_RELATIVE)
    inspect(ledger)
    if counts is not None:
        counts.update(ledger_verified=1, commits=len(ledger["commit_order"]))
    gitlink = read_gitlink(source_root)
    _require(
        gitlink == ledger["fork"]["pinned_head"],
        "client gitlink differs from governed pinned_head",
        reason="gitlink_mismatch",
    )
    repo = mihomo_repository(source_root)
    floor = load_floor(floor_path) if floor_path is not None else None
    if fetch_ci_history:
        _require(
            resolve_commit(repo, "HEAD", "checked-out fork") == gitlink,
            "checked-out mihomo HEAD differs from the signed source gitlink",
        )
        # The fork need not publish upstream release tags. A non-forcing,
        # explicit refspec rejects missing upstream or conflicting local tags.
        ref = f"refs/tags/{ledger['upstream']['stable_tag']}"
        fetch_timeout = int(FETCH_TIMEOUT_SECONDS)
        try:
            git(
                repo,
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                UPSTREAM_URL,
                f"{ref}:{ref}",
                git_options=GIT_FETCH_HTTP_ARGS,
                timeout=fetch_timeout,
            )
        except CompatError as exc:
            raise CompatError(str(exc), reason="stable_tag_fetch_failed") from exc
        if git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
            git(
                repo,
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                "--unshallow",
                FORK_URL,
                gitlink,
                git_options=GIT_FETCH_HTTP_ARGS,
                timeout=fetch_timeout,
            )
    verify_declared_base_ancestry(repo, ledger)
    if counts is not None:
        counts["history_verified"] = 1
    computed = non_merge_patch_ids(
        repo,
        ledger["upstream"]["base"],
        ledger["fork"]["pinned_head"],
        expected_order=ledger["commit_order"],
    )
    if counts is not None:
        counts["patch_ids"] = len(computed)
    if floor is not None:
        enforce_floor(computed, floor)
        floor_tag = floor.get("stable_tag")
        floor_base = floor.get("base")
        if isinstance(floor_tag, str) and isinstance(floor_base, str):
            ledger_tag = ledger["upstream"]["stable_tag"]
            ledger_base = ledger["upstream"]["base"]
            _require(
                _version_key(ledger_tag) >= _version_key(floor_tag),
                "stable_tag cannot move below the reviewed floor",
                reason="stable_tag_downgrade",
            )
            if ledger_base == floor_base:
                _require(
                    ledger_tag == floor_tag,
                    "stable_tag changed without changing the rebase base",
                    reason="stable_tag_advanced_without_rebase",
                )
                if "ahead_by" in floor:
                    _require(
                        ledger["fork"]["ahead_by"] >= floor["ahead_by"],
                        "fork ahead_by regressed below the reviewed floor on the same upstream.base",
                        reason="fork_ahead_regression",
                    )
                if "non_merge_commits" in floor:
                    _require(
                        len(computed) >= floor["non_merge_commits"],
                        "non-merge patch count regressed below the reviewed floor on the same upstream.base",
                        reason="patch_count_regression",
                    )
                floor_pin = floor.get("pinned_head")
                if isinstance(floor_pin, str):
                    has_floor_pin = git(
                        repo, "rev-parse", "-q", "--verify", f"{floor_pin}^{{commit}}", check=False
                    )
                    if has_floor_pin.returncode == 0:
                        ff_check = git(
                            repo,
                            "merge-base",
                            "--is-ancestor",
                            floor_pin,
                            ledger["fork"]["pinned_head"],
                            check=False,
                            git_options=GIT_NO_COMMIT_GRAPH,
                        )
                        if ff_check.returncode not in (0, 1):
                            raise CompatError(
                                "mihomo history unavailable: cannot verify the reviewed floor fast-forward",
                                reason="history_unavailable",
                            )
                        _require(
                            ff_check.returncode == 0,
                            "same-base fork commit must keep or fast-forward past reviewed floor pinned_head",
                            reason="fork_not_fast_forward",
                        )
            elif ledger_tag == floor_tag:
                raise CompatError(
                    "declared base differs from the reviewed floor for this stable tag",
                    reason="floor_base_mismatch",
                )
        if counts is not None:
            counts["floor_verified"] = 1
    if previous is not None:
        validate_transition(ledger, previous, diff=diff)


def _summary(
    counts: dict[str, int],
    code: int,
    diff: dict[str, Any] | None = None,
    reason: str | None = None,
) -> int:
    report: dict[str, Any] = {"check": "mihomo_upgrade_compat", "counts": counts, "exit_code": code}
    if diff is not None:
        report["diff"] = diff or None
    if reason:
        report["reason"] = reason
    print(json.dumps(report, sort_keys=True))
    return code


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--summary-json", "--json", action="store_true",
        help="emit redacted check counts and an incompatibility reason when available",
    )
    output.add_argument(
        "--diff-json", action="store_true",
        help="emit pin, commit and config key changes as JSON (requires --previous-ledger)",
    )
    parser.add_argument("--source-root", type=Path, help="YueLink checkout containing the ledger and gitlink")
    parser.add_argument(
        "--fetch-ci-history",
        action="store_true",
        help="fetch the exact upstream tag and any missing fork history before verification",
    )
    parser.add_argument("--ledger", type=Path, help="ledger JSON to inspect without a checkout")
    parser.add_argument("--gitlink", help="optional 40-character gitlink SHA when using --ledger")
    parser.add_argument(
        "--previous-ledger",
        type=Path,
        help="optional previous ledger; not a substitute for the reviewed patch-id floor",
    )
    parser.add_argument(
        "--floor",
        type=Path,
        default=None,
        help="reviewed patch-id floor (default: the shipped fixture when using --source-root)",
    )
    if any(flag in argv for flag in ("--json", "--summary-json", "--diff-json")):
        try:
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                args = parser.parse_args(argv)
        except SystemExit as exc:
            diff_only = "--diff-json" in argv and "--json" not in argv and "--summary-json" not in argv
            return _summary({"usage": 1}, 0 if exc.code == 0 else 2, {} if diff_only else None)
    else:
        args = parser.parse_args(argv)
    diff: dict[str, Any] | None = {} if args.diff_json else None
    json_output = args.summary_json or args.diff_json
    if args.diff_json and args.previous_ledger is None:
        return _summary({"usage": 1}, 2, diff)
    if args.fetch_ci_history and args.source_root is None:
        if json_output:
            return _summary({"usage": 1}, 2, diff)
        parser.error("--fetch-ci-history requires --source-root")
    if args.source_root is None and args.ledger is None:
        if json_output:
            return _summary({"usage": 1}, 2, diff)
        parser.print_usage(sys.stderr)
        return 2
    counts: dict[str, int] = {}
    stage = "previous"
    try:
        previous = load_ledger(args.previous_ledger) if args.previous_ledger else None
        if args.source_root is not None:
            stage = "source"
            floor = args.floor if args.floor is not None else DEFAULT_FLOOR
            check_source_root(
                args.source_root, previous, floor_path=floor,
                fetch_ci_history=args.fetch_ci_history, counts=counts, diff=diff,
            )
        else:
            stage = "ledger"
            assert args.ledger is not None
            ledger = load_ledger(args.ledger)
            inspect(ledger)
            if args.gitlink is not None:
                _require(
                    args.gitlink == ledger["fork"]["pinned_head"],
                    "client gitlink differs from governed pinned_head",
                    reason="gitlink_mismatch",
                )
            counts.update(ledger_verified=1, commits=len(ledger["commit_order"]))
            if previous is not None:
                stage = "transition"
                validate_transition(ledger, previous, diff=diff)
            # --ledger without a mihomo history cannot enforce the patch-id floor
            # or declared-base ancestry; that is an incomplete admission, not a pass
            # over those gates. The CLI still reports structural inspection only.
            if args.floor is not None:
                stage = "floor"
                raise CompatError(
                    "patch-id floor and declared-base ancestry require --source-root "
                    "with mihomo history; --ledger alone cannot admit a floor"
                )
        if previous is not None:
            counts["transition_verified"] = 1
    except (CompatError, OSError, UnicodeError, subprocess.SubprocessError) as exc:
        if json_output:
            counts[f"{stage}_rejected"] = 1
            return _summary(
                counts, 1, diff, exc.reason if isinstance(exc, CompatError) else None,
            )
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    if json_output:
        return _summary(counts, 0, diff)
    if args.source_root is not None:
        print("PASS: mihomo ledger is internally consistent and patch-preserving")
    else:
        print("PASS: mihomo ledger is internally consistent (history and patch floor unchecked)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
