#!/usr/bin/env bash
# Shared annotated-tag binding validation for release planning and dial baselines.
set -euo pipefail
REF_NAME="${1:?stable release tag required}"
TRIGGER_COMMIT="${2:-}"
REPOSITORY=onesyue/yuelink-ci
stable_tag="$(python3 "$(dirname "$0")/constants.py" STABLE_TAG_PATTERN)"
[[ "$REF_NAME" =~ ^$stable_tag$ ]] || exit 2
if [ -n "$TRIGGER_COMMIT" ] && [[ ! "$TRIGGER_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  exit 2
fi
ref_json="$(GH_PROMPT_DISABLED=1 gh api "repos/$REPOSITORY/git/ref/tags/$REF_NAME")"
# Validate the JSON string before command substitution can strip newlines.
if ! tag_object_sha="$(jq -ers --arg tag "$REF_NAME" '
    select(length == 1) | .[0] |
    select((has("ref") | not) or .ref == ("refs/tags/" + $tag)) |
    .object | select(.type == "tag") |
    .sha | strings | select(test("\\A[0-9a-f]{40}\\z"))
  ' <<<"$ref_json")"; then
  echo "::error::public release ref must be an annotated tag"
  exit 1
fi
if [ -z "$TRIGGER_COMMIT" ]; then
  initial_tag_json="$(GH_PROMPT_DISABLED=1 gh api "repos/$REPOSITORY/git/tags/$tag_object_sha")"
  TRIGGER_COMMIT="$(jq -ers '
    select(length == 1) | .[0].object | select(.type == "commit") |
    .sha | strings | select(test("\\A[0-9a-f]{40}\\z"))
  ' <<<"$initial_tag_json")" || exit 1
fi
tag_json=''
_ci_constants="scripts/constants.py"
_ci_source="${BASH_SOURCE:-}"
if [ -n "$_ci_source" ] && [ -f "$_ci_source" ] && [ -f "$(dirname "$_ci_source")/constants.py" ]; then
  _ci_constants="$(cd "$(dirname "$_ci_source")" && pwd)/constants.py"
fi
PUBLIC_TAG_VERIFY_ATTEMPTS="$(python3 "$_ci_constants" PUBLIC_TAG_VERIFY_ATTEMPTS)"
PUBLIC_TAG_VERIFY_INTERVAL_SECONDS="$(python3 "$_ci_constants" PUBLIC_TAG_VERIFY_INTERVAL_SECONDS)"
for ((attempt = 1; attempt <= PUBLIC_TAG_VERIFY_ATTEMPTS; attempt++)); do
  tag_json="$(GH_PROMPT_DISABLED=1 gh api "repos/$REPOSITORY/git/tags/$tag_object_sha")"
  if jq -es --arg tag "$REF_NAME" --arg builder "$TRIGGER_COMMIT" '
      length == 1 and (.[0] |
        .tag == $tag and .object.type == "commit" and
        .object.sha == $builder and .verification.verified == true and
        .verification.reason == "valid")
    ' <<<"$tag_json" >/dev/null; then
    break
  fi
  # Only an explicit pending verification may consume the wait budget.
  jq -es --arg tag "$REF_NAME" --arg builder "$TRIGGER_COMMIT" '
    length == 1 and (.[0] |
      .tag == $tag and .object.type == "commit" and
      .object.sha == $builder and .verification.verified == false and
      (.verification.reason == "gpgverify_unavailable" or .verification.reason == "gpgverify_error"))
  ' <<<"$tag_json" >/dev/null || {
    echo "::error::public tag content or signature rejected"
    exit 1
  }
  [ "$attempt" -eq "$PUBLIC_TAG_VERIFY_ATTEMPTS" ] || sleep "$PUBLIC_TAG_VERIFY_INTERVAL_SECONDS"
done
jq -es --arg tag "$REF_NAME" --arg builder "$TRIGGER_COMMIT" '
  length == 1 and (.[0] |
    .tag == $tag and .object.type == "commit" and
    .object.sha == $builder and .verification.verified == true and
    .verification.reason == "valid")
' <<<"$tag_json" >/dev/null || {
  echo "::error::public tag is not exact builder + verified/valid"
  exit 1
}
# Count every occurrence of each key, including malformed or empty values.
tag_message="$(jq -ces 'select(length == 1) | .[0].message | strings | split("\n")' <<<"$tag_json")"
jq -e --arg tag "$REF_NAME" --arg tag_object "$tag_object_sha" --arg builder "$TRIGGER_COMMIT" '
  def field($key; $pattern):
    map(select(startswith($key)) | ltrimstr($key)) |
    select(length == 1) | .[0] | select(test($pattern));
  {
    tag: $tag, tag_object: $tag_object, builder: $builder,
    source: field("ATTESTED_SOURCE_COMMIT="; "\\A[0-9a-f]{40}\\z"),
    attestation_run: field("SOURCE_ATTESTATION_RUN_ID="; "\\A[1-9][0-9]*\\z")
  }
' <<<"$tag_message" || {
  echo "::error::public signed tag lacks one closed source binding"
  exit 1
}
