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
  * each workflow's latest completed success and the run owning its latest
    non-expired successful artifact, including all artifacts of both runs.
    Rank by newest timestamp, then by id. Keep unidentifiable successes;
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
deleting. ``--json`` changes output only, emitting one redacted summary.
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
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path as _Path

_SCRIPTS = str(_Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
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
FILTERED_RUN_RESULTS = 1000  # GitHub caps a single filtered workflow-run search.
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

    def paginate(self, path, key, params=None, *, result_cap=None, allow_stale_total=False):
        items = []
        seen = set()
        total = None
        for page in range(1, PAGE_CAP + 1):
            status, data = self.request("GET", path, {**(params or {}), "per_page": PER_PAGE, "page": page})
            if not isinstance(data, dict) or not isinstance(data.get(key), list):
                raise ApiError(status, "清理列表响应格式无效，已停止清理")
            batch = data[key]
            if len(batch) > PER_PAGE:
                raise ApiError(status, "清理列表超出每页上限，已停止清理")
            count = data.get("total_count")
            if "total_count" in data and (type(count) is not int or count < 0):
                raise ApiError(status, "清理列表总数无效，已停止清理")
            if page == 1:
                total = count
            elif count != total:
                if not allow_stale_total:
                    raise ApiError(status, "分页期间清理列表总数变化，已停止清理")
                total = count
            for item in batch:
                ident = item.get("id") if isinstance(item, dict) else None
                if type(ident) is not int or ident <= 0:
                    raise ApiError(status, "清理列表标识无效或重复，已停止清理")
                if ident in seen:
                    if allow_stale_total:
                        continue
                    raise ApiError(status, "清理列表标识无效或重复，已停止清理")
                seen.add(ident)
                items.append(item)
            if total is not None and not allow_stale_total and len(items) > total:
                raise ApiError(status, "清理列表超出声明总数，已停止清理")
            if result_cap is not None and len(items) >= result_cap:
                return items[:result_cap]
            if total is not None and not allow_stale_total and len(items) == total:
                return items
            if len(batch) < PER_PAGE:
                if total is not None and not allow_stale_total and len(items) != total:
                    raise ApiError(status, "清理列表提前结束，已停止清理")
                return items
        raise ApiError(0, "清理列表超过分页上限，已停止清理")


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
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:[0-5]\d)", value
    ):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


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


