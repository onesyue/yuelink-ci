#!/bin/bash
# After a stable release is live, record it in the signed yueto release ledger
# and land that ledger commit, plus the yuelink-ci replay-floor update, on
# origin/master through the reviewed land path (signed yt-push, fast-forward
# only). This is a MANDATORY part of every stable publish: release.sh refuses
# to tag without YUETO_ROOT and YUELINK_CHECKOUT, and this step fails closed
# (non-zero) on a missing recorder, a go-live timeout, a recorder failure, a
# ledger or floor that would move backwards, a refused land, or an origin
# readback that does not show the released version under a valid signature.
# Re-running for the same tag is idempotent: anything already landed is a no-op.
#
#   YUETO_ROOT=/path/to/yueto YUELINK_CHECKOUT=/path/to/yuelink \
#     scripts/record-ledger-after-golive.sh X.Y.Z
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CI_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
version="${1:-}"
stable_version="$(python3 "$SCRIPT_DIR/constants.py" STABLE_VERSION_PATTERN)"
ver_ok() { [[ "$1" =~ ^$stable_version$ ]]; }
if [ "$#" -ne 1 ] || ! ver_ok "$version"; then
  echo "usage: $0 X.Y.Z" >&2
  exit 2
fi
fail() { echo "::error::ledger: $*" >&2; exit 1; }
[ -n "${YUETO_ROOT:-}" ] || fail "YUETO_ROOT must point at a yueto checkout"
[ -n "${YUELINK_CHECKOUT:-}" ] || fail "YUELINK_CHECKOUT must point at a yuelink checkout"
recorder="$YUETO_ROOT/scripts/record-yuelink-ledger.sh"
[ -f "$recorder" ] || fail "$recorder missing"
git -C "$YUETO_ROOT" rev-parse --git-dir >/dev/null 2>&1 || fail "$YUETO_ROOT is not a git checkout"
yt_push="$YUETO_ROOT/scripts/yt-push"
[ -x "$yt_push" ] || fail "$yt_push missing; the ledger and replay floor land only through signed yt-push"

FLOOR_PATHS=('tests/fixtures/update-manifest-v1.json')
GIT_HTTP_CONNECT_TIMEOUT_SECONDS="$(python3 "$SCRIPT_DIR/constants.py" GIT_HTTP_CONNECT_TIMEOUT_SECONDS)"
GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND="$(python3 "$SCRIPT_DIR/constants.py" GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND)"
GIT_HTTP_LOW_SPEED_TIME_SECONDS="$(python3 "$SCRIPT_DIR/constants.py" GIT_HTTP_LOW_SPEED_TIME_SECONDS)"

