#!/usr/bin/env python3
"""Bound a few release reads; never replay a release write or a rejected proof."""
from __future__ import annotations

import json
import os
import re
import runpy
import signal
import stat
import subprocess
import sys
import tempfile
import time
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
ATTEMPTS = _LIMITS["GH_READ_ATTEMPTS"]
ATTEMPT_SECONDS = _LIMITS["GH_READ_ATTEMPT_SECONDS"]
TOTAL_SECONDS = _LIMITS["GH_READ_TOTAL_SECONDS"]
OUTPUT_LIMIT = _LIMITS["GH_READ_OUTPUT_LIMIT"]
OUTPUT_LIMIT_EXIT_CODE = _LIMITS["OUTPUT_LIMIT_EXIT_CODE"]
TIMEOUT_EXIT_CODE = _LIMITS["TIMEOUT_EXIT_CODE"]
REPOSITORY = "onesyue/yuelink-ci"
TRANSIENT_SERVER_ERRORS = {500, 502, 503, 504}
REJECTION = re.compile(
    r"HTTP(?:/[0-9.]+)?\s*[45][0-9]{2}|x509|certificate|invalid|expired|signature|"
    r"verification failed|mismatch|not available|unauthorized|forbidden|authentication|"
    r"bad credentials|access denied|permission denied|malformed", re.IGNORECASE,
)


def validate(argv: list[str]) -> Path | None:
    """Allow only the exact read families used by the two native consumers."""
    if argv == ["git", "fetch", "--prune", "--no-tags", "origin", "master"]:
        return None
    if (len(argv) == 5 and argv[:2] == ["gh", "api"]
            and re.fullmatch(r"repos/onesyue/yuelink-ci/releases/assets/[1-9][0-9]*", argv[2])
            and argv[3:] == ["-H", "Accept: application/octet-stream"]):
        return None
    if (argv[:3] == ["gh", "attestation", "verify"]
            and len(argv) > 2 and argv[-2] == "--bundle"):
        bundle = Path(argv[-1])
        if not bundle.is_absolute() or not bundle.is_file() or bundle.is_symlink():
            raise ValueError("bundle must be an absolute regular file")
        return validate(argv[:-2])
    if argv[:2] == ["gh", "api"]:
        if (len(argv) not in (3, 5) or not re.fullmatch(
                r"repos/onesyue/(?:yuelink|yuelink-ci)/[A-Za-z0-9._/?&=%:-]+", argv[2])
                or len(argv) == 5 and argv[3] != "--jq"):
            raise ValueError("only a GET endpoint and optional --jq are allowed")
        endpoint_path = argv[2].split("?", 1)[0]
        segments = endpoint_path.split("/")
        if (
            len(segments) < 4
            or any(seg in ("", ".", "..") for seg in segments)
            or re.search(r"%(?:2e|2f)", endpoint_path, re.IGNORECASE)
        ):
            raise ValueError("API endpoint path traversal is forbidden")
        return None
    if argv == ["gh", "secret", "list", "-R", REPOSITORY,
                "--json", "name", "--jq", ".[].name"]:
        return None
    if (len(argv) == 10 and argv[:3] == ["gh", "run", "download"]
            and re.fullmatch(r"[1-9][0-9]*", argv[3])
            and argv[4:7] == ["-R", REPOSITORY, "--name"]
            and re.fullmatch(r"yuelink-source-attestation-[0-9a-f]{40}", argv[7])
            and argv[8] == "--dir"):
        target = Path(argv[9])
        info = target.lstat()
        if (not target.is_absolute() or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or any(target.iterdir())):
            raise ValueError("proof destination must be an empty private owned directory")
        return target
    if (argv[:3] == ["gh", "attestation", "verify"] and
            argv[6:10] == ["--cert-oidc-issuer", _LIMITS["ACTIONS_OIDC_ISSUER"],
                           "--predicate-type", _LIMITS["SLSA_PROVENANCE_PREDICATE"]]):
        return validate(argv[:6] + argv[10:])
    if (len(argv) == 17 and argv[:3] == ["gh", "attestation", "verify"]
            and not argv[3].startswith("-")
            and argv[4:6] == ["--repo", REPOSITORY]
            and (
                argv[6:10] == [
                    "--signer-workflow",
                    REPOSITORY + "/.github/workflows/source-attestation.yml",
                    "--source-ref",
                    "refs/heads/master",
                ]
                or (
                    argv[6:9] == [
                        "--signer-workflow",
                        REPOSITORY + "/.github/workflows/build-matrix.yml",
                        "--source-ref",
                    ]
                    and re.fullmatch("refs/tags/" + _LIMITS["STABLE_TAG_PATTERN"], argv[9])
                )
            )
            and argv[10] == "--source-digest" and argv[12] == "--signer-digest"
            and argv[11] == argv[13] and re.fullmatch(r"[0-9a-f]{40}", argv[11])
            and argv[14:] == ["--deny-self-hosted-runners", "--format", "json"]):
        return None
    # The native verifier does not request JSON, but all its identity flags
    # are otherwise identical. Normalize only for validation, never execution.
    if len(argv) == 15 and argv[-1] == "--deny-self-hosted-runners":
        return validate(argv + ["--format", "json"])
    raise ValueError("not an approved release read")


