#!/bin/bash
# After a stable release is live, record it in the signed yueto release ledger.
# This is a MANDATORY part of every stable publish: release.sh refuses to tag
# without YUETO_ROOT and YUELINK_CHECKOUT, and this step fails closed (non-zero)
# on a missing recorder, a go-live timeout, a recorder failure, or a readback
# that does not show the released version under a valid signature.
# The ledger only moves forward: yueto release-yaml.py write-yuelink refuses a
# regressed YueLink version (_check_client_advance); a newer ledger is kept.
#
#   YUETO_ROOT=/path/to/yueto YUELINK_CHECKOUT=/path/to/yuelink \
#     scripts/record-ledger-after-golive.sh X.Y.Z
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CI_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
version="${1:-}"
if [[ ! "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "usage: $0 X.Y.Z" >&2
  exit 2
fi
fail() { echo "::error::ledger: $*" >&2; exit 1; }
[ -n "${YUETO_ROOT:-}" ] || fail "YUETO_ROOT must point at a yueto checkout"
[ -n "${YUELINK_CHECKOUT:-}" ] || fail "YUELINK_CHECKOUT must point at a yuelink checkout"
recorder="$YUETO_ROOT/scripts/record-yuelink-ledger.sh"
[ -f "$recorder" ] || fail "$recorder missing"
git -C "$YUETO_ROOT" rev-parse --git-dir >/dev/null 2>&1 || fail "$YUETO_ROOT is not a git checkout"

# Print the signed YueLink ledger version after checking the ledger files are
# committed and their recording commit is signed; refuse if the copies disagree.
readback() {
  # The ledger files must be committed unchanged, and the commit that last
  # recorded release/yuelink.yaml must carry a good signature.
  local paths=(release.yaml release.yaml.asc)
  [ -f "$YUETO_ROOT/release/yuelink.yaml" ] && paths+=(release/yuelink.yaml release/yuelink.yaml.asc)
  [ -z "$(git -C "$YUETO_ROOT" status --porcelain --untracked-files=all -- "${paths[@]}")" ] ||
    fail "signed ledger files in $YUETO_ROOT have uncommitted changes"
  local ledger_commit
  ledger_commit="$(git -C "$YUETO_ROOT" log -1 --format=%H -- release/yuelink.yaml 2>/dev/null || true)"
  [ -n "$ledger_commit" ] || ledger_commit="$(git -C "$YUETO_ROOT" log -1 --format=%H -- release.yaml)"
  [ -n "$ledger_commit" ] || fail "no committed ledger in $YUETO_ROOT"
  git -C "$YUETO_ROOT" verify-commit "$ledger_commit" >/dev/null 2>&1 ||
    fail "ledger commit ${ledger_commit:0:12} in $YUETO_ROOT has no good signature"
  python3 - "$YUETO_ROOT" <<'PY'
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
key() { local IFS=.; read -r -a p <<<"$1"; printf "%d %d %d" "${p[0]}" "${p[1]}" "${p[2]}"; }
at_least() { # at_least A B : A >= B
  local a b; read -r -a a <<<"$(key "$1")"; read -r -a b <<<"$(key "$2")"
  for i in 0 1 2; do
    (( a[i] > b[i] )) && return 0
    (( a[i] < b[i] )) && return 1
  done
  return 0
}

before="$(readback)" || fail "cannot read the signed ledger before recording"
[[ "$before" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "unparseable ledger version '$before'"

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
    live="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("version",""))' "$live_manifest" 2>/dev/null || true)"
  fi
  [ "$live" = "$version" ] && break
  if [[ "$live" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && ! at_least "$version" "$live"; then
    fail "live version $live is newer than $version; a superseded release never moves the ledger"
  fi
  if [ "$SECONDS" -ge "$deadline" ]; then
    fail "live version '${live:-unknown}' != $version after ${wait_seconds}s; the release is not closed until the ledger records it"
  fi
  sleep "$interval"
done
echo "live update.json shows $version; recording the signed ledger (was $before)"
if ! YUELINK_CI="$CI_ROOT" bash "$recorder"; then
  fail "ledger recorder failed; the release is not closed (docs/reconcile-yuelink-pin.md)"
fi
after="$(readback)" || fail "cannot read the signed ledger after recording"
[[ "$after" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "unparseable ledger version '$after'"
at_least "$after" "$before" || fail "ledger moved backwards: $before -> $after"
at_least "$after" "$version" || fail "ledger readback $after is older than released $version"
echo "ledger readback OK: signed yueto ledger records $after (>= $version)"
# Replay floor: computed from the exact live root (verified against the pinned
# key and the current floor), written to this checkout only; lands via yt-push.
if python3 "$SCRIPT_DIR/advance-replay-floor.py" "$live_manifest"; then
  echo "replay floor fixtures updated in $CI_ROOT (commit signed, land with yt-push)"
else
  echo "::warning::advance-replay-floor refused; see its message" >&2
fi
exit 0
