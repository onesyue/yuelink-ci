"""Retention contract for scripts/actions-retention.py against an in-memory GitHub."""
import importlib.util
import io
import json
import re
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "actions-retention.py"
NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
REPO = "onesyue/yuelink-ci"
TOKEN = "ghs_FAKE_TOKEN_VALUE"
SHA_A, SHA_B = "a" * 40, "b" * 40


def load():
    spec = importlib.util.spec_from_file_location("actions_retention_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def ago(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_(run_id, days, status="completed", sha=None, updated=None):
    return {"id": run_id, "status": status, "head_sha": sha or f"{run_id:040x}", "created_at": ago(days),
            "run_started_at": ago(days), "updated_at": ago(days if updated is None else updated)}


def verified(run_id, days, workflow_id, **kwargs):
    return {**run_(run_id, days, **kwargs), "workflow_id": workflow_id, "conclusion": "success"}


def artifact(art_id, days, run_id=None, sha=None):
    return {"id": art_id, "created_at": ago(days), "updated_at": ago(days), "expired": False,
            "workflow_run": {"id": run_id, "head_sha": sha or (f"{run_id:040x}" if run_id else None)}}


def cache(cache_id, days, ref="refs/heads/feature"):
    return {"id": cache_id, "ref": ref, "key": f"k{cache_id}", "last_accessed_at": ago(days),
            "created_at": ago(days + 1)}


class FakeGitHub:
    """transport(method, url, headers) -> (status, headers, body); records every call."""

    def __init__(self, runs=(), artifacts=(), caches=()):
        self.runs = {item["id"]: item for item in runs}
        self.artifacts = {item["id"]: item for item in artifacts}
        self.caches = {item["id"]: item for item in caches}
        self.calls, self.auth, self.canned = [], set(), {}

    def deleted(self, kind):
        return [path for method, path in self.calls if method == "DELETE" and f"/{kind}/" in path]

    def __call__(self, method, url, headers):
        parsed, query = urlparse(url), parse_qs(urlparse(url).query)
        path = parsed.path
        self.calls.append((method, path))
        self.auth.add(headers.get("Authorization"))
        if self.canned.get((method, path)):
            return self.canned[(method, path)].pop(0)
        base = f"/repos/{REPO}/actions"
        for kind, store, key in (("runs", self.runs, "workflow_runs"), ("artifacts", self.artifacts, "artifacts"),
                                 ("caches", self.caches, "actions_caches")):
            if path == f"{base}/{kind}" and method == "GET":
                items = list(store.values())
                if "created" in query:
                    cutoff = query["created"][0].lstrip("<")
                    items = [i for i in items if i["created_at"] < cutoff]  # ISO-8601 Z sorts lexically
                per, page = int(query["per_page"][0]), int(query["page"][0])
                body = {"total_count": len(items), key: items[(page - 1) * per:page * per]}
                return 200, {}, json.dumps(body).encode()
            if path.startswith(f"{base}/{kind}/") and method == "DELETE":
                item_id = int(path.rsplit("/", 1)[1])
                return (204, {}, b"") if store.pop(item_id, None) else (404, {}, b'{"message":"Not Found"}')
        return 404, {}, b'{"message":"unrouted"}'


class Env:
    def __init__(self, fake, **env):
        self.fake, self.sleeps = fake, []
        self.env = {"GITHUB_TOKEN": TOKEN, "GITHUB_REPOSITORY": REPO, **env}

    def main(self, *argv, module=None):
        module = module or load()
        out = io.StringIO()
        with redirect_stdout(out):
            code = module.main(list(argv), env=self.env, transport=self.fake, sleep=self.sleeps.append, now=NOW)
        return code, out.getvalue()


class ActionsRetention(unittest.TestCase):
    def test_old_completed_runs_deleted_young_and_incomplete_kept(self):
        fake = FakeGitHub(runs=[run_(1, 45), run_(2, 31), run_(3, 29), run_(4, 90, status="in_progress"),
                                run_(5, 60, status="queued"), run_(6, 40, updated=2)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.runs), {3, 4, 5, 6})  # 6 was re-run recently
        self.assertEqual(sorted(fake.deleted("runs")), sorted(f"/repos/{REPO}/actions/runs/{i}" for i in (1, 2)))

    def test_keep_run_ids_and_keep_shas_protect_runs_and_their_artifacts(self):
        fake = FakeGitHub(
            runs=[run_(10, 50), run_(11, 50, sha=SHA_A), run_(12, 50, sha=SHA_B), run_(13, 50)],
            artifacts=[artifact(100, 50, 10), artifact(101, 50, 11), artifact(102, 50, 12), artifact(103, 50, 13)])
        code, out = Env(fake, KEEP_RUN_IDS="10", KEEP_SHAS=f"{SHA_A}, {SHA_B[:12]}").main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.runs), {10, 11, 12})
        self.assertEqual(set(fake.artifacts), {100, 101, 102})

    def test_artifacts_follow_age_and_the_state_of_their_run(self):
        fake = FakeGitHub(
            runs=[run_(20, 60, status="in_progress"), run_(21, 60), run_(22, 40, updated=1)],
            artifacts=[artifact(200, 60, 20), artifact(201, 60, 21), artifact(202, 5, 21), artifact(203, 60, 22),
                       artifact(204, 31, None), artifact(205, 29, None)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.artifacts), {200, 202, 203, 205})

    def test_artifact_missing_created_at_is_kept_and_preserves_run_protection_precedence(self):
        module = load()
        keep = module.parse_keep("10", "")
        missing_created = {
            "id": 300,
            "updated_at": ago(60),
            "expired": False,
            "workflow_run": {"id": 21, "head_sha": f"{21:040x}"},
        }
        null_created = {**missing_created, "id": 301, "created_at": None, "workflow_run": None}
        protected_run_missing = {
            **missing_created,
            "id": 302,
            "workflow_run": {"id": 99, "head_sha": f"{99:040x}"},
        }
        kept_run_missing = {
            **missing_created,
            "id": 303,
            "workflow_run": {"id": 10, "head_sha": f"{10:040x}"},
        }
        bad_run_missing = {**missing_created, "id": 304, "workflow_run": "bad"}
        old_artifact = artifact(305, 31, 21)
        young_artifact = artifact(306, 29, 21)
        recently_updated = {**artifact(307, 60, 21), "updated_at": ago(5)}

        self.assertEqual(module.artifact_keep_reason(missing_created, NOW, keep, {21}), "no-timestamp")
        self.assertEqual(module.artifact_keep_reason(null_created, NOW, keep, {21}), "no-timestamp")
        self.assertEqual(module.artifact_keep_reason(protected_run_missing, NOW, keep, {21}), "run-protected")
        self.assertEqual(module.artifact_keep_reason(kept_run_missing, NOW, keep, {21}), "KEEP_RUN_IDS")
        self.assertEqual(module.artifact_keep_reason(bad_run_missing, NOW, keep, {21}), "run-protected")
        self.assertEqual(module.artifact_keep_reason(old_artifact, NOW, keep, {21}), "")
        self.assertEqual(module.artifact_keep_reason(young_artifact, NOW, keep, {21}), "young")
        self.assertEqual(module.artifact_keep_reason(recently_updated, NOW, keep, {21}), "young")

        # End-to-end: partial artifact with old updated_at survives (protecting its parent run),
        # while a normal old artifact is deleted and a normal young artifact is kept.
        fake = FakeGitHub(
            runs=[run_(21, 60), run_(22, 60)],
            artifacts=[missing_created, null_created, artifact(308, 31, 22), artifact(309, 29, None)],
        )
        code, out = Env(fake).main(module=module)
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.artifacts), {300, 301, 309})
        self.assertEqual(set(fake.runs), {21})

    def test_collect_old_runs_uses_utc_cutoff_for_equivalent_instants_and_rejects_naive(self):
        module = load()
        expected_cutoff = (NOW - timedelta(days=module.RUN_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        before_cutoff = {
            **run_(401, 31),
            "created_at": "2026-11-02T23:59:59Z",
            "run_started_at": "2026-11-02T23:59:59Z",
            "updated_at": "2026-11-02T23:59:59Z",
        }
        at_cutoff = {
            **run_(402, 30),
            "created_at": "2026-11-03T00:00:00Z",
            "run_started_at": "2026-11-03T00:00:00Z",
            "updated_at": "2026-11-03T00:00:00Z",
        }
        after_cutoff = {
            **run_(403, 29),
            "created_at": "2026-11-03T04:00:00Z",
            "run_started_at": "2026-11-03T04:00:00Z",
            "updated_at": "2026-11-03T04:00:00Z",
        }

        for tz in (
            timezone.utc,
            timezone(timedelta(hours=8)),
            timezone(timedelta(hours=-5)),
            timezone(timedelta(hours=5, minutes=30)),
        ):
            when = NOW.astimezone(tz)
            seen_created = []
            fake = FakeGitHub(runs=[before_cutoff, at_cutoff, after_cutoff])

            def recording_transport(method, url, headers, _fake=fake, _seen=seen_created):
                query = parse_qs(urlparse(url).query)
                if "created" in query:
                    _seen.append(query["created"][0])
                return _fake(method, url, headers)

            client = module.Client(TOKEN, transport=recording_transport, sleep=lambda _: None)
            with self.subTest(tz=tz):
                items = module.collect_old_runs(client, REPO, when)
                self.assertEqual(seen_created, [f"<{expected_cutoff}"])
                self.assertEqual([item["id"] for item in items], [401])

        naive = NOW.replace(tzinfo=None)
        fake = FakeGitHub(runs=[before_cutoff])
        client = module.Client(TOKEN, transport=fake, sleep=lambda _: None)
        with self.assertRaises(ValueError):
            module.collect_old_runs(client, REPO, naive)
        with self.assertRaises(ValueError):
            module.run_keep_reason(before_cutoff, naive, module.Keep())
        with self.assertRaises(ValueError):
            module.artifact_keep_reason(artifact(410, 60, 401), naive, module.Keep(), {401})
        with self.assertRaises(ValueError):
            module.cache_keep_reason(cache(420, 10), naive)
        with self.assertRaises(ValueError):
            module.run(client, REPO, naive, module.Keep())
        self.assertEqual(fake.calls, [])

    def test_caches_not_accessed_for_7_days_are_deleted_master_included_when_stale(self):
        fake = FakeGitHub(caches=[cache(1, 8), cache(2, 6), cache(3, 8, "refs/heads/master"),
                                  cache(4, 1, "refs/heads/master"), cache(5, 30, "refs/pull/9/merge")])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(set(fake.caches), {2, 4})

    def test_fresh_master_cache_is_never_deleted_even_if_the_age_rule_regresses(self):
        module = load()
        self.assertEqual(module.cache_keep_reason(cache(1, 1, "refs/heads/master"), NOW), "master-fresh")
        self.assertEqual(module.cache_keep_reason(cache(2, 7.5, "refs/heads/master"), NOW), "")

    def test_listings_are_paginated(self):
        fake = FakeGitHub(runs=[run_(1000 + i, 90) for i in range(250)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.runs, {})

    def test_dry_run_deletes_nothing(self):
        fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(2, 90, 1)], caches=[cache(3, 30)])
        code, out = Env(fake).main("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("would delete run 1", out)
        self.assertFalse([c for c in fake.calls if c[0] == "DELETE"])

    def test_json_dry_run_only_reads_and_separates_planned_counts(self):
        for flag, args in ((" TrUe ", ()), ("false", ("--dry-run",))):
            fake = FakeGitHub(runs=[run_(101, 90)], artifacts=[artifact(102, 90, 101)], caches=[cache(103, 30)])
            code, out = Env(fake, RETENTION_DRY_RUN=flag).main("--json", *args)
            self.assertEqual(code, 0)
            self.assertEqual({method for method, _ in fake.calls}, {"GET"})
            report = json.loads(out)
            self.assertEqual(out, json.dumps(report, sort_keys=True) + "\n")
            self.assertTrue(report["dry_run"])
            self.assertEqual(report["would_delete"], {"artifacts": 1, "runs": 1, "caches": 1})
            self.assertEqual(report["deleted"], {"artifacts": 0, "runs": 0, "caches": 0})
            for private in (REPO, TOKEN, "101", "102", "103"):
                self.assertNotIn(private, out)

    def test_json_empty_lists_and_live_deletion(self):
        for runs in ([], [run_(1, 90)]):
            fake = FakeGitHub(runs=runs)
            code, out = Env(fake).main("--json")
            self.assertEqual(code, 0)
            report = json.loads(out)
            self.assertEqual(report["deleted"], {"artifacts": 0, "runs": len(runs), "caches": 0})
            self.assertEqual(sum(report["would_delete"].values()), 0)
            self.assertEqual(len(fake.deleted("runs")), len(runs))

    def test_json_usage_config_and_server_failures_are_redacted(self):
        for args, env, status, expected in (
            (("--json=private",), {}, 0, 2),
            (("--json", "--max-rounds", "private"), {}, 0, 2),
            (("--json",), {"RETENTION_DRY_RUN": "private"}, 0, 2),
            (("--json",), {}, 403, 1),
            (("--json",), {}, 429, 3),
        ):
            fake = FakeGitHub()
            headers = {"Retry-After": "86400"} if status == 429 else {}
            fake.canned[("GET", f"/repos/{REPO}/actions/runs")] = [(status, headers, b'{"message":"private"}')]
            with self.subTest(args=args, status=status), redirect_stderr(io.StringIO()) as err:
                code, out = Env(fake, **env).main(*args)
                self.assertEqual((code, err.getvalue()), (expected, ""))
                self.assertEqual(json.loads(out)["exit_code"], expected)
                self.assertNotIn("private", out)
                self.assertNotIn(REPO, out)
                self.assertEqual(len(fake.calls), int(bool(status)))

    def test_inconsistent_pages_abort_before_deleting(self):
        module = load()
        item = run_(1, 90)
        for pages in (
            [(1, [])], [(False, [])], [(0, [item])], [(1, [{"id": "bad/id"}])],
            [(2, [item]), (2, [])], [(2, [item]), (2, [item])], [(2, [item]), (1, [])],
        ):
            fake = FakeGitHub(artifacts=[artifact(2, 60, 1)])
            fake.canned[("GET", f"/repos/{REPO}/actions/runs")] = [
                (200, {}, json.dumps({"total_count": count, "workflow_runs": batch}).encode())
                for count, batch in pages
            ]
            with self.subTest(pages=pages), patch.object(module, "PER_PAGE", 1):
                self.assertEqual(Env(fake).main(module=module)[0], 1)
                self.assertEqual({method for method, _ in fake.calls}, {"GET"})

    def test_page_cap_requires_complete_listing_and_preserves_unseen_runs_artifacts(self):
        module = load()
        with patch.object(module, "PER_PAGE", 1), patch.object(module, "PAGE_CAP", 1):
            fake = FakeGitHub(runs=[run_(1, 90), run_(2, 90)], artifacts=[artifact(3, 60, 2)])
            self.assertEqual(Env(fake).main(module=module)[0], 1)
            self.assertEqual({method for method, _ in fake.calls}, {"GET"})
            fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(3, 60, 2)])
            self.assertEqual(Env(fake).main(module=module)[0], 0)
            self.assertEqual(fake.runs, {})
            self.assertIn(3, fake.artifacts)

    def test_incomplete_cache_listing_blocks_otherwise_eligible_deletions(self):
        fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(2, 90, 1)])
        fake.canned[("GET", f"/repos/{REPO}/actions/caches")] = [
            (200, {}, b'{"total_count":1,"actions_caches":[]}')
        ]
        code, out = Env(fake).main("--json")
        self.assertEqual(code, 1)
        self.assertEqual(sum(json.loads(out)["deleted"].values()), 0)
        self.assertEqual({method for method, _ in fake.calls}, {"GET"})

    def test_new_activity_during_deletions_protects_later_categories(self):
        class BusyGitHub(FakeGitHub):
            def __call__(self, method, url, headers):
                response = super().__call__(method, url, headers)
                if method == "DELETE" and "/artifacts/" in url:
                    self.runs[1]["status"] = "in_progress"
                if method == "DELETE" and "/runs/" in url:
                    self.caches[4]["last_accessed_at"] = ago(1)
                return response

        fake = BusyGitHub(runs=[run_(1, 90), run_(2, 90)], artifacts=[artifact(3, 90, 2)], caches=[cache(4, 90)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual((set(fake.runs), set(fake.caches)), ({1}, {4}))
        self.assertEqual(fake.artifacts, {})

    def test_filtered_search_repeats_only_after_real_progress(self):
        module = load()
        for args, expected in ((("--dry-run",), 1), ((), 2)):
            fake = FakeGitHub(runs=[run_(1, 90), run_(2, 90)])
            with patch.object(module, "PER_PAGE", 1), patch.object(module, "FILTERED_RUN_RESULTS", 1):
                code, out = Env(fake).main("--json", *args, module=module)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["would_delete" if args else "deleted"]["runs"], expected)
            self.assertEqual(len(fake.deleted("runs")), 0 if args else expected)

    def test_api_run_listing_cap_does_not_deadlock_or_drop_later_round_floor(self):
        module = load()

        class CappedRunsGitHub(FakeGitHub):
            def __init__(self, cap, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.cap = cap

            def __call__(self, method, url, headers):
                parsed = urlparse(url)
                if method == "GET" and parsed.path == f"/repos/{REPO}/actions/runs":
                    query = parse_qs(parsed.query)
                    items = list(self.runs.values())
                    if "created" in query:
                        cutoff = query["created"][0].lstrip("<")
                        items = [i for i in items if i["created_at"] < cutoff]
                    per, page = int(query["per_page"][0]), int(query["page"][0])
                    start = (page - 1) * per
                    # Simulate GitHub's 1,000-result cap: pages past the cap return [].
                    visible = items[:self.cap]
                    body = {"total_count": len(items), "workflow_runs": visible[start:start + per]}
                    self.calls.append((method, parsed.path))
                    self.auth.add(headers.get("Authorization"))
                    return 200, {}, json.dumps(body).encode()
                return super().__call__(method, url, headers)

        # Total runs (5) and old runs (4) both exceed the simulated cap (2).
        # Run 50 is the sole green run of workflow 99 and only appears in round 1.
        fake = CappedRunsGitHub(
            2,
            runs=[
                verified(10, 2, 42),
                run_(20, 90),
                run_(30, 90),
                verified(40, 80, 42),
                verified(50, 95, 99),
            ],
        )
        with patch.object(module, "PER_PAGE", 1), patch.object(module, "FILTERED_RUN_RESULTS", 2):
            code, out = Env(fake).main("--json", module=module)
        self.assertEqual(code, 0, out)
        report = json.loads(out)
        self.assertEqual(report["errors"], 0)
        self.assertEqual(report["deleted"]["runs"], 3)
        # Recent green 10 (workflow 42) and sole green 50 (workflow 99) survive;
        # old failures 20/30 and superseded green 40 are deleted.
        self.assertEqual(set(fake.runs), {10, 50})

    def test_post_delete_stale_total_count_finishes_run_pruning_and_prunes_caches(self):
        class LaggingSearchIndexGitHub(FakeGitHub):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.saw_run_delete = False

            def __call__(self, method, url, headers):
                if method == "DELETE" and "/runs/" in url:
                    self.saw_run_delete = True
                status, resp_headers, body = super().__call__(method, url, headers)
                if self.saw_run_delete and method == "GET" and (
                    url.endswith("/actions/runs") or "/actions/runs?" in url
                ):
                    payload = json.loads(body)
                    # Simulate GitHub search-index lag after round_no=0 deletes runs:
                    # total_count still reflects pre-delete count while fewer live items return.
                    payload["total_count"] = len(payload["workflow_runs"]) + 14
                    body = json.dumps(payload).encode()
                return status, resp_headers, body

        kept_green = verified(10, 60, 501)
        fake = LaggingSearchIndexGitHub(
            runs=[run_(1, 90), run_(2, 45), kept_green],
            caches=[cache(301, 14), cache(302, 2, "refs/heads/master")],
        )
        code, out = Env(fake).main("--json")
        self.assertEqual(code, 0, out)
        report = json.loads(out)
        self.assertEqual(report["errors"], 0)
        self.assertEqual(report["deleted"], {"artifacts": 0, "runs": 2, "caches": 1})
        self.assertEqual(set(fake.runs), {10})
        self.assertEqual(set(fake.caches), {302})

    def test_verified_floor_protects_latest_success_and_latest_available_artifact_per_workflow(self):
        runs = [
            verified(1, 100, 42, updated=35),
            verified(2, 60, 42),
            verified(3, 80, 42),
            {**verified(4, 31, 42), "conclusion": "failure"},
            verified(5, 75, 43),
            verified(6, 75, 43),
            verified(7, 70, 44),
            verified(8, 2, 44),
            {**run_(9, 90), "conclusion": "success"},
        ]
        artifacts = [
            {**artifact(11, 60, 2), "expired": True},
            artifact(12, 80, 3),
            artifact(13, 31, 4),
            artifact(14, 75, 5),
            artifact(15, 75, 6),
            artifact(16, 76, 6),
            artifact(17, 70, 7),
            artifact(18, 2, 8),
            artifact(19, 90, 9),
        ]
        fake = FakeGitHub(runs=runs, artifacts=artifacts, caches=[cache(99, 20)])
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        # Workflow 42: run 1 is newest by updated_at (35d), run 3 owns newest non-expired artifact (12);
        # Workflow 43: run 6 wins tie-break by id over run 5;
        # Workflow 44: run 8 (2d) is newest green so old run 7 (70d) and artifact 17 are deleted;
        # Run 9: unknown workflow_id with conclusion=success is protected fail-closed.
        self.assertEqual(set(fake.runs), {1, 3, 6, 8, 9})
        self.assertEqual(set(fake.artifacts), {12, 15, 16, 18, 19})
        self.assertEqual(fake.caches, {})

    def test_every_call_is_preceded_by_a_pause_and_the_token_never_leaks(self):
        fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(2, 90, 1)], caches=[cache(3, 30)])
        env = Env(fake)
        code, out = env.main()
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(len(env.sleeps), len(fake.calls))
        self.assertTrue(all(delay > 0 for delay in env.sleeps))
        self.assertEqual(fake.auth, {f"Bearer {TOKEN}"})
        self.assertNotIn(TOKEN, out)

    def test_delete_of_an_already_gone_item_is_success_and_hard_failure_is_counted(self):
        fake = FakeGitHub(runs=[run_(1, 90), run_(2, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(404, {}, b"{}")]
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/2")] = [(422, {}, b'{"message":"nope"}')]
        code, out = Env(fake).main()
        self.assertEqual(code, 1, out)
        self.assertIn("already gone", out)
        attempts = fake.deleted("runs")
        self.assertIn(f"/repos/{REPO}/actions/runs/2", attempts)
        self.assertEqual(attempts.count(f"/repos/{REPO}/actions/runs/2"), 1, "a hard failure is not retried")

    def test_429_is_retried_after_the_server_wait(self):
        fake = FakeGitHub(runs=[run_(1, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(429, {"Retry-After": "7"}, b"{}")]
        env = Env(fake)
        code, out = env.main()
        self.assertEqual(code, 0, out)
        self.assertIn(7.0, env.sleeps)
        self.assertEqual(len(fake.deleted("runs")), 2)
        self.assertEqual(fake.runs, {})

    def test_403_rate_limit_is_retried_but_plain_403_is_not(self):
        limited = FakeGitHub(runs=[run_(1, 90)])
        limited.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [
            (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 5)}, b"{}")]
        code, out = Env(limited).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(limited.runs, {})
        plain = FakeGitHub(runs=[run_(1, 90)])
        plain.canned[("GET", f"/repos/{REPO}/actions/runs")] = [
            (403, {}, b'{"message":"Resource not accessible by integration"}')]
        code, out = Env(plain).main()
        self.assertEqual(code, 1, out)
        self.assertEqual(len([c for c in plain.calls if c[0] == "GET"]), 1)

    def test_persistent_rate_limit_stops_the_run_with_exit_3(self):
        module = load()
        fake = FakeGitHub(runs=[run_(1, 90), run_(2, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(429, {"Retry-After": "1"}, b"{}")] * 10
        env = Env(fake)
        code, out = env.main(module=module)
        self.assertEqual(code, 3, out)
        self.assertEqual(len(fake.deleted("runs")), module.ATTEMPTS + 1)
        self.assertIn(2, fake.runs, "no further deletion once stopped")

    def test_rate_limit_wait_beyond_the_cap_stops_instead_of_sleeping(self):
        fake = FakeGitHub(runs=[run_(1, 90)])
        fake.canned[("GET", f"/repos/{REPO}/actions/runs")] = [(429, {"Retry-After": "86400"}, b"{}")]
        env = Env(fake)
        code, _ = env.main()
        self.assertEqual(code, 3)
        self.assertNotIn(86400.0, env.sleeps)

    def test_server_errors_are_retried_with_backoff(self):
        fake = FakeGitHub(runs=[run_(1, 90)])
        fake.canned[("DELETE", f"/repos/{REPO}/actions/runs/1")] = [(502, {}, b""), (0, {}, b"")]
        code, out = Env(fake).main()
        self.assertEqual(code, 0, out)
        self.assertEqual(fake.runs, {})

    def test_malformed_configuration_aborts_before_any_call(self):
        for env in ({"KEEP_RUN_IDS": "12,abc"}, {"KEEP_SHAS": "zz"}, {"KEEP_SHAS": "abc"},
                    {"GITHUB_TOKEN": ""}, {"GITHUB_REPOSITORY": "not-a-repo"},
                    {"GITHUB_API_URL": "http://api.github.com"}):
            with self.subTest(env=env):
                fake = FakeGitHub(runs=[run_(1, 90)])
                code, _ = Env(fake, **env).main()
                self.assertEqual(code, 2)
                self.assertEqual(fake.calls, [])

    def test_budget_bounds_deletions_per_invocation(self):
        fake = FakeGitHub(runs=[run_(i, 90) for i in range(1, 8)])
        code, out = Env(fake).main("--max-deletes", "3")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(fake.runs), 4)

    def test_workflow_grants_only_the_narrow_token_scopes_and_no_pat(self):
        text = (ROOT / ".github/workflows/retention.yml").read_text()
        self.assertNotIn("YUETO_CI_PAT", text)
        self.assertEqual(set(re.findall(r"secrets\.(\w+)", text)), {"GITHUB_TOKEN"})
        expected = {"actions", "packages"} if (ROOT / "scripts/ghcr-retention.py").exists() else {"actions"}
        self.assertEqual(set(re.findall(r"^\s+(\w+): (?:write|admin)$", text, re.M)), expected)

    def test_the_script_really_executes_as_a_program(self):
        # importlib-based tests stay green if the __main__ guard is removed; run the file itself.
        result = subprocess.run([sys.executable, str(SCRIPT)], env={"PATH": "/usr/bin:/bin"}, text=True,
                                capture_output=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("GITHUB_TOKEN is required", result.stderr)


class MutationChecks(unittest.TestCase):
    """The guards must be load-bearing: neutralise each and the kept item is deleted."""

    def test_kept_run_id_is_deleted_when_the_keep_guard_is_removed(self):
        module = load()
        module.Keep.run_kept = lambda self, run_id, sha: ""
        fake = FakeGitHub(runs=[run_(10, 90)], artifacts=[artifact(100, 90, 10)])
        Env(fake, KEEP_RUN_IDS="10").main(module=module)
        self.assertEqual((fake.runs, fake.artifacts), ({}, {}))

    def test_incomplete_run_is_deleted_when_the_status_guard_is_removed(self):
        module = load()
        real = module.run_keep_reason
        module.run_keep_reason = lambda run, now, keep: real({**run, "status": "completed"}, now, keep)
        fake = FakeGitHub(runs=[run_(4, 90, status="in_progress")])
        Env(fake).main(module=module)
        self.assertEqual(fake.runs, {})

    def test_old_items_survive_when_the_age_rule_is_inverted(self):
        module = load()
        module.RUN_RETENTION_DAYS = 100000
        fake = FakeGitHub(runs=[run_(1, 90)], artifacts=[artifact(2, 90, 1)])
        Env(fake).main(module=module)
        self.assertEqual(set(fake.runs), {1})
        self.assertEqual(set(fake.artifacts), {2})


if __name__ == "__main__":
    unittest.main()
