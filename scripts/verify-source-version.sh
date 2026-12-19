#!/usr/bin/env bash
# Verify the immutable private source tag before authorizing a public build.
set -euo pipefail
repo="${1:?usage: verify-source-version.sh SOURCE_REPO TAG SOURCE_SHA}"
tag="${2:?missing tag}"
source_sha="${3:?missing source SHA}"
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 1
[[ "$source_sha" =~ ^[0-9a-f]{40}$ ]] || exit 1
if ! tag_object="$(git -C "$repo" rev-parse --verify "refs/tags/$tag")" ||
   ! git -C "$repo" -c gpg.minTrustLevel=fully verify-tag "$tag_object" >/dev/null 2>&1; then
  echo '::error::source tag signature verification failed (git verify-tag)' >&2
  exit 1
fi
if ! tagged_commit="$(git -C "$repo" rev-parse --verify "${tag_object}^{commit}")" ||
   [ "$tagged_commit" != "$source_sha" ]; then
  echo '::error::source tag does not match the attested source SHA' >&2
  exit 1
fi
pubspec_raw=""
for _attempt in 1 2 3 4; do
  if pubspec_raw="$(git -C "$repo" \
      -c http.version=HTTP/1.1 \
      -c credential.helper= \
      -c 'credential.helper=!gh auth git-credential' \
      show "${tagged_commit}:pubspec.yaml" 2>/dev/null)"; then
    break
  fi
  if [ "$_attempt" -eq 4 ]; then
    echo '::error::cannot read pubspec.yaml from the attested commit' >&2
    exit 1
  fi
  sleep "$_attempt"
done
version_lines="$(printf '%s\n' "$pubspec_raw" | sed -n '/^version[[:blank:]]*:/p')"
if [[ "$version_lines" == *$'\n'* ]]; then
  echo '::error::pubspec.yaml has multiple version declarations' >&2
  exit 1
fi
version="$(printf '%s\n' "$version_lines" |
  sed -nE "s/^version:[[:space:]]+([0-9]+\.[0-9]+\.[0-9]+)(\+[0-9]+)?[[:space:]]*$/\1/p")"
if [ "v$version" != "$tag" ]; then
  echo '::error::source tag differs from pubspec.yaml version; release admission rejected' >&2
  exit 1
fi
echo "Source release identity verified: $tag"
