#!/usr/bin/env bash
# Run only the exact signed stable desktop package on a disposable Ubuntu runner.
set -euo pipefail
umask 077

# With --json, stream command output to stderr and emit one summary on exit.
json=false
if [[ ${1-} == --json ]]; then
  shift
  json=true
  exec 3>&1 >&2
fi

finish() {
  local code=$? ok=false cleanup_code=0
  if [[ -n ${1-} ]]; then
    rm -rf -- "$1" || cleanup_code=$?
    if (( code == 0 && cleanup_code != 0 )); then
      stage=cleanup
      code=$cleanup_code
    fi
  fi
  if [[ $json == true ]]; then
    if (( code == 0 )); then ok=true; fi
    printf '{"check":"linux-desktop","stage":"%s","ok":%s,"exit_code":%d}\n' \
      "$stage" "$ok" "$code" >&3
  fi
  exit "$code"
}

stage=usage
trap finish EXIT
if (( $# != 0 )); then
  echo "usage: scripts/check-linux-desktop.sh [--json]" >&2
  exit 2
fi

stage=runner
platform="$(uname -sm)"
[[ "$platform" == 'Linux x86_64' && "$EUID" -ne 0 ]]
stage=fixture
if [[ -n ${RUNNER_TEMP:-} && $RUNNER_TEMP != /* ]]; then
  RUNNER_TEMP="$PWD/$RUNNER_TEMP"
fi
script_dir="$(dirname -- "${BASH_SOURCE[0]}")"
CDPATH='' cd -- "$script_dir/.."
fixture=tests/fixtures/update-manifest-v1.json
if [[ -L "$fixture" || ! -f "$fixture" || ! -r "$fixture" ]]; then
  printf 'Missing or unreadable fixture: %s\n' "$fixture" >&2
  exit 2
fi

stage=setup
work="$(mktemp -d "${RUNNER_TEMP:?}/linux-desktop.XXXXXXXX")"
trap 'finish "$work"' EXIT
mkdir "$work/home" "$work/runtime"
manifest="$work/update.json"
image="$work/YueLink.AppImage"
connect="$(python3 scripts/constants.py CURL_CONNECT_TIMEOUT_SECONDS)"
fetch_seconds="$(python3 scripts/constants.py DESKTOP_FETCH_TIMEOUT_SECONDS)"
retries="$(python3 scripts/constants.py DESKTOP_FETCH_RETRIES)"
retry_seconds="$(python3 scripts/constants.py DESKTOP_FETCH_RETRY_BUDGET_SECONDS)"
manifest_bytes="$(python3 scripts/constants.py MAX_UPDATE_MANIFEST_BYTES)"
image_bytes="$(python3 scripts/constants.py DESKTOP_PACKAGE_MAX_BYTES)"
guest_seconds="$(python3 scripts/constants.py DESKTOP_GUEST_TIMEOUT_SECONDS)"
kill_seconds="$(python3 scripts/constants.py DESKTOP_GUEST_KILL_AFTER_SECONDS)"

fetch() {
  local effective_url size max_bytes=$3
  effective_url="$(curl --disable --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
    --tlsv1.2 --connect-timeout "$connect" --max-time "$fetch_seconds" \
    --retry "$retries" --retry-max-time "$retry_seconds" \
    --max-filesize "$max_bytes" --write-out '%{url_effective}' --output "$2" -- "$1")"
  [[ "$effective_url" == "https://${asset_host}/"* ]] &&
    [[ "$effective_url" != *"?"* && "$effective_url" != *"#"* ]] || {
    echo "Untrusted redirect target while fetching release payload" >&2
    return 1
  }
  [[ ! -L "$2" && -f "$2" ]]
  size="$(stat --format='%s' "$2")"
  (( size > 0 && size <= max_bytes ))
}

stage='manifest-url'
asset_host="$(python3 scripts/brand_literals.py ASSET_HOST)"
[[ "$asset_host" =~ ^[A-Za-z0-9.-]+$ ]]
manifest_url="$(python3 scripts/brand_literals.py URL_UPDATE_MANIFEST)"
stage='fetch-manifest'
fetch "$manifest_url" "$manifest" "$manifest_bytes"
stage='verify-manifest'
python3 scripts/verify-update-manifest.py --enforce-expiry "$manifest"
cmp -- "$manifest" "$fixture"
sha256sum "$manifest"
jq -e '{version,sourceCommit,package:.platforms["linux-amd64-appimage"]}' "$manifest"
url="$(jq -er '.platforms["linux-amd64-appimage"].url' "$manifest")"
digest="$(jq -er '.platforms["linux-amd64-appimage"].sha256' "$manifest")"
[[ "$digest" =~ ^[a-f0-9]{64}$ ]]
stage='fetch-image'
fetch "$url" "$image" "$image_bytes"
stage='verify-image'
printf '%s  %s\n' "$digest" "$image" | sha256sum --check --strict
stat --format='AppImage bytes=%s' "$image"
chmod u+x "$image"

# The privileged part configures loopback only. Drop privileges before even
# extracting the package. Namespace teardown also reaps children on failure.
stage=guest
guest_uid="$(id -u)"
guest_gid="$(id -g)"
sudo /usr/bin/unshare --net --pid --fork --mount-proc /bin/sh -ec \
  '/usr/sbin/ip link set lo up; exec "$@"' offline \
  /usr/bin/setpriv --reuid="$guest_uid" --regid="$guest_gid" --clear-groups --no-new-privs \
  /usr/bin/env -i PATH=/usr/bin:/bin HOME="$work/home" XDG_RUNTIME_DIR="$work/runtime" \
  LANG=C.UTF-8 GDK_BACKEND=x11 LIBGL_ALWAYS_SOFTWARE=1 NO_AT_BRIDGE=1 \
  APPIMAGE="$image" APPDIR="$work/squashfs-root" \
  /usr/bin/timeout -k "$kill_seconds" "$guest_seconds" /bin/bash -euc '
    cd "$1"
    [[ "$EUID" -ne 0 ]]
    [[ "$(/usr/sbin/ip -o link show | cut -d" " -f2)" == "lo:" ]]
    "$APPIMAGE" --appimage-extract >/dev/null
    exec dbus-run-session -- xvfb-run -a -s "-screen 0 1600x1000x24 -nolisten tcp +extension GLX +extension RENDER -noreset" \
      /usr/bin/python3 -I -B "$2"
  ' desktop "$work" "$PWD/scripts/verify_linux_desktop.py"