def _as_utc(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def action_timestamp(item):
    # A start/update alone cannot establish the age of a partial record.
    if item.get("created_at") is None:
        return None
    return newest(item["created_at"], item.get("run_started_at"), item.get("updated_at"))


def workflow_id(run):
    ident = run.get("workflow_id")
    return ident if type(ident) is int and ident > 0 else None


def artifact_run_id(artifact):
    run = artifact.get("workflow_run")
    ident = run.get("id") if isinstance(run, dict) else None
    return ident if type(ident) is int and ident > 0 else None


def verified_floor(runs, artifacts):
    """Return protected run ids and reasons. A success need not upload anything."""
    successes = {r["id"]: workflow_id(r) for r in runs
                 if r.get("status") == "completed" and r.get("conclusion") == "success"}
    protected = {i: "unknown-workflow" for i, workflow in successes.items() if workflow is None}

    def latest(items, parent_id):
        winners = {}
        for item in items:
            owner = parent_id(item)
            workflow = successes.get(owner)
            if workflow is None:
                continue
            stamp = action_timestamp(item)
            if stamp is None:  # Kept separately. Do not displace a rankable success.
                continue
            rank = (stamp, item["id"], owner)
            if workflow not in winners or rank > winners[workflow]:
                winners[workflow] = rank
        return [owner for _, _, owner in winners.values()]

    available = (a for a in artifacts if a.get("expired") is not True)
    for owner in latest(available, artifact_run_id):
        protected[owner] = "latest-verified-artifact"
    for owner in latest(runs, lambda run: run["id"]):
        protected[owner] = "latest-verified-run"
    return protected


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
    now_utc = _as_utc(now)
    if run.get("status") != "completed":
        return "incomplete"
    kept = keep.run_kept(run.get("id"), run.get("head_sha"))
    if kept:
        return kept
    stamp = action_timestamp(run)
    if stamp is None:
        return "no-timestamp"
    if stamp >= now_utc - timedelta(days=RUN_RETENTION_DAYS):
        return "young"
    return ""


def _run_protected_reason(run, now, keep: Keep, floor) -> str:
    return run_keep_reason(run, now, keep) or (floor.get(run.get("id"), "") if floor else "")


def artifact_keep_reason(artifact, now, keep: Keep, eligible_run_ids) -> str:
    now_utc = _as_utc(now)
    run = artifact.get("workflow_run")
    if run is None:
        run = {}
    if not isinstance(run, dict):
        return "run-protected"
    run_id = run.get("id")
    kept = keep.run_kept(run_id, run.get("head_sha"))
    if kept:
        return kept
    # An absent parent in a filtered or capped listing is not proof of completion.
    if run_id is not None and (type(run_id) is not int or run_id not in eligible_run_ids):
        return "run-protected"
    stamp = action_timestamp(artifact)
    if stamp is None:
        return "no-timestamp"
    if stamp >= now_utc - timedelta(days=RUN_RETENTION_DAYS):
        return "young"
    return ""


def cache_keep_reason(cache, now) -> str:
    now_utc = _as_utc(now)
    stamp = parse_ts(cache.get("last_accessed_at"))
    if stamp is None:
        return "no-timestamp"
    if stamp >= now_utc - timedelta(days=CACHE_RETENTION_DAYS):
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


def collect_old_runs(client, repo, now, *, allow_stale_total=False):
    cutoff = (_as_utc(now) - timedelta(days=RUN_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return client.paginate(f"/repos/{repo}/actions/runs", "workflow_runs", {"created": f"<{cutoff}"},
                           result_cap=FILTERED_RUN_RESULTS, allow_stale_total=allow_stale_total)


def collect_caches(client, repo, *, allow_stale_total=False):
    return client.paginate(f"/repos/{repo}/actions/caches", "actions_caches",
                           {"sort": "last_accessed_at", "direction": "asc"},
                           allow_stale_total=allow_stale_total)


def prune_artifacts(client, repo, now, keep, artifacts, eligible_run_ids, summary, dry_run, budget):
    kept_parent_runs = set()
    budget_logged = False
    for artifact in artifacts:
        owner = artifact_run_id(artifact)
        if artifact_keep_reason(artifact, now, keep, eligible_run_ids):
            summary.kept["artifacts"] += 1
            if owner is not None:
                kept_parent_runs.add(owner)
            continue
        if summary.deleted["artifacts"] >= budget:
            if not budget_logged:
                print("artifact delete budget reached; remaining artifacts wait for the next run")
                budget_logged = True
            if owner is not None:
                kept_parent_runs.add(owner)
            continue
        if not _delete(client, f"/repos/{repo}/actions/artifacts/{artifact['id']}", "artifact", artifact["id"],
                       summary, "artifacts", dry_run) and owner is not None:
            kept_parent_runs.add(owner)
    return kept_parent_runs


def prune_runs(client, repo, now, keep, runs, summary, dry_run, budget, max_rounds, floor=None,
               *, artifacts=(), seen_runs=None):
    """The run listing is capped by the API (1000 per filtered search), so re-list after each pass."""
    floor = dict(floor or {})
    observed = {r["id"]: r for r in (seen_runs if seen_runs is not None else runs)}
    failed = set()
    deleted_ids = set()
    for round_no in range(max_rounds):
        if round_no:
            runs = collect_old_runs(client, repo, now, allow_stale_total=True)
        for item in runs:
            observed[item["id"]] = item
        if round_no or seen_runs is not None:
            floor = {**floor, **verified_floor(observed.values(), artifacts)}
        doomed = [run for run in runs
                  if run["id"] not in failed
                  and run["id"] not in deleted_ids
                  and not _run_protected_reason(run, now, keep, floor)]
        if round_no == 0:
            summary.kept["runs"] = sum(
                1 for run in runs if _run_protected_reason(run, now, keep, floor)
            )
        if not doomed:
            return
        progressed = False
        for run in doomed:
            if summary.deleted["runs"] >= budget:
                print("run delete budget reached; remaining runs wait for the next run")
                return
            if _delete(client, f"/repos/{repo}/actions/runs/{run['id']}", "run", run["id"],
                       summary, "runs", dry_run):
                deleted_ids.add(run["id"])
                observed.pop(run["id"], None)
                progressed = True
            else:
                failed.add(run["id"])
        if dry_run or not progressed:
            return


def prune_caches(client, repo, now, caches, summary, dry_run, budget):
    for cache in caches:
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
    now = _as_utc(now)
    summary = Summary()
    try:
        # Validate all listings strictly before issuing the first DELETE.
        runs = collect_old_runs(client, repo, now)
        artifacts = client.paginate(f"/repos/{repo}/actions/artifacts", "artifacts")
        caches = collect_caches(client, repo)
        floor_runs = runs
        if len(runs) == FILTERED_RUN_RESULTS or any(
            r.get("status") == "completed" and r.get("conclusion") == "success" for r in runs
        ):
            all_runs = client.paginate(
                f"/repos/{repo}/actions/runs",
                "workflow_runs",
                result_cap=FILTERED_RUN_RESULTS,
            )
            floor_runs = list({r["id"]: r for r in (*all_runs, *runs)}.values())
        floor = verified_floor(floor_runs, artifacts)
        eligible = {item["id"] for item in runs if not _run_protected_reason(item, now, keep, floor)}
        kept_artifact_runs = prune_artifacts(
            client, repo, now, keep, artifacts, eligible, summary, dry_run, max_deletes
        )
        if kept_artifact_runs:
            floor = {**{rid: "artifact-protected" for rid in kept_artifact_runs}, **floor}
        # Throttled writes can take long enough for a re-run or a cache access,
        # and GitHub's search index total_count lags immediately after DELETEs.
        if not dry_run and (summary.deleted["artifacts"] or summary.errors):
            runs = collect_old_runs(client, repo, now, allow_stale_total=True)
        prune_runs(
            client, repo, now, keep, runs, summary, dry_run, max_deletes, max_rounds,
            floor=floor, artifacts=artifacts, seen_runs=floor_runs,
        )
        if not dry_run and (summary.deleted["artifacts"] or summary.deleted["runs"] or summary.errors):
            caches = collect_caches(client, repo, allow_stale_total=True)
        prune_caches(client, repo, now, caches, summary, dry_run, max_deletes)
    except RateLimited as exc:
        summary.stopped = True
        print(f"stopped: {exc}")
    except ApiError as exc:
        summary.errors += 1
        print(f"error: {exc}")
    return summary


def _summary(code, *, issue=None, dry_run=False, summary=None):
    report = {"check": "actions_retention", "exit_code": code, "issues": [issue] if issue else []}
    if summary is not None:
        # The legacy text report counts simulated and actual deletions together.
        zero = dict.fromkeys(summary.deleted, 0)
        report.update(dry_run=dry_run, deleted=zero if dry_run else summary.deleted,
                      would_delete=summary.deleted if dry_run else zero, kept=summary.kept,
                      errors=summary.errors, stopped=summary.stopped)
    print(json.dumps(report, sort_keys=True))
    return code


def main(argv=None, env=None, transport=urllib_transport, sleep=time.sleep, now=None) -> int:
    env = os.environ if env is None else env
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__ and __doc__.splitlines()[0])
    parser.add_argument("--repo", default=env.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true", help="仅输出脱敏汇总，试运行请另加 --dry-run")
    parser.add_argument("--max-deletes", type=int, default=DELETE_CAP,
                        help="per-category deletion budget for one invocation")
    parser.add_argument("--max-rounds", type=int, default=ROUND_CAP)
    if any(arg.partition("=")[0] == "--json" for arg in argv):
        try:
            with redirect_stderr(None), redirect_stdout(None):
                args = parser.parse_args(argv)
        except SystemExit as exc:
            return _summary(0 if exc.code == 0 else 2, issue="usage")
    else:
        args = parser.parse_args(argv)
    try:
        mode = env.get("RETENTION_DRY_RUN", "false").strip().lower()
        if mode in ("1", "true", "yes"):
            args.dry_run = True
        elif mode not in ("0", "false", "no"):
            raise ConfigError("RETENTION_DRY_RUN 应为 1、true、yes 或 0、false、no")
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
        if args.json:
            return _summary(2, issue="configuration")
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    client = Client(token, api_url, transport=transport, sleep=sleep)
    when = _as_utc(datetime.now(timezone.utc) if now is None else now)
    with redirect_stdout(None) if args.json else nullcontext():
        summary = run(client, args.repo, when, keep, args.dry_run, args.max_deletes, args.max_rounds)
    code = 3 if summary.stopped else int(bool(summary.errors))
    if args.json:
        issue = "rate_limited" if summary.stopped else "api_error" if summary.errors else None
        return _summary(code, issue=issue, dry_run=args.dry_run, summary=summary)
    print(json.dumps({"repo": args.repo, "dry_run": args.dry_run, "deleted": summary.deleted,
                      "kept": summary.kept, "errors": summary.errors, "stopped": summary.stopped}))
    return code


if __name__ == "__main__":
    sys.exit(main())
