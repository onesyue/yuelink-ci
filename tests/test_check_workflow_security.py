"""Static workflow security and supply-chain pin policy contract tests."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_workflow_security as gate  # noqa: E402

SHA_A = "3d3c42e5aac5ba805825da76410c181273ba90b1"
SHA_B = "9000827ccba6bdab643e8b6fd33ac0654aef8333"
SHA_C = "cf430e030ddbb5b0abf93d22962f4752f3646cd9"

VALID_WORKFLOW = f"""\
name: Sample
on:
  workflow_dispatch: {{}}
permissions:
  contents: read
jobs:
  verify:
    runs-on: ubuntu-24.04
    timeout-minutes: 10
    steps:
      - name: Checkout source
        uses: actions/checkout@{SHA_A}
        with:
          persist-credentials: false
      - name: Download receipt
        continue-on-error: false
        uses: actions/download-artifact@{SHA_B}
        with:
          name: gate-receipt
          path: receipts
          digest-mismatch: error
      - name: Run check via env
        env:
          INPUT_REF: ${{{{ github.sha }}}}
        run: |
          set -euo pipefail
          test -n "$INPUT_REF"
      - name: Upload output
        uses: actions/upload-artifact@{SHA_C}
        with:
          name: gate-output
          path: receipts
          retention-days: 14
