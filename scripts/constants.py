"""Budgets, floors and non-brand endpoints for YueLink CI scripts.

One name per meaning. Brand hosts stay in ``scripts/brand_literals.py``;
this module does not repeat them and does not read another repository.
Policy floors keep the reviewed minimum. They are not knobs.

``CI_CHECK_ATTEMPTS`` and ``CI_CHECK_INTERVAL_SECONDS`` are the defaults
for the deploy-specific ``CI_CHECK_ATTEMPTS`` and ``CI_CHECK_INTERVAL``
environment overrides. ``WORKERS`` is the default for
``YUELINK_COVERAGE_MAX_WORKERS``. Call sites apply those overrides.
Nothing else here is deploy-specific.
"""

from __future__ import annotations

import sys

# --- Endpoints. Not brand hosts. ---

YUELINK_PRIVATE_REPOSITORY = "https://github.com/onesyue/yuelink.git"
ACTIONS_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
SLSA_PROVENANCE_PREDICATE = "https://slsa.dev/provenance/v1"
CLOUDFLARE_API_ORIGIN = "https://api.cloudflare.com"

# Shared by Python fullmatch, Bash ERE and jq. Callers anchor the whole input.
STABLE_VERSION_PATTERN = r"(0|[1-9][0-9]*)([.](0|[1-9][0-9]*)){2}"
STABLE_TAG_PATTERN = "v" + STABLE_VERSION_PATTERN

# --- Timeouts and intervals, in seconds unless the name says otherwise. ---

ANTIFREEZE_GIT_TIMEOUT_SECONDS = 30
IOS_COMPILER_DISCOVERY_TIMEOUT_SECONDS = 60
IOS_NATIVE_BUILD_TIMEOUT_SECONDS = 2400
IOS_GIT_REV_PARSE_TIMEOUT_SECONDS = 60
IOS_SIMCTL_LIST_TIMEOUT_SECONDS = 120
IOS_OTOOL_PROBE_TIMEOUT_SECONDS = 120
GH_COMMAND_TIMEOUT_SECONDS = 120
CI_CHECK_ATTEMPTS = 30
CI_CHECK_INTERVAL_SECONDS = 20
GH_PROCESS_LIST_TIMEOUT_SECONDS = 2
GH_PROCESS_GROUP_POLL_SECONDS = 0.05
GH_PROCESS_GROUP_SIGNAL_ATTEMPTS = 21
GH_PROCESS_TERM_GRACE_SECONDS = 1
GH_DARWIN_PROCESS_LIST_EXECUTABLE = "/bin/ps"
GH_READ_ATTEMPTS = 3
GH_READ_ATTEMPT_SECONDS = 60
GH_READ_TOTAL_SECONDS = 150
AUTH_STORAGE_COMMAND_TIMEOUT_SECONDS = 1200
ATTESTATION_DOWNLOAD_TIMEOUT_SECONDS = 150
CHANNEL_FETCH_TIMEOUT_SECONDS = 30
COVERAGE_WORKER_TIMEOUT_SECONDS = 350
COVERAGE_VM_STAT_TIMEOUT_SECONDS = 5
COVERAGE_GITLINK_TIMEOUT_SECONDS = 120
COVERAGE_GIT_TIMEOUT_SECONDS = 120
COVERAGE_MERGE_TIMEOUT_SECONDS = 300
COVERAGE_FLUTTER_VERSION_TIMEOUT_SECONDS = 30
COVERAGE_GROUP_KILL_AFTER_SECONDS = 30
COVERAGE_GROUP_DEADLINE_SECONDS = 300
COVERAGE_PUB_GET_TIMEOUT_SECONDS = 120
COVERAGE_SLANG_TIMEOUT_SECONDS = 120
COVERAGE_WORKTREE_REMOVE_TIMEOUT_SECONDS = 60
GO_MOD_TIDY_TIMEOUT_SECONDS = 120
GO_MOD_EDIT_TIMEOUT_SECONDS = 10
GO_LIST_TIMEOUT_SECONDS = 30
OSV_SCAN_TIMEOUT_SECONDS = 105
ARTIFACT_LIST_TIMEOUT_SECONDS = 60
RELEASE_CLOSURE_FETCH_TIMEOUT_SECONDS = 120
CURL_CONNECT_TIMEOUT_SECONDS = 10
DESKTOP_FETCH_TIMEOUT_SECONDS = 120
DESKTOP_FETCH_RETRIES = 2
DESKTOP_FETCH_RETRY_BUDGET_SECONDS = 150
DESKTOP_PACKAGE_MAX_BYTES = 512 * 1024 * 1024
DESKTOP_GUEST_TIMEOUT_SECONDS = 180
DESKTOP_GUEST_KILL_AFTER_SECONDS = 5
DESKTOP_WINDOW_TIMEOUT_SECONDS = 90
DESKTOP_WINDOW_POLL_SECONDS = 0.25
DESKTOP_FRAME_INTERVAL_SECONDS = 5
# Finish before the desktop kill fallback (9s) and watchdog (11s).
DESKTOP_CLOSE_TIMEOUT_SECONDS = 8
DESKTOP_MIN_FRAME_COLORS = 32
DESKTOP_MIN_NONMODAL_PERCENT = 1
SOURCE_FETCH_LOW_SPEED_BYTES_PER_SECOND = 1000
SOURCE_FETCH_LOW_SPEED_SECONDS = 60
SOURCE_FETCH_ATTEMPTS = 3
PUBLIC_TAG_LOOKUP_ATTEMPTS = 3
PUBLIC_TAG_VERIFY_ATTEMPTS = 12
PUBLIC_TAG_VERIFY_INTERVAL_SECONDS = 5
R2_PROOF_LIFETIME_SECONDS = 1800
# Signed update.json lifetime and publish skew. Not the page-health age window.
MAX_MANIFEST_LIFETIME_SECONDS = 45 * 24 * 60 * 60
MAX_PUBLISH_CLOCK_SKEW_SECONDS = 6 * 60 * 60
# Shipped source on master may stay untagged for one day.
UNTAGGED_SHIPPED_SOURCE_SECONDS = 24 * 60 * 60
# Lock-endpoint fetch_with_budget arguments. Not the candidate fetch.
R2_LOCK_FETCH_BUDGET_SECONDS = 30
R2_LOCK_FETCH_ATTEMPTS = 3
R2_LOCK_FETCH_ATTEMPT_CAP_SECONDS = 10

