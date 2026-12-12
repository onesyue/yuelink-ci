#!/usr/bin/env bash
# Run only the exact signed stable desktop package on a disposable Ubuntu runner.
set -euo pipefail
umask 077

[[ "$(uname -sm)" == 'Linux x86_64' && "$EUID" -ne 0 ]]
work="$(mktemp -d "${RUNNER_TEMP:?}/linux-desktop.XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/home" "$work/runtime"
manifest="$work/update.json"
image="$work/YueLink.AppImage"

fetch() {
  curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' \
    --tlsv1.2 --connect-timeout 10 --max-time 120 --retry 2 --retry-max-time 150 \
    --max-filesize "$3" --output "$2" -- "$1"
}

fetch "$(python3 scripts/brand_literals.py URL_UPDATE_MANIFEST)" "$manifest" 1048576
python3 scripts/verify-update-manifest.py "$manifest"
cmp "$manifest" tests/fixtures/update-manifest-v1.json
sha256sum "$manifest"
jq -e '{version,sourceCommit,package:.platforms["linux-amd64-appimage"]}' "$manifest"
url="$(jq -er '.platforms["linux-amd64-appimage"].url' "$manifest")"
digest="$(jq -er '.platforms["linux-amd64-appimage"].sha256' "$manifest")"
[[ "$digest" =~ ^[a-f0-9]{64}$ ]]
fetch "$url" "$image" 536870912
printf '%s  %s\n' "$digest" "$image" | sha256sum --check --strict
stat --format='AppImage bytes=%s' "$image"
chmod u+x "$image"

# The privileged part configures loopback only. Drop privileges before even
# extracting the package. Namespace teardown also reaps children on failure.
sudo /usr/bin/unshare --net --pid --fork --mount-proc /bin/sh -ec \
  '/usr/sbin/ip link set lo up; exec "$@"' offline \
  /usr/bin/setpriv --reuid="$(id -u)" --regid="$(id -g)" --clear-groups --no-new-privs \
  /usr/bin/env -i PATH=/usr/bin:/bin HOME="$work/home" XDG_RUNTIME_DIR="$work/runtime" \
  LANG=C.UTF-8 GDK_BACKEND=x11 LIBGL_ALWAYS_SOFTWARE=1 NO_AT_BRIDGE=1 \
  APPIMAGE="$image" APPDIR="$work/squashfs-root" \
  /usr/bin/timeout -k 5 180 /bin/bash -euc '
    cd "$1"
    [[ "$EUID" -ne 0 ]]
    [[ "$(/usr/sbin/ip -o link show | cut -d" " -f2)" == "lo:" ]]
    "$APPIMAGE" --appimage-extract >/dev/null
    exec dbus-run-session -- xvfb-run -a -s "-screen 0 1600x1000x24 -nolisten tcp +extension GLX +extension RENDER -noreset" \
      /usr/bin/python3 -I -B "$2"
  ' desktop "$work" "$PWD/scripts/verify_linux_desktop.py"
