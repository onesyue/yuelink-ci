# Flutter package coverage ratchet

The offline comparison groups unique executable lines by `lib` for top-level
files, `lib/<area>` or `packages/<name>` for workspace package libraries.
The default Markdown table and sorted `--json` report use the same verdict.
Each existing package must stay within `--max-drop-pp` (default 0) before
rounding. New packages have no delta. Missing packages fail. The optional
aggregate `--min-line-percent` still applies independently.

## Verification

The fixtures raise overall coverage from 5/7 to 6/8 but drop `lib/core` from
100% to 75%. The example below exits 1. An allowance of 25 points passes.
The 9 offline cases passed locally under pytest and unittest and on Ubuntu
24.04 without networking. The existing Linux selection passed 128 tests.
Local policy checks passed 51 tests. All listed linters and ratchets passed.
Independent review caught a tiny negative delta displayed as zero. A
regression test now checks the sign. Only the main lane edited files.

```sh
export TZ=UTC PYTHONDONTWRITEBYTECODE=1 TMPDIR="$PWD/.lane-work"
python3 scripts/run-flutter-coverage.py --baseline-lcov tests/fixtures/flutter-coverage-baseline.info --lcov tests/fixtures/flutter-coverage-current.info
python3 -m pytest -q -p no:cacheprovider --tb=short tests/test_flutter_coverage_ratchet.py
python3 -m unittest discover -s tests -p 'test_flutter_coverage_ratchet.py'
python3 -m pytest -q -p no:cacheprovider --tb=short tests/test_policy_discovery_contract.py tests/test_literal_classes_20261125.py tests/test_antifreeze_lint.py tests/test_brand_literals.py scripts/test_check_flag_manifest.py
docker run --pull=never --rm --network none -v "$PWD:/repo:ro" -w /repo -e PYTHONDONTWRITEBYTECODE=1 -e TZ=UTC ylci-diag:ubuntu2404-openssl python3 -m pytest -q -p no:cacheprovider --tb=short scripts/flutter_coverage tests/test_flutter_coverage_runner.py tests/test_coverage_shard.py tests/test_coverage_tools.py tests/test_contract_baseline.py
docker run --pull=never --rm --network none -v "$PWD:/repo:ro" -w /repo -e PYTHONDONTWRITEBYTECODE=1 -e TZ=UTC ylci-diag:ubuntu2404-openssl python3 -m pytest -q -p no:cacheprovider --tb=short tests/test_flutter_coverage_ratchet.py
ruff check --no-cache scripts/flutter_coverage/runner.py tests/test_flutter_coverage_ratchet.py
ruff format --no-cache --check tests/test_flutter_coverage_ratchet.py
for span in 376-390 465-534 712-731 756-772 778-789; do
  ruff format --no-cache --check --line-length 120 --range="$span" scripts/flutter_coverage/runner.py
done
./sync-build.sh --check
python3 scripts/antifreeze_lint.py --json
python3 scripts/check_bot_handle.py
python3 scripts/check_flag_manifest.py
actionlint .github/workflows/*.yml
shellcheck --severity=warning ./*.sh scripts/*.sh
GITLEAKS_BIN="$(command -v gitleaks)" python3 scripts/gitleaks_scan.py --json
```

## Delivery

The marker names the signed implementation based on `659d732`. The second
signed commit adds this report. The pre-existing untracked `BRIEF.md` stays
local.

```sh
git add -- scripts/flutter_coverage/runner.py tests/test_flutter_coverage_ratchet.py tests/fixtures/flutter-coverage-{baseline,current}.info
git diff --cached --check
git commit -S -m "Ratchet per-package Flutter line coverage against offline LCOV"
git verify-commit HEAD
git add -- REPORT.md
git diff --cached --check
GITLEAKS_BIN="$(command -v gitleaks)" python3 scripts/gitleaks_scan.py --json
git commit -S -m "Record Flutter package ratchet checks and signed implementation"
git verify-commit HEAD
git push --no-follow-tags --set-upstream origin HEAD:refs/heads/lane/codex-ylci-w10-flutter-cov-ratchet
git ls-remote --heads origin refs/heads/lane/codex-ylci-w10-flutter-cov-ratchet
git status --short --branch
```

LANE-DONE abccc2263f5f6d7a05c1c5cd6a4e7dcc670c2cfb
