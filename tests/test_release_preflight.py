"""Exercise the release plan and PR scope with local fixtures."""

import io
import json
import shutil
import sys
from contextlib import redirect_stdout
from typing import Any
from unittest.mock import patch
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import release_preflight as preflight
from tests import test_release_source_binding_behavior as bindings

DIAL_WORKFLOW = ROOT / ".github/workflows/dial-gate.yml"


class PullRequestBaseTests(unittest.TestCase):
    def run_scope(self, event, payload):
        block = DIAL_WORKFLOW.read_text().split("- name: Compare pull request platform inputs\n")[1]
        block = block.split("      - name:", 1)[0]
        self.assertIn("BASE_SHA: ${{ github.event.pull_request.base.sha }}", block)
        script = textwrap.dedent(block.split("        run: |\n", 1)[1])
        base = payload.get("pull_request", {}).get("base", {}).get("sha", "")
        with tempfile.TemporaryDirectory() as tmp:
            # Keep the fetch offline. It must request exactly the supplied object.
            fake_git = Path(tmp, "git")
            fake_git.write_text(
                '#!/bin/sh\nif [ "$1" = fetch ]; then\n'
                '  test "$*" = "fetch --no-tags --depth=1 origin $BASE_SHA" || exit 9\n'
                '  echo "fetch $BASE_SHA"\nelse\n  exec "$REAL_GIT" "$@"\nfi\n'
            )
            fake_git.chmod(0o755)
            git = shutil.which("git")
            assert git is not None
            return subprocess.run(
                ["bash", "-c", script], cwd=ROOT, capture_output=True, text=True,
                env={**os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"],
                     "REAL_GIT": git, "RUNNER_TEMP": tmp,
                     "GITHUB_OUTPUT": str(Path(tmp, "output")), "EVENT_NAME": event,
                     "BASE_SHA": base},
            )

    def test_november_26_pull_request_payloads(self):
        for base in ("49970ea55cd780bd022be59adf540c034ff6b21e",
                     "d4a4aad11950d4d377e9b8cfd5849d2f4177cee8"):
            with self.subTest(base=base):
                result = self.run_scope("pull_request", {"pull_request": {"base": {"sha": base}}})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("fetch " + base, result.stdout)

    def test_empty_real_pr_base_fails_before_fetch(self):
        result = self.run_scope("pull_request", {"pull_request": {"base": {"sha": ""}}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("NOT-READY pr_base pull request base is not 40 lowercase hex", result.stdout)
        self.assertNotIn("fetch ", result.stdout)

    def test_dispatch_without_pr_base_runs_all(self):
        result = self.run_scope("workflow_dispatch", {"inputs": {}})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("fetch ", result.stdout)


class ReleasePlanTests(unittest.TestCase):
    TAG = "v1.3.203"

    def binding(self, **changes):
        fixture = bindings.ReleaseSourceBindingBehaviorTests()
        fixture.setUp()
        args: dict[str, Any] = dict(event="workflow_dispatch", dispatch_on_tag=True,
                    dispatch_source=bindings.SOURCE, ref_name=self.TAG,
                    tag=bindings.tag_json().replace("v9.8.7", self.TAG),
                    proof=bindings.source_proof(releaseTag=self.TAG))
        return fixture.run_binding(**(args | changes))

    def test_refuse_mutations_and_restore_stable_release(self):
        mutations = [
            ("tag_not_annotated", dict(ref_json=json.dumps({"object": {"type": "commit", "sha": bindings.BUILDER}}))),
            ("tag_not_annotated", dict(ref_json=json.dumps(
                {"object": {"type": "tag", "sha": bindings.TAG_OBJECT + "\n"}}))),
            ("tag_not_annotated", dict(ref_json=json.dumps(
                {"object": {"type": "tag", "sha": "junk\n" + bindings.TAG_OBJECT}}))),
            ("stable_tag", dict(ref_name=self.TAG + "-rc.1")),
            ("tag_binding", dict(tag=bindings.tag_json(builder="e" * 40))),
            ("source_attestation", dict(run=bindings.source_run(conclusion="failure"))),
            ("source_attestation", dict(attestation_ok=False)),
            ("pubspec_version", dict(proof=bindings.source_proof(releaseTag="v1.3.202"))),
            ("dispatch_source", dict(dispatch_source="d" * 40)),
        ]
        for name, mutation in mutations:
            with self.subTest(name=name):
                result, output = self.binding(**mutation)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("NOT-READY " + name + " ", result.stdout)
                self.assertEqual(output, "")
        result, output = self.binding()
        self.assertEqual(result.returncode, 0, result.stdout)
        for name in ("stable_tag", "tag_binding", "source_attestation", "pubspec_version"):
            self.assertIn("READY " + name + " ", result.stdout)
        self.assertIn("source_commit=" + bindings.SOURCE, output)
        self.assertIn("attestation verify", result.gh_log)

    def cli(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["release_preflight.py", *args]), redirect_stdout(output):
            return preflight.main(), output.getvalue()

    def test_malformed_duplicate_signed_fields_are_not_ignored(self):
        message = f"ATTESTED_SOURCE_COMMIT={bindings.SOURCE}\nSOURCE_ATTESTATION_RUN_ID=12345"
        for extra in ("ATTESTED_SOURCE_COMMIT=short", "SOURCE_ATTESTATION_RUN_ID="):
            with self.subTest(extra=extra):
                tag = bindings.tag_json(message=message + "\n" + extra).replace("v9.8.7", self.TAG)
                result, output = self.binding(tag=tag)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("NOT-READY tag_binding", result.stdout)
                self.assertEqual(output, "")
                self.assertNotIn("attestation verify", result.gh_log)

    def test_invalid_release_coordinates_stop_before_resolution(self):
        for tag, builder in (("v1.3.0203", bindings.BUILDER), (self.TAG, ""), (self.TAG, "HEAD")):
            with self.subTest(tag=tag, builder=builder), patch.object(preflight.subprocess, "run") as run:
                run.return_value.returncode = 1
                rc, _ = self.cli("release", "--tag", tag, "--builder", builder,
                                 "--resolver", "resolve", "--verifier", "verify")
                self.assertEqual(rc, 1)
                run.assert_not_called()

    def test_bad_resolver_output_cannot_reach_proof_or_actions_output(self):
        binding = dict(tag=self.TAG, builder=bindings.BUILDER, source=bindings.SOURCE,
                       attestation_run="12345", tag_object=bindings.TAG_OBJECT)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "output")
            malformed = ["{", "[]", "{}"]
            for field, value in (
                ("tag", "v1.3.204"), ("builder", bindings.SOURCE), ("source", "A" * 40),
                ("source", bindings.SOURCE + "\nx=y"), ("attestation_run", "012345"),
                ("attestation_run", 12345), ("tag_object", "short"),
            ):
                malformed.append(json.dumps({**binding, field: value}))
            for bad in malformed:
                with (
                    self.subTest(bad=bad),
                    patch.dict(os.environ, GITHUB_OUTPUT=str(output)),
                    patch.object(preflight.subprocess, "run") as run,
                ):
                    run.return_value = subprocess.CompletedProcess([], 0, stdout=bad)
                    rc, log = self.cli("release", "--tag", self.TAG, "--builder", bindings.BUILDER,
                                       "--resolver", "resolve", "--verifier", "verify")
                    self.assertEqual(rc, 1)
                    self.assertIn("NOT-READY tag_binding", log)
                    run.assert_called_once()
                    self.assertFalse(output.exists())

    def test_coverage_mutation_and_restore(self):
        for sha, expected in [(bindings.SOURCE, 1), (bindings.BUILDER, 0)]:
            rc, output = self.cli("coverage", sha, bindings.BUILDER)
            self.assertEqual(rc, expected)
            self.assertTrue(output.startswith(("NOT-READY" if rc else "READY") + " coverage_sha "))

    def test_every_coverage_checkout_consumes_the_verified_object(self):
        plan = (ROOT / ".github/workflows/plan.yml").read_text()
        build = (ROOT / ".github/workflows/build.yml").read_text()
        validate = (ROOT / ".github/workflows/validate.yml").read_text()
        self.assertIn('coverage "$tools_sha" "$BUILDER_SHA"', plan)
        self.assertIn("value: ${{ jobs.source_binding.outputs.coverage_tools_sha }}", plan)
        self.assertIn("coverage_tools_sha: ${{ needs.plan.outputs.coverage_tools_sha }}", build)
        refs = [lines.splitlines()[-1] for lines in validate.split("          path: coverage/canonical-tools")[:-1]]
        self.assertEqual(len(refs), 3)
        for ref in refs:
            self.assertIn("inputs.coverage_tools_sha", ref)
        self.assertIn('python3 "$checker" "$(git -C "$tools_root" rev-parse HEAD)"', validate)

    def test_runner_capability_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(preflight, "XCODE_DEVELOPER_DIR", root / "Xcode/Contents/Developer"):
                rc, message = self.cli("capability", "xcode")
                self.assertEqual(rc, 1)
                self.assertIn("NOT-READY xcode CAPABILITY-MISSING xcode", message)
                tool = preflight.XCODE_DEVELOPER_DIR / "usr/bin/xcodebuild"
                tool.parent.mkdir(parents=True)
                tool.write_text('#!/bin/sh\necho "Xcode 26.6"\n')
                tool.chmod(0o755)
                self.assertEqual(self.cli("capability", "xcode")[0], 0)
            with patch.object(preflight, "KVM_DEVICE", root / "kvm"):
                rc, message = self.cli("capability", "android-kvm")
                self.assertEqual(rc, 1)
                self.assertIn("NOT-READY android-kvm CAPABILITY-MISSING android-kvm", message)
                preflight.KVM_DEVICE.touch()
                with patch("fcntl.ioctl", return_value=preflight.KVM_API_VERSION):
                    self.assertEqual(self.cli("capability", "android-kvm")[0], 0)

    def test_platform_images_match_release_and_dial_jobs(self):
        plan = (ROOT / ".github/workflows/plan.yml").read_text()
        matrix = (ROOT / "scripts/dial_platform_matrix.yml").read_text()
        release_rows = json.loads(plan.split("ALL='")[1].split("'")[0])
        for row in release_rows:
            self.assertIn("image: " + row["os"] + "}", plan)
        for line in matrix.splitlines():
            if line.startswith("  os: "):
                self.assertIn("image: " + line.split()[-1] + "}", plan)
        for host, (system, arch) in preflight.HOSTS.items():
            with patch("platform.system", return_value=system), patch("platform.machine", return_value=arch):
                self.assertEqual(self.cli("capability", host)[0], 0)
            with patch("platform.system", return_value="wrong-image"):
                rc, reason = self.cli("capability", host)
                self.assertEqual(rc, 1)
                self.assertIn("CAPABILITY-MISSING " + host, reason)
        self.assertIn("needs: [source_binding, release_preflight]", plan)
