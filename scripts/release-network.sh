#!/usr/bin/env bash
# Shared by the release shell and its GitHub CLI subprocesses. Only network
# diagnostics leave the attempt directory, never response bodies or credentials.

release_response() {
  python3 - "$@" <<'PY'
import datetime
import email.utils
import re
import shutil
import sys

action, mode, output, errors, *args = sys.argv[1:]
with open(output, "rb") as stream:
    status = None
    retry_after = ""
    if mode == "api":
        line = stream.readline(8192)
        match = re.fullmatch(rb"HTTP/[\d.]+ ([1-5]\d\d)[^\r\n]*\r?\n", line)
        if match:
            status = int(match[1])
            while True:
                line = stream.readline(8192)
                if line in (b"\r\n", b"\n"):
                    break
                if not line or not line.endswith(b"\n"):
                    sys.exit("invalid GitHub response headers")
                key, _, value = line.partition(b":")
                if key.lower() == b"retry-after":
                    retry_after = value.decode("ascii", errors="replace").strip()
        else:
            stream.seek(0)
    if action == "body":
        if status is None or not 200 <= status < 300:
            sys.exit("invalid GitHub success response")
        shutil.copyfileobj(stream, sys.stdout.buffer)
        sys.exit(0)

with open(errors, encoding="utf-8", errors="replace") as stream:
    lines = [line.strip() for line in stream if line.strip()]

# Do not let a later EOF hide an authentication, certificate, signature,
# content, or Git hook rejection. Unknown diagnostics also fail closed.
refusal = re.compile(r"reject|denied|forbidden|unauthori[sz]ed|authentication failed|"
                     r"certificate|x509|verification failed|failed to verify|signature|mismatch|"
                     r"protected (?:branch|tag)|hook declined", re.I)
http = re.compile(r"(?:HTTP(?:/[\d.]+)?\s+|requested URL returned error:\s*)([45]\d\d)\b", re.I)
# Strip only known native prefixes. A verifier/parser message ending in EOF
# is not evidence that the HTTP request itself failed.
prefix = re.compile(r'^(?:(?:Error|error|fatal|gh): )?(?:(?:Get|Head|Post) "https?://[^"]+": |'
                    r"unable to access '[^']+': |RPC failed; )?(?:curl \d+ )?", re.I)
transport = (
    ("eof", r"(?:early |unexpected )?EOF|empty reply from server|the remote end hung up unexpectedly"),
    ("reset", r"(?:Recv failure: )?(?:Connection reset(?: by peer)?|Broken pipe|Connection refused|Network is unreachable)"),
    ("timeout", r"(?:net/http: )?TLS handshake timeout|(?:i/o |connection )?timeout|"
                r"(?:operation|connection) timed out\b.*|operation too slow\b.*|"
                r"Failed to connect to .+ after \d+ ms: (?:Timeout was reached|Connection timed out)"),
    ("tls", r"(?:LibreSSL |OpenSSL )?(?:SSL_connect|SSL_read): SSL_ERROR_(?:SYSCALL|SSL)\b.*|"
            r"(?:(?:gnutls_handshake\(\) failed|GnuTLS recv error \(-110\)): )?The TLS connection was non-properly terminated\.?|"
            r"(?:remote error: )?tls: (?:internal error|unexpected message|handshake failure)"),
)
consequences = re.compile(r"(?:fatal: (?:expected (?:flush|packfile).*|"
                          r"fetch-pack: invalid index-pack output|could not fetch .* from promisor remote)|"
                          r"error: failed to push some refs to .*|fetch-pack: unexpected disconnect.*|"
                          r"error: [\d]+ bytes of body are still expected)", re.I)
status_line = re.compile(r"(?:HTTP(?:/[\d.]+)? [45]\d\d(?: .*)?|gh: (?:HTTP [45]\d\d.*|"
                         r".*\(HTTP [45]\d\d\)(?: \(.*\))?)|(?:fatal: unable to access '[^']+': |"
                         r"error: RPC failed; curl 22 )?(?:The )?requested URL returned error: [45]\d\d)", re.I)
race_line = f"remote: error: cannot lock ref '{args[0]}': reference already exists" if args else ""
raced = mode == "push" and race_line in lines
statuses = {int(m[1]) for line in lines for m in http.finditer(line)}
if status and status >= 400:
    statuses.add(status)
cause = None
unknown = False
for line in lines:
    if raced and (line == race_line or re.fullmatch(
            r"! \[remote rejected\] .+ -> .+ \(failed to update ref\)", line)):
        continue
    if mode == "push" and (line.startswith("To ") or line == "Everything up-to-date" or
                          line == "send-pack: unexpected disconnect while reading sideband packet"):
        continue
    if refusal.search(line):
        unknown = True
        break
    if line.lower().startswith("retry-after:"):
        retry_after = line.split(":", 1)[1].strip()
        continue
    if status_line.fullmatch(line) or consequences.fullmatch(line):
        continue
    diagnostic = prefix.sub("", line, count=1)
    diagnostic = re.sub(r"^(?:read|write|dial) tcp [^\s]+: (?:read: |write: |connect: )?", "", diagnostic, flags=re.I)
    for label, pattern in transport:
        if re.fullmatch(pattern, diagnostic, re.I):
            cause = label
            break
    else:
        unknown = True

if any(code < 500 and code != 429 for code in statuses):
    cause = "http-" + str(min(code for code in statuses if code < 500 and code != 429))
elif unknown:
    cause = "refusal"
elif raced and not statuses:
    cause = "ref-exists"
elif 429 in statuses:
    cause = "rate-limit"
elif statuses:
    cause = "http-5xx"
else:
    cause = cause or "unclassified"

delay = 0
if cause == "rate-limit" and retry_after:
    try:
        if re.fullmatch(r"[0-9]+", retry_after):
            delay = int(retry_after[:10])
        else:
            until = email.utils.parsedate_to_datetime(retry_after)
            now = datetime.datetime.now(datetime.timezone.utc)
            delay = int((until - now).total_seconds() + 0.999)
    except (TypeError, ValueError, OverflowError):
        pass
print(cause, max(0, min(10, delay)))
PY
}

