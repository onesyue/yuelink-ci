#!/usr/bin/env python3
"""Read-only check of one published YueLink version.

Reuses ``verify-update-manifest.py`` for the pinned Ed25519 signature and the
reviewed anti-rollback floor, and ``verify-release-closure.py`` for the
SHA256SUMS anchor and per-file digest. Nothing here publishes, tags, or
rewrites a release.

Offline fixtures, used by tests:

    python3 scripts/verify-released-version.py --version 1.3.285 \\
        --manifest path/update.json \\
        --artifact-root path/artifacts

Live read-only GET, after the signed manifest passes:

    python3 scripts/verify-released-version.py --version 1.3.285 --live

Explicit quick mode (signed manifest, floor, download page, SHA256SUMS, and
selected platform artifacts only; never emits the full ``OK version=...``
completion line):

    python3 scripts/verify-released-version.py --version 1.3.285 --live \\
        --quick --platform macos-universal --progress

Exit 0 is a match (complete by default, or explicitly labeled ``QUICK-OK`` in
``--quick`` mode). Exit 1 is a failed check. Exit 2 is usage. Exit 124 is a
request or overall timeout. A missing payload, status, or floor input is a
failure, not a skip.
"""

from __future__ import annotations

import hashlib
import importlib.util
import math
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
OK_STATUS = 200
PAYLOAD_COUNT = 19
STATUS_FILE_BYTES = 64
DEFAULT_QUICK_PLATFORMS = ("macos-universal",)
TIMEOUT_FAILURE_CODES = frozenset({"overall_timeout", "request_timeout"})
_METADATA_SUFFIXES = ("-INSTALL-NOTICE.txt", "-RELEASE.json")
_NAME = re.compile(r"[A-Za-z0-9._-]+")
_LENGTH = re.compile(r"0|[1-9][0-9]*")
_STATUS_LINE = re.compile(r"([0-9]{3}) ([0-9]+)")


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"{filename} is missing")
    module = importlib.util.module_from_spec(spec)
    # dataclasses consult sys.modules during class creation.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


manifest_verifier = _load("verify_update_manifest_for_released", "verify-update-manifest.py")
closure = _load("verify_release_closure_for_released", "verify-release-closure.py")
floor_tool = _load("advance_replay_floor_for_released", "advance-replay-floor.py")

_LIMITS = manifest_verifier._LIMITS
TIMEOUT_EXIT_CODE = _LIMITS["TIMEOUT_EXIT_CODE"]
OPEN_ATTEMPTS = _LIMITS["RELEASE_VERIFY_OPEN_ATTEMPTS"]
RETRY_DELAY_SECONDS = _LIMITS["RELEASE_VERIFY_RETRY_DELAY_SECONDS"]
TOTAL_TIMEOUT_SECONDS = _LIMITS["RELEASE_VERIFY_TOTAL_TIMEOUT_SECONDS"]
METADATA_REQUEST_TIMEOUT_SECONDS = _LIMITS["RELEASE_VERIFY_METADATA_REQUEST_TIMEOUT_SECONDS"]
ARTIFACT_REQUEST_TIMEOUT_SECONDS = _LIMITS["RELEASE_VERIFY_ARTIFACT_REQUEST_TIMEOUT_SECONDS"]
READ_CHUNK_BYTES = _LIMITS["RELEASE_VERIFY_READ_CHUNK_BYTES"]
PROGRESS_INTERVAL_SECONDS = _LIMITS["RELEASE_VERIFY_PROGRESS_INTERVAL_SECONDS"]
GIT_TIMEOUT_SECONDS = _LIMITS["RELEASE_VERIFY_GIT_TIMEOUT_SECONDS"]

Fetch = Callable[..., "Observation"]
ProgressCallback = Callable[[str, int, int | None, bool], None]