"""


class WorkflowSecurityPolicyTests(unittest.TestCase):
    def _run_fixture(
        self,
        workflows: dict[str, str],
        actions: dict[str, str] | None = None,
    ) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wf_dir = root / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            for name, content in workflows.items():
                (wf_dir / name).write_text(content, encoding="utf-8")
            if actions:
                for rel, content in actions.items():
                    dest = root / ".github" / "actions" / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(content, encoding="utf-8")
            return gate.check_repo(root)

    def test_live_repository_workflows_and_actions_pass_all_invariants(self) -> None:
        report = gate.check_repo(ROOT)
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["errors"], [])
        self.assertGreaterEqual(report["workflows"], 12)
        self.assertGreaterEqual(report["actions"], 1)
        self.assertGreaterEqual(report["uses"], 90)
        self.assertGreaterEqual(report["checkouts"], 15)
        self.assertGreaterEqual(report["downloads"], 5)
        self.assertGreaterEqual(report["uploads"], 10)
        self.assertGreaterEqual(report["runs"], 50)

        entry = (ROOT / "scripts/check-policy.sh").read_text(encoding="utf-8")
        self.assertIn("python3 scripts/check_workflow_security.py", entry)

    def test_valid_fixture_passes_and_cli_emits_clean_json(self) -> None:
        report = self._run_fixture({"sample.yml": VALID_WORKFLOW})
        self.assertTrue(report["ok"], report["errors"])
        with tempfile.TemporaryDirectory() as tmp:
            wf = Path(tmp) / "sample.yml"
            wf.write_text(VALID_WORKFLOW, encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "check_workflow_security.py"), "--json", str(wf)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["ok"])

    def test_unpinned_or_malformed_uses_fail_closed(self) -> None:
        bad_refs = (
            "actions/checkout@v7",
            "actions/checkout@master",
            "actions/checkout@3d3c42e5",
            "actions/checkout@" + ("0" * 40),
            "actions/checkout@" + ("A" * 40),
            "./.github/actions/setup-flutter",
            "docker://alpine:3.20",
        )
        for bad_ref in bad_refs:
            with self.subTest(bad_ref=bad_ref):
                mutated = VALID_WORKFLOW.replace(f"actions/checkout@{SHA_A}", bad_ref, 1)
                report = self._run_fixture({"sample.yml": mutated})
                self.assertFalse(report["ok"])
                codes = {err["code"] for err in report["errors"]}
                self.assertIn("unpinned_action", codes)

        missing_reusable = (
            "name: Caller\non: {workflow_dispatch: {}}\njobs:\n  call:\n"
            "    uses: ./.github/workflows/missing.yml\n"
        )
        report = self._run_fixture({"caller.yml": missing_reusable})
        self.assertFalse(report["ok"])
        self.assertIn("unpinned_action", {err["code"] for err in report["errors"]})

    def test_checkout_requires_persist_credentials_false(self) -> None:
        mutations = (
            VALID_WORKFLOW.replace(
                "        with:\n          persist-credentials: false\n",
                "",
                1,
            ),
            VALID_WORKFLOW.replace("persist-credentials: false", "persist-credentials: true", 1),
            VALID_WORKFLOW.replace("persist-credentials: false", "persist-credentials: 'false'", 1),
        )
        for idx, mutated in enumerate(mutations):
            with self.subTest(case=idx):
                report = self._run_fixture({"sample.yml": mutated})
                self.assertFalse(report["ok"])
                self.assertIn(
                    "checkout_persist_credentials",
                    {err["code"] for err in report["errors"]},
                )

    def test_download_artifact_requires_digest_mismatch_error_and_fatal_verdict(self) -> None:
        mutations = (
            (
                VALID_WORKFLOW.replace("          digest-mismatch: error\n", "", 1),
                "download_digest_mismatch",
            ),
            (
                VALID_WORKFLOW.replace("digest-mismatch: error", "digest-mismatch: warn", 1),
                "download_digest_mismatch",
            ),
            (
                VALID_WORKFLOW.replace("continue-on-error: false", "continue-on-error: true", 1),
                "download_continue_on_error",
            ),
        )
        for mutated, expected_code in mutations:
            with self.subTest(expected=expected_code):
                report = self._run_fixture({"sample.yml": mutated})
                self.assertFalse(report["ok"])
                self.assertIn(expected_code, {err["code"] for err in report["errors"]})

    def test_job_continue_on_error_cannot_ignore_required_download(self) -> None:
        def with_job_coe(value: str) -> str:
            return VALID_WORKFLOW.replace(
                "    timeout-minutes: 10\n",
                f"    timeout-minutes: 10\n    continue-on-error: {value}\n",
                1,
            )

        for value in ("true", "'true'", "'false'", "${{ true }}"):
            with self.subTest(value=value):
                report = self._run_fixture({"sample.yml": with_job_coe(value)})
                self.assertFalse(report["ok"])
                self.assertIn(
                    "download_continue_on_error",
                    {err["code"] for err in report["errors"]},
                )

        explicit_false = self._run_fixture({"sample.yml": with_job_coe("false")})
        self.assertTrue(explicit_false["ok"], explicit_false["errors"])

        no_download = with_job_coe("true").replace(
            "      - name: Download receipt\n"
            "        continue-on-error: false\n"
            f"        uses: actions/download-artifact@{SHA_B}\n"
            "        with:\n"
            "          name: gate-receipt\n"
            "          path: receipts\n"
            "          digest-mismatch: error\n",
            "",
            1,
        )
        untouched = self._run_fixture({"sample.yml": no_download})
        self.assertTrue(untouched["ok"], untouched["errors"])

        optional = (
            "name: Validate\n"
            "on: {workflow_dispatch: {}}\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  coverage_join:\n"
            "    runs-on: ubuntu-24.04\n"
            "    continue-on-error: true\n"
            "    steps:\n"
            "      - name: Download coverage shards\n"
            "        continue-on-error: true\n"
            f"        uses: actions/download-artifact@{SHA_B}\n"
            "        with:\n"
            "          digest-mismatch: error\n"
        )
        optional_report = self._run_fixture({"validate.yml": optional})
        self.assertTrue(optional_report["ok"], optional_report["errors"])

        inner = (
            "name: Inner\n"
            "on: {workflow_call: {}}\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  fetch:\n"
            "    runs-on: ubuntu-24.04\n"
            "    steps:\n"
            "      - name: Download receipt\n"
            f"        uses: actions/download-artifact@{SHA_B}\n"
            "        with:\n"
            "          digest-mismatch: error\n"
        )
        caller = (
            "name: Caller\n"
            "on: {workflow_dispatch: {}}\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  call:\n"
            "    continue-on-error: true\n"
            "    uses: ./.github/workflows/inner.yml\n"
        )
        called = self._run_fixture({"inner.yml": inner, "caller.yml": caller})
        self.assertFalse(called["ok"])
        self.assertEqual(
            [err for err in called["errors"] if err.get("name") == "inner.yml"],
            [],
        )
        self.assertIn(
            "download_continue_on_error",
            {err["code"] for err in called["errors"] if err.get("name") == "caller.yml"},
        )

        optional_caller = (
            "name: Caller\n"
            "on: {workflow_dispatch: {}}\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  call:\n"
            "    continue-on-error: true\n"
            "    uses: ./.github/workflows/validate.yml\n"
        )
        optional_called = self._run_fixture(
            {"validate.yml": optional, "caller.yml": optional_caller},
        )
        self.assertTrue(optional_called["ok"], optional_called["errors"])

        plan = (
            "name: Plan\n"
            "on: {workflow_call: {}}\n"
            "permissions:\n"
            "  contents: read\n"
            "jobs:\n"
            "  plan:\n"
            "    runs-on: ubuntu-24.04\n"
            "    steps:\n"
            "      - name: Show ref\n"
            "        run: echo ok\n"
        )
        plan_caller = caller.replace(
            "./.github/workflows/inner.yml",
            "./.github/workflows/plan.yml",
            1,
        )
        allowed = self._run_fixture({"plan.yml": plan, "caller.yml": plan_caller})
        self.assertTrue(allowed["ok"], allowed["errors"])

    def test_upload_artifact_requires_explicit_positive_integer_retention_days(self) -> None:
        mutations = (
            VALID_WORKFLOW.replace("          retention-days: 14\n", "", 1),
            VALID_WORKFLOW.replace("retention-days: 14", "retention-days: 0", 1),
            VALID_WORKFLOW.replace("retention-days: 14", "retention-days: -3", 1),
            VALID_WORKFLOW.replace("retention-days: 14", "retention-days: '14'", 1),
        )
        for idx, mutated in enumerate(mutations):
            with self.subTest(case=idx):
                report = self._run_fixture({"sample.yml": mutated})
                self.assertFalse(report["ok"])
                self.assertIn(
                    "upload_retention_days",
                    {err["code"] for err in report["errors"]},
                )

    def test_any_expression_interpolation_in_run_block_fails_closed(self) -> None:
        injected = VALID_WORKFLOW.replace(
            'test -n "$INPUT_REF"',
            'echo "${{ github.sha }}"',
            1,
        )
        report = self._run_fixture({"sample.yml": injected})
        self.assertFalse(report["ok"])
        self.assertIn("expression_in_run", {err["code"] for err in report["errors"]})

        bad_composite = (
            "name: Bad Composite\nruns:\n  using: composite\n  steps:\n"
            "    - shell: bash\n      run: echo ${{ inputs.version }}\n"
        )
        comp_report = self._run_fixture(
            {"sample.yml": VALID_WORKFLOW},
            actions={"bad/action.yml": bad_composite},
        )
        self.assertFalse(comp_report["ok"])
        self.assertIn("expression_in_run", {err["code"] for err in comp_report["errors"]})

    def test_duplicate_keys_and_empty_corpus_fail_closed(self) -> None:
        dup = VALID_WORKFLOW + "  verify:\n    runs-on: ubuntu-24.04\n    steps: []\n"
        dup_report = self._run_fixture({"sample.yml": dup})
        self.assertFalse(dup_report["ok"])
        self.assertIn("invalid_workflow", {err["code"] for err in dup_report["errors"]})

        empty_report = gate.check_paths([])
        self.assertFalse(empty_report["ok"])
        self.assertEqual(empty_report["errors"], [{"code": "no_workflows"}])

    def test_top_level_and_job_permissions_must_be_minimal_and_explicit(self) -> None:
        missing_top = VALID_WORKFLOW.replace("permissions:\n  contents: read\n", "", 1)
        report = self._run_fixture({"sample.yml": missing_top})
        self.assertFalse(report["ok"])
        self.assertIn("missing_top_level_permissions", {err["code"] for err in report["errors"]})

        for bad_top in (
            "permissions: write-all\n",
            "permissions: read-all\n",
            "permissions:\n  contents: write\n",
            "permissions:\n  contents: read\n  actions: read\n",
        ):
            with self.subTest(bad_top=bad_top.strip()):
                mutated = VALID_WORKFLOW.replace("permissions:\n  contents: read\n", bad_top, 1)
                res = self._run_fixture({"sample.yml": mutated})
                self.assertFalse(res["ok"])
                self.assertIn("unsafe_top_level_permissions", {err["code"] for err in res["errors"]})

        bad_job_perm = VALID_WORKFLOW.replace(
            "  verify:\n    runs-on: ubuntu-24.04\n",
            "  verify:\n    runs-on: ubuntu-24.04\n    permissions: write-all\n",
            1,
        )
        job_res = self._run_fixture({"sample.yml": bad_job_perm})
        self.assertFalse(job_res["ok"])
        self.assertIn("unsafe_job_permissions", {err["code"] for err in job_res["errors"]})

    def test_reusable_workflow_caller_must_grant_callee_permissions(self) -> None:
        callee = f"""\