# A failed attempt's stdout is private until the command has succeeded.
# Status 75 identifies exhausted transport for a final read-only push receipt.
release_retry() (
  local mode=$1 attempt rc cause delay hint classification dir
  shift
  dir=$(mktemp -d "${TMPDIR:-/tmp}/yuelink-network.XXXXXXXX") || return 1
  trap 'rm -rf -- "$dir"' EXIT
  for attempt in 1 2 3 4; do
    if "$@" >"$dir/out" 2>"$dir/err"; then
      if [[ $mode == api ]]; then
        release_response body "$mode" "$dir/out" "$dir/err"
      else
        cat "$dir/out"
      fi
      return $?
    else
      rc=$?
    fi
    if [[ $mode == lookup && $rc == 2 ]]; then return 2; fi
    if [[ $rc == 124 || $rc == 125 ]]; then
      echo "::error::release $mode exceeded its time or output limit (exit=$rc)" >&2
      return "$rc"
    fi
    classification=$(release_response classify "$mode" "$dir/out" "$dir/err" "${2:-}") || return 1
    read -r cause hint <<<"$classification"
    case "$cause" in
      eof|reset|timeout|tls|http-5xx|rate-limit) ;;
      ref-exists) return 76 ;;
      *)
        echo "::error::release $mode failed (class=$cause, exit=$rc)" >&2
        # Keep reserved exhaustion/no-match statuses distinct from refusals.
        if [[ $rc == 75 || $rc == 76 || $rc == 2 ]]; then return 1; fi
        return "$rc"
        ;;
    esac
    if [[ $attempt == 4 ]]; then
      echo "::error::release $mode exhausted (class=$cause, attempts=$attempt)" >&2
      return 75
    fi
    delay=$((1 << (attempt - 1)))
    if (( hint > delay )); then delay=$hint; fi
    echo "::notice::release $mode retry (class=$cause, attempt=$attempt/4, sleep=${delay}s)" >&2
    sleep "$delay" || return 1
  done
)

# The Python reader owns validation, the total deadline and atomic download
# publication. Give its single child the whole budget; the CLI adapter bounds
# each individual network attempt inside it.
release_gh_read() {
  python3 - "$@" <<'PYTHON'
import importlib.util
import sys

path, *argv = sys.argv[1:]
spec = importlib.util.spec_from_file_location("release_reader", path)
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)
reader.ATTEMPTS = 1
reader.ATTEMPT_SECONDS = reader.TOTAL_SECONDS
try:
    sys.exit(reader.run(argv))
except (OSError, ValueError):
    sys.exit("release read refused")
PYTHON
}

release_snapshot_once() (
  local snapshot
  snapshot=$(mktemp -d "${TMPDIR:-/tmp}/yuelink-ci-source-tag.XXXXXXXX") || return 1
  trap 'rm -rf -- "$snapshot"' EXIT
  if ! git init -q "$snapshot" 2>/dev/null; then
    echo 'cannot initialize source snapshot' >&2
    return 1
  fi
  git -C "$snapshot" "$@" || return $?
  printf '%s\n' "$snapshot"
  trap - EXIT
)

