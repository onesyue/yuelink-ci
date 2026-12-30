"""Regression checks for the release cache warmer's toolchains and trust boundary."""

import re
import unittest
from pathlib import Path

from scripts import release_cache_plan as plan


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/nightly.yml"
XCODE_PATH = "format('/Applications/Xcode_{0}.app/Contents/Developer', needs.plan.outputs.xcode)"


class WarmReleaseCachesZizmorTest(unittest.TestCase):
    def setUp(self):
        self.workflow = WORKFLOW.read_text(encoding="utf-8")
        self.steps = dict(plan.steps(self.workflow))
        self.build_core = self.steps["Build exact native core and service inputs"]

    def test_workflow_does_not_append_to_github_env(self):
        self.assertNotRegex(self.workflow, r'''>>\s*["']?\$(?:GITHUB_ENV\b|\{GITHUB_ENV\})''')

    def test_apple_core_receives_checked_xcode_path(self):
        select = self.steps["Select canonical Xcode for Apple core"]
        self.assertEqual(plan.field(select, "if"), "runner.os == 'macOS'")
        self.assertEqual(plan.field(select, "DEVELOPER_DIR"), "${{ " + XCODE_PATH + " }}")
        self.assertIn('test -d "$DEVELOPER_DIR"', plan.field(select, "run").splitlines())
        self.assertEqual(
            plan.field(self.build_core, "DEVELOPER_DIR"),
            "${{ runner.os == 'macOS' && " + XCODE_PATH + " || '' }}",
        )

    def test_android_build_steps_export_both_ndk_variables_before_build_tools(self):
        install = self.steps["Install canonical NDK"]
        self.assertEqual(plan.field(install, "NDK"), "${{ needs.plan.outputs.ndk }}")
        self.assertIn('sdkmanager "ndk;$NDK"', plan.field(install, "run").splitlines())
        for step in (self.build_core, self.steps["Resolve Android dependencies without signing or packaging"]):
            with self.subTest(step=step.splitlines()[0].strip()):
                self.assertEqual(plan.field(step, "NDK"), "${{ needs.plan.outputs.ndk }}")
                run = plan.field(step, "run")
                exports = (
                    'export ANDROID_NDK_HOME="$ANDROID_SDK_ROOT/ndk/$NDK"\n'
                    'export ANDROID_NDK="$ANDROID_NDK_HOME"'
                )
                if step == self.build_core:
                    exports = 'if [ "$PLATFORM" = android ]; then\n' + exports + '\nfi'
                else:
                    self.assertIn("matrix.platform == 'android'", plan.field(step, "if"))
                self.assertIn(exports + '\nflutter pub get --enforce-lockfile', run)

    def test_warm_requires_master_and_manual_dispatch_or_healthy_manifest_cron(self):
        self.assertRegex(
            self.workflow,
            r"(?m)^on:\n  workflow_run:[^\n]*\n"
            r"    workflows: \[\"Build YueLink\"\]\n    types: \[completed\]\n",
        )
        header = self.workflow.split("\njobs:\n", 1)[0]
        self.assertNotIn('"Source attestation"', header)
        self.assertIn("    - cron: '17 1 * * *'\n", header)
        self.assertNotIn("    - cron: '17 2 * * *'\n", header)
        self.assertNotIn("\n    branches:", self.workflow)
        manifest_match = re.search(
            r"(?m)^  manifest_check:\n    if: >-\n((?:      [^\n]+\n)+)",
            self.workflow,
        )
        if manifest_match is None:
            self.fail("manifest_check must declare an explicit schedule condition")
        self.assertIn("github.event.schedule == '17 1 * * *'", " ".join(manifest_match[1].split()))
        match = re.search(
            r"(?m)^  plan:\n    needs: \[manifest_check\]\n    if: >-\n((?:      [^\n]+\n)+)",
            self.workflow,
        )
        if match is None:
            self.fail("warm-up plan must depend on manifest health")
        self.assertEqual(
            " ".join(match[1].split()),
            "!cancelled() && github.ref == 'refs/heads/master' && "
            "((github.event_name == 'workflow_dispatch' && inputs.version == '' && inputs.source_commit != '') || "
            "(github.event_name == 'schedule' && github.event.schedule == '17 1 * * *' && "
            "needs.manifest_check.result == 'success' && needs.manifest_check.outputs.promoted_source != ''))",
        )
        self.assertIn("\n  warm:\n    if: github.ref == 'refs/heads/master'\n", self.workflow)
        self.assertIn("\n    needs: [plan]\n", self.workflow.split("\n  warm:\n", 1)[1])

    def test_workflow_checks_out_full_source_commit_from_validated_input(self):
        derive = self.steps["Derive source, platform matrix and toolchains from canonical workflows"]
        run = plan.field(derive, "run") or ""
        self.assertEqual(plan.field(derive, "SOURCE_SHA"), "${{ inputs.source_commit }}")
        self.assertEqual(plan.field(derive, "PROMOTED_SOURCE_SHA"), "${{ needs.manifest_check.outputs.promoted_source }}")
        self.assertIn('python3 scripts/release_cache_plan.py plan --source-sha "$SOURCE_SHA"', run)
        self.assertIn(
            'if [[ "$GITHUB_EVENT_NAME" == schedule ]]; then\n'
            'python3 scripts/release_cache_plan.py plan --source-sha "$PROMOTED_SOURCE_SHA" --platform android\n'
            'else',
            run,
        )
        self.assertIn("\n      source_sha: ${{ steps.plan.outputs.source_sha }}\n", self.workflow)
        checkout = self.steps["Checkout exact attested source"]
        self.assertEqual(plan.field(checkout, "ref"), "${{ needs.plan.outputs.source_sha }}")

        sha = "a" * 40
        self.assertEqual(plan.source_sha("", sha), sha)
        self.assertEqual(plan.source_sha("Source attestation " + sha, ""), sha)
        for invalid in (sha[:-1], sha + "a", sha.upper(), sha + " extra"):
            with self.subTest(source_sha=invalid), self.assertRaises(plan.PlanError):
                plan.source_sha("", invalid)
            with self.subTest(title=invalid), self.assertRaises(plan.PlanError):
                plan.source_sha("Source attestation " + invalid, "")

    def test_schedule_gets_source_from_already_verified_manifest(self):
        self.assertIn("promoted_source: ${{ steps.check.outputs.promoted_source }}", self.workflow)
        health = plan.field(self.steps["Validate live update.json freshness"], "run") or ""
        verify = 'if ! python3 scripts/verify-update-manifest.py "$tmp"; then'
        extract = 'source_commit="$(jq -r \'.sourceCommit // empty\' "$tmp")"'
        export = "printf 'promoted_source=%s\\n' \"$source_commit\" >> \"$GITHUB_OUTPUT\""
        self.assertIn(verify, health)
        self.assertLess(health.index(verify), health.index(extract))
        self.assertIn(
            extract + '\nif [[ "$source_commit" =~ ^[0-9a-f]{40}$ ]]; then\n' + export, health,
        )
