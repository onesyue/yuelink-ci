#!/usr/bin/env bash
set -euo pipefail

# With --json, keep cmp diagnostics on stderr and reserve stdout for the summary.
if [[ $# == 2 && $2 == --json ]]; then
  set -- --json "$1"
fi
if [[ ${1-} == --json ]]; then
  shift
  stage=usage
  summary() {
    local code=$? ok=false
    if (( code == 0 )); then ok=true; fi
    printf '{"check":"antifreeze-copy","stage":"%s","ok":%s,"exit_code":%d}\n' \
      "$stage" "$ok" "$code" >&3
  }
  exec 3>&1 >&2
  trap summary EXIT
fi

if [ "$#" -ne 1 ]; then
  echo "usage: bash scripts/check-antifreeze-copy.sh <pinned-yuelink-checkout>" >&2
  exit 2
fi

stage=compare
script_dir="$(dirname -- "${BASH_SOURCE[0]}")"
script_dir="$(CDPATH='' cd -- "$script_dir" && pwd)"
cmp -- "$script_dir/antifreeze_lint.py" "${1%/}/scripts/antifreeze_lint.py"
