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
  local base_ref='' mb='' f base need_all_workflows=0 need_flag_check=0 need_wf_security=0
  local file_added=0 raw_stem='' stem=''
  local -a changed_files=() changed_sh=() changed_wf=()
  local -a selected_tests=()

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
    local candidate=$1 existing rest module path
    local -a kept=()
    if [[ $candidate == tests/test_*.py && ${candidate#tests/} == "${candidate##*/}" ]]; then
      [[ -f $candidate ]] || return 0
      module=${candidate#tests/}
      module=${module%.py}
      for existing in ${selected_tests[@]+"${selected_tests[@]}"}; do
        [[ $existing == "tests.${module}."* ]] && continue
        kept+=("$existing")
      done
      selected_tests=()
      for existing in ${kept[@]+"${kept[@]}"}; do
        selected_tests+=("$existing")
      done
    elif [[ $candidate == tests.test_*.* ]]; then
      rest=${candidate#tests.}
      [[ $rest == *.* && ${rest#*.} != *.* ]] || return 0
      [[ ${rest#*.} =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 0
      module=${rest%%.*}
      path="tests/${module}.py"
      [[ -f $path ]] || return 0
    else
      return 0
    fi
    for existing in ${selected_tests[@]+"${selected_tests[@]}"}; do
      [[ $existing == "$candidate" ]] && return 0
    done
    selected_tests+=("$candidate")
  }

  note_added() {
    local before=${#selected_tests[@]}
    add_unique_test "$1"
    if (( ${#selected_tests[@]} > before )); then
      file_added=1
    fi
  }

  # Imports name modules without ".py". Key fixtures share a file with the
  # cases that exercise a script, so an excluded file contributes only the
  # classes whose body names this basename.
  select_mentions() {
    local needle=$1 hit existing
    local -a normal=() incidental=()
    local classes='' cls='' module='' hit_selected=0
    [[ ${#needle} -ge 4 ]] || return 0
    while IFS= read -r hit; do
      [[ -n $hit ]] || continue
      if grep -Eq -- '--quick-generate-key|FAKE_ACTIONLINT|test_shell_scripts_have_no_shellcheck_warnings' "$hit"; then
        incidental+=("$hit")
      else
        normal+=("$hit")
      fi
    done < <(grep -rlF -- "$needle" tests 2>/dev/null | grep -E '^tests/test_[^/]+\.py$' || true)
    if (( ${#normal[@]} > 0 && ${#normal[@]} <= 12 )); then
      for hit in "${normal[@]}"; do
        note_added "$hit"
      done
    fi
    if (( ${#incidental[@]} == 0 )); then
      return 0
    fi
    for hit in "${incidental[@]}"; do
      hit_selected=0
      if (( ${#selected_tests[@]} )); then
        for existing in "${selected_tests[@]}"; do
          [[ $existing == "$hit" ]] && hit_selected=1
        done
      fi
      if (( hit_selected )); then
        continue
      fi
      classes=$(python3 - "$hit" "$needle" <<'PY'
import ast
import pathlib
import sys

path, needle = sys.argv[1], sys.argv[2]
try:
    source = pathlib.Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
except (OSError, SyntaxError, UnicodeDecodeError):
    raise SystemExit(0)
lines = source.splitlines()
for node in tree.body:
    if not isinstance(node, ast.ClassDef) or not node.name.isidentifier():
        continue
    end = node.end_lineno or node.lineno
    chunk = "\n".join(lines[node.lineno - 1:end])
    if needle not in chunk:
        continue
    bases = []
    for base in node.bases:
        if isinstance(base, ast.Name):
            bases.append(base.id)
        elif isinstance(base, ast.Attribute):
            bases.append(base.attr)
    has_test = any(
        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_")
        for item in node.body
    )
    if "TestCase" in bases or has_test:
        print(node.name)
PY
) || return 1
      module=${hit#tests/}
      module=${module%.py}
      while IFS= read -r cls; do
        [[ -n $cls ]] || continue
        note_added "tests.${module}.${cls}"
      done <<< "$classes"
    done
  }

  if (( ${#changed_files[@]} )); then
    for f in "${changed_files[@]}"; do
      file_added=0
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
        scripts/*.py|scripts/*.sh|release.sh|sync-build.sh)
          stem=${base%.*}
          stem=${stem//-/_}
          note_added "tests/test_${stem}.py"
          ;;
      esac
      select_mentions "$base" || return 1
      if (( file_added == 0 )); then
        raw_stem=${base%.*}
        if (( ${#raw_stem} >= 8 )) && [[ $raw_stem == *_* || ${#raw_stem} -ge 16 ]]; then
          select_mentions "$raw_stem" || return 1
        fi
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
    # tests/*.py import siblings by bare module name.
    PYTHONPATH="tests${PYTHONPATH:+:$PYTHONPATH}" python3 -m unittest "${selected_tests[@]}" -v &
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
        scripts/run-policy-tests.py|scripts/test-reconcile-yuelink-pin.py)
          # tests/fixtures is not a bypass: a test-named file there must fail this check.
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