def retryable(stderr: bytes) -> bool:
    text = stderr.decode("utf-8", errors="replace")
    # A network-looking suffix cannot override a real authentication, content
    # or signature rejection, including a verifier initialization failure.
    if REJECTION.search(text):
        return False
    # Match the complete native diagnostic, not a suffix that could conceal
    # an unrecognized content/verifier failure on an earlier line.
    return bool(re.fullmatch(
        r'\s*(?:Error: )?(?:Get|Head) "https://[^"\r\n]+": '
        r'(?:EOF|unexpected EOF|(?:net/http: )?TLS handshake timeout|'
        r'(?:read|write|dial) tcp [^\r\n]+: (?:read: |write: |connect: )?'
        r'(?:connection reset by peer|connection refused|i/o timeout|network is unreachable))\s*',
        text))


def api_response(output: bytes) -> tuple[int | None, bytes, bytes]:
    """Separate gh api --include metadata without decoding the response body."""
    if not output.startswith(b"HTTP/"):
        return None, b"", output
    status = re.match(rb"HTTP/[0-9](?:\.[0-9])? ([0-9]{3})(?: [^\r\n]*)?\r?\n", output)
    end = re.search(rb"\r?\n\r?\n", output)
    if not status or not end:
        raise ValueError("GitHub 响应头不完整")
    return int(status[1]), output[status.end():end.start()], output[end.end():]


