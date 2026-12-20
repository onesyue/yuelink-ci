# Release manifest diff

The offline checker compares a baseline and a proposed updater root. It uses
the verifier's nine platform targets and stable version parser. It rejects
non-increasing versions, incorrect artifact URLs, missing or invalid SHA-256
digests and removal of an existing aggregate digest. JSON reports reviewed
platform names and issue codes. Payload changes are based on digest values.
See [the usage guide](docs/version-gates.md#offline-release-manifest-diff).
Signature verification and artifact downloads remain separate release checks.

## Verification

The lane started at `ad8e864`. Acceptance required a correct fixture diff,
rejection of malformed inputs and regressions, deterministic redacted
output, passing author gates and a signed delivery on the lane branch.
The main lane owned all edits. The gates and review lanes were read-only.
Independent review found no blocking issues.

The local selection passed 53 tests. All 10 checker tests passed under
unittest and in the offline Ubuntu 24.04 container. Ruff, discovery, the
literal and anti-freeze ratchets, flag and bot checks, Gitleaks and whitespace
checks passed. The fixture comparison from 1.3.256 to 1.3.258 reported nine
changed digests, no added or removed platforms and zero issues.

```sh
export PYTHONDONTWRITEBYTECODE=1 TMPDIR="$PWD"
python3 -m pytest -q -p no:cacheprovider tests/test_release_manifest_diff.py tests/test_policy_discovery_contract.py tests/test_literal_classes_20261125.py tests/test_brand_literals.py tests/test_antifreeze_lint.py --tb=short
python3 -m unittest discover -s tests -p 'test_release_manifest_diff.py' -v
docker run --rm --network none -v "$PWD:/repo:ro" -w /repo -e PYTHONDONTWRITEBYTECODE=1 -e TZ=UTC ylci-diag:ubuntu2404-openssl python3 -m pytest -q -p no:cacheprovider tests/test_release_manifest_diff.py --tb=short
ruff check --no-cache scripts/release_manifest_diff.py tests/test_release_manifest_diff.py
ruff format --no-cache --check scripts/release_manifest_diff.py tests/test_release_manifest_diff.py
python3 scripts/antifreeze_lint.py --json
python3 scripts/check_flag_manifest.py
python3 scripts/check_bot_handle.py
GITLEAKS_BIN="$(command -v gitleaks)" python3 scripts/gitleaks_scan.py --json
python3 scripts/release_manifest_diff.py tests/fixtures/update-manifest-v1.3.256.json tests/fixtures/update-manifest-v1.json --json
git diff --cached --check
```

## Delivery

The marker identifies the verified implementation. A second signed commit
records this report.

```sh
git commit -S -m "Check stable release manifest regressions and report platform payload diffs"
git verify-commit HEAD
git add -- REPORT.md
git diff --cached --check
git commit -S -m "Record release manifest diff verification and signed implementation"
git verify-commit HEAD
git push --set-upstream origin HEAD:refs/heads/lane/codex-ylci-w9-release-manifest-diff
git ls-remote --heads origin refs/heads/lane/codex-ylci-w9-release-manifest-diff
git status --short --branch
```

LANE-DONE c3a480d90a5eb80f143db09b8e256783a1bc4f72
