#!/usr/bin/env bash
# Run the public builder's offline policy checks. Install the pinned actionlint
# and ShellCheck on PATH before invoking either profile.
set -euo pipefail

usage() {
  echo 'usage: scripts/check-policy.sh [quick|ci] [--yuelink <path>]' >&2
  exit 2
}

profile=ci
case ${1:-} in
  quick|ci) profile=$1; shift ;;
esac
yuelink=
if (( $# )); then
  [[ $# == 2 && $1 == --yuelink && -d $2 && -n $2 ]] || usage
  yuelink=$(cd -- "$2" && pwd)
fi
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "$ROOT"

actionlint_version=1.7.12
installed=$(actionlint -version)
if [[ ${installed%%$'\n'*} != "$actionlint_version" ]]; then
  echo "policy requires actionlint $actionlint_version" >&2
  exit 1
fi
command -v shellcheck >/dev/null

run_script_tests() {
  local f
  local -a unittest_files=() pytest_files=()
  for f in "$@"; do
    [[ -f $f ]] || continue
    if grep -Eq '^[[:space:]]*(import|from)[[:space:]]+pytest\b' "$f"; then
      pytest_files+=("$f")
    else
      unittest_files+=("$f")
    fi
  done
  if (( ${#unittest_files[@]} )); then
    PYTHONPATH="scripts${PYTHONPATH:+:$PYTHONPATH}" python3 -m unittest "${unittest_files[@]}" -v
  fi
  if (( ${#pytest_files[@]} )); then
    local -a pytest_runner=()
    if python3 -c 'import pytest' >/dev/null 2>&1; then
      pytest_runner=(python3 -m pytest)
    elif command -v pytest >/dev/null 2>&1; then
      pytest_runner=("$(command -v pytest)")
    else
      local candidate
      for candidate in "${HOME:-}/.venvs/yueto/bin/python" "/Users/j/.venvs/yueto/bin/python"; do
        [[ -n ${YUELINK_POLICY_NO_FALLBACK_VENV:-} ]] && break
        if [[ -n $candidate && -x $candidate ]] && "$candidate" -c 'import pytest' >/dev/null 2>&1; then
          pytest_runner=("$candidate" -m pytest)
          break
        fi
      done
    fi
    if (( ${#pytest_runner[@]} == 0 )); then
      echo "policy requires pytest to run: ${pytest_files[*]}" >&2
      exit 1
    fi
    PYTHONPATH="scripts${PYTHONPATH:+:$PYTHONPATH}" "${pytest_runner[@]}" -q -p no:cacheprovider "${pytest_files[@]}"
  fi
}

resolve_yuelink_repo() {
  local sibling
  sibling="$(cd -- "$ROOT/.." && pwd)/yuelink"
  if [[ -n ${YUELINK_CHECKOUT:-} ]]; then
    printf '%s\n' "$YUELINK_CHECKOUT"
  elif [[ -d $sibling ]]; then
    printf '%s\n' "$sibling"
  else
    printf '%s\n' "${YUETO_ROOT:-$HOME/Projects/yueto}/yuelink"
  fi
}

run_quick_git() {
  local base_ref='' mb='' f base hit count need_all_workflows=0 need_flag_check=0
  local -a changed_files=() changed_sh=() changed_wf=()
  local -a selected_tests=() selected_script_tests=() hits=()

  if git rev-parse --verify -q origin/master >/dev/null 2>&1; then
    base_ref=origin/master
  elif git rev-parse --verify -q master >/dev/null 2>&1; then
    base_ref=master
  fi
  while IFS= read -r f; do
    [[ -n $f && -f $f ]] && changed_files+=("$f")
  done < <(
    {
      if [[ -n $base_ref ]]; then
        mb=$(git merge-base "$base_ref" HEAD 2>/dev/null || true)
        [[ -z $mb ]] || git diff --name-only "$mb" HEAD --
      fi
      git diff --name-only HEAD -- 2>/dev/null || true
      git ls-files --others --exclude-standard
    } | sort -u
  )

  add_unique_test() {
    local candidate=$1 existing
    [[ -f $candidate ]] || return 0
    case $candidate in
      tests/test_*.py)
        for existing in ${selected_tests[@]+"${selected_tests[@]}"}; do
          [[ $existing == "$candidate" ]] && return 0
        done
        selected_tests+=("$candidate")
        ;;
      scripts/test_*.py|scripts/test-*.py)
        for existing in ${selected_script_tests[@]+"${selected_script_tests[@]}"}; do
          [[ $existing == "$candidate" ]] && return 0
        done
        selected_script_tests+=("$candidate")
        ;;
    esac
  }

  if (( ${#changed_files[@]} )); then
    for f in "${changed_files[@]}"; do
      case $f in
        *.sh) changed_sh+=("$f") ;;
      esac
      case $f in
        scripts/*|policy/literal-classes.json)
          add_unique_test tests/test_literal_classes_20261125.py
          ;;
      esac
      case $f in
        .github/workflows/*.yml) changed_wf+=("$f"); need_flag_check=1 ;;
        sync-build.sh|.github/actions/*) need_all_workflows=1 ;;
        policy/flags.json|scripts/check_flag_manifest.py) need_flag_check=1 ;;
      esac
      case $f in
        tests/test_*.py|scripts/test_*.py|scripts/test-*.py)
          add_unique_test "$f"
          continue
          ;;
      esac
      base=$(basename -- "$f")
      [[ ${#base} -ge 4 ]] || continue
      hits=()
      while IFS= read -r hit; do
        [[ -n $hit ]] || continue
        grep -Eq -- '--quick-generate-key|FAKE_ACTIONLINT|test_shell_scripts_have_no_shellcheck_warnings' "$hit" && continue
        hits+=("$hit")
      done < <(grep -rlF -- "$base" tests scripts 2>/dev/null | grep -E '^(tests/test_[^/]+|scripts/test[-_][^/]+)\.py$' || true)
      count=${#hits[@]}
      if (( count > 0 && count <= 12 )); then
        for hit in "${hits[@]}"; do
          add_unique_test "$hit"
        done
      fi
    done
  fi

  local -a pids=()
  local pid rc=0
  if (( ${#changed_sh[@]} )); then
    for f in "${changed_sh[@]}"; do
      bash -n "$f"
    done
    shellcheck --severity=warning "${changed_sh[@]}" &
    pids+=("$!")
  fi
  if (( need_all_workflows )); then
    actionlint .github/workflows/*.yml &
    pids+=("$!")
  elif (( ${#changed_wf[@]} )); then
    actionlint "${changed_wf[@]}" &
    pids+=("$!")
  fi
  if (( need_flag_check )) && [[ -f scripts/check_flag_manifest.py && -f policy/flags.json ]]; then
    python3 scripts/check_flag_manifest.py &
    pids+=("$!")
  fi
  if (( ${#selected_tests[@]} )); then
    python3 -m unittest "${selected_tests[@]}" -v &
    pids+=("$!")
  fi
  if (( ${#selected_script_tests[@]} )); then
    run_script_tests "${selected_script_tests[@]}" &
    pids+=("$!")
  fi
  for pid in ${pids[@]+"${pids[@]}"}; do
    wait "$pid" || rc=$?
  done
  return "$rc"
}

if [[ $profile == quick ]] && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  run_quick_git
  exit 0
fi

python3 -m unittest discover -s tests -p 'test_*.py' -v
if [[ $profile == ci ]]; then
  shopt -s nullglob
  ci_script_tests=(scripts/test_*.py scripts/test-*.py)
  shopt -u nullglob
  if (( ${#ci_script_tests[@]} )); then
    run_script_tests "${ci_script_tests[@]}"
  fi
  if [[ -f scripts/check_flag_manifest.py && -f policy/flags.json ]]; then
    python3 scripts/check_flag_manifest.py
  fi
  if [[ -z $yuelink && ${GITHUB_ACTIONS:-} != true ]]; then
    yuelink_repo=$(resolve_yuelink_repo)
    yuelink=$(mktemp -d /tmp/yuelink-policy.XXXXXXXX)
    trap 'find "$yuelink" -type d -exec chmod u+w {} + && rm -rf -- "$yuelink"' EXIT
    git -C "$yuelink_repo" -c tar.umask=0222 archive origin/master |
      tar -xpf - -C "$yuelink"
    chmod a-w "$yuelink"
  fi
  # The public runner has no private source checkout. sync-build's documented
  # zero-source form validates the same canonical public build.yml.
  ./sync-build.sh --check ${yuelink:+"$yuelink"}
  python3 scripts/check_bot_handle.py
fi
actionlint .github/workflows/*.yml
if [[ $profile == ci ]]; then
  shellcheck --severity=warning ./*.sh scripts/*.sh
fi