def retry_after(status: int | None, headers: bytes, stderr: bytes) -> float | None:
    """Only an explicit server wait on a transient API response permits replay."""
    if status != 429 and status not in TRANSIENT_SERVER_ERRORS:
        return None
    # A second diagnostic or conflicting rejection must never become retryable.
    message = stderr.decode(errors="replace").strip()
    if message and message != f"HTTP {status}":
        diagnostic = re.fullmatch(rf"gh: ([^\r\n]*) \(HTTP {status}\)", message)
        if not diagnostic or REJECTION.search(diagnostic[1]):
            return None
    value = None
    for line in headers.split(b"\n"):
        name, separator, field = line.removesuffix(b"\r").partition(b":")
        # Do not overlook a folded or malformed second Retry-After field.
        if (not separator or b"\r" in field
                or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)):
            return None
        if name.lower() == b"retry-after":
            if value is not None:
                return None
            value = field.strip(b" \t")
    if not value:
        return None
    if value.isdigit():
        # Avoid converting an unbounded integer. The deadline rejects this wait.
        digits = value.lstrip(b"0") or b"0"
        return TOTAL_SECONDS if len(digits) > len(str(TOTAL_SECONDS)) else int(digits)
    # The email date parser also accepts trailing junk and non-HTTP time zones.
    if len(value) != 29:  # IMF-fixdate
        return None
    try:
        stamp = value.decode("ascii")
        date = parsedate_to_datetime(stamp)
        if format_datetime(date, usegmt=True) == stamp:
            return max(0, date.timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        pass
    return None


def release_transport_class(stderr: bytes, *, download: bool) -> str | None:
    message = stderr.decode(errors="replace").strip()
    if download:
        message = re.sub(r"^(?:error fetching artifacts|error downloading "
                         r"yuelink-source-attestation-[0-9a-f]{40}): ", "", message)
        status = re.fullmatch(r"HTTP (5[0-9]{2})([: ][^\r\n]*)?", message)
        if status:
            if int(status[1]) in TRANSIENT_SERVER_ERRORS and not REJECTION.search(status[2] or ""):
                return f"HTTP {status[1]}"
            return None
    if REJECTION.search(message):
        return None
    if download:
        message = re.sub(r'^Get "https://[^"\r\n]+": |^error writing zip archive: ', "", message)
    else:
        message = re.sub(r"^fatal: unable to access '[^'\r\n]+': ", "", message)
    message = re.sub(r"^(?:(?:read|write|dial) tcp [^\r\n]+?: (?:read: |write: |connect: )?"
                     r"|net/http: |Recv failure: )", "", message)
    if message in ("EOF", "unexpected EOF", "TLS handshake timeout", "i/o timeout"):
        return message
    if message.lower() in ("connection reset", "connection reset by peer"):
        return "connection reset"
    if re.fullmatch(r"(?:(?:LibreSSL|OpenSSL) SSL_connect: )?SSL_ERROR_SYSCALL"
                    r"(?: in connection to [^\s]+)?", message):
        return "SSL_ERROR_SYSCALL"
    if not download:
        if re.fullmatch(
            r"Operation too slow\. Less than [0-9]+ bytes/sec transferred the last [0-9]+ seconds",
            message,
        ):
            return "low-speed timeout"
        if re.fullmatch(
            r"(?:Failed to connect to [^\r\n]+: Timeout was reached|"
            r"Connection timed out after [0-9]+ milliseconds)",
            message,
        ):
            return "connect timeout"
    return None


def signal_group(process: subprocess.Popen, sig: signal.Signals) -> None:
    pgid = process.pid
    signal_attempts = _LIMITS["GH_PROCESS_GROUP_SIGNAL_ATTEMPTS"]
    for attempt in range(1, signal_attempts + 1):
        try:
            os.killpg(pgid, sig)
            return
        except ProcessLookupError:
            return
        except PermissionError as error:
            # Reap the exited leader, then signal the same group for descendants.
            if attempt == 1 and process.poll() is not None:
                continue
            if sys.platform != "darwin":
                raise
            # Retry the exit race before inspecting any remaining group members.
            if attempt == signal_attempts:
                try:
                    members = subprocess.check_output(
                        [_LIMITS["GH_DARWIN_PROCESS_LIST_EXECUTABLE"], "-axo", "pgid=,stat="],
                        text=True, timeout=_LIMITS["GH_PROCESS_LIST_TIMEOUT_SECONDS"],
                    )
                except (OSError, subprocess.SubprocessError) as check_error:
                    raise error from check_error
                if not any(group == str(pgid) and not state.startswith("Z")
                           for group, state in map(str.split, members.splitlines())):
                    return
                raise
            time.sleep(_LIMITS["GH_PROCESS_GROUP_POLL_SECONDS"])


def stop(process: subprocess.Popen) -> None:
    signal_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=_LIMITS["GH_PROCESS_TERM_GRACE_SECONDS"])
    except subprocess.TimeoutExpired:
        pass
    # The group can still contain descendants after its leader exits.
    signal_group(process, signal.SIGKILL)
    process.wait()


def _inject_git_http_config(env: dict[str, str]) -> None:
    raw_count = env.get("GIT_CONFIG_COUNT", "0")
    base = int(raw_count) if raw_count.isdigit() else 0
    pairs = (
        ("http.connectTimeout", str(_LIMITS["GIT_HTTP_CONNECT_TIMEOUT_SECONDS"])),
        ("http.lowSpeedLimit", str(_LIMITS["GIT_HTTP_LOW_SPEED_LIMIT_BYTES_PER_SECOND"])),
        ("http.lowSpeedTime", str(_LIMITS["GIT_HTTP_LOW_SPEED_TIME_SECONDS"])),
    )
    for offset, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{base + offset}"] = key
        env[f"GIT_CONFIG_VALUE_{base + offset}"] = value
    env["GIT_CONFIG_COUNT"] = str(base + len(pairs))


def execute(argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        # gh 2.102 opens one extra TLS session to cafe.github.com for telemetry.
        # A release read keeps its retries on the API host only.
        env = os.environ.copy()
        env["GH_TELEMETRY"] = "disabled"
        if argv[:1] == ["git"]:
            _inject_git_http_config(env)
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=err, start_new_session=True, env=env)
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if time.monotonic() >= deadline:
                    return TIMEOUT_EXIT_CODE, b"", b"release read deadline exceeded; not retrying\n"
                if max(os.fstat(out.fileno()).st_size, os.fstat(err.fileno()).st_size) > OUTPUT_LIMIT:
                    return OUTPUT_LIMIT_EXIT_CODE, b"", b"release read output limit exceeded; not retrying\n"
                time.sleep(min(_LIMITS["GH_PROCESS_GROUP_POLL_SECONDS"], max(0, deadline - time.monotonic())))
        finally:
            stop(process)
        out.seek(0)
        err.seek(0)
        stdout, stderr = out.read(OUTPUT_LIMIT + 1), err.read(OUTPUT_LIMIT + 1)
        if max(len(stdout), len(stderr)) > OUTPUT_LIMIT:
            return OUTPUT_LIMIT_EXIT_CODE, b"", b"release read output limit exceeded; not retrying\n"
        return process.returncode, stdout, stderr


