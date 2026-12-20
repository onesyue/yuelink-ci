# Release guard audit

Based on `ad8e86473f22`. Stable tag checks now reject zero-padded components and
ambiguous source bindings. The signed source tag must name the requested release
and target the attested commit directly. The builder checks that commit for one
matching CHANGELOG heading outside fenced code and HTML comments.

Drift now fails immediately when shipped source changes without a version bump.
The ledger rejects ambiguous versions and compares decimal components without
machine integer overflow. The existing next-patch rule, abandoned-tag exceptions
and pinned upstream version-gate fixture are unchanged.

## Verification

At `0df9582`, full pytest passed 1,112 tests and 1,687 subtests. Local Policy CI completed
942 tests, including the ratchets, and passed the public build check, bot
check, actionlint 1.7.12 and ShellCheck 0.11.0. Both runs skipped the same
nine tests (three require private source, six require PowerShell). The eight
flag tests, flag check, Ruff, Gitleaks 8.30.1 and whitespace check passed.

An earlier run found the downloaded manifest in the working tree during
the URL scan. Both full runs passed after removing that temporary file.
The public CI profile checks the builder without a private source checkout.
On macOS the sandbox hides the optional sibling checkout from test discovery.

```bash
scope="(version 1)(allow default)(deny file-read* (with errno 2) (subpath \"$HOME/Projects/yueto/yuelink\"))"
python3 -m unittest discover -s scripts -p 'test_check_flag_manifest.py' -v
python3 scripts/check_flag_manifest.py
sandbox-exec -p "$scope" python3 -m pytest -q -rs
GITHUB_ACTIONS=true sandbox-exec -p "$scope" scripts/check-policy.sh ci
ruff check --no-cache scripts/check-release-changelog.py
ruff format --check --no-cache scripts/check-release-changelog.py
GITLEAKS_BIN="$(command -v gitleaks)" python3 scripts/gitleaks_scan.py
git diff --cached --check
```

The first hosted run flagged ShellCheck SC2015 after the test suite passed.
The follow-up uses an explicit `if` in the source identity step. All 47 focused
tests and 460 subtests passed, along with eight version cases, ShellCheck at
info severity on the extracted step, and the following workflow checks.

```bash
actionlint -shellcheck "$(command -v shellcheck)" .github/workflows/*.yml
shellcheck --severity=warning ./*.sh scripts/*.sh
./sync-build.sh --check
python3 scripts/check_bot_handle.py
sandbox-exec -p "$scope" python3 -m pytest -q tests/test_source_attestation_contract.py tests/test_source_attestation_dispatch.py tests/test_version_release_gates.py::WiringTests tests/test_policy_lint_contract.py
```

The live signed manifest verified at version `1.3.258` against the repository floor.

```bash
mkdir -p .lane-work
set -euo pipefail
manifest_url="$(python3 scripts/brand_literals.py URL_UPDATE_MANIFEST)"
curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --tlsv1.2 --connect-timeout 5 --max-time 30 --retry 2 --retry-all-errors "$manifest_url" -o .lane-work/update.json
python3 scripts/verify-update-manifest.py .lane-work/update.json
unlink .lane-work/update.json
```
