#!/usr/bin/env bash
# Verify the immutable private source tag before authorizing a public build.
set -euo pipefail

# Keep the default human output. In JSON mode emit one summary even on
# early failures. Omit unvalidated arguments and private paths from JSON.
json=false
if [[ $# == 4 && $4 == --json ]]; then
  set -- --json "$1" "$2" "$3"
fi
if [[ ${1-} == --json ]]; then
  json=true
  shift
fi
stage=usage
metadata=''
release_tag=''
pubspec_version=''
finish() {
  local code=$? ok=false cleanup_code=0
  if [[ -n $metadata ]]; then
    rm -rf -- "$metadata" || cleanup_code=$?
    if (( code == 0 && cleanup_code != 0 )); then
      stage=cleanup
      code=$cleanup_code
    fi
  fi
  if [[ $json == true ]]; then
    if (( code == 0 )); then ok=true; fi
    # Both values are restricted to validated ASCII release syntax.
    printf '{"check":"source-version","stage":"%s","ok":%s,"exit_code":%d,"tag":"%s","pubspec_version":"%s"}\n' \
      "$stage" "$ok" "$code" "$release_tag" "$pubspec_version"
  fi
  exit "$code"
}
trap finish EXIT
if [[ $# != 3 || -z $1 || -z $2 || -z $3 ]]; then
  echo 'usage: verify-source-version.sh [--json] SOURCE_REPO TAG SOURCE_SHA' >&2
  exit 1
fi
repo=$1
tag=$2
source_sha=$3
stage=tag
script_dir="$(CDPATH='' cd -- "$(dirname "$0")" && pwd)"
stable_tag="$(python3 "$script_dir/constants.py" STABLE_TAG_PATTERN)"
[[ "$tag" =~ ^$stable_tag$ ]] || exit 1
release_tag=$tag
stage=source_sha
[[ "$source_sha" =~ ^[0-9a-f]{40}$ ]] || exit 1
stage=source_repo
if [[ ! -d $repo ]]; then
  echo '::error::source repository directory is missing' >&2
  exit 1
fi
stage=tag_lookup
if ! tag_object="$(git -C "$repo" rev-parse --verify "refs/tags/$tag")"; then
  echo '::error::cannot resolve source tag' >&2
  exit 1
fi
stage=signature
if ! git -C "$repo" -c gpg.minTrustLevel=fully verify-tag "$tag_object" >/dev/null 2>&1; then
  echo '::error::source tag signature verification failed (git verify-tag)' >&2
  exit 1
fi
stage=attested_commit
if ! tagged_commit="$(git -C "$repo" rev-parse --verify "${tag_object}^{commit}")" ||
   [ "$tagged_commit" != "$source_sha" ]; then
  echo '::error::source tag does not match the attested source SHA' >&2
  exit 1
fi
# A signed object can be copied under another ref, and ^{commit} peels nested
# tags. Require the actual signed headers to bind this name directly to the SHA.
stage=tag_binding
if ! git -C "$repo" cat-file tag "$tag_object" | sed -n '1,3p' |
    cmp -s - <(printf 'object %s\ntype commit\ntag %s\n' "$tagged_commit" "$tag"); then
  echo '::error::signed tag name or direct commit binding differs' >&2
  exit 1
fi

# The release snapshot is a partial clone. A failed lazy fetch may leave
# partial stdout, so only inspect a file after git show succeeds.
stage=metadata
metadata="$(mktemp -d)"
git_connect_timeout="$(python3 "$script_dir/constants.py" GIT_HTTP_CONNECT_TIMEOUT_SECONDS)"
git_low_speed_limit="$(python3 "$script_dir/constants.py" GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND)"
git_low_speed_time="$(python3 "$script_dir/constants.py" GIT_HTTP_LOW_SPEED_TIME_SECONDS)"
read_source_file() {
  local name=$1 attempt tree_entry
  for attempt in 1 2 3 4; do
    if tree_entry="$(git -C "$repo" \
        -c http.version=HTTP/1.1 \
        -c "http.connectTimeout=$git_connect_timeout" \
        -c "http.lowSpeedLimit=$git_low_speed_limit" \
        -c "http.lowSpeedTime=$git_low_speed_time" \
        -c credential.helper= \
        -c 'credential.helper=!gh auth git-credential' \
        ls-tree "${tagged_commit}" -- "$name" 2>/dev/null)" &&
        [[ "$tree_entry" =~ ^100(644|755)\ blob\ [0-9a-f]{40}$'\t'"$name"$ ]] &&
        git -C "$repo" \
        -c http.version=HTTP/1.1 \
        -c "http.connectTimeout=$git_connect_timeout" \
        -c "http.lowSpeedLimit=$git_low_speed_limit" \
        -c "http.lowSpeedTime=$git_low_speed_time" \
        -c credential.helper= \
        -c 'credential.helper=!gh auth git-credential' \
        show "${tagged_commit}:$name" > "$metadata/$name" 2>/dev/null; then
      return 0
    fi
    if [ "$attempt" -lt 4 ]; then sleep "$attempt"; fi
  done
  echo "::error::cannot read $name from the attested commit" >&2
  return 1
}
stage=pubspec_read
read_source_file pubspec.yaml
stage=pubspec_version
version="$(python3 "$script_dir/source_version.py" < "$metadata/pubspec.yaml")"
pubspec_version=$version
stage=version_mismatch
if [[ "v${pubspec_version%%+*}" != "$tag" ]]; then
  echo '::error::source tag differs from pubspec.yaml version; release admission rejected' >&2
  exit 1
fi
stage=changelog_read
read_source_file CHANGELOG.md
stage=changelog
python3 "$script_dir/check-release-changelog.py" "$tag" < "$metadata/CHANGELOG.md"
stage=verified
if [[ $json == false ]]; then echo "Source release identity verified: $tag"; fi