def run(argv: list[str], *, summary: dict | None = None) -> int:
    target = validate(argv)
    original = target.lstat() if target is not None else None
    release_transport = argv[0] == "git" or (
        target is not None and os.environ.get("YUELINK_RELEASE_TRANSPORT_RETRY") == "1")
    # Release transport has an initial try plus its existing full retry budget.
    attempts = ATTEMPTS + int(release_transport)
    interval = _LIMITS["PUBLIC_TAG_VERIFY_INTERVAL_SECONDS"] if release_transport else 1
    api = argv[:2] == ["gh", "api"]
    deadline = time.monotonic() + TOTAL_SECONDS
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return TIMEOUT_EXIT_CODE
        # Failed downloads never leave a partial proof in the next attempt.
        with tempfile.TemporaryDirectory(dir=target.parent if target else None,
                                         prefix="gh-release-read-") as temporary:
            command = list(argv)
            if api:
                command.append("--include")
            if target is not None:
                command[-1] = temporary
            if summary is not None:
                summary["attempts"] = attempt
            code, stdout, stderr = execute(command, min(ATTEMPT_SECONDS, remaining))
            status, headers = None, b""
            if api and code in (0, 1):
                try:
                    status, headers, stdout = api_response(stdout)
                except ValueError:
                    if summary is None:
                        print("GitHub 响应头不完整", file=sys.stderr)
                    return 1
                if code == 0 and status is not None and not 200 <= status < 300:
                    return 1
            if target is not None or api:
                # Both artifact downloads and release asset redirects can expose signed URLs.
                stderr = re.sub(rb'(https://[^\s?"]+)\?[^\s"]*', rb'\1?[redacted]', stderr)
            if summary is None and (not release_transport or code == 0):
                sys.stderr.buffer.write(stderr)
                sys.stderr.buffer.flush()
            if code == 0:
                if time.monotonic() >= deadline:
                    return TIMEOUT_EXIT_CODE
                if target is not None and original is not None:
                    current = target.lstat()
                    if ((current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)
                            or not stat.S_ISDIR(current.st_mode) or any(target.iterdir())):
                        raise ValueError("proof destination changed during download")
                    os.replace(temporary, target)
                if summary is None:
                    sys.stdout.buffer.write(stdout)
                return 0
        # Deadline termination and arbitrary nonzero status are not evidence
        # of a retryable transport error. Keep them immediately red.
        # Fixed schedules (1/2 or 5/10/20 seconds), with no random jitter.
        pause = interval * 2 ** (attempt - 1)
        if release_transport:
            fault = release_transport_class(stderr, download=target is not None)
            expected_code = 1 if target is not None else 128
            if code != expected_code or fault is None or attempt == attempts:
                if summary is None:
                    sys.stderr.buffer.write(stderr)
                return code if code > 0 else 1
            notice = f"transport retry {attempt}/{attempts}: {fault}"
        elif code == 1 and attempt < attempts and status is not None:
            wait = retry_after(status, headers, stderr)
            if wait is None:
                return code
            pause = max(pause, wait)
            notice = f"GitHub 暂时无法响应，准备第 {attempt} 次重试"
        elif code == 1 and attempt < attempts and retryable(stderr):
            notice = f"release read transport failure; retry {attempt}/{attempts}"
        else:
            return code if code > 0 else 1
        if time.monotonic() + pause >= deadline:
            if summary is None and release_transport:
                sys.stderr.buffer.write(stderr)
            return TIMEOUT_EXIT_CODE
        if summary is None:
            print(notice, file=sys.stderr)
        else:
            summary["wait_seconds"] += pause
        time.sleep(pause)
    return 1


def main(argv: list[str]) -> int:
    """A leading --json requests only a redacted summary, never the payload."""
    summary = None
    if argv[:1] == ["--json"]:
        argv = argv[1:]
        summary = {"check": "gh_read_retry", "attempts": 0, "wait_seconds": 0}
    try:
        code = run(argv, summary=summary)
    except (OSError, ValueError) as exc:
        if summary is None:
            print(f"release read refused: {exc}", file=sys.stderr)
        code = 2
    if summary is not None:
        print(json.dumps({**summary, "ok": code == 0, "exit_code": code}, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
