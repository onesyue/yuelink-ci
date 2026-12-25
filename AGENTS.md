# yuelink-ci Agent Guidelines

`onesyue/yuelink-ci` is the public GitHub Actions builder and release controller for the private `onesyue/yuelink` client repository. This repository contains zero application source code; workflows check out attested `onesyue/yuelink` commits via `SRC_DEPLOY_KEY` and publish signed, immutable release artifacts and `update.json` manifests to the `yuelink-dist` R2 bucket (`yuetong.app`).

## Policy & Workflow Self-Check Commands

Run both checks before committing workflow, script, or policy changes:

- **Canonical public build workflow self-check**:
  ```sh
  bash sync-build.sh --check
  # Or against a specific YueLink checkout:
  bash sync-build.sh --check ../yuelink
  ```
  `sync-build.sh` is read-only (`--check` only); edit workflows directly under `.github/workflows/` (`build.yml`, `plan.yml`, `validate.yml`, `build-matrix.yml`, `publish.yml`, `dial-gate.yml`).
- **Offline policy gate** (runs all `tests/test_*.py` modules and tracked `scripts/**/test_*.py` / `scripts/**/test-*.py` suites with anti-escape verification, `scripts/check_flag_manifest.py`, `sync-build.sh --check`, `scripts/check_bot_handle.py`, pinned `actionlint 1.7.12`, and `shellcheck`):
  ```sh
  bash scripts/check-policy.sh quick
  bash scripts/check-policy.sh ci
  ```

Keep literal-class budgets in `policy/literal-classes.json` within their one-way `<=` ceilings, pin all external GitHub Actions by full 40-hex commit SHA, and guard `pull_request` jobs that require `SRC_DEPLOY_KEY` with `github.event.pull_request.head.repo.full_name == github.repository`.

## `release.sh` Attestation, Tagging & Replay-Floor Ordering

Never push a public release tag before source attestation and pre-tag dry-run verification succeed on the exact clean, GPG-signed `yuelink-ci` `origin/master` commit:

1. **Compute next patch tag & finalize signed commits** in `onesyue/yuelink` and `onesyue/yuelink-ci` (`python3 scripts/release_candidate.py next-tag`).
2. **Source attestation** (binds exact 40-hex `SOURCE_SHA` to exact signed `BUILDER_COMMIT` on `master`):
   ```sh
   ./release.sh --attest "$SOURCE_SHA"
   ```
3. **Pre-tag dry-run receipt** on the same `master` commit and `SOURCE_SHA`:
   ```sh
   gh workflow run release-dry-run.yml --ref master -f "source_sha=$SOURCE_SHA"
   ```
4. **Private signed annotated tag first, then public `./release.sh vX.Y.Z`**:
   - Push the GPG-signed annotated tag `vX.Y.Z` in private `onesyue/yuelink`.
   - Run `./release.sh vX.Y.Z` from clean `yuelink-ci/master` (with `YUETO_ROOT` and `YUELINK_CHECKOUT` set). `release.sh` verifies required repository secrets, authenticates the private signed annotated tag and exact `Source attestation` proof artifact, pushes the matching signed annotated public tag idempotently (never deleting or overwriting an immutable tag), and waits for go-live to record the signed `yueto` release ledger (`scripts/record-ledger-after-golive.sh`).
5. **Post-go-live replay-floor advancement & ledger reconciliation**:
   - After `Sign root manifest and promote (in-pipeline)` promotes live `update.json`, advance the anti-replay floor via `python3 scripts/advance-replay-floor.py <live-update.json>` (updating `tests/fixtures/update-manifest-v1.json` and archiving the prior root — never hand-edit the fixture) and land via `yt-push`.
   - Verify `yueto` signed ledger convergence (`scripts/reconcile-yuelink-pin.py` / `release-state.py --component yuelink` reports `OK`).
