#!/usr/bin/env python3
"""Recurring GitHub Actions retention for one repository (t1573u / t1604u / t1608u).

Runs with the job's own GITHUB_TOKEN (permissions: actions: write, contents: read)
and the Python standard library only. It never uses a PAT and never mints a token.

Deleted:
  * completed workflow runs older than RUN_RETENTION_DAYS (30);
  * workflow-run artifacts older than RUN_RETENTION_DAYS (30);
  * Actions caches whose last access is older than CACHE_RETENTION_DAYS (7).

Never deleted:
  * a run that is not ``completed`` (queued / in_progress / waiting / ...), nor the
    artifacts of such a run;
  * anything younger than the cutoff. A run's age is its NEWEST timestamp
    (created_at, run_started_at, updated_at), so a recent re-run protects it;
  * a run whose id is in KEEP_RUN_IDS or whose head SHA is in KEEP_SHAS, nor the
    artifacts of such a run (env, comma/whitespace separated, default empty;
    a SHA of 7+ hex digits is accepted as a prefix);
  * a cache on refs/heads/master accessed within the last 7 days.

Fail-closed rules: an item whose timestamp cannot be parsed is kept; malformed
KEEP_* values abort before any call is made.

Rate limits: every call is preceded by a pause (reads READ_PAUSE, deletes
WRITE_PAUSE seconds). A 429, or a 403 that is a rate limit (Retry-After header,
x-ratelimit-remaining: 0, or "rate limit" in the message), is retried a bounded
number of times honouring the server's wait; a wait above WAIT_CEILING_SECONDS or
exhausted retries STOP the run (exit 3). A plain 403 is a permission error, not
retried. 5xx / network errors are retried with backoff.

Exit codes: 0 clean; 1 some deletions failed; 2 configuration error; 3 stopped
by rate limiting. Nothing but ids, counts and reasons is logged; the token is
never printed. ``--dry-run`` (or RETENTION_DRY_RUN=1) lists decisions without
deleting.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from pathlib import Path as _Path
import sys as _sys
_SCRIPTS = str(_Path(__file__).resolve().parent)
if _SCRIPTS not in _sys.path:
    _sys.path.insert(0, _SCRIPTS)
from constants import (
    RETENTION_ATTEMPTS,
    RETENTION_CACHE_DAYS,
    RETENTION_DELETE_CAP,
    RETENTION_GITHUB_API_ORIGIN,
    RETENTION_HTTP_TIMEOUT_SECONDS,
    RETENTION_PAGE_CAP,
    RETENTION_PER_PAGE,
    RETENTION_READ_PAUSE_SECONDS,
    RETENTION_ROUND_CAP,
    RETENTION_RUN_DAYS,
    RETENTION_WAIT_CEILING_SECONDS,
    RETENTION_WRITE_PAUSE_SECONDS,
)

RUN_RETENTION_DAYS = RETENTION_RUN_DAYS
CACHE_RETENTION_DAYS = RETENTION_CACHE_DAYS
PROTECTED_CACHE_REF = "refs/heads/master"
DEFAULT_API_URL = RETENTION_GITHUB_API_ORIGIN
PER_PAGE = RETENTION_PER_PAGE
PAGE_CAP = RETENTION_PAGE_CAP
READ_PAUSE = RETENTION_READ_PAUSE_SECONDS
WRITE_PAUSE = RETENTION_WRITE_PAUSE_SECONDS
ATTEMPTS = RETENTION_ATTEMPTS
WAIT_CEILING_SECONDS = RETENTION_WAIT_CEILING_SECONDS
DELETE_CAP = RETENTION_DELETE_CAP
ROUND_CAP = RETENTION_ROUND_CAP
RUN_ID_RE = re.compile(r"^\d+$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ConfigError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


class RateLimited(ApiError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never forward the token elsewhere
        return None


def urllib_transport(method: str, url: str, headers: dict):
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, method=method, headers=headers)
    try:
        with opener.open(request, timeout=RETENTION_HTTP_TIMEOUT_SECONDS) as response:
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, {}, b""


class Client:
    """Tiny GitHub REST client: pause before every call, bounded retry, no secrets in errors."""

    def __init__(self, token, api_url=DEFAULT_API_URL, transport=urllib_transport, sleep=time.sleep,
                 clock=time.time, read_pause=READ_PAUSE, write_pause=WRITE_PAUSE):
        self._token = token
        self.api_url = api_url.rstrip("/")
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._read_pause = read_pause
        self._write_pause = write_pause

    def request(self, method, path, params=None, allow=(), headers=None):
        """Return (status, parsed_json_or_None). 2xx and statuses in ``allow`` are returned."""
        url = self.api_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "Authorization": f"Bearer {self._token}", "User-Agent": "yueto-ci-retention",
                   **(headers or {})}
        pause = self._read_pause if method == "GET" else self._write_pause
        for attempt in range(ATTEMPTS + 1):
            self._sleep(pause)
            status, response_headers, body = self._transport(method, url, headers)
            response_headers = {str(k).lower(): str(v) for k, v in response_headers.items()}
            if 200 <= status < 300 or status in allow:
                return status, _json(body)
            message = _message(body)
            if status == 429 or (status == 403 and _is_rate_limit(response_headers, message)):
                wait = _rate_limit_wait(response_headers, attempt, self._clock())
                if attempt == ATTEMPTS or wait > WAIT_CEILING_SECONDS:
                    raise RateLimited(status, f"rate limited, stopping (wait {wait:.0f}s): {message}")
                self._sleep(wait)
                continue
            if (status == 0 or status >= 500) and attempt < ATTEMPTS:
                self._sleep(min(2 ** (attempt + 1), 30))
                continue
            raise ApiError(status, message or "request failed")
        raise ApiError(0, "retries exhausted")  # pragma: no cover

    def paginate(self, path, key, params=None):
        items = []
        for page in range(1, PAGE_CAP + 1):
            status, data = self.request("GET", path, {**(params or {}), "per_page": PER_PAGE, "page": page})
            batch = data.get(key) if isinstance(data, dict) else None
            if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
                raise ApiError(status, "清理列表响应格式无效，已停止清理")
            items.extend(batch)
            if len(batch) < PER_PAGE:
                return items
        print(f"warning: {path} truncated at {PAGE_CAP} pages")
        return items


def _json(body):
    try:
        return json.loads(body) if body else None
    except (ValueError, UnicodeDecodeError):
        return None


def _message(body) -> str:
    data = _json(body)
    text = data.get("message", "") if isinstance(data, dict) else ""
    return str(text)[:200]


def _is_rate_limit(headers, message) -> bool:
    return ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"
            or "rate limit" in message.lower())


def _rate_limit_wait(headers, attempt, now) -> float:
    try:
        if "retry-after" in headers:
            return max(float(headers["retry-after"]), 1.0)
        if headers.get("x-ratelimit-remaining") == "0" and "x-ratelimit-reset" in headers:
            return max(float(headers["x-ratelimit-reset"]) - now, 0.0) + 1.0
    except ValueError:
        pass
    return 60.0 * (attempt + 1)


def parse_ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def newest(*values):
    # A malformed update may be newer than an otherwise deletable creation.
    stamps = []
    for value in values:
        if value is None:
            continue
        stamp = parse_ts(value)
        if stamp is None:
            return None
        stamps.append(stamp)
    return max(stamps, default=None)


@dataclass(frozen=True)
class Keep:
    run_ids: frozenset = frozenset()
    shas: frozenset = frozenset()

    def sha_matches(self, sha) -> bool:
        sha = str(sha or "").lower()
        return bool(sha) and any(sha == keep or sha.startswith(keep) for keep in self.shas)

    def run_kept(self, run_id, sha) -> str:
        if str(run_id) in self.run_ids:
            return "KEEP_RUN_IDS"
        if self.sha_matches(sha):
            return "KEEP_SHAS"
        return ""


def parse_keep(run_ids_text: str, shas_text: str) -> Keep:
    run_ids = [item for item in re.split(r"[,\s]+", run_ids_text or "") if item]
    shas = [item.lower() for item in re.split(r"[,\s]+", shas_text or "") if item]
    for item in run_ids:
        if not RUN_ID_RE.match(item):
            raise ConfigError("KEEP_RUN_IDS entries must be numeric run ids")
    for item in shas:
        if not SHA_RE.match(item):
            raise ConfigError("KEEP_SHAS entries must be 7-40 hex digits")
    return Keep(frozenset(run_ids), frozenset(shas))


def run_keep_reason(run, now, keep: Keep) -> str:
    """Empty string means the run is deletable."""
    if run.get("status") != "completed":
        return "incomplete"
    kept = keep.run_kept(run.get("id"), run.get("head_sha"))
    if kept:
        return kept
    stamp = newest(run.get("created_at"), run.get("run_started_at"), run.get("updated_at"))
    if stamp is None:
        return "no-timestamp"
    if stamp >= now - timedelta(days=RUN_RETENTION_DAYS):
        return "young"
    return ""


def artifact_keep_reason(artifact, now, keep: Keep, protected_run_ids) -> str:
    run = artifact.get("workflow_run") or {}
    run_id = run.get("id")
    kept = keep.run_kept(run_id, run.get("head_sha"))
    if kept:
        return kept
    if run_id is not None and str(run_id) in protected_run_ids:
        return "run-protected"
    stamp = newest(artifact.get("created_at"), artifact.get("updated_at"))
    if stamp is None:
        return "no-timestamp"
    if stamp >= now - timedelta(days=RUN_RETENTION_DAYS):
        return "young"
    return ""


def cache_keep_reason(cache, now) -> str:
    stamp = parse_ts(cache.get("last_accessed_at"))
    if stamp is None:
        return "no-timestamp"
    if stamp >= now - timedelta(days=CACHE_RETENTION_DAYS):
        return "master-fresh" if cache.get("ref") == PROTECTED_CACHE_REF else "fresh"
    return ""


@dataclass
class Summary:
    deleted: dict = field(default_factory=lambda: {"artifacts": 0, "runs": 0, "caches": 0})
    kept: dict = field(default_factory=lambda: {"artifacts": 0, "runs": 0, "caches": 0})
    errors: int = 0
    stopped: bool = False


def _delete(client, path, label, ident, summary, kind, dry_run) -> bool:
    if dry_run:
        print(f"dry-run: would delete {label} {ident}")
        summary.deleted[kind] += 1
        return True
    try:
        status, _ = client.request("DELETE", path, allow=(404,))
    except RateLimited:
        raise
    except ApiError as exc:
        summary.errors += 1
        print(f"error: delete {label} {ident}: {exc}")
        return False
    print(f"deleted {label} {ident}" + (" (already gone)" if status == 404 else ""))
    summary.deleted[kind] += 1
    return True


def collect_old_runs(client, repo, now):
    cutoff = (now - timedelta(days=RUN_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return client.paginate(f"/repos/{repo}/actions/runs", "workflow_runs", {"created": f"<{cutoff}"})


def prune_artifacts(client, repo, now, keep, protected_run_ids, summary, dry_run, budget):
    for artifact in client.paginate(f"/repos/{repo}/actions/artifacts", "artifacts"):
        if artifact.get("id") is None:
            continue
        if artifact_keep_reason(artifact, now, keep, protected_run_ids):
            summary.kept["artifacts"] += 1
            continue
        if summary.deleted["artifacts"] >= budget:
            print("artifact delete budget reached; remaining artifacts wait for the next run")
            return
        _delete(client, f"/repos/{repo}/actions/artifacts/{artifact['id']}", "artifact", artifact["id"],
                summary, "artifacts", dry_run)


def prune_runs(client, repo, now, keep, summary, dry_run, budget, max_rounds):
    """The run listing is capped by the API (1000 per filtered search), so re-list after each pass."""
    failed = set()
    for round_no in range(max_rounds):
        runs = collect_old_runs(client, repo, now)
        doomed = [run for run in runs if run.get("id") is not None and run["id"] not in failed
                  and not run_keep_reason(run, now, keep)]
        if round_no == 0:
            summary.kept["runs"] = sum(1 for run in runs if run_keep_reason(run, now, keep))
        if not doomed:
            return
        progressed = False
        for run in doomed:
            if summary.deleted["runs"] >= budget:
                print("run delete budget reached; remaining runs wait for the next run")
                return
            if _delete(client, f"/repos/{repo}/actions/runs/{run['id']}", "run", run["id"],
                       summary, "runs", dry_run):
                progressed = True
            else:
                failed.add(run["id"])
        if dry_run or not progressed:
            return


def prune_caches(client, repo, now, summary, dry_run, budget):
    caches = client.paginate(f"/repos/{repo}/actions/caches", "actions_caches",
                             {"sort": "last_accessed_at", "direction": "asc"})
    for cache in caches:
        if cache.get("id") is None:
            continue
        if cache_keep_reason(cache, now):
            summary.kept["caches"] += 1
            continue
        if summary.deleted["caches"] >= budget:
            print("cache delete budget reached; remaining caches wait for the next run")
            return
        _delete(client, f"/repos/{repo}/actions/caches/{cache['id']}", "cache", cache["id"],
                summary, "caches", dry_run)


def run(client, repo, now, keep, dry_run=False, max_deletes=DELETE_CAP,
        max_rounds=ROUND_CAP) -> Summary:
    summary = Summary()
    try:
        runs = collect_old_runs(client, repo, now)
        protected = {str(item["id"]) for item in runs if item.get("id") is not None
                     and run_keep_reason(item, now, keep)}
        prune_artifacts(client, repo, now, keep, protected, summary, dry_run, max_deletes)
        prune_runs(client, repo, now, keep, summary, dry_run, max_deletes, max_rounds)
        prune_caches(client, repo, now, summary, dry_run, max_deletes)
    except RateLimited as exc:
        summary.stopped = True
        print(f"stopped: {exc}")
    except ApiError as exc:
        summary.errors += 1
        print(f"error: {exc}")
    return summary


def main(argv=None, env=None, transport=urllib_transport, sleep=time.sleep, now=None) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=__doc__ and __doc__.splitlines()[0])
    parser.add_argument("--repo", default=env.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--dry-run", action="store_true",
                        default=env.get("RETENTION_DRY_RUN", "").lower() in ("1", "true", "yes"))
    parser.add_argument("--max-deletes", type=int, default=DELETE_CAP,
                        help="per-category deletion budget for one invocation")
    parser.add_argument("--max-rounds", type=int, default=ROUND_CAP)
    args = parser.parse_args(argv)
    try:
        token = env.get("GITHUB_TOKEN", "")
        if not token:
            raise ConfigError("GITHUB_TOKEN is required")
        if not REPO_RE.match(args.repo):
            raise ConfigError("--repo / GITHUB_REPOSITORY must be owner/name")
        api_url = env.get("GITHUB_API_URL", DEFAULT_API_URL)
        if not api_url.startswith("https://"):
            raise ConfigError("GITHUB_API_URL must be https")
        if args.max_deletes < 1 or args.max_rounds < 1:
            raise ConfigError("--max-deletes and --max-rounds must be positive")
        keep = parse_keep(env.get("KEEP_RUN_IDS", ""), env.get("KEEP_SHAS", ""))
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    client = Client(token, api_url, transport=transport, sleep=sleep)
    when = now or datetime.now(timezone.utc)
    summary = run(client, args.repo, when, keep, args.dry_run, args.max_deletes, args.max_rounds)
    print(json.dumps({"repo": args.repo, "dry_run": args.dry_run, "deleted": summary.deleted,
                      "kept": summary.kept, "errors": summary.errors, "stopped": summary.stopped}))
    if summary.stopped:
        return 3
    return 1 if summary.errors else 0


if __name__ == "__main__":
    sys.exit(main())
