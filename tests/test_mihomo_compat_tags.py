"""Offline version-order and redacted diagnostics for the standalone checker."""

import json
import tempfile
import unittest
from pathlib import Path

from tests.test_mihomo_upgrade_compat import (
    build_fork,
    git,
    load_checker,
    populated_source,
    run_checker,
    sha,
    valid_ledger,
    write_json,
)


def ledger_for(stable, latest, base=100):
    ledger = valid_ledger()
    upstream = ledger["upstream"]
    upstream.update(stable_tag=stable, latest_stable_tag=latest, base=sha(base))
    del upstream["assessment_compare_url"]
    return ledger


class MihomoTagTests(unittest.TestCase):
    def setUp(self):
        self.checker = load_checker()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "private-ledger.json"

    def rejection(self, *args, reason, stage="ledger", flag="--json"):
        result = run_checker(flag, *args)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertNotIn("private", result.stdout)
        self.assertNotIn(str(self.root), result.stdout)
        report = json.loads(result.stdout)
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["counts"][stage + "_rejected"], 1)
        self.assertEqual(report["reason"], reason)

    def test_only_canonical_stable_tags(self):
        for value in (
            None, True, 123, [], {}, "", "1.2.3", "V1.2.3", "v1.2", "v1.2.3.4",
            "v01.2.3", "v1.02.3", "v1.2.03", "v1.２.3", " v1.2.3", "v1.2.3\n",
            "v1.2.3-rc.1", "v1.2.3+build", "refs/tags/v1.2.3",
        ):
            with self.subTest(value=value), self.assertRaisesRegex(
                self.checker.CompatError, "stable_tag"
            ):
                self.checker.inspect(ledger_for(value, "v2.0.0"))

    def test_numeric_order_and_equal_assessment(self):
        for stable, latest in (
            ("v0.0.0", "v0.0.0"), ("v1.9.99", "v1.10.0"),
            ("v1.10.9", "v1.10.10"), ("v9.99.0", "v10.0.0"),
            ("v1.0." + "9" * 5000, "v2.0.0"),
        ):
            with self.subTest(stable=stable[:20]):
                self.checker.inspect(ledger_for(stable, latest))

    def test_older_assessment_and_invalid_tags_are_distinct_and_redacted(self):
        for stable, latest, reason in (
            ("v1.10.0", "v1.9.99", "latest_stable_tag_older_than_stable"),
            ("v1.2.3-private", "v1.2.3", "invalid_stable_tag"),
            ("v1.2.3", "private", "invalid_latest_stable_tag"),
        ):
            with self.subTest(reason=reason):
                write_json(self.path, ledger_for(stable, latest))
                self.rejection("--ledger", self.path, reason=reason)

    def test_compare_url_requires_exact_ordered_release_endpoints(self):
        ledger = valid_ledger()
        upstream = ledger["upstream"]
        url = upstream["assessment_compare_url"]
        upstream["assessment_compare_url"] = url + "?expand=1"
        self.checker.inspect(ledger)
        for value in (
            None, "", False, url + "0", url + "-rc", url.replace(".31...", ".310..."),
            url.replace(".31...v1.19.34", ".34...v1.19.31"),
            "https://example.invalid/?private=" + url,
        ):
            with self.subTest(value=value), self.assertRaisesRegex(
                self.checker.CompatError, "assessment_compare_url"
            ):
                upstream["assessment_compare_url"] = value
                self.checker.inspect(ledger)
        write_json(self.path, ledger)
        self.rejection("--ledger", self.path, reason="assessment_compare_url_mismatch")

    def test_transition_preserves_binding_and_advances_numerically(self):
        previous = ledger_for("v1.9.1", "v1.10.0")
        self.checker.validate_transition(previous, previous)
        self.checker.validate_transition(ledger_for("v1.10.0", "v1.10.0", 101), previous)
        old = self.root / "previous.json"
        write_json(old, previous)
        for tag, base, reason in (
            ("v1.8.99", 101, "stable_tag_downgrade"),
            ("v1.9.1", 101, "stable_tag_base_changed"),
            ("v1.10.0", 100, "stable_tag_advanced_without_rebase"),
        ):
            with self.subTest(reason=reason):
                write_json(self.path, ledger_for(tag, "v1.10.0", base))
                self.rejection("--ledger", self.path, "--previous-ledger", old,
                               stage="transition", reason=reason, flag="--summary-json")

    def test_source_floor_uses_the_same_tag_parser_and_redacted_codes(self):
        fork = build_fork(self.root)
        source = populated_source(self.root / "private-source", fork)
        for tag, reason in (
            ("v1.019.31", "invalid_floor_stable_tag"),
            ("v1.19.31", "floor_base_mismatch"),
        ):
            with self.subTest(tag=tag):
                write_json(self.path, {**fork["floor"], "stable_tag": tag, "base": fork["assessed"]})
                self.rejection("--source-root", source, "--floor", self.path,
                               stage="source", reason=reason)

    def test_ledger_only_does_not_claim_patch_verification(self):
        write_json(self.path, valid_ledger())
        result = run_checker("--ledger", self.path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("history and patch floor unchecked", result.stdout)

    def test_failed_tag_fetch_does_not_expose_git_output(self):
        fork = build_fork(self.root / "private-upstream")
        source = populated_source(self.root, fork)
        donor = fork["mihomo"]
        git(donor, "tag", "-d", "v1.19.31")
        git(source / "core/mihomo", "config", f"url.{donor.as_uri()}.insteadOf", self.checker.UPSTREAM_URL)
        self.rejection("--source-root", source, "--fetch-ci-history",
                       stage="source", reason="stable_tag_fetch_failed")


if __name__ == "__main__":
    unittest.main()
