#!/usr/bin/env python3
"""Bound a few release reads; never replay a release write or a rejected proof."""
from __future__ import annotations

import os
import runpy
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))
ATTEMPTS = _LIMITS["GH_READ_ATTEMPTS"]
ATTEMPT_SECONDS = _LIMITS["GH_READ_ATTEMPT_SECONDS"]
TOTAL_SECONDS = _LIMITS["GH_READ_TOTAL_SECONDS"]
OUTPUT_LIMIT = _LIMITS["GH_READ_OUTPUT_LIMIT"]
OUTPUT_LIMIT_EXIT_CODE = _LIMITS["OUTPUT_LIMIT_EXIT_CODE"]
TIMEOUT_EXIT_CODE = _LIMITS["TIMEOUT_EXIT_CODE"]
REPOSITORY = "onesyue/yuelink-ci"
REJECTION = re.compile(
    r"HTTP\s*[45][0-9]{2}|x509|certificate|invalid|expired|signature|verification failed|"
    r"mismatch|not available|unauthorized|forbidden", re.IGNORECASE,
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
            and argv[4:10] == ["--repo", REPOSITORY, "--signer-workflow",
                REPOSITORY + "/.github/workflows/source-attestation.yml",
                "--source-ref", "refs/heads/master"]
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
    status = re.match(rb"HTTP/[0-9.]+ ([0-9]{3})(?: [^\r\n]*)?\r?\n", output)
    end = re.search(rb"\r?\n\r?\n", output)
    if not status or not end:
        raise ValueError("GitHub 响应头不完整")
    return int(status[1]), output[status.end():end.start()], output[end.end():]


def retry_after(status: int | None, headers: bytes, stderr: bytes) -> float | None:
    """Only an explicit server wait on a transient API response permits replay."""
    if status not in (429, 500, 502, 503, 504):
        return None
    # A second diagnostic or conflicting rejection must never become retryable.
    message = stderr.decode(errors="replace").strip()
    if message and message != f"HTTP {status}":
        diagnostic = re.fullmatch(rf"gh: ([^\r\n]*) \(HTTP {status}\)", message)
        if not diagnostic or REJECTION.search(diagnostic[1]):
            return None
    values = [line.partition(b":")[2].strip() for line in headers.splitlines()
              if line.lower().startswith(b"retry-after:")]
    if len(values) != 1:
        return None
    value = values[0]
    if value.isdigit():
        # Avoid converting an unbounded integer. The deadline rejects this wait.
        digits = value.lstrip(b"0") or b"0"
        return TOTAL_SECONDS if len(digits) > len(str(TOTAL_SECONDS)) else int(digits)
    try:
        date = parsedate_to_datetime(value.decode("ascii"))
        if date.tzinfo is not None:
            return max(0, date.timestamp() - time.time())
    except (ValueError, OverflowError, OSError):
        pass
    return None


def release_transport_class(stderr: bytes, *, download: bool) -> str | None:
    message = stderr.decode(errors="replace").strip()
    if download:
        message = re.sub(r"^(?:error fetching artifacts|error downloading "
                         r"yuelink-source-attestation-[0-9a-f]{40}): ", "", message)
        status = re.fullmatch(r"(HTTP 5[0-9]{2})(?:[: ][^\r\n]*)?", message)
        if status:
            return status[1]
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


def execute(argv: list[str], timeout: float) -> tuple[int, bytes, bytes]:
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        # gh 2.102 opens one extra TLS session to cafe.github.com for telemetry.
        # A release read keeps its retries on the API host only.
        env = os.environ.copy()
        env["GH_TELEMETRY"] = "disabled"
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


def run(argv: list[str]) -> int:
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
            code, stdout, stderr = execute(command, min(ATTEMPT_SECONDS, remaining))
            status, headers = None, b""
            if api and code in (0, 1):
                status, headers, stdout = api_response(stdout)
                if code == 0 and status is not None and not 200 <= status < 300:
                    return 1
            if release_transport and target is not None:
                # Blob download diagnostics can include a signed URL.
                stderr = re.sub(rb'(https://[^\s?"\x27]+)\?[^\s"\x27)]*', rb'\1?[redacted]', stderr)
            if not release_transport or code == 0:
                sys.stderr.buffer.write(stderr)
                sys.stderr.buffer.flush()
            if code == 0:
                if target is not None and original is not None:
                    current = target.lstat()
                    if ((current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)
                            or not stat.S_ISDIR(current.st_mode) or any(target.iterdir())):
                        raise ValueError("proof destination changed during download")
                    os.replace(temporary, target)
                sys.stdout.buffer.write(stdout)
                return 0
        # Deadline termination and arbitrary nonzero status are not evidence
        # of a retryable transport error. Keep them immediately red.
        pause = interval * 2 ** (attempt - 1)
        if release_transport:
            fault = release_transport_class(stderr, download=target is not None)
            if (code < 0 or code in (TIMEOUT_EXIT_CODE, OUTPUT_LIMIT_EXIT_CODE)
                    or fault is None or attempt == attempts):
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
            if release_transport:
                sys.stderr.buffer.write(stderr)
            return TIMEOUT_EXIT_CODE
        print(notice, file=sys.stderr)
        time.sleep(pause)
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(run(sys.argv[1:]))
    except (OSError, ValueError) as exc:
        print(f"release read refused: {exc}", file=sys.stderr)
        raise SystemExit(2)
