"""Scheduled workflows must not share a cron with each other or with heavy yueto-ci jobs.

The sibling schedules are pinned here. This repository's CI checkout does not
contain yueto-ci, and a missing sibling must not make the guard skip.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
NIGHTLY = WORKFLOWS / "nightly.yml"

# Exact yueto-ci expressions. alert-chain-deadman uses `17,47 * * * *`, which
# is a different expression from a once-daily minute-17 slot, so it is not here.
YUETO_CI_HEAVY_CRONS = frozenset({
    "17 2 * * *",  # image-rescan.yml
    "17 3 * * *",  # weekly-vuln-sbom.yml
    "17 3 * * 1",  # weekly-vuln-sbom.yml
    "17 4 * * *",  # weekly-scan-deadman.yml
    "23 4 * * 0",  # retention.yml
    "30 16 * * *",  # yueops-master-validate.yml
    "7 * * * *",  # yueops-master-validate.yml
})
MANIFEST_CRON = "17 1 * * *"
AUDIT_CRON = "30 18 * * *"
IMAGE_RESCAN_CRON = "17 2 * * *"
CRON_LINE = re.compile(
    r"^[ \t]*-[ \t]*cron:[ \t]*(?:'([^']+)'|\"([^\"]+)\"|(\S+))[ \t]*(?:#.*)?$"
)


def scheduled_crons() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = CRON_LINE.match(line)
            if match is None:
                continue
            found.append((path.name, next(group for group in match.groups() if group)))
    return found


def minutes_after_midnight(cron: str) -> int:
    minute, hour, day, month, weekday = cron.split()
    if not (minute.isdecimal() and hour.isdecimal() and day == "*" and month == "*" and weekday == "*"):
        raise AssertionError(f"expected a daily cron, got {cron}")
    minute_i, hour_i = int(minute), int(hour)
    if minute_i > 59 or hour_i > 23:
        raise AssertionError(f"invalid daily cron {cron}")
    return hour_i * 60 + minute_i


class ScheduledWorkflowCollisionTests(unittest.TestCase):
    def test_crons_are_unique_and_avoid_heavy_yueto_ci_slots(self) -> None:
        found = scheduled_crons()
        self.assertGreaterEqual(len(found), 3, found)
        expressions = [expression for _name, expression in found]
        self.assertEqual(sorted(expressions), sorted(set(expressions)), found)
        overlap = sorted(set(expressions) & YUETO_CI_HEAVY_CRONS)
        self.assertEqual(overlap, [])
        self.assertIn(("nightly.yml", MANIFEST_CRON), found)
        self.assertIn(("nightly.yml", AUDIT_CRON), found)
        self.assertIn(("retention.yml", "47 4 * * 0"), found)

    def test_manifest_warm_ends_before_image_rescan_and_does_not_open_the_audit(self) -> None:
        text = NIGHTLY.read_text(encoding="utf-8")
        warm = re.search(r"(?m)^  warm:\n(?:    .+\n)*?    timeout-minutes: (\d+)\n", text)
        self.assertIsNotNone(warm, "warm job must declare timeout-minutes")
        assert warm is not None
        timeout = int(warm.group(1))
        self.assertEqual(timeout, 45)
        start = minutes_after_midnight(MANIFEST_CRON)
        rescan = minutes_after_midnight(IMAGE_RESCAN_CRON)
        self.assertLess(start + timeout, rescan)

        manifest_if = re.search(
            r"(?m)^  manifest_check:\n    if: >-\n((?:      .+\n)+)",
            text,
        )
        plan_if = re.search(
            r"(?m)^  plan:\n    needs: \[manifest_check\]\n    if: >-\n((?:      .+\n)+)",
            text,
        )
        audit_if = re.search(
            r"(?m)^  audit:\n(?:    .+\n)*?    if: >-\n((?:      .+\n)+)",
            text,
        )
        self.assertIsNotNone(manifest_if)
        self.assertIsNotNone(plan_if)
        self.assertIsNotNone(audit_if)
        assert manifest_if is not None and plan_if is not None and audit_if is not None
        for block in (manifest_if.group(1), plan_if.group(1)):
            self.assertIn(f"github.event.schedule == '{MANIFEST_CRON}'", block)
            self.assertNotIn(IMAGE_RESCAN_CRON, block)
        self.assertIn(f"github.event.schedule == '{AUDIT_CRON}'", audit_if.group(1))
        self.assertNotIn(MANIFEST_CRON, audit_if.group(1))
        self.assertNotIn(IMAGE_RESCAN_CRON, audit_if.group(1))


if __name__ == "__main__":
    unittest.main()
