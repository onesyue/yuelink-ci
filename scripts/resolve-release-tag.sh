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
ref_json="$(gh api "repos/$REPOSITORY/git/ref/tags/$REF_NAME")"
tag_object_sha="$(jq -er '.object.sha' <<<"$ref_json")"
if ! { [ "$(jq -er '.object.type' <<<"$ref_json")" = tag ] &&
       [[ "$tag_object_sha" =~ ^[0-9a-f]{40}$ ]]; }; then
  echo "::error::public release ref must be an annotated tag"
  exit 1
fi
if [ -z "$TRIGGER_COMMIT" ]; then
  TRIGGER_COMMIT="$(gh api "repos/$REPOSITORY/git/tags/$tag_object_sha" --jq '.object.sha')"
  [[ "$TRIGGER_COMMIT" =~ ^[0-9a-f]{40}$ ]] || exit 1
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
  tag_json="$(gh api "repos/$REPOSITORY/git/tags/$tag_object_sha")"
  if jq -e --arg tag "$REF_NAME" --arg builder "$TRIGGER_COMMIT" '
      .tag == $tag and .object.type == "commit" and
      .object.sha == $builder and .verification.verified == true and
      .verification.reason == "valid"
    ' <<<"$tag_json" >/dev/null; then
    break
  fi
  # Only an explicit pending verification may consume the wait budget.
  jq -e --arg tag "$REF_NAME" --arg builder "$TRIGGER_COMMIT" '
    .tag == $tag and .object.type == "commit" and
    .object.sha == $builder and .verification.verified == false and
    (.verification.reason == "gpgverify_unavailable" or .verification.reason == "gpgverify_error")
  ' <<<"$tag_json" >/dev/null || {
    echo "::error::public tag content or signature rejected"
    exit 1
  }
  [ "$attempt" -eq "$PUBLIC_TAG_VERIFY_ATTEMPTS" ] || sleep "$PUBLIC_TAG_VERIFY_INTERVAL_SECONDS"
done
jq -e --arg tag "$REF_NAME" --arg builder "$TRIGGER_COMMIT" '
  .tag == $tag and .object.type == "commit" and
  .object.sha == $builder and .verification.verified == true and
  .verification.reason == "valid"
' <<<"$tag_json" >/dev/null || {
  echo "::error::public tag is not exact builder + verified/valid"
  exit 1
}
tag_message="$(jq -er '.message | strings' <<<"$tag_json")"
if ! { [ "$(grep -c '^ATTESTED_SOURCE_COMMIT=' <<<"$tag_message")" -eq 1 ] &&
       [ "$(grep -c '^SOURCE_ATTESTATION_RUN_ID=' <<<"$tag_message")" -eq 1 ] &&
       grep -Eq '^ATTESTED_SOURCE_COMMIT=[0-9a-f]{40}$' <<<"$tag_message" &&
       grep -Eq '^SOURCE_ATTESTATION_RUN_ID=[1-9][0-9]*$' <<<"$tag_message"; }; then
  echo "::error::public signed tag lacks one closed source binding"
  exit 1
fi
source_commit="$(sed -nE 's/^ATTESTED_SOURCE_COMMIT=([0-9a-f]{40})$/\1/p' <<<"$tag_message")"
attestation_run_id="$(sed -nE 's/^SOURCE_ATTESTATION_RUN_ID=([1-9][0-9]*)$/\1/p' <<<"$tag_message")"
jq -n --arg tag "$REF_NAME" --arg tag_object "$tag_object_sha" \
  --arg builder "$TRIGGER_COMMIT" --arg source "$source_commit" \
  --arg attestation_run "$attestation_run_id" \
  '{tag:$tag, tag_object:$tag_object, builder:$builder, source:$source, attestation_run:$attestation_run}'