# git ls-remote --exit-code uses 2 exclusively for a successful no-match.
release_tag_object() {
  local ref=$1 row rc oid
  if row=$(git ls-remote --exit-code --tags origin "$ref"); then
    oid=${row%%$'\t'*}
    if [[ $oid =~ ^[0-9a-f]{40}$ && $row == "$oid"$'\t'"$ref" ]]; then
      printf '%s\n' "$oid"
    else
      echo "invalid remote tag object" >&2
      return 1
    fi
  else
    rc=$?
    [[ $rc == 2 ]] || return "$rc"
    printf '%s\n' absent
  fi
}

release_push_if_absent() {
  local ref=$1 expected=$2 current
  current=$(release_tag_object "$ref") || return $?
  [[ $current != "$expected" ]] || return 0
  if [[ $current != absent ]]; then
    echo 'remote tag object mismatch' >&2
    return 1
  fi
  # Pin the verified object even if the local tag changes concurrently.
  git -c push.followTags=false push origin "$expected:$ref"
}

release_push_tag() {
  local ref=$1 expected=$2 rc current
  if release_retry push release_push_if_absent "$ref" "$expected"; then
    return 0
  else
    rc=$?
  fi
  [[ $rc == 75 || $rc == 76 ]] || return "$rc"
  current=$(release_retry lookup release_tag_object "$ref") || return 1
  [[ $current == "$expected" ]]
}

# Bound the native CLI streams before they reach the retry spool. The CLI
# stays in the existing reader's process group for cancellation and cleanup.
release_gh_once() {
  python3 - "$RELEASE_GH_BIN" "$@" <<'PYTHON'
import os
import selectors
import subprocess
import sys
import time

limit = int(os.environ["RELEASE_GH_OUTPUT_LIMIT"])
deadline = time.monotonic() + int(os.environ["RELEASE_GH_ATTEMPT_SECONDS"])
with subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE) as process, selectors.DefaultSelector() as pipes:
    try:
        for pipe, sink in ((process.stdout, sys.stdout.buffer), (process.stderr, sys.stderr.buffer)):
            pipes.register(pipe, selectors.EVENT_READ, sink)
        sizes = {process.stdout: 0, process.stderr: 0}
        while pipes.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                sys.exit(124)
            for key, _ in pipes.select(remaining):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    pipes.unregister(key.fileobj)
                    continue
                sizes[key.fileobj] += len(chunk)
                if sizes[key.fileobj] > limit:
                    sys.exit(125)
                key.data.write(chunk)
        try:
            sys.exit(process.wait(timeout=max(0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            sys.exit(124)
    finally:
        if process.poll() is None:
            process.kill()
PYTHON
}

release_download_once() (
  # gh run download can leave partial files. Its caller supplies a fresh,
  # private directory and publishes it only after a successful download.
  local target=${!#} stage
  stage=$(mktemp -d "$target/.download.XXXXXXXX") || return 1
  trap 'rm -rf -- "$stage"' EXIT
  release_gh_once "${@:1:$#-1}" "$stage" || return $?
  shopt -s dotglob nullglob
  local files=("$stage"/*)
  if [[ -n ${files[0]:-} ]]; then mv -- "${files[@]}" "$target/"; fi
)

# The existing Python reader still validates argv, limits output and runtime,
# and stages proof downloads. Its child sees this adapter only during release.
# Terminal diagnostics from the adapter cannot trigger a second retry loop.
if [[ ${BASH_SOURCE[0]##*/} == gh && ${BASH_SOURCE[0]} == "$0" ]]; then
  : "${RELEASE_GH_BIN:?missing GitHub CLI path}"
  case "${1:-} ${2:-}" in
    "api "*)
      # Only GET variants used by the release readers. Fields, request bodies
      # and explicit methods can mutate state and must never be replayed.
      if [[ $# == 2 || ( $# == 4 && ( $3 == --jq ||
            ( $3 == -H && $4 == 'Accept: application/octet-stream' ) ) ) ]]; then
        release_retry api release_gh_once "$@" --include
        exit $?
      fi ;;
    'secret list'|'attestation verify')
      release_retry "${1}" release_gh_once "$@"
      exit $? ;;
    'run download')
      if [[ $# == 9 && $8 == --dir ]]; then
        release_retry download release_download_once "$@"
        exit $?
      fi ;;
  esac
  # Includes the credential helper and the separate --attest dispatch.
  exec "$RELEASE_GH_BIN" "$@"
fi

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  case "$1" in
    lookup|blob) release_retry "$@" ;;
    snapshot) shift; release_retry fetch release_snapshot_once "$@" ;;
    gh-read) shift; release_gh_read "$@" ;;
    *) exit 2 ;;
  esac
fi
