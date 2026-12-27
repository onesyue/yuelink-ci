#!/usr/bin/env bash
# Install official FiloSottile/age v1.3.2 binaries (age + age-keygen) after
# verifying exact per-platform SHA-256 checksums. Compatible with Bash 3.2+.
set -euo pipefail
unset CDPATH
umask 077

fail() {
  echo "::error::$*" >&2
  exit 1
}

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PY=""
if command -v python3 >/dev/null 2>&1; then
  PY="python3"
elif command -v python >/dev/null 2>&1; then
  PY="python"
else
  fail "python3 is required to verify and extract pinned age archives"
fi

dest="${1:-${RUNNER_TEMP:-}/age-bin}"
[ -n "$dest" ] && [ "$dest" != "/age-bin" ] || fail "destination directory or RUNNER_TEMP is required"
mkdir -p "$dest"
dest="$(cd -- "$dest" && pwd)"

raw_os="${RUNNER_OS:-$(uname -s)}"
raw_arch="${RUNNER_ARCH:-$(uname -m)}"

case "$raw_os" in
  Linux|linux) norm_os="linux"; ext=""; fmt="tar.gz" ;;
  macOS|Darwin|darwin) norm_os="darwin"; ext=""; fmt="tar.gz" ;;
  Windows|windows|MINGW*|MSYS*|CYGWIN*) norm_os="windows"; ext=".exe"; fmt="zip" ;;
  *) fail "unsupported age runner OS: $raw_os" ;;
esac

case "$raw_arch" in
  X64|x86_64|amd64|AMD64) norm_arch="amd64" ;;
  ARM64|arm64|aarch64) norm_arch="arm64" ;;
  *) fail "unsupported age runner architecture: $raw_arch" ;;
esac

case "${norm_os}-${norm_arch}" in
  linux-amd64) hash_key="AGE_LINUX_AMD64_SHA256" ;;
  linux-arm64) hash_key="AGE_LINUX_ARM64_SHA256" ;;
  darwin-amd64) hash_key="AGE_DARWIN_AMD64_SHA256" ;;
  darwin-arm64) hash_key="AGE_DARWIN_ARM64_SHA256" ;;
  windows-amd64) hash_key="AGE_WINDOWS_AMD64_SHA256" ;;
  windows-arm64) hash_key="AGE_WINDOWS_ARM64_SHA256" ;;
  *) fail "unreviewed age platform combination: ${norm_os}-${norm_arch}" ;;
esac

age_version="$("$PY" "$SCRIPT_DIR/constants.py" AGE_VERSION)"
release_base="$("$PY" "$SCRIPT_DIR/constants.py" AGE_RELEASE_BASE)"
expected_sha256="$("$PY" "$SCRIPT_DIR/constants.py" "$hash_key")"
connect_cfg="$("$PY" "$SCRIPT_DIR/constants.py" CURL_CONNECT_TIMEOUT_SECONDS)"
 transfer_cfg="$("$PY" "$SCRIPT_DIR/constants.py" AGE_DOWNLOAD_MAX_SECONDS)"
try_cfg="$("$PY" "$SCRIPT_DIR/constants.py" AGE_DOWNLOAD_ATTEMPTS)"

scratch="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/yuelink-age.XXXXXXXX")"
trap 'rm -rf -- "$scratch"' EXIT

asset="age-${age_version}-${norm_os}-${norm_arch}.${fmt}"
archive="$scratch/$asset"
asset_url="${release_base}/${age_version}/${asset}"

curl --fail --location --silent --show-error \
  --proto '=https' --proto-redir '=https' --tlsv1.2 \
  --connect-timeout "$connect_cfg" \
  --max-time "$transfer_cfg" \
  --retry "$try_cfg" --retry-all-errors \
  --output "$archive" \
  "$asset_url"

"$PY" - "$archive" "$expected_sha256" "$fmt" "$ext" "$dest" <<'PYEXTRACT'
import hashlib
import os
import sys
import tarfile
import zipfile
from pathlib import Path

archive_path = Path(sys.argv[1])
expected_sha256 = sys.argv[2].strip().lower()
fmt = sys.argv[3]
ext = sys.argv[4]
dest_dir = Path(sys.argv[5])

raw = archive_path.read_bytes()
actual_sha256 = hashlib.sha256(raw).hexdigest()
if len(expected_sha256) != 64 or actual_sha256 != expected_sha256:
    raise SystemExit(
        f"age archive SHA-256 mismatch: expected {expected_sha256}, got {actual_sha256}"
    )

wanted = {f"age/age{ext}": f"age{ext}", f"age/age-keygen{ext}": f"age-keygen{ext}"}
extracted: dict[str, bytes] = {}

if fmt == "tar.gz":
    with tarfile.open(archive_path, mode="r:gz") as bundle:
        for member in bundle.getmembers():
            if member.name in wanted:
                if not member.isfile():
                    raise SystemExit(f"refusing non-regular tar member: {member.name}")
                handle = bundle.extractfile(member)
                if handle is None:
                    raise SystemExit(f"unreadable tar member: {member.name}")
                extracted[wanted[member.name]] = handle.read()
elif fmt == "zip":
    with zipfile.ZipFile(archive_path, mode="r") as bundle:
        for info in bundle.infolist():
            if info.filename in wanted:
                if info.is_dir():
                    raise SystemExit(f"refusing directory zip member: {info.filename}")
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000:
                    raise SystemExit(f"refusing symlink zip member: {info.filename}")
                extracted[wanted[info.filename]] = bundle.read(info.filename)
else:
    raise SystemExit(f"unsupported archive format: {fmt}")

missing = sorted(set(wanted.values()) - set(extracted))
if missing:
    raise SystemExit(f"verified age archive missing expected binaries: {missing}")

for binary_name, payload in extracted.items():
    if not payload:
        raise SystemExit(f"extracted age binary is empty: {binary_name}")
    target = dest_dir / binary_name
    target.write_bytes(payload)
    os.chmod(target, 0o755)
PYEXTRACT

for tool in "age${ext}" "age-keygen${ext}"; do
  [ -x "$dest/$tool" ] || fail "installed binary is not executable: $dest/$tool"
  reported="$("$dest/$tool" --version | tr -d '\r')"
  [ "$reported" = "$age_version" ] || fail "$tool reported unexpected version: $reported (expected $age_version)"
done

if [ -n "${GITHUB_PATH:-}" ]; then
  printf '%s\n' "$dest" >> "$GITHUB_PATH"
fi
printf 'verified age %s (%s-%s) at %s\n' "$age_version" "$norm_os" "$norm_arch" "$dest"