# Canonical decimal components compare by digit count, then byte order.
# Shell integer conversion can truncate large components.
at_least() { # at_least A B : A >= B
  local LC_ALL=C i
  local -a a b
  IFS=. read -r -a a <<<"$1"
  IFS=. read -r -a b <<<"$2"
  for i in 0 1 2; do
    (( ${#a[i]} > ${#b[i]} )) && return 0
    (( ${#a[i]} < ${#b[i]} )) && return 1
    [[ "${a[i]}" == "${b[i]}" ]] && continue
    [[ "${a[i]}" > "${b[i]}" ]]
    return
  done
  return 0
}

# ledger_version_from_files DIR : print release.yaml yuelink.version, refusing
# a release/yuelink.yaml copy that disagrees.
ledger_version_from_files() {
  python3 - "$1" <<'PY'
import re, sys
from pathlib import Path
root = Path(sys.argv[1])
def block(path):
    if not path.is_file():
        return None
    lines = path.read_text().splitlines()
    for i, line in enumerate(lines):
        if line.rstrip() == "yuelink:":
            for sub in lines[i + 1:]:
                if sub and not sub[0].isspace():
                    break
                m = re.match(r"\s+version:\s*(\S+)\s*$", sub)
                if m:
                    return m.group(1).strip("'\"")
    return None
agg = block(root / "release.yaml")
frag = block(root / "release/yuelink.yaml")
if agg is None:
    raise SystemExit("release.yaml has no yuelink.version")
if frag is not None and frag != agg:
    raise SystemExit(f"release.yaml yuelink {agg} != release/yuelink.yaml {frag}")
print(agg)
PY
}

# local_ledger : signed YueLink ledger version of the YUETO_ROOT working tree.
local_ledger() {
  local paths=(release.yaml release.yaml.asc release/yuelink.yaml release/yuelink.yaml.asc)
  [ -z "$(git -C "$YUETO_ROOT" status --porcelain --untracked-files=all -- "${paths[@]}")" ] ||
    fail "signed ledger files in $YUETO_ROOT have uncommitted changes"
  local path ledger_commit checked=0
  for path in "${paths[@]}"; do
    ledger_commit="$(git -C "$YUETO_ROOT" log -1 --format=%H -- "$path" 2>/dev/null || true)"
    [ -n "$ledger_commit" ] || continue
    checked=1
    git -C "$YUETO_ROOT" verify-commit "$ledger_commit" >/dev/null 2>&1 ||
      fail "ledger commit ${ledger_commit:0:12} in $YUETO_ROOT has no good signature"
  done
  [ "$checked" -eq 1 ] || fail "no committed ledger in $YUETO_ROOT"
  ledger_version_from_files "$YUETO_ROOT"
}

fetch_master() { # fetch_master REPO
  local -a http_args=()
  local constants="${SCRIPT_DIR:-}/constants.py"
  if [ -n "${GIT_HTTP_CONNECT_TIMEOUT_SECONDS:-}" ]; then
    http_args=(
      -c "http.connectTimeout=$GIT_HTTP_CONNECT_TIMEOUT_SECONDS"
      -c "http.lowSpeedLimit=$GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND"
      -c "http.lowSpeedTime=$GIT_HTTP_LOW_SPEED_TIME_SECONDS"
    )
  else
    [ -f "$constants" ] || constants="scripts/constants.py"
    if [ -f "$constants" ]; then
      http_args=(
        -c "http.connectTimeout=$(python3 "$constants" GIT_HTTP_CONNECT_TIMEOUT_SECONDS)"
        -c "http.lowSpeedLimit=$(python3 "$constants" GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND)"
        -c "http.lowSpeedTime=$(python3 "$constants" GIT_HTTP_LOW_SPEED_TIME_SECONDS)"
      )
    fi
  fi
  git -C "$1" ${http_args[@]+"${http_args[@]}"} fetch -q --no-tags origin master || fail "cannot fetch origin master of $1"
}

# origin_ledger : yueto origin/master ledger version; its recording commit must be signed.
origin_ledger() {
  fetch_master "$YUETO_ROOT"
  local tmp commit v path checked=0
  local paths=(release.yaml release.yaml.asc release/yuelink.yaml release/yuelink.yaml.asc)
  tmp="$(mktemp -d)"
  mkdir -p "$tmp/release"
  git -C "$YUETO_ROOT" show origin/master:release.yaml > "$tmp/release.yaml" 2>/dev/null ||
    { rm -rf "$tmp"; fail "yueto origin/master has no release.yaml"; }
  git -C "$YUETO_ROOT" show origin/master:release/yuelink.yaml > "$tmp/release/yuelink.yaml" 2>/dev/null || true
  for path in "${paths[@]}"; do
    commit="$(git -C "$YUETO_ROOT" log -1 --format=%H origin/master -- "$path" 2>/dev/null || true)"
    [ -n "$commit" ] || continue
    checked=1
    git -C "$YUETO_ROOT" verify-commit "$commit" >/dev/null 2>&1 ||
      { rm -rf "$tmp"; fail "yueto origin/master ledger commit ${commit:0:12} has no good signature"; }
  done
  if [ "$checked" -eq 0 ]; then
    commit="$(git -C "$YUETO_ROOT" rev-parse origin/master)"
    git -C "$YUETO_ROOT" verify-commit "$commit" >/dev/null 2>&1 ||
      { rm -rf "$tmp"; fail "yueto origin/master ledger commit ${commit:0:12} has no good signature"; }
  fi
  v="$(ledger_version_from_files "$tmp")" || { rm -rf "$tmp"; fail "cannot parse yueto origin/master ledger"; }
  rm -rf "$tmp"
  printf '%s\n' "$v"
}

# Reject ambiguous JSON and validate before command substitution trims newlines.
manifest_version() {
  python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
from release_drift import STABLE_VERSION, read_manifest
version = read_manifest(sys.stdin.buffer)["version"]
if not isinstance(version, str) or not STABLE_VERSION.fullmatch(version):
    sys.exit(1)
print(version)
' "$SCRIPT_DIR" 2>/dev/null
}

# origin_floor : yuelink-ci origin/master replay floor version.
origin_floor() {
  fetch_master "$CI_ROOT"
  git -C "$CI_ROOT" show origin/master:tests/fixtures/update-manifest-v1.json 2>/dev/null |
    manifest_version ||
    fail "cannot read the replay floor on yuelink-ci origin/master"
}

local_floor() {
  manifest_version < "$CI_ROOT/tests/fixtures/update-manifest-v1.json" || fail "cannot read the local replay floor"
}

only_paths_changed() { # only_paths_changed REPO RANGE ledger|floor ; prints stray paths
  local repo="$1" range="$2" kind="$3" f
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    case "$kind:$f" in
      ledger:release.yaml|ledger:release.yaml.asc|ledger:release/yuelink.yaml|ledger:release/yuelink.yaml.asc) ;;
      floor:tests/fixtures/update-manifest-v1.json) ;;
      *) echo "$f"; return 1 ;;
    esac
  done < <(git -C "$repo" diff --name-only "$range")
  return 0
}

all_signed() { # all_signed REPO RANGE
  local target_repo="$1" range="$2" s
  while read -r s; do
    [ "$s" = G ] || return 1
  done < <(git -C "$target_repo" log --format=%G? "$range")
  return 0
}

# land REPO LABEL LANE KIND (ledger|floor)
# Lands REPO HEAD on origin/master via signed yt-push. Ledger-only (yueto) lands
# directly; yuelink-ci needs its lane push-run checks on the exact SHA first.
land() {
  local repo="$1" label="$2" lane="$3"; shift 3
  local head origin_head stray kind="$1"
  head="$(git -C "$repo" rev-parse HEAD)"
  fetch_master "$repo"
  origin_head="$(git -C "$repo" rev-parse origin/master)"
  [ "$head" = "$origin_head" ] && return 0
  if ! git -C "$repo" merge-base --is-ancestor "$origin_head" "$head"; then
    # origin/master moved after the record commit: replay only this release's
    # ledger/floor commits on top of it (signed), never merge or force.
    local base c
    base="$(git -C "$repo" merge-base "$origin_head" "$head")"
    stray="$(only_paths_changed "$repo" "$base..$head" "$kind")" ||
      fail "$label: $repo diverged from origin/master with changes outside the $label paths ($stray)"
    all_signed "$repo" "$base..$head" || fail "$label: an unlanded commit in $repo is not signed"
    [ "$(git -C "$repo" symbolic-ref -q --short HEAD || true)" = master ] ||
      fail "$label: $repo is not on master; cannot replay onto origin/master"
    [ -z "$(git -C "$repo" status --porcelain --untracked-files=no)" ] ||
      fail "$label: $repo has local changes; cannot replay onto origin/master"
    git -C "$repo" reset -q --keep "$base" || fail "$label: cannot move $repo back to its base"
    git -C "$repo" merge -q --ff-only origin/master || fail "$label: cannot fast-forward $repo to origin/master"
    for c in $(git -C "$repo" rev-list --reverse "$base..$head"); do
      git -C "$repo" cherry-pick -S "$c" >/dev/null 2>&1 || {
        git -C "$repo" cherry-pick --abort >/dev/null 2>&1 || true
        fail "$label: replaying ${c:0:12} onto origin/master failed"
      }
    done
    head="$(git -C "$repo" rev-parse HEAD)"
    [ "$head" = "$origin_head" ] && return 0
  fi
  stray="$(only_paths_changed "$repo" "$origin_head..$head" "$kind")" ||
    fail "$label: $repo has unlanded changes outside the $label paths ($stray); refusing to land them from a release"
  all_signed "$repo" "$origin_head..$head" ||
    fail "$label: an unlanded commit in $repo is not signed"
  local origin_url=""
  if [ -n "$lane" ]; then
    origin_url="$(git -C "$repo" remote get-url origin)"
  fi
  if [ -n "$lane" ] && grep -qiE '(github\.com[:/])' <<<"$origin_url"; then
    local remote_lane push_lane="$lane"
    local -a git_http_args=(
      -c http.version=HTTP/1.1
      -c "http.connectTimeout=$GIT_HTTP_CONNECT_TIMEOUT_SECONDS"
      -c "http.lowSpeedLimit=$GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND"
      -c "http.lowSpeedTime=$GIT_HTTP_LOW_SPEED_TIME_SECONDS"
    )
    remote_lane="$(git -C "$repo" "${git_http_args[@]}" ls-remote origin "refs/heads/$push_lane" | awk '{print $1}')"
    if [ "$remote_lane" != "$head" ]; then
      if [ -n "$remote_lane" ] && ! git -C "$repo" merge-base --is-ancestor "$remote_lane" "$head" 2>/dev/null; then
        # origin/master moved after a prior lane push and replayed a new signed
        # SHA; use a SHA-scoped lane ref instead of deadlocking or force-pushing.
        push_lane="${lane}-${head:0:12}"
        remote_lane="$(git -C "$repo" "${git_http_args[@]}" ls-remote origin "refs/heads/$push_lane" | awk '{print $1}')"
        if [ -n "$remote_lane" ] && [ "$remote_lane" != "$head" ]; then
          fail "$label: remote $push_lane points at ${remote_lane:0:12}, not ${head:0:12}; refusing"
        fi
      fi
      if [ "$remote_lane" != "$head" ]; then
        git -C "$repo" "${git_http_args[@]}" push -q origin "$head:refs/heads/$push_lane" || fail "$label: cannot push $push_lane"
      fi
    fi
    wait_lane_checks "$repo" "$push_lane" "$head" || fail "$label: lane checks on ${head:0:12} did not pass"
  fi
  "$yt_push" --worktree "$repo" || fail "$label: signed yt-push of $repo refused"
  fetch_master "$repo"
  git -C "$repo" merge-base --is-ancestor "$head" origin/master ||
    fail "$label: ${head:0:12} is not on origin/master after yt-push"
}

wait_lane_checks() { # wait_lane_checks REPO LANE SHA
  local repo_name deadline concl
  repo_name="$(git -C "$1" remote get-url origin | sed -E 's#\.git$##; s#.*[/:]([^/]+/[^/]+)$#\1#')"
  deadline=$((SECONDS + ${LANE_CHECK_WAIT_SECONDS:-2700}))
  while :; do
    concl="$(GH_PROMPT_DISABLED=1 gh run list -R "$repo_name" --branch "$2" --commit "$3" --json status,conclusion \
      --jq 'if type != "array" or length == 0 then "pending" elif any(.[]; .status == "completed" and .conclusion != "success") then "failure" elif all(.[]; .status == "completed" and .conclusion == "success") then "success" else "pending" end' 2>/dev/null || echo pending)"
    case "$concl" in
      success) return 0 ;;
      failure) return 1 ;;
    esac
    [ "$SECONDS" -ge "$deadline" ] && return 1
    sleep "${LANE_CHECK_POLL_SECONDS:-30}"
  done
}

# Bring REPO up to origin/master before recording, so the ledger/floor commit
# is a fast-forward. Only a clean master checkout is moved.
sync_master() { # sync_master REPO : fast-forward a clean master checkout to origin/master
  local repo="$1" head origin_head
  fetch_master "$repo"
  head="$(git -C "$repo" rev-parse HEAD)"
  origin_head="$(git -C "$repo" rev-parse origin/master)"
  [ "$head" = "$origin_head" ] && return 0
  if git -C "$repo" merge-base --is-ancestor "$head" "$origin_head" 2>/dev/null; then
    [ "$(git -C "$repo" symbolic-ref -q --short HEAD || true)" = master ] ||
      fail "$repo is behind origin/master and not on master; update it first"
    [ -z "$(git -C "$repo" status --porcelain --untracked-files=no)" ] ||
      fail "$repo is behind origin/master with local changes; clean it first"
    git -C "$repo" merge -q --ff-only origin/master || fail "cannot fast-forward $repo"
  fi
}

sync_master "$YUETO_ROOT"
before="$(local_ledger)" || fail "cannot read the signed ledger before recording"
ver_ok "$before" || fail "unparseable ledger version '$before'"
origin_before="$(origin_ledger)"
ver_ok "$origin_before" || fail "unparseable origin ledger version '$origin_before'"

url="${LEDGER_MANIFEST_URL:-$(python3 "$SCRIPT_DIR/brand_literals.py" URL_UPDATE_MANIFEST)}"
wait_seconds="${LEDGER_WAIT_SECONDS:-5400}"
interval="${LEDGER_POLL_SECONDS:-30}"
deadline=$((SECONDS + wait_seconds))
live=""
live_manifest="$(mktemp)"
trap 'rm -f "$live_manifest"' EXIT
while :; do
  live=""
  if curl -fsSL --max-time 25 -H 'Cache-Control: no-cache' "$url" -o "$live_manifest" 2>/dev/null; then
    live="$(manifest_version < "$live_manifest" || true)"
  fi
  [ "$live" = "$version" ] && break
  if ver_ok "$live" && ! at_least "$version" "$live"; then
    fail "live version $live is newer than $version; a superseded release never moves the ledger"
  fi
  if [ "$SECONDS" -ge "$deadline" ]; then
    fail "live version '${live:-unknown}' != $version after ${wait_seconds}s; the release is not closed until the ledger records it"
  fi
  sleep "$interval"
done

# Ledger: record locally (signed), land on yueto origin/master, read origin back.
if at_least "$origin_before" "$version"; then
  echo "yueto origin/master ledger already records $origin_before (>= $version); nothing to record"
else
  echo "live update.json shows $version; recording the signed ledger (local $before, origin $origin_before)"
  if ! YUELINK_CI="$CI_ROOT" bash "$recorder"; then
    fail "ledger recorder failed; the release is not closed (docs/reconcile-yuelink-pin.md)"
  fi
  after="$(local_ledger)" || fail "cannot read the signed ledger after recording"
  ver_ok "$after" || fail "unparseable ledger version '$after'"
  at_least "$after" "$before" || fail "ledger moved backwards: $before -> $after"
  at_least "$after" "$version" || fail "ledger readback $after is older than released $version"
  land "$YUETO_ROOT" ledger "" ledger
fi
origin_after="$(origin_ledger)"
ver_ok "$origin_after" || fail "unparseable origin ledger version '$origin_after'"
at_least "$origin_after" "$origin_before" || fail "origin ledger moved backwards: $origin_before -> $origin_after"
at_least "$origin_after" "$version" || fail "yueto origin/master ledger reads $origin_after, older than released $version"
echo "ledger readback OK: signed yueto origin/master ledger records $origin_after (>= $version)"

# Replay floor: advance from the exact live root (verified against the pinned
# key and the current floor), commit signed, land on yuelink-ci origin/master
# through the lane checks, and read origin back.
sync_master "$CI_ROOT"
floor_origin_before="$(origin_floor)"
ver_ok "$floor_origin_before" || fail "unparseable origin replay floor '$floor_origin_before'"
if at_least "$floor_origin_before" "$version" && [ "$floor_origin_before" != "$version" ]; then
  echo "replay floor on origin/master is $floor_origin_before (> $version); kept forward-only"
else
  [ -z "$(git -C "$CI_ROOT" status --porcelain --untracked-files=all -- "${FLOOR_PATHS[@]}")" ] ||
    fail "replay floor fixtures in $CI_ROOT have uncommitted changes"
  python3 "$SCRIPT_DIR/advance-replay-floor.py" "$live_manifest" ||
    fail "advance-replay-floor refused; the release is not closed"
  floor_local="$(local_floor)"
  ver_ok "$floor_local" || fail "unparseable local replay floor '$floor_local'"
  at_least "$floor_local" "$version" || fail "local replay floor $floor_local is older than released $version"
  if [ -n "$(git -C "$CI_ROOT" status --porcelain --untracked-files=all -- "${FLOOR_PATHS[@]}")" ]; then
    [ "$(git -C "$CI_ROOT" symbolic-ref -q --short HEAD || true)" = master ] ||
      fail "yuelink-ci checkout is not on master; cannot commit the replay floor"
    git -C "$CI_ROOT" add -- "${FLOOR_PATHS[@]}"
    git -C "$CI_ROOT" commit -q -S -m "Advance the signed updater replay floor to v$floor_local" -- "${FLOOR_PATHS[@]}" ||
      fail "cannot commit the replay floor"
  fi
  land "$CI_ROOT" "replay floor" "lane/replay-floor-v$floor_local" floor
fi
floor_origin_after="$(origin_floor)"
ver_ok "$floor_origin_after" || fail "unparseable origin replay floor '$floor_origin_after'"
at_least "$floor_origin_after" "$floor_origin_before" || fail "origin replay floor moved backwards: $floor_origin_before -> $floor_origin_after"
at_least "$floor_origin_after" "$version" || fail "yuelink-ci origin/master replay floor reads $floor_origin_after, older than released $version"
if [ "$floor_origin_after" = "$version" ]; then
  git -C "$CI_ROOT" show origin/master:tests/fixtures/update-manifest-v1.json | cmp -s - "$live_manifest" ||
    fail "origin replay floor $version differs from the live signed root bytes"
fi
echo "replay floor readback OK: yuelink-ci origin/master floor is $floor_origin_after (>= $version)"
exit 0
