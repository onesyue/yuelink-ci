#!/bin/bash
# After a stable release is live, record it in the signed yueto release ledger.
# release.sh calls this only when YUETO_ROOT points at a yueto checkout.
# Waits (bounded) until the live update.json shows the released version, then
# runs yueto's scripts/record-yuelink-ledger.sh. Never fails the release: a
# timeout or a recorder failure is a warning, and the manual runbook
# (docs/reconcile-yuelink-pin.md) still applies.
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
: "${YUETO_ROOT:?YUETO_ROOT must point at a yueto checkout}"
: "${YUELINK_CHECKOUT:?YUELINK_CHECKOUT must point at a yuelink checkout}"
recorder="$YUETO_ROOT/scripts/record-yuelink-ledger.sh"
[ -f "$recorder" ] || { echo "::warning::$recorder missing; use docs/reconcile-yuelink-pin.md" >&2; exit 0; }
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
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "::warning::live version '${live:-unknown}' != $version after ${wait_seconds}s; run the ledger step by hand (docs/reconcile-yuelink-pin.md)" >&2
    exit 0
  fi
  sleep "$interval"
done
echo "live update.json shows $version; recording the signed ledger"
if YUELINK_CI="$CI_ROOT" bash "$recorder"; then
  echo "ledger recorded in $YUETO_ROOT (commit signed, gate, land with yt-push; no pull requests)"
else
  echo "::warning::ledger recorder failed; use docs/reconcile-yuelink-pin.md" >&2
fi
# Replay floor: computed from the exact live root (verified against the pinned
# key and the current floor), written to this checkout only; lands via yt-push.
if python3 "$SCRIPT_DIR/advance-replay-floor.py" "$live_manifest"; then
  echo "replay floor fixtures updated in $CI_ROOT (commit signed, land with yt-push)"
else
  echo "::warning::advance-replay-floor refused; see its message" >&2
fi
exit 0
