# YueLink version and release drift gates

The source repository owns `scripts/check-version-bump.sh` (including
service-path coverage from `a0c86ccb0310738bd7c26a187dc7dc8d305b55d0`);
absence is an error, never a skipped gate.
No workflow is added to the private repository.

## Pre-delivery validation

Dispatch the existing public Policy CI workflow with the exact signed YueLink commit:

```bash
gh workflow run policy-ci.yml -R onesyue/yuelink-ci -f yuelink_sha=<40-character-sha>
```

The validation job fetches the source history and tags, checks the committed
release metadata, and runs the offline version-gate tests. Source attestation
runs the same gate before the expensive build checks. This blocks unchanged or
lower stable versions, build-only bumps and incomplete release documentation
when shipped source changed since the latest reachable release.

This is an explicit validation entry point for direct signed delivery (GitHub
pull requests are retired across the workspace). The Policy CI result belongs to
yuelink-ci; review, branch-protection enforcement and administrator bypass
policy remain separate controls. No claim is made that this change addresses
database schema/grants or the yueto-ci packaging seal.

## Release admission

`release.sh` fetches the immutable private tag into its temporary source snapshot
via HTTPS and the existing gh authentication. Before creating any public tag it
requires `git -c gpg.minTrustLevel=fully verify-tag`, the attested source SHA,
and an exact stable version match against the pubspec at that tag. The local Git
signing trust configuration must trust the source tag signer at least fully. OpenPGP keys with undefined,
never or marginal trust are rejected even when their signature is valid; SSH
signers must be authorized by `gpg.ssh.allowedSignersFile`. The command-line
minimum overrides weaker local Git configuration. Missing trust, unsigned tags,
version mismatch or fetch failures stop admission with an explicit error.
Existing GitHub signature verification and attestation checks remain in force.

Stable tags use `vX.Y.Z` with ASCII decimal components and no leading zeros.
The signed tag must name the requested release and point directly to the
attested commit. The builder reads both `pubspec.yaml` and `CHANGELOG.md`
from that commit. The changelog must contain exactly one `## vX.Y.Z` heading
for this release. A space or tab can separate the version from a date or
other text. Fenced examples and HTML comments do not count.

## Read-only drift monitor

```bash
bash scripts/release-drift.sh /path/to/yuelink
```

The monitor refreshes origin/master and tags, then prints master SHA, latest
reachable stable tag, pubspec version and the version advertised by
`https://yuetong.app/update.json` (the primary endpoint in
`lib/modules/updater/update_checker.dart`). It exits 1 if the channel differs from
the tag or the pubspec version regresses. Shipped-source changes require a
strictly higher version immediately. With a valid bump, the first untagged
shipped-source change warns for 24 hours on the master first-parent history
and fails afterward. A later docs commit does not reset the clock.
This observes an advertised version, not package/runtime health or
proof of a complete live release. No schedule, tag or release is created.

Missing source history reports `UNKNOWN: unable to read source history`.
An unavailable or malformed channel response reports
`UNKNOWN: unable to read update channel`. Both exit 1.
`--no-fetch` and `--manifest-file <json>` support explicitly offline
checks; their results do not establish current live state. The source checkout
must contain the version gate implementation.

The same command reports every `core/` gitlink from the checked parent history.
It prints the pinned SHA, the submodule's checked `refs/remotes/origin/master`
SHA when that ref is already local, whether the pin is an ancestor, and a
status: `current`, `behind`, `not_ancestor`, `pin_missing`, `history_missing`,
`available_missing`, `unrecorded`, or `unknown`. `behind` means the checked
upstream master has moved past the pin. That is a review signal. It does not
fail this command and does not block a release. A pin or upstream commit that
is absent from the checked local history is reported as missing. An empty core
directory is missing submodule history (`history_missing`); the parent repository
is not read as that history. A missing object between the pin and upstream master
is `unknown`. Neither status fails this command. The monitor does not fetch the
submodule. `--no-fetch` uses whatever parent and submodule history is already present.

Targeted regression command:

```bash
python3 -m unittest discover -s tests -p 'test_version_release_gates.py' -v
python3 -m unittest discover -s tests -p 'test_core_pin_drift.py' -v
```

The offline suite includes real OpenPGP and SSH signatures and a service-only
Git history through both source admission and drift reporting. The source checker
fixture is pinned in `tests/fixtures/source-version-gate/README.md`; set
`SOURCE_VERSION_GATE_REPO=/path/to/yuelink` to test a source checkout directly.
