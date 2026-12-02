# YueLink release preflight

A public tag push or a dispatch on a tag resolves the verified annotation at the triggering builder revision. The annotation binds one private source SHA and one Source attestation run. A tag dispatch must supply that same source SHA. Branch dispatch remains a source preview.

The attestation workflow reads the stable version from the bound source commit's `pubspec.yaml` and signs it as `releaseTag`. The plan uses the existing proof verifier to check the exact run, builder, source, signature and version. The public builder repository has no client pubspec. The plan and coverage validation also check the tools checkout against the expected Git object.

Before tagging, run the Release dry run workflow on builder master with the exact
attested bump SHA. Its plan and validation jobs are shared with the tag pipeline.
The live version comes from the signature-verified updater root. The stable
source shell receives the computed tag and exercises its attested preflight
bootstrap, including the builder constants, release metadata and clean-tree
checks. Only that shell subprocess rehearses the tag ref. The workflow retains
its real branch identity and read-only GitHub token. Desktop packaging also
checks the macOS catalog and PNG sizes, verifies packaging icon inputs against
`brand/brand-assets.manifest.json` and the retired-logo hash denylist, compares
staged icons with `check_brand_parity.py --compare-artifacts`, and executes the
platform icon parity gate.

The receipt is the successful Actions job on the latest matching dry run. Its
name records the computed tag and exact source-attestation run and attempt.
Public tag creation, the tag plan and publication each verify that receipt
and read the signed live version again. For independent inspection of an
existing proof, use `verify-source-attestation.sh proof TAG SOURCE BUILDER RUN`.
Proof import/export and same-source lookup remain available for archive verification.

A two-minute matrix job probes the hosted image labels used for the release. Linux must provide the Android KVM API, Windows and macOS must match the dial host architecture, and selected Apple builds must have the pinned Xcode developer directory and version. All dispatches run the four required dial platforms. An individual platform build still checks its own runner, since GitHub assigns a fresh VM to each job.

The plan writes `READY` and `NOT-READY` lines to the job logs. A failed source or runner check prevents matrix preparation and downstream release work. GitHub queue time is outside the job timeout.

The dial harness validates the source identities, round indices and observation counts. The release verdict compares median latency across successful measured dials for each protocol, excluding warmup. It requires the existing absolute success rate and baseline-relative success count, including per-round success. The release table prints the limits beside the observations. A baseline with zero successful dials supplies no latency limit.
