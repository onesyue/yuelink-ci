#!/usr/bin/env bash
# Verify the immutable private source tag before authorizing a public build.
set -euo pipefail
repo="${1:?usage: verify-source-version.sh SOURCE_REPO TAG SOURCE_SHA}"
tag="${2:?missing tag}"
source_sha="${3:?missing source SHA}"
script_dir="$(cd "$(dirname "$0")" && pwd)"
stable_tag="$(python3 "$script_dir/constants.py" STABLE_TAG_PATTERN)"
[[ "$tag" =~ ^$stable_tag$ ]] || exit 1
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
# A signed object can be copied under another ref, and ^{commit} peels nested
# tags. Require the actual signed headers to bind this name directly to the SHA.
if ! git -C "$repo" cat-file tag "$tag_object" | sed -n '1,3p' |
    cmp -s - <(printf 'object %s\ntype commit\ntag %s\n' "$tagged_commit" "$tag"); then
  echo '::error::signed tag name or direct commit binding differs' >&2
  exit 1
fi

# The release snapshot is a partial clone. A failed lazy fetch may leave
# partial stdout, so only inspect a file after git show succeeds.
metadata="$(mktemp -d)"
trap 'rm -rf -- "$metadata"' EXIT
read_source_file() {
  local name=$1 attempt
  for attempt in 1 2 3 4; do
    if git -C "$repo" \
        -c http.version=HTTP/1.1 \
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
read_source_file pubspec.yaml
version_lines="$(sed -n '/^version[[:blank:]]*:/p' "$metadata/pubspec.yaml")"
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
read_source_file CHANGELOG.md
python3 "$script_dir/check-release-changelog.py" "$tag" < "$metadata/CHANGELOG.md"
echo "Source release identity verified: $tag"