# Kernel build identity. Callers import these; the bytes stay the current tag.
GO_KERNEL_BUILD_TAGS = "with_gvisor"
GO_RUNTIME_VERSION_PREFIX = "go"

# --- Counts, floors and read bounds. ---

MIN_TEST_FILES = 8
MIN_HASHED_FILES = 20
MIN_FILES = 80
MIN_PRIVATE_CHECKOUTS = 7
PAGE_LIMIT = 20
SOURCE_ATTESTATION_MAX_PAGES = 5
SOURCE_ATTESTATION_PAGE_SIZE = 100
MAX_SUMS_BYTES = 65536
MAX_AGE_SECONDS = 15 * 60
MAX_FUTURE_SKEW_SECONDS = 2 * 60
MAX_ENVELOPE_BYTES = 64 * 1024
MIN_BODY_BYTES = 1024
MAX_BODY_BYTES = 1024 * 1024
# Signed update.json read bound. Same count as MAX_BODY_BYTES, different body.
MAX_UPDATE_MANIFEST_BYTES = 1024 * 1024
# Curl --max-filesize shared by R2 proof fetches.
R2_PROOF_MAX_RESPONSE_BYTES = 256 * 1024
MAX_LATENCY_MS = 20_000
DIAL_MIN_SUCCESS_RATE = 0.95
MINIMUM_FILES = 500
MINIMUM_TESTS = 2044
WORKERS = 4
GROUP_FILE_CAP = 8
GROUP_WEIGHT_BUDGET = 8
# GNU timeout's status when the command exceeds its deadline. Not a knob.
TIMEOUT_EXIT_CODE = 124
OUTPUT_LIMIT_EXIT_CODE = 125
GH_READ_OUTPUT_LIMIT = 16 * 1024 * 1024

# Pinned Gitleaks linux_x64 tarball. Same bytes as source attestation.
# The absent push parent is GitHub's all-zero before SHA on a new ref.
GITLEAKS_VERSION = "8.30.1"
GITLEAKS_LINUX_X64_SHA256 = (
    "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
)
GITLEAKS_RELEASE_BASE = "https://github.com/gitleaks/gitleaks/releases/download"
GITLEAKS_DOCKER_IMAGE = "ubuntu:24.04"
GITLEAKS_CONTAINER_BIN = "/usr/local/bin/gitleaks"
GITLEAKS_DOWNLOAD_MAX_SECONDS = 120
GITLEAKS_DOWNLOAD_ATTEMPTS = 3
GITLEAKS_SCAN_TIMEOUT_SECONDS = 180
GITLEAKS_ABSENT_PUSH_BEFORE = "0" * 40


def main(argv: list[str]) -> int:
    names = {
        name: value
        for name, value in globals().items()
        if name.isupper() and type(value) in (int, float, str)
    }
    if len(argv) != 2 or argv[1] not in names:
        print("usage: constants.py NAME", file=sys.stderr)
        return 2
    print(names[argv[1]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

# Actions retention (scripts/actions-retention.py). Kept here so the literal
# ratchet continues to treat this file as the single config module.
RETENTION_GITHUB_API_ORIGIN = "https://api.github.com"
RETENTION_RUN_DAYS = 30
RETENTION_CACHE_DAYS = 7
RETENTION_PER_PAGE = 100
RETENTION_PAGE_CAP = 100
RETENTION_READ_PAUSE_SECONDS = 0.25
RETENTION_WRITE_PAUSE_SECONDS = 1.0
RETENTION_ATTEMPTS = 4
RETENTION_WAIT_CEILING_SECONDS = 300
RETENTION_DELETE_CAP = 1000
RETENTION_ROUND_CAP = 5
RETENTION_HTTP_TIMEOUT_SECONDS = 60