name: Callee
on:
  workflow_call: {{}}
permissions:
  contents: read
jobs:
  work:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
      actions: read
    steps:
      - uses: actions/checkout@{SHA_A}
        with:
          persist-credentials: false
"""
        caller_missing = """\
name: Caller
on:
  workflow_dispatch: {}
permissions:
  contents: read
jobs:
  call:
    uses: ./.github/workflows/callee.yml
"""
        res = self._run_fixture({"callee.yml": callee, "caller.yml": caller_missing})
        self.assertFalse(res["ok"])
        self.assertIn("reusable_caller_permissions", {err["code"] for err in res["errors"]})

        caller_ok = caller_missing + "    permissions:\n      contents: read\n      actions: read\n"
        ok_res = self._run_fixture({"callee.yml": callee, "caller.yml": caller_ok})
        self.assertTrue(ok_res["ok"], ok_res["errors"])

        callee_with_download = callee + (
            f"      - name: Download receipt\n"
            f"        uses: actions/download-artifact@{SHA_B}\n"
            f"        with:\n"
            f"          digest-mismatch: error\n"
        )
        caller_both_bad = caller_missing + "    continue-on-error: true\n"
        both_res = self._run_fixture(
            {"callee.yml": callee_with_download, "caller.yml": caller_both_bad}
        )
        self.assertFalse(both_res["ok"])
        caller_codes = {
            err["code"] for err in both_res["errors"] if err.get("name") == "caller.yml"
        }
        self.assertIn("reusable_caller_permissions", caller_codes)
        self.assertIn("download_continue_on_error", caller_codes)

    def test_job_level_always_is_rejected_in_favor_of_not_cancelled(self) -> None:
        bad_job_if = VALID_WORKFLOW.replace(
            "  verify:\n    runs-on: ubuntu-24.04\n",
            "  verify:\n    if: always() && github.ref == 'refs/heads/master'\n    runs-on: ubuntu-24.04\n",
            1,
        )
        res = self._run_fixture({"sample.yml": bad_job_if})
        self.assertFalse(res["ok"])
        self.assertIn("job_if_always", {err["code"] for err in res["errors"]})

        good_job_if = VALID_WORKFLOW.replace(
            "  verify:\n    runs-on: ubuntu-24.04\n",
            "  verify:\n    if: '!cancelled() && github.ref == \"refs/heads/master\"'\n    runs-on: ubuntu-24.04\n",
            1,
        )
        ok_res = self._run_fixture({"sample.yml": good_job_if})
        self.assertTrue(ok_res["ok"], ok_res["errors"])


if __name__ == "__main__":
    unittest.main()
