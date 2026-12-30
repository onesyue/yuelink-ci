"""Workflow contract regressions from EVO-175 deep review."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path
from types import SimpleNamespace

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _load_workflow(name: str) -> dict:
    return yaml.load((WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _eval_if(
    expr: str,
    *,
    cancelled: bool = False,
    event_name: str = "push",
    ref: str = "refs/tags/v1.3.287",
    repo: str = "onesyue/yuelink-ci",
    head_repo: str = "onesyue/yuelink-ci",
    plan: str = "success",
    validate: str = "success",
    build: str = "success",
    dial_gate: str = "success",
    dial_gate_summary: str = "success",
    version: str = "",
) -> bool:
    text = expr.strip().removeprefix("${{").removesuffix("}}").strip()
    text = re.sub(r"!(?!=)", " not ", text).replace("&&", " and ").replace("||", " or ").strip()
    tree = ast.parse(text, mode="eval")
    allowed = (
        ast.Expression,
        ast.BoolOp,
        ast.And,
        ast.Or,
        ast.UnaryOp,
        ast.Not,
        ast.Compare,
        ast.Eq,
        ast.NotEq,
        ast.Call,
        ast.Name,
        ast.Load,
        ast.Attribute,
        ast.Constant,
    )
    if any(not isinstance(node, allowed) for node in ast.walk(tree)):
        raise ValueError(f"unsupported expression: {expr}")
    ns = {
        "cancelled": lambda: cancelled,
        "failure": lambda: False,
        "startsWith": lambda value, prefix: value.startswith(prefix),
        "github": SimpleNamespace(
            event_name=event_name,
            ref=ref,
            repository=repo,
            event=SimpleNamespace(
                pull_request=SimpleNamespace(
                    head=SimpleNamespace(repo=SimpleNamespace(full_name=head_repo))
                )
            ),
        ),
        "inputs": SimpleNamespace(version=version),
        "needs": SimpleNamespace(
            plan=SimpleNamespace(result=plan),
            validate=SimpleNamespace(result=validate),
            build=SimpleNamespace(result=build),
            dial_gate=SimpleNamespace(result=dial_gate),
            dial_gate_summary=SimpleNamespace(result=dial_gate_summary),
        ),
    }
    return bool(eval(compile(tree, "<workflow-if>", "eval"), {"__builtins__": {}}, ns))


class BuildCancellationAndTagPublishContractTests(unittest.TestCase):
    def test_publish_refuses_cancelled_runs_and_tag_dispatches_while_allowing_partial_build(self) -> None:
        build = _load_workflow("build.yml")
        publish_if = build["jobs"]["publish"]["if"]
        self.assertNotIn("always()", publish_if)
        self.assertIn("!cancelled()", publish_if)

        # Normal stable tag push succeeds even if build had a partial platform failure.
        self.assertTrue(_eval_if(publish_if, build="success"))
        self.assertTrue(_eval_if(publish_if, build="failure"))

        # Cancelled release runs must never enter publish/promote.
        self.assertFalse(_eval_if(publish_if, cancelled=True, build="success"))
        self.assertFalse(_eval_if(publish_if, cancelled=True, build="cancelled"))

        # workflow_dispatch on a tag ref or non-v tag must not enter publish.
        self.assertFalse(_eval_if(publish_if, event_name="workflow_dispatch", ref="refs/tags/v1.3.287"))
        self.assertFalse(_eval_if(publish_if, event_name="push", ref="refs/tags/test-1"))
        self.assertFalse(_eval_if(publish_if, event_name="push", ref="refs/heads/master"))

    def test_dial_gate_and_summary_refuse_cancelled_runs_and_fork_prs(self) -> None:
        build = _load_workflow("build.yml")
        for job_name in ("dial_gate", "dial_gate_summary"):
            job_if = build["jobs"][job_name]["if"]
            with self.subTest(job=job_name):
                self.assertNotIn("always()", job_if)
                self.assertIn("!cancelled()", job_if)
                self.assertFalse(_eval_if(job_if, cancelled=True))
                self.assertTrue(
                    _eval_if(
                        job_if,
                        event_name="pull_request",
                        ref="refs/pull/9/merge",
                        plan="skipped",
                    )
                )
                self.assertFalse(
                    _eval_if(
                        job_if,
                        event_name="pull_request",
                        ref="refs/pull/9/merge",
                        head_repo="attacker/yuelink-ci",
                        plan="skipped",
                    )
                )


class PrivilegedDispatchMasterGuardContractTests(unittest.TestCase):
    def test_privileged_dispatch_jobs_require_refs_heads_master(self) -> None:
        cases = (
            ("nightly.yml", "audit"),
            ("nightly.yml", "prove"),
            ("retention.yml", "actions"),
            ("source-attestation.yml", "attest"),
            ("source-attestation.yml", "abort-on-gate-failure"),
            ("source-attestation.yml", "cancel-duplicate-run"),
            ("release-dry-run.yml", "plan"),
        )
        for workflow_name, job_name in cases:
            with self.subTest(workflow=workflow_name, job=job_name):
                doc = _load_workflow(workflow_name)
                job_if = doc["jobs"][job_name].get("if", "")
                self.assertIn("github.ref == 'refs/heads/master'", job_if)

    def test_nightly_prove_rejects_non_master_branch(self) -> None:
        prove_if = _load_workflow("nightly.yml")["jobs"]["prove"]["if"]
        self.assertTrue(
            _eval_if(
                prove_if,
                event_name="workflow_dispatch",
                ref="refs/heads/master",
                version="1.3.287",
            )
        )
        self.assertFalse(
            _eval_if(
                prove_if,
                event_name="workflow_dispatch",
                ref="refs/heads/lane/unreviewed",
                version="1.3.287",
            )
        )

    def test_release_dry_run_scopes_permissions_per_job(self) -> None:
        doc = _load_workflow("release-dry-run.yml")
        self.assertEqual(doc["permissions"], {"contents": "read"})
        self.assertEqual(
            doc["jobs"]["plan"]["permissions"],
            {"contents": "read", "actions": "read", "attestations": "read"},
        )
        self.assertEqual(
            doc["jobs"]["version"]["permissions"],
            {"contents": "read", "actions": "read"},
        )
        self.assertEqual(
            doc["jobs"]["validate"]["permissions"],
            {"contents": "read", "actions": "read", "attestations": "read"},
        )
        self.assertEqual(doc["jobs"]["receipt"]["permissions"], {})


class PrivateSourceCheckoutVerificationContractTests(unittest.TestCase):
    def test_source_attestation_probes_verify_checked_out_head_sha(self) -> None:
        doc = _load_workflow("source-attestation.yml")
        for job_name in ("gitleaks", "govulncheck", "macos_integration", "windows_durability"):
            with self.subTest(job=job_name):
                steps = doc["jobs"][job_name]["steps"]
                verify_steps = [
                    step
                    for step in steps
                    if step.get("name") == "Verify exact attested source checkout"
                ]
                self.assertEqual(len(verify_steps), 1)
                self.assertEqual(
                    verify_steps[0]["env"]["SOURCE_SHA"],
                    "${{ inputs.source_sha }}",
                )
                self.assertIn('git rev-parse HEAD', verify_steps[0]["run"])
                self.assertIn('"$actual" = "$SOURCE_SHA"', verify_steps[0]["run"])

    def test_nightly_warm_and_policy_source_version_and_dial_gate_verify_head(self) -> None:
        warm_steps = _load_workflow("nightly.yml")["jobs"]["warm"]["steps"]
        self.assertTrue(
            any(
                step.get("name") == "Verify exact attested source checkout"
                and 'git rev-parse HEAD' in step.get("run", "")
                for step in warm_steps
            )
        )

        source_ver_steps = _load_workflow("policy-ci.yml")["jobs"]["source_version"]["steps"]
        self.assertTrue(
            any(
                step.get("name") == "Verify exact requested source checkout"
                and 'git rev-parse HEAD' in step.get("run", "")
                for step in source_ver_steps
            )
        )

        dial = _load_workflow("dial-gate.yml")["jobs"]
        self.assertTrue(
            any(
                step.get("name") == "Verify exact candidate checkout"
                and 'git -C candidate rev-parse HEAD' in step.get("run", "")
                for step in dial["dial_gate"]["steps"]
            )
        )
        for job_name in ("linux_auth_storage", "ios_unsigned_compile"):
            runs = "\n".join(step.get("run", "") for step in dial[job_name]["steps"])
            self.assertIn('test "$sha" = "$CANDIDATE_REF"', runs)


if __name__ == "__main__":
    unittest.main()
