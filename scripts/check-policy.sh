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
  local base_ref='' mb='' f base stem hit count need_all_workflows=0 need_flag_check=0 need_wf_security=0
  local -a changed_files=() changed_sh=() changed_wf=()
  local -a selected_tests=() hits=()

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
    if [[ $candidate == tests/test_*.py && ${candidate#tests/} == "${candidate##*/}" ]]; then
      [[ -f $candidate ]] || return 0
    elif [[ $candidate == tests.test_*.* ]]; then
      :
    else
      return 0
    fi
    for existing in ${selected_tests[@]+"${selected_tests[@]}"}; do
      [[ $existing == "$candidate" ]] && return 0
    done
    selected_tests+=("$candidate")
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
        .github/workflows/*.yml) changed_wf+=("$f"); need_flag_check=1; need_wf_security=1 ;;
        sync-build.sh|.github/actions/*) need_all_workflows=1; need_wf_security=1 ;;
        policy/flags.json|scripts/check_flag_manifest.py) need_flag_check=1 ;;
        scripts/check_workflow_security.py) need_wf_security=1 ;;
      esac
      if [[ $f == tests/test_*.py && ${f#tests/} == "${f##*/}" ]]; then
        add_unique_test "$f"
        continue
      fi
      base=$(basename -- "$f")
      [[ ${#base} -ge 4 ]] || continue
      case $f in
        scripts/*.py)
          stem=${base%.py}
          stem=${stem//-/_}
          add_unique_test "tests/test_${stem}.py"
          ;;
      esac
      case $f in
        scripts/release_drift.py|scripts/release-drift.sh)
          # The behavioral tests share a file with OpenPGP generation, which
          # quick mode skips wholesale. Select only the drift classes.
          add_unique_test tests.test_version_release_gates.DriftTests
          add_unique_test tests.test_version_release_gates.SourceServiceIntegrationTests
          ;;
      esac
      hits=()
      while IFS= read -r hit; do
        [[ -n $hit ]] || continue
        grep -Eq -- '--quick-generate-key|FAKE_ACTIONLINT|test_shell_scripts_have_no_shellcheck_warnings' "$hit" && continue
        hits+=("$hit")
      done < <(grep -rlF -- "$base" tests 2>/dev/null | grep -E '^tests/test_[^/]+\.py$' || true)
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
  if (( need_wf_security )) && [[ -f scripts/check_workflow_security.py ]]; then
    python3 scripts/check_workflow_security.py &
    pids+=("$!")
  fi
  if (( ${#selected_tests[@]} )); then
    python3 -m unittest "${selected_tests[@]}" -v &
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

if [[ -f scripts/run-policy-tests.py ]]; then
  python3 scripts/run-policy-tests.py
else
  python3 -m unittest discover -s tests -p 'test_*.py' -v
fi
if [[ $profile == ci ]]; then
  escaped_script_tests=()
  if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    while IFS= read -r tracked_py; do
      [[ $tracked_py == *.py && -f $tracked_py ]] || continue
      case $tracked_py in
        scripts/run-policy-tests.py|scripts/test-reconcile-yuelink-pin.py|tests/fixtures/*)
          continue
          ;;
      esac
      if [[ $tracked_py == tests/test_*.py && ${tracked_py#tests/} == "${tracked_py##*/}" ]]; then
        continue
      fi
      base_py=${tracked_py##*/}
      case $base_py in
        test_*.py|test-*.py|*_test.py|*-test.py)
          escaped_script_tests+=("$tracked_py")
          ;;
        *test*.py)
          if grep -Eq '^[[:space:]]*(async[[:space:]]+)?def[[:space:]]+test_|TestCase' "$tracked_py"; then
            escaped_script_tests+=("$tracked_py")
          fi
          ;;
      esac
    done < <(git ls-files)
    if (( ${#escaped_script_tests[@]} )); then
      echo "policy error: tracked Python test files escaped execution: ${escaped_script_tests[*]}" >&2
      exit 1
    fi
  fi
  if [[ -f scripts/check_flag_manifest.py && -f policy/flags.json ]]; then
    python3 scripts/check_flag_manifest.py
  fi
  if [[ -f scripts/check_workflow_security.py ]]; then
    python3 scripts/check_workflow_security.py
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