class ReleaseVerificationError(Exception):
    """A closed failure. ``code`` is safe to print; it contains no URL."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Observation:
    status: int
    size: int
    sha256: str
    declared_length: int | None
    body: bytes | None = None


@dataclass(frozen=True)
class SignedRelease:
    manifest: dict[str, Any]
    floor_version: str
    previous_version: str
    archive_version: str
    checked_payloads: int = PAYLOAD_COUNT
    quick: bool = False
    selected_platforms: tuple[str, ...] = ()


def canonical_version(raw: str) -> str:
    text = raw[1:] if raw.startswith("v") else raw
    manifest_verifier._stable_version(text)
    return text


def _require_reviewed_url(url: str, expected_host: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    name = parsed.path.rsplit("/", 1)[-1]
    if (
        parsed.scheme != "https"
        or parsed.hostname != expected_host
        or parsed.username
        or parsed.password
        or parsed.port is not None
        or parsed.query
        or parsed.fragment
        or _NAME.fullmatch(name) is None
    ):
        raise ReleaseVerificationError("untrusted_url")
    return name


def _declared_length(raw: str | None, *, required: bool) -> int | None:
    if raw is None or raw == "":
        if required:
            raise ReleaseVerificationError("size_mismatch")
        return None
    if _LENGTH.fullmatch(raw) is None:
        raise ReleaseVerificationError("size_mismatch")
    return int(raw)


def _stderr_progress(name: str, received: int, declared: int | None, done: bool) -> None:
    """Emit sanitized artifact name and byte counts to stderr; never print URLs or secrets."""

    if _NAME.fullmatch(name) is None:
        return
    size_text = f"{received}/{declared}" if declared is not None else str(received)
    suffix = " done" if done else ""
    print(f"PROGRESS artifact={name} bytes={size_text}{suffix}", file=sys.stderr, flush=True)


def _set_stream_timeout(stream: Any, timeout: float) -> None:
    fp = getattr(stream, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        sock.settimeout(timeout)


def _remaining_budget(
    *,
    request_deadline: float | None,
    overall_deadline: float | None,
) -> tuple[float | None, bool]:
    now = time.monotonic()
    if overall_deadline is not None and now >= overall_deadline:
        raise ReleaseVerificationError("overall_timeout")
    if request_deadline is not None and now >= request_deadline:
        raise ReleaseVerificationError("request_timeout")
    if overall_deadline is None and request_deadline is None:
        return None, False
    if overall_deadline is None:
        assert request_deadline is not None
        return request_deadline - now, False
    if request_deadline is None:
        return overall_deadline - now, True
    bounded_by_overall = overall_deadline <= request_deadline
    nearest = overall_deadline if bounded_by_overall else request_deadline
    return nearest - now, bounded_by_overall


def _timeout_error_code(
    *,
    bounded_by_overall: bool,
    overall_deadline: float | None,
) -> str:
    if bounded_by_overall or (
        overall_deadline is not None and time.monotonic() >= overall_deadline
    ):
        return "overall_timeout"
    return "request_timeout"


def _consume(
    stream,
    max_bytes: int,
    keep_body: bool,
    *,
    name: str = "",
    declared: int | None = None,
    request_deadline: float | None = None,
    overall_deadline: float | None = None,
    progress: ProgressCallback | None = None,
) -> tuple[str, int, bytes | None]:
    digest = hashlib.sha256()
    total = 0
    chunks: list[bytes] = []
    read_fn = getattr(stream, "read1", None)
    if not callable(read_fn):
        read_fn = stream.read
    last_progress = time.monotonic()
    while True:
        try:
            remaining, bounded_by_overall = _remaining_budget(
                request_deadline=request_deadline,
                overall_deadline=overall_deadline,
            )
        except ReleaseVerificationError:
            if progress is not None and name and total > 0:
                progress(name, total, declared, False)
            raise
        if remaining is not None:
            _set_stream_timeout(stream, remaining)
        try:
            block = read_fn(READ_CHUNK_BYTES)
        except TimeoutError as exc:
            if progress is not None and name:
                progress(name, total, declared, False)
            raise ReleaseVerificationError(
                _timeout_error_code(
                    bounded_by_overall=bounded_by_overall,
                    overall_deadline=overall_deadline,
                )
            ) from exc
        if not block:
            break
        total += len(block)
        if total > max_bytes:
            raise ReleaseVerificationError("size_mismatch")
        digest.update(block)
        if keep_body:
            chunks.append(block)
        if progress is not None and name:
            now = time.monotonic()
            if now - last_progress >= PROGRESS_INTERVAL_SECONDS:
                progress(name, total, declared, False)
                last_progress = now
    if progress is not None and name:
        progress(name, total, declared, True)
    body = b"".join(chunks) if keep_body else None
    return digest.hexdigest(), total, body


def _read_status(path: Path) -> tuple[int, int]:
    if path.is_symlink() or not path.is_file():
        raise ReleaseVerificationError("missing_artifact")
    with path.open("rb") as stream:
        raw = stream.read(STATUS_FILE_BYTES)
    if len(raw) >= STATUS_FILE_BYTES:
        raise ReleaseVerificationError("missing_artifact")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ReleaseVerificationError("missing_artifact") from exc
    match = _STATUS_LINE.fullmatch(text.strip())
    if match is None:
        raise ReleaseVerificationError("missing_artifact")
    status = int(match.group(1))
    if not 100 <= status <= 599:
        raise ReleaseVerificationError("http_status")
    declared = _declared_length(match.group(2), required=True)
    if declared is None:
        raise ReleaseVerificationError("size_mismatch")
    return status, declared


class LocalReleaseStore:
    """Serve one directory of fixture bodies and ``<name>.http`` status lines."""

    def __init__(
        self,
        root: Path,
        *,
        progress: ProgressCallback | None = None,
    ) -> None:
        if root.is_symlink() or not root.is_dir():
            raise ReleaseVerificationError("missing_artifact")
        self.root = root
        self.progress = progress

    def __call__(
        self,
        url: str,
        *,
        expected_host: str,
        max_bytes: int,
        keep_body: bool,
        request_timeout: float | None = None,
    ) -> Observation:
        del request_timeout
        name = _require_reviewed_url(url, expected_host)
        body_path = self.root / name
        status_path = self.root / f"{name}.http"
        if (
            body_path.is_symlink()
            or status_path.is_symlink()
            or not body_path.is_file()
            or not status_path.is_file()
        ):
            raise ReleaseVerificationError("missing_artifact")
        status, declared = _read_status(status_path)
        with body_path.open("rb") as stream:
            digest, size, body = _consume(
                stream,
                max_bytes,
                keep_body,
                name=name,
                declared=declared,
                progress=self.progress,
            )
        return Observation(
            status=status,
            size=size,
            sha256=digest,
            declared_length=declared,
            body=body,
        )


def _transient_transport(exc: BaseException) -> bool:
    """A fast resolver or handshake failure can be repeated. A timeout already waited."""

    if not isinstance(exc, urllib.error.URLError):
        return False
    reason = exc.reason
    if isinstance(reason, TimeoutError):
        return False
    return isinstance(reason, OSError)


def live_observe(
    url: str,
    *,
    expected_host: str,
    max_bytes: int,
    keep_body: bool,
    request_timeout: float | None = None,
    overall_deadline: float | None = None,
    progress: ProgressCallback | None = None,
) -> Observation:
    """GET through the closure opener. The request has no body and no method override."""

    name = _require_reviewed_url(url, expected_host)
    effective_request_timeout = (
        ARTIFACT_REQUEST_TIMEOUT_SECONDS
        if request_timeout is None
        else request_timeout
    )
    start = time.monotonic()
    if overall_deadline is not None and start >= overall_deadline:
        raise ReleaseVerificationError("overall_timeout")
    request_deadline = start + effective_request_timeout
    last_transport: BaseException | None = None
    for attempt in range(OPEN_ATTEMPTS):
        attempt_timeout, bounded_by_overall = _remaining_budget(
            request_deadline=request_deadline,
            overall_deadline=overall_deadline,
        )
        assert attempt_timeout is not None
        try:
            response = closure._open(url, timeout=attempt_timeout)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise ReleaseVerificationError("http_status") from exc
        except TimeoutError as exc:
            raise ReleaseVerificationError(
                _timeout_error_code(
                    bounded_by_overall=bounded_by_overall,
                    overall_deadline=overall_deadline,
                )
            ) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise ReleaseVerificationError(
                    _timeout_error_code(
                        bounded_by_overall=bounded_by_overall,
                        overall_deadline=overall_deadline,
                    )
                ) from exc
            if not _transient_transport(exc):
                raise ReleaseVerificationError("verification_failed") from exc
            last_transport = exc
        else:
            try:
                with response:
                    _require_reviewed_url(response.geturl(), expected_host)
                    status = response.status
                    if type(status) is not int:
                        raise ReleaseVerificationError("http_status")
                    header = response.headers.get("Content-Length")
                    declared = _declared_length(
                        header.strip() if isinstance(header, str) else None, required=False
                    )
                    if declared is not None and declared > max_bytes:
                        raise ReleaseVerificationError("size_mismatch")
                    digest, size, body = _consume(
                        response,
                        max_bytes,
                        keep_body,
                        name=name,
                        declared=declared,
                        request_deadline=request_deadline,
                        overall_deadline=overall_deadline,
                        progress=progress,
                    )
                return Observation(
                    status=status,
                    size=size,
                    sha256=digest,
                    declared_length=declared,
                    body=body,
                )
            except ReleaseVerificationError:
                raise
            except TimeoutError as exc:
                raise ReleaseVerificationError(
                    _timeout_error_code(
                        bounded_by_overall=bounded_by_overall,
                        overall_deadline=overall_deadline,
                    )
                ) from exc
            except (OSError, HTTPException) as exc:
                last_transport = exc
        if attempt + 1 == OPEN_ATTEMPTS:
            break
        remaining, bounded_by_overall = _remaining_budget(
            request_deadline=request_deadline,
            overall_deadline=overall_deadline,
        )
        assert remaining is not None
        if remaining <= RETRY_DELAY_SECONDS:
            raise ReleaseVerificationError(
                _timeout_error_code(
                    bounded_by_overall=bounded_by_overall,
                    overall_deadline=overall_deadline,
                )
            )
        time.sleep(RETRY_DELAY_SECONDS)
    raise ReleaseVerificationError("verification_failed") from last_transport


class LiveReleaseFetcher:
    """Bounded live GET fetcher carrying an overall deadline and optional progress hook."""

    def __init__(
        self,
        *,
        overall_deadline: float | None = None,
        request_timeout: float | None = None,
        progress: ProgressCallback | None = None,
    ) -> None:
        self.overall_deadline = overall_deadline
        self.request_timeout = request_timeout
        self.progress = progress

    def __call__(
        self,
        url: str,
        *,
        expected_host: str,
        max_bytes: int,
        keep_body: bool,
        request_timeout: float | None = None,
    ) -> Observation:
        chosen_timeout = (
            self.request_timeout
            if self.request_timeout is not None
            else request_timeout
        )
        return live_observe(
            url,
            expected_host=expected_host,
            max_bytes=max_bytes,
            keep_body=keep_body,
            request_timeout=chosen_timeout,
            overall_deadline=self.overall_deadline,
            progress=self.progress,
        )


def _accept(
    observed: Observation,
    *,
    expected_sha: object,
    require_length: bool,
    min_size: int,
    max_size: int,
) -> None:
    if observed.status != OK_STATUS:
        raise ReleaseVerificationError("http_status")
    if observed.size <= 0:
        raise ReleaseVerificationError("empty_artifact")
    if observed.size < min_size or observed.size > max_size:
        raise ReleaseVerificationError("size_mismatch")
    if require_length and observed.declared_length is None:
        raise ReleaseVerificationError("size_mismatch")
    if observed.declared_length is not None and observed.declared_length != observed.size:
        raise ReleaseVerificationError("size_mismatch")
    if expected_sha is not None and not closure._payload_matches(
        expected_sha, observed.sha256, observed.size
    ):
        raise ReleaseVerificationError("checksum_mismatch")


def read_manifest_file(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ReleaseVerificationError("missing_input")
    try:
        return manifest_verifier.read_manifest_bytes(path)
    except OSError as exc:
        raise ReleaseVerificationError("missing_input") from exc


def origin_master_floor(*, overall_deadline: float | None = None) -> bytes:
    """Reviewed floor bytes on origin/master. Read-only; a miss is not success."""

    git_deadline = time.monotonic() + GIT_TIMEOUT_SECONDS
    git_timeout, bounded_by_overall = _remaining_budget(
        request_deadline=git_deadline,
        overall_deadline=overall_deadline,
    )
    try:
        completed = subprocess.run(
            ["git", "show", "origin/master:tests/fixtures/update-manifest-v1.json"],
            cwd=ROOT,
            capture_output=True,
            check=False,
            timeout=git_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReleaseVerificationError(
            _timeout_error_code(
                bounded_by_overall=bounded_by_overall,
                overall_deadline=overall_deadline,
            )
        ) from exc
    if completed.returncode != 0 or not completed.stdout:
        raise ReleaseVerificationError("missing_input")
    if len(completed.stdout) > manifest_verifier._LIMITS["MAX_UPDATE_MANIFEST_BYTES"]:
        raise ReleaseVerificationError("size_mismatch")
    return completed.stdout


def _version_text(manifest: dict[str, Any]) -> str:
    version = manifest.get("version")
    manifest_verifier._stable_version(version)
    if not isinstance(version, str):
        raise ReleaseVerificationError("floor_regressed")
    return version


def floor_did_not_regress(floor: dict[str, Any], previous: dict[str, Any]) -> None:
    """The reviewed floor may stay or move forward. It may not move backward."""

    if manifest_verifier._stable_version(floor.get("version")) < manifest_verifier._stable_version(
        previous.get("version")
    ):
        raise ReleaseVerificationError("floor_regressed")
    if manifest_verifier._published_at(floor.get("publishedAt")) < manifest_verifier._published_at(
        previous.get("publishedAt")
    ):
        raise ReleaseVerificationError("floor_regressed")


def floor_ahead_of_archives(floor: dict[str, Any], fixtures: Path) -> dict[str, Any]:
    """Reject a floor that is not strictly newer than every retained signed archive."""

    try:
        archive_path = floor_tool.newest_archive(fixtures)
    except SystemExit as exc:
        raise ReleaseVerificationError("missing_input") from exc
    if archive_path.is_symlink() or not archive_path.is_file():
        raise ReleaseVerificationError("missing_input")
    archive = manifest_verifier.verify_historical_archive(archive_path.read_bytes())
    if manifest_verifier._stable_version(floor.get("version")) <= manifest_verifier._stable_version(
        archive.get("version")
    ):
        raise ReleaseVerificationError("floor_regressed")
    if manifest_verifier._published_at(floor.get("publishedAt")) < manifest_verifier._published_at(
        archive.get("publishedAt")
    ):
        raise ReleaseVerificationError("floor_regressed")
    return archive


def verify_signatures(
    *,
    version: str,
    manifest_raw: bytes,
    floor_raw: bytes,
    previous_raw: bytes,
    fixtures: Path | None = None,
    valid_at: datetime | None = None,
) -> SignedRelease:
    archive_fixtures = FIXTURES if fixtures is None else fixtures
    requested = canonical_version(version)
    manifest = manifest_verifier.verify(manifest_raw, minimum_raw=floor_raw, valid_at=valid_at)
    if manifest.get("version") != requested:
        raise ReleaseVerificationError("version_mismatch")
    floor = manifest_verifier._verify_signed_manifest(floor_raw)
    previous = manifest_verifier.verify_historical_archive(previous_raw)
    floor_did_not_regress(floor, previous)
    archive = floor_ahead_of_archives(floor, archive_fixtures)
    return SignedRelease(
        manifest=manifest,
        floor_version=_version_text(floor),
        previous_version=_version_text(previous),
        archive_version=_version_text(archive),
    )


def feed_url() -> str:
    return f"https://{manifest_verifier.ASSET_HOST}/update.json"


def _normalize_quick_platforms(selected: Iterable[str] | None) -> tuple[str, ...]:
    allowed = manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS
    raw = tuple(selected) if selected is not None else ()
    if not raw:
        raw = DEFAULT_QUICK_PLATFORMS
    unknown = [platform for platform in raw if platform not in allowed]
    if unknown:
        raise ReleaseVerificationError("invalid_selection")
    return tuple(sorted(set(raw)))


def _fetch_with_limit(
    fetch: Fetch,
    url: str,
    *,
    expected_host: str,
    max_bytes: int,
    keep_body: bool,
    request_timeout: float,
) -> Observation:
    if isinstance(fetch, (LiveReleaseFetcher, LocalReleaseStore)) or fetch is live_observe:
        return fetch(
            url,
            expected_host=expected_host,
            max_bytes=max_bytes,
            keep_body=keep_body,
            request_timeout=request_timeout,
        )
    return fetch(
        url,
        expected_host=expected_host,
        max_bytes=max_bytes,
        keep_body=keep_body,
    )


def check_assets(
    manifest: dict[str, Any],
    fetch: Fetch,
    *,
    quick: bool = False,
    selected_platforms: Iterable[str] | None = None,
) -> int:
    """Require HTTP 200, a matching size, and the signed digest for every checked payload."""

    if not quick and selected_platforms:
        raise ReleaseVerificationError("invalid_selection")
    chosen_platforms = _normalize_quick_platforms(selected_platforms) if quick else ()
    limits = manifest_verifier._LIMITS
    page_host = urllib.parse.urlsplit(manifest_verifier.RELEASE_URL).hostname
    if not isinstance(page_host, str) or page_host == "":
        raise ReleaseVerificationError("untrusted_url")
    page = _fetch_with_limit(
        fetch,
        manifest["releaseUrl"],
        expected_host=page_host,
        max_bytes=limits["MAX_BODY_BYTES"],
        keep_body=False,
        request_timeout=METADATA_REQUEST_TIMEOUT_SECONDS,
    )
    _accept(
        page,
        expected_sha=None,
        require_length=False,
        min_size=limits["MIN_BODY_BYTES"],
        max_size=limits["MAX_BODY_BYTES"],
    )
    try:
        base = closure._closure_base(manifest)
    except ValueError as exc:
        raise ReleaseVerificationError("missing_artifact") from exc
    # Install notices and release metadata are bound only through this signed digest.
    if not manifest.get("sha256SumsSha256"):
        raise ReleaseVerificationError("missing_artifact")
    sums = _fetch_with_limit(
        fetch,
        f"{base}YueLink-{manifest['version']}-SHA256SUMS",
        expected_host=manifest_verifier.ASSET_HOST,
        max_bytes=closure.MAX_SUMS_BYTES,
        keep_body=True,
        request_timeout=METADATA_REQUEST_TIMEOUT_SECONDS,
    )
    _accept(
        sums,
        expected_sha=manifest.get("sha256SumsSha256"),
        require_length=True,
        min_size=1,
        max_size=closure.MAX_SUMS_BYTES,
    )
    if sums.body is None:
        raise ReleaseVerificationError("missing_artifact")
    try:
        entries = closure._parse_sums(sums.body, manifest)
    except ValueError as exc:
        if "binding" in str(exc):
            raise ReleaseVerificationError("checksum_mismatch") from exc
        raise ReleaseVerificationError("missing_artifact") from exc
    if len(entries) != PAYLOAD_COUNT:
        raise ReleaseVerificationError("missing_artifact")
    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict):
        raise ReleaseVerificationError("missing_artifact")
    for spec in platforms.values():
        name = str(spec.get("url", "")).rsplit("/", 1)[-1]
        if name not in entries:
            raise ReleaseVerificationError("missing_artifact")
    if quick:
        targets: list[tuple[str, str]] = []
        for platform_key in chosen_platforms:
            spec = platforms.get(platform_key)
            if not isinstance(spec, dict):
                raise ReleaseVerificationError("missing_artifact")
            filename = str(spec.get("url", "")).rsplit("/", 1)[-1]
            want = entries.get(filename)
            if not want or want != spec.get("sha256"):
                raise ReleaseVerificationError("checksum_mismatch")
            targets.append((filename, want))
    else:
        targets = list(entries.items())
    checked = 0
    for filename, want in targets:
        per_item_timeout = (
            METADATA_REQUEST_TIMEOUT_SECONDS
            if filename.endswith(_METADATA_SUFFIXES)
            else ARTIFACT_REQUEST_TIMEOUT_SECONDS
        )
        observed = _fetch_with_limit(
            fetch,
            base + filename,
            expected_host=manifest_verifier.ASSET_HOST,
            max_bytes=limits["DESKTOP_PACKAGE_MAX_BYTES"],
            keep_body=False,
            request_timeout=per_item_timeout,
        )
        _accept(
            observed,
            expected_sha=want,
            require_length=True,
            min_size=1,
            max_size=limits["DESKTOP_PACKAGE_MAX_BYTES"],
        )
        checked += 1
    expected_checked = len(chosen_platforms) if quick else PAYLOAD_COUNT
    if checked != expected_checked:
        raise ReleaseVerificationError("missing_artifact")
    return checked


def verify_released_version(
    *,
    version: str,
    manifest_raw: bytes,
    floor_raw: bytes,
    previous_raw: bytes,
    fetch: Fetch,
    fixtures: Path | None = None,
    valid_at: datetime | None = None,
    quick: bool = False,
    selected_platforms: Iterable[str] | None = None,
) -> SignedRelease:
    if not quick and selected_platforms:
        raise ReleaseVerificationError("invalid_selection")
    resolved_platforms = _normalize_quick_platforms(selected_platforms) if quick else ()
    signed = verify_signatures(
        version=version,
        manifest_raw=manifest_raw,
        floor_raw=floor_raw,
        previous_raw=previous_raw,
        fixtures=fixtures,
        valid_at=valid_at,
    )
    checked = check_assets(
        signed.manifest,
        fetch,
        quick=quick,
        selected_platforms=resolved_platforms,
    )
    return SignedRelease(
        manifest=signed.manifest,
        floor_version=signed.floor_version,
        previous_version=signed.previous_version,
        archive_version=signed.archive_version,
        checked_payloads=checked,
        quick=quick,
        selected_platforms=resolved_platforms,
    )


def _positive_seconds(raw: str) -> float | None:
    try:
        parsed = float(raw)
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _usage() -> int:
    print(
        "usage: verify-released-version.py --version X.Y.Z "
        "(--live [--timeout SECONDS] [--request-timeout SECONDS] "
        "| --manifest FILE --artifact-root DIR) "
        "[--floor FILE] [--previous-floor FILE] "
        "[--quick [--platform KEY ...]] [--progress]",
        file=sys.stderr,
    )
    return 2


def _parse(argv: list[str]) -> dict[str, Any] | int:
    version = ""
    live = False
    quick = False
    progress = False
    platforms: list[str] = []
    total_timeout: float | None = None
    request_timeout: float | None = None
    manifest: Path | None = None
    artifact_root: Path | None = None
    floor: Path | None = None
    previous: Path | None = None
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--live":
            live = True
            index += 1
            continue
        if token == "--quick":
            quick = True
            index += 1
            continue
        if token == "--progress":
            progress = True
            index += 1
            continue
        if token in {
            "--version",
            "--manifest",
            "--artifact-root",
            "--floor",
            "--previous-floor",
            "--platform",
            "--timeout",
            "--request-timeout",
        }:
            if index + 1 >= len(argv) or argv[index + 1].startswith("-"):
                return _usage()
            value = argv[index + 1]
            index += 2
            if token == "--version":
                if version:
                    return _usage()
                version = value
            elif token == "--manifest":
                manifest = Path(value)
            elif token == "--artifact-root":
                artifact_root = Path(value)
            elif token == "--floor":
                floor = Path(value)
            elif token == "--previous-floor":
                previous = Path(value)
            elif token == "--platform":
                if value not in manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS:
                    return _usage()
                platforms.append(value)
            elif token == "--timeout":
                if total_timeout is not None:
                    return _usage()
                parsed_timeout = _positive_seconds(value)
                if parsed_timeout is None:
                    return _usage()
                total_timeout = parsed_timeout
            else:
                if request_timeout is not None:
                    return _usage()
                parsed_request_timeout = _positive_seconds(value)
                if parsed_request_timeout is None:
                    return _usage()
                request_timeout = parsed_request_timeout
            continue
        return _usage()
    offline = manifest is not None or artifact_root is not None
    if not version or live == offline or (offline and (manifest is None or artifact_root is None)):
        return _usage()
    if platforms and not quick:
        return _usage()
    if not live and (total_timeout is not None or request_timeout is not None):
        return _usage()
    return {
        "version": version,
        "live": live,
        "quick": quick,
        "progress": progress,
        "platforms": tuple(platforms),
        "timeout": TOTAL_TIMEOUT_SECONDS if total_timeout is None else total_timeout,
        "request_timeout": request_timeout,
        "manifest": manifest,
        "artifact_root": artifact_root,
        "floor": floor,
        "previous": previous,
    }


def main(argv: list[str] | None = None) -> int:
    parsed = _parse(sys.argv[1:] if argv is None else argv)
    if isinstance(parsed, int):
        return parsed
    progress_cb = _stderr_progress if parsed["progress"] else None
    overall_deadline: float | None = None
    try:
        if parsed["live"]:
            limits = manifest_verifier._LIMITS
            overall_deadline = time.monotonic() + parsed["timeout"]
            fetcher = LiveReleaseFetcher(
                overall_deadline=overall_deadline,
                request_timeout=parsed["request_timeout"],
                progress=progress_cb,
            )
            observed = fetcher(
                feed_url(),
                expected_host=manifest_verifier.ASSET_HOST,
                max_bytes=limits["MAX_UPDATE_MANIFEST_BYTES"],
                keep_body=True,
                request_timeout=METADATA_REQUEST_TIMEOUT_SECONDS,
            )
            _accept(
                observed,
                expected_sha=None,
                require_length=True,
                min_size=1,
                max_size=limits["MAX_UPDATE_MANIFEST_BYTES"],
            )
            if observed.body is None:
                raise ReleaseVerificationError("missing_input")
            manifest_raw = observed.body
            fetch: Fetch = fetcher
            valid_at = datetime.now(timezone.utc)
        else:
            manifest_raw = read_manifest_file(parsed["manifest"])
            fetch = LocalReleaseStore(parsed["artifact_root"], progress=progress_cb)
            valid_at = None
        floor_raw = (
            read_manifest_file(parsed["floor"])
            if parsed["floor"] is not None
            else read_manifest_file(manifest_verifier.MINIMUM_MANIFEST)
        )
        previous_raw = (
            read_manifest_file(parsed["previous"])
            if parsed["previous"] is not None
            else origin_master_floor(overall_deadline=overall_deadline)
        )
        signed = verify_released_version(
            version=parsed["version"],
            manifest_raw=manifest_raw,
            floor_raw=floor_raw,
            previous_raw=previous_raw,
            fetch=fetch,
            valid_at=valid_at,
            quick=parsed["quick"],
            selected_platforms=parsed["platforms"] if parsed["quick"] else None,
        )
    except ReleaseVerificationError as exc:
        print(f"FAIL: {exc.code}", file=sys.stderr)
        return TIMEOUT_EXIT_CODE if exc.code in TIMEOUT_FAILURE_CODES else 1
    except manifest_verifier.ManifestError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    except (OSError, HTTPException, ValueError):
        print("FAIL: verification_failed", file=sys.stderr)
        return 1
    if signed.quick:
        selected_label = ",".join(signed.selected_platforms)
        print(
            f"QUICK-OK partial=true version={signed.manifest['version']} "
            f"platforms={len(signed.manifest['platforms'])} "
            f"selected_platforms={selected_label} "
            f"checked_payloads={signed.checked_payloads}/{PAYLOAD_COUNT} "
            f"download={OK_STATUS} "
            f"floor={signed.floor_version} previous={signed.previous_version} "
            f"archive={signed.archive_version}"
        )
        return 0
    if signed.checked_payloads != PAYLOAD_COUNT:
        print("FAIL: missing_artifact", file=sys.stderr)
        return 1
    print(
        f"OK version={signed.manifest['version']} "
        f"platforms={len(signed.manifest['platforms'])} "
        f"payloads={PAYLOAD_COUNT} download={OK_STATUS} "
        f"floor={signed.floor_version} previous={signed.previous_version} "
        f"archive={signed.archive_version}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
