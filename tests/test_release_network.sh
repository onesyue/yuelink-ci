#!/usr/bin/env bash
# Exercise the actual release transport with deterministic GitHub/Git programs.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=scripts/release-network.sh
source "$root/scripts/release-network.sh"
state=$(mktemp -d)
trap 'rm -rf -- "$state"' EXIT
mkdir "$state/bin"
ln -s "$root/scripts/release-network.sh" "$state/bin/gh"
export state RELEASE_GH_BIN="$state/fake-gh" PATH="$state/bin:$PATH"
export RELEASE_GH_OUTPUT_LIMIT=1048576 RELEASE_GH_ATTEMPT_SECONDS=15
export ref=refs/tags/v9.8.7 expected=1111111111111111111111111111111111111111
other=2222222222222222222222222222222222222222

cat > "$RELEASE_GH_BIN" <<'FAKE'
#!/usr/bin/env bash
set -eu
echo call >> "$state/calls"
if [[ $1 == run && $2 == download ]]; then
  target=${!#}
  if [[ $(wc -l < "$state/calls") -eq 1 ]]; then
    echo incomplete >"$target/stale"
    echo 'Get "https://example.invalid/proof": EOF' >&2
    exit 1
  fi
  echo verified >"$target/proof"
  exit 0
fi
[[ $1 == api && ${!#} == --include ]] || exit 97
case "$scenario" in
  eof) if [[ $(wc -l < "$state/calls") -eq 1 ]]; then
         echo 'partial untrusted body'
         echo 'Get "https://example.invalid/api": EOF' >&2
         exit 1
       fi ;;
  tls|timeout)
       if [[ $(wc -l < "$state/calls") -eq 1 ]]; then
         if [[ $scenario == tls ]]; then
           echo 'OpenSSL SSL_connect: SSL_ERROR_SYSCALL in connection' >&2
         else
           echo 'Get "https://example.invalid/api": dial tcp endpoint: i/o timeout' >&2
         fi
         exit 1
       fi ;;
  oversized) printf '%08000d' 1; exit 1 ;;
  404) printf 'HTTP/2.0 404 Not Found\r\n\r\n{}'
       echo 'gh: Not Found (HTTP 404)' >&2; exit 1 ;;
  503) printf 'HTTP/2.0 503 Unavailable\r\n\r\n{}'; exit 1 ;;
  429|429-date)
       if [[ $(wc -l < "$state/calls") -eq 1 ]]; then
         hint=999
         [[ $scenario != 429-date ]] || hint='Thu, 31 Dec 2099 23:59:59 GMT'
         printf 'HTTP/2.0 429 Slow Down\r\nRetry-After: %s\r\n\r\n{}' "$hint"
         echo 'gh: Slow Down (HTTP 429)' >&2; exit 1
       fi ;;
  verification) printf 'invalid signature\nGet "https://example.invalid/api": EOF\n' >&2; exit 1 ;;
  proof500) echo 'failed to verify signature (HTTP 500)' >&2; exit 1 ;;
  unknown) echo 'unexpected policy response: EOF' >&2; exit 1 ;;
esac
printf 'HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n\r\nexpected'
FAKE
cat > "$state/bin/git" <<'FAKE'
#!/usr/bin/env bash
set -eu
case "$*" in
  "init -q "*) echo "$3" >> "$state/inits" ;;
  *" fetch --filter=blob:none "*)
    echo read >> "$state/events"
    if [[ $(wc -l < "$state/events") -eq 1 ]]; then
      echo 'fatal: early EOF' >&2; exit 128
    fi ;;
  "ls-remote --exit-code --tags origin $ref")
    echo read >> "$state/events"
    [[ -f $state/object ]] || exit 2
    printf '%s\t%s\n' "$(cat "$state/object")" "$ref" ;;
  "-c push.followTags=false push origin $expected:$ref")
    echo push >> "$state/events"
    case "$scenario" in
      race|race-other)
        oid=$expected
        [[ $scenario != race-other ]] || oid=$other
        echo "$oid" > "$state/object"
        echo "remote: error: cannot lock ref '$ref': reference already exists" >&2
        echo '! [remote rejected] fixture -> fixture (failed to update ref)' >&2
        echo 'error: failed to push some refs to origin' >&2
        exit 1 ;;
      landed) echo "$expected" > "$state/object" ;;
      changed) echo "$other" > "$state/object" ;;
      fourth) [[ $(grep -c '^push$' "$state/events") != 4 ]] || echo "$expected" > "$state/object" ;;
      denied) echo 'remote: protected tag hook declined' >&2; exit 1 ;;
      retry) if [[ $(grep -c '^push$' "$state/events") == 2 ]]; then
               echo "$expected" > "$state/object"; exit 0
             fi ;;
    esac
    echo 'error: RPC failed; curl 56 Recv failure: Connection reset by peer' >&2
    echo 'send-pack: unexpected disconnect while reading sideband packet' >&2
    echo 'Everything up-to-date' >&2
    echo 'error: failed to push some refs to origin' >&2
    exit 1 ;;
  *"show refs/tags/v9.8.7:pubspec.yaml")
    echo read >> "$state/events"
    if [[ $(wc -l < "$state/events") -eq 1 ]]; then
      echo 'fatal: early EOF' >&2
      echo 'fatal: could not fetch fixture from promisor remote' >&2
      exit 128
    fi
    echo 'version: 9.8.7+1' ;;
  *"verify-tag v9.8.7") : ;;
  *"rev-parse refs/tags/v9.8.7^{commit}") echo "$expected" ;;
  *) exit 97 ;;
esac
FAKE
cat > "$state/bin/sleep" <<'FAKE'
#!/bin/sh
echo "$1" >> "$state/sleeps"
FAKE
chmod +x "$RELEASE_GH_BIN" "$state/bin/git" "$state/bin/sleep"
export other scenario
passed=0
reset_case() {
  scenario=$1
  : >"$state/events"; : >"$state/calls"; : >"$state/sleeps"
  rm -f "$state/object"
}
check() {
  if ! "$@"; then echo "FAIL $scenario" >&2; exit 1; fi
}
ok() { passed=$((passed + 1)); }
api() {
  # The release entry calls this validated reader, which launches the adapter.
  release_gh_read "$root/scripts/gh-read-retry.py" gh api repos/onesyue/yuelink-ci/commits/main
}
for scenario in eof tls timeout 404 503 429 429-date verification proof500 unknown; do
  reset_case "$scenario"
  rc=0
  api >"$state/out" 2>"$state/log" || rc=$?
  calls=$(wc -l <"$state/calls")
  sleeps=$(xargs <"$state/sleeps")
  case "$scenario" in
    eof|tls|timeout) check test "$rc" -eq 0; check test "$calls" -eq 2
         check test "$(cat "$state/out")" = expected
         check grep -q "class=$scenario" "$state/log" ;;
    404|verification|proof500|unknown)
         check test "$rc" -ne 0; check test "$calls" -eq 1; check test -z "$sleeps" ;;
    503) check test "$rc" -ne 0; check test "$calls" -eq 4
         check test "$sleeps" = '1 2 4'; check grep -q 'class=http-5xx' "$state/log" ;;
    429*) check test "$rc" -eq 0; check test "$calls" -eq 2
          check test "$sleeps" = '10'; check grep -q 'class=rate-limit' "$state/log" ;;
  esac
  ok
done

reset_case oversized
rc=0
RELEASE_GH_OUTPUT_LIMIT=1024 api >"$state/out" 2>"$state/log" || rc=$?
check test "$rc" -eq 125
check test ! -s "$state/out"
check test "$(wc -l <"$state/calls")" -eq 1
ok

reset_case download
mkdir -m 700 "$state/artifact"
release_gh_read "$root/scripts/gh-read-retry.py" gh run download 123 -R onesyue/yuelink-ci \
  --name "yuelink-source-attestation-$expected" --dir "$state/artifact" 2>"$state/log"
check test -f "$state/artifact/proof"
check test ! -e "$state/artifact/stale"
check test "$(wc -l <"$state/calls")" -eq 2
ok

for scenario in same mismatch landed changed race race-other retry fourth denied; do
  reset_case "$scenario"
  case "$scenario" in
    same) echo "$expected" >"$state/object" ;;
    mismatch) echo "$other" >"$state/object" ;;
  esac
  rc=0
  release_push_tag "$ref" "$expected" >"$state/out" 2>"$state/log" || rc=$?
  events=$(xargs <"$state/events")
  case "$scenario" in
    same) check test "$rc" -eq 0; check test "$events" = read ;;
    mismatch) check test "$rc" -ne 0; check test "$events" = read ;;
    landed|race) check test "$rc" -eq 0; check test "$events" = 'read push read' ;;
    changed|race-other) check test "$rc" -ne 0; check test "$events" = 'read push read' ;;
    retry) check test "$rc" -eq 0; check test "$events" = 'read push read push' ;;
    fourth) check test "$rc" -eq 0; check test "$events" = 'read push read push read push read push read' ;;
    denied) check test "$rc" -ne 0; check test "$events" = 'read push'
            check test ! -s "$state/sleeps" ;;
  esac
  ok
done

reset_case 503
rc=0
python3 "$root/scripts/gh-read-retry.py" gh api repos/onesyue/yuelink-ci/actions/runs \
  >"$state/out" 2>"$state/log" || rc=$?
check test "$rc" -ne 0
check test "$(wc -l <"$state/calls")" -eq 4
ok

reset_case snapshot
mkdir "$state/snapshots"
snapshot="$(TMPDIR="$state/snapshots" bash "$root/scripts/release-network.sh" snapshot \
  fetch --filter=blob:none --depth=1 --quiet --no-tags origin "$ref:$ref" 2>"$state/log")"
check test "$(wc -l <"$state/inits")" -eq 2
check test "$snapshot" = "$(tail -1 "$state/inits")"
check test -d "$snapshot"
check test ! -d "$(head -1 "$state/inits")"
ok

reset_case blob
bash "$root/scripts/verify-source-version.sh" "$state" v9.8.7 "$expected" >"$state/out" 2>"$state/log"
check test "$(xargs <"$state/events")" = 'read read'
check grep -q 'class=eof' "$state/log"
ok
echo "PASS $passed release network scenarios"
