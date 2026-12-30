"""Exercise Source attestation deduplication, green-run reuse and workflow guard."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DISPATCH = ROOT / "scripts/source_attestation_dispatch.py"
RELEASE = ROOT / "release.sh"
WORKFLOW = ROOT / ".github/workflows/source-attestation.yml"

SOURCE = "a" * 40
BUILDER = "b" * 40
OTHER_BUILDER = "d" * 40
TAG = "v1.3.206"
GATES = [
    "source-master-ancestry",
    "android-release-signing-contract",
    "unreleased-dart-format",
    "flutter-analyze",
    "architecture-imports",
    "cocoapods-residue",
    "workflow-policy",
    "security-scan",
    "wintun-bundle",
    "release-metadata",
    "manifest-schema",
    "gitleaks-full-history",
    "govulncheck-core-service",
    "macos-integration",
    "windows-durability",
    "windows-native-core-runtime",
]


def make_run(
    run_id: int = 12345,
    *,
    source: str = SOURCE,
    builder: str = BUILDER,
    status: str = "completed",
    conclusion: str | None = "success",
    created_at: str = "2026-11-30T10:00:00Z",
) -> dict[str, object]:
    return {
        "id": run_id,
        "workflow_id": 56789,
        "name": "Source attestation",
        "display_title": f"Source attestation {source}",
        "path": ".github/workflows/source-attestation.yml",
        "event": "workflow_dispatch",
        "status": status,
        "conclusion": conclusion,
        "head_sha": builder,
        "head_branch": "master",
        "run_attempt": 1,
        "created_at": created_at,
        "repository": {"full_name": "onesyue/yuelink-ci"},
    }


def make_proof(
    run_id: str = "12345",
    *,
    source: str = SOURCE,
    builder: str = BUILDER,
    tag: str = TAG,
) -> dict[str, object]:
    return {
        "schemaVersion": 2,
        "sourceRepository": "onesyue/yuelink",
        "sourceSha": source,
        "releaseTag": tag,
        "builderRepository": "onesyue/yuelink-ci",
        "workflowSha": builder,
        "runId": run_id,
        "runAttempt": "1",
        "gates": GATES,
        "reuse": {
            "schemaVersion": 1,
            "flutter": {
                "schemaVersion": 1,
                "kind": "flutter",
                "sourceSha": source,
                "workflowSha": builder,
                "runId": run_id,
                "runAttempt": "1",
                "gates": ["flutter-analyze"],
                "toolchain": {"flutter": "3.47.8"},
            },
            "service": {
                "schemaVersion": 1,
                "kind": "service",
                "sourceSha": source,
                "workflowSha": builder,
                "runId": run_id,
                "runAttempt": "1",
                "gates": ["service-go-race"],
                "toolchain": {"go": "1.27.4"},
            },
        },
    }


FAKE_GH = r"""
import hashlib
import json
import os
import pathlib
import shutil
import sys
from urllib.parse import parse_qs, urlparse

state = pathlib.Path(os.environ["ATTEST_TEST_STATE"])
argv = sys.argv[1:]
calls_path = state / "calls.json"
calls = json.loads(calls_path.read_text()) if calls_path.exists() else []
calls.append(argv)
calls_path.write_text(json.dumps(calls))

if argv[:1] == ["api"]:
    endpoint = argv[1]
    if endpoint.endswith("/actions/workflows/source-attestation.yml"):
        sys.stdout.write((state / "workflow.json").read_text())
        sys.exit(0)
    if "/actions/workflows/source-attestation.yml/runs?" in endpoint:
        query = parse_qs(urlparse(endpoint).query)
        page = int(query.get("page", ["1"])[0])
        pages = json.loads((state / "pages.json").read_text())
        payload = pages[page - 1] if 1 <= page <= len(pages) else {"workflow_runs": []}
        status_filter = query.get("status", [""])[0]
        if status_filter == "success":
            payload = {
                "workflow_runs": [
                    r for r in payload["workflow_runs"]
                    if r.get("status") == "completed" and r.get("conclusion") == "success"
                ]
            }
        sys.stdout.write(json.dumps(payload))
        sys.exit(0)
    if "/actions/runs/" in endpoint:
        run_id = endpoint.rsplit("/", 1)[-1]
        runs_by_id = json.loads((state / "runs_by_id.json").read_text())
        if run_id not in runs_by_id:
            sys.stderr.write("HTTP 404\n")
            sys.exit(1)
        sys.stdout.write(json.dumps(runs_by_id[run_id]))
        sys.exit(0)
    sys.exit(97)

if argv[:2] == ["run", "download"]:
    run_id = argv[2]
    proofs = json.loads((state / "proofs.json").read_text())
    if run_id not in proofs:
        sys.stderr.write("HTTP 404: artifact expired\n")
        sys.exit(1)
    dest = pathlib.Path(argv[argv.index("--dir") + 1])
    (dest / "source-attestation.json").write_text(json.dumps(proofs[run_id]))
    sys.exit(0)

if argv[:2] == ["attestation", "verify"]:
    proof_bytes = pathlib.Path(argv[2]).read_bytes()
    signed = json.loads((state / "signed_digests.json").read_text())
    builder = argv[argv.index("--source-digest") + 1]
    signer = argv[argv.index("--signer-digest") + 1]
    digest = hashlib.sha256(proof_bytes).hexdigest()
    if builder == signer and signed.get(digest) == builder:
        sys.exit(0)
    sys.stderr.write("signature verification failed\n")
    sys.exit(1)

if argv[:2] == ["workflow", "run"]:
    if os.environ.get("DISPATCH_FAIL") == "1":
        sys.stderr.write("HTTP 500 dispatch failed\n")
        sys.exit(1)
    sys.exit(0)

sys.exit(95)
"""


class SourceAttestationDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.bin = self.state / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text("#!" + sys.executable + "\n" + FAKE_GH, encoding="utf-8")
        gh.chmod(0o755)
        (self.state / "workflow.json").write_text(
            json.dumps(
                {
                    "id": 56789,
                    "name": "Source attestation",
                    "path": ".github/workflows/source-attestation.yml",
                    "state": "active",
                }
            ),
            encoding="utf-8",
        )
        self.configure_runs([make_run()], {"12345": make_proof()})

    def configure_runs(
        self,
        runs: list[dict[str, object]],
        proofs: dict[str, dict[str, object]],
        *,
        pages: list[dict[str, object]] | None = None,
        valid_signatures: bool = True,
    ) -> None:
        if pages is None:
            pages = [{"workflow_runs": runs}]
        (self.state / "pages.json").write_text(json.dumps(pages), encoding="utf-8")
        by_id = {
            str(r["id"]): r
            for page in pages
            for r in page.get("workflow_runs", [])
            if isinstance(r, dict) and "id" in r
        }
        (self.state / "runs_by_id.json").write_text(json.dumps(by_id), encoding="utf-8")
        (self.state / "proofs.json").write_text(json.dumps(proofs), encoding="utf-8")
        signed = {}
        if valid_signatures:
            for proof in proofs.values():
                raw = json.dumps(proof).encode("utf-8")
                signed[hashlib.sha256(raw).hexdigest()] = str(proof["workflowSha"])
        (self.state / "signed_digests.json").write_text(json.dumps(signed), encoding="utf-8")
        (self.state / "calls.json").unlink(missing_ok=True)

    def calls(self) -> list[list[str]]:
        path = self.state / "calls.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def invoke(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "ATTEST_TEST_STATE": str(self.state),
            **(extra_env or {}),
        }
        return subprocess.run(
            [sys.executable, str(DISPATCH), *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_ensure_reuses_verified_green_run_without_dispatching(self) -> None:
        result = self.invoke("ensure", "--source-sha", SOURCE, "--builder-sha", BUILDER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("REUSED_GREEN_RUN_ID=12345", result.stdout)
        self.assertFalse(any(c[:2] == ["workflow", "run"] for c in self.calls()))
        self.assertTrue(any(c[:2] == ["attestation", "verify"] for c in self.calls()))

    def test_ensure_joins_active_in_progress_run_without_duplicate_dispatch(self) -> None:
        self.configure_runs(
            [make_run(22222, status="in_progress", conclusion=None)],
            {},
        )
        result = self.invoke("ensure", "--source-sha", SOURCE, "--builder-sha", BUILDER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("JOINED_ACTIVE_RUN_ID=22222", result.stdout)
        self.assertFalse(any(c[:2] == ["workflow", "run"] for c in self.calls()))

    def test_ensure_dispatches_when_only_other_builder_or_unverified_run_exists(self) -> None:
        # Run on a different builder SHA cannot satisfy OIDC provenance for BUILDER.
        self.configure_runs(
            [make_run(33333, builder=OTHER_BUILDER)],
            {"33333": make_proof("33333", builder=OTHER_BUILDER)},
        )
        result = self.invoke("ensure", "--source-sha", SOURCE, "--builder-sha", BUILDER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"DISPATCHED_SOURCE_ATTESTATION={SOURCE}", result.stdout)
        dispatches = [c for c in self.calls() if c[:2] == ["workflow", "run"]]
        self.assertEqual(len(dispatches), 1)
        self.assertIn(f"source_sha={SOURCE}", dispatches[0])

        # Same builder but failed OIDC signature must not be reused either.
        self.configure_runs(
            [make_run(44444)],
            {"44444": make_proof("44444")},
            valid_signatures=False,
        )
        result = self.invoke("ensure", "--source-sha", SOURCE, "--builder-sha", BUILDER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"DISPATCHED_SOURCE_ATTESTATION={SOURCE}", result.stdout)

    def test_check_existing_excludes_current_run_and_writes_github_output(self) -> None:
        gh_out = self.state / "github-output"
        # Current run 12345 alone -> no earlier green run to reuse.
        result = self.invoke(
            "check-existing",
            "--source-sha",
            SOURCE,
            "--builder-sha",
            BUILDER,
            "--exclude-run-id",
            "12345",
            extra_env={"GITHUB_OUTPUT": str(gh_out)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gh_out.read_text(encoding="utf-8"), "reusable_run_id=\n")

        # Duplicate run 99999 while 12345 is already verified green -> reports 12345.
        gh_out.unlink()
        result = self.invoke(
            "check-existing",
            "--source-sha",
            SOURCE,
            "--builder-sha",
            BUILDER,
            "--exclude-run-id",
            "99999",
            extra_env={"GITHUB_OUTPUT": str(gh_out)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(gh_out.read_text(encoding="utf-8"), "reusable_run_id=12345\n")

    def test_find_green_searches_beyond_first_page(self) -> None:
        other_source = "e" * 40
        page1 = [make_run(1000 + i, source=other_source) for i in range(100)]
        page2 = [make_run(12345)]
        self.configure_runs(
            [],
            {"12345": make_proof("12345")},
            pages=[{"workflow_runs": page1}, {"workflow_runs": page2}],
        )
        result = self.invoke(
            "find-green",
            "--source-sha",
            SOURCE,
            "--builder-sha",
            BUILDER,
            "--tag",
            TAG,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "12345")

    def test_invalid_inputs_fail_before_remote_calls(self) -> None:
        for tag in ("", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.3\n"):
            for command in ("ensure", "find-green"):
                with self.subTest(tag=tag, command=command):
                    result = self.invoke(command, "--source-sha", SOURCE, "--builder-sha", BUILDER,
                                         "--tag", tag)
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(self.calls(), [])
        for bad in ("not-a-sha", SOURCE.upper(), ""):
            result = self.invoke("ensure", "--source-sha", bad, "--builder-sha", BUILDER)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(self.calls(), [])
        rel = subprocess.run(
            ["/bin/bash", str(RELEASE), "--attest", "bad-sha"],
            env={**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"]},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(rel.returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_workflow_contains_duplicate_run_short_circuit_guard(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        block = text.split("\n  cancel-duplicate-run:\n", 1)[1]
        self.assertIn("if: github.ref == 'refs/heads/master' && github.run_attempt == 1", block)
        self.assertIn("python3 scripts/source_attestation_dispatch.py check-existing", block)
        self.assertIn('--exclude-run-id "$RUN_ID"', block)
        self.assertIn("if: steps.check.outputs.reusable_run_id != ''", block)
        self.assertIn('gh run cancel "$RUN_ID"', block)

    def test_ensure_rejects_extra_artifact_file_and_corrupt_utf8_proof(self) -> None:
        # Inject an extra file alongside source-attestation.json in the downloaded artifact.
        gh = self.bin / "gh"
        original_gh = gh.read_text(encoding="utf-8")
        try:
            extra_gh = original_gh.replace(
                '(dest / "source-attestation.json").write_text(json.dumps(proofs[run_id]))',
                '(dest / "source-attestation.json").write_text(json.dumps(proofs[run_id]))\n'
                '    (dest / "extra.txt").write_text("stray")',
            )
            gh.write_text(extra_gh, encoding="utf-8")
            result = self.invoke("ensure", "--source-sha", SOURCE, "--builder-sha", BUILDER)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"DISPATCHED_SOURCE_ATTESTATION={SOURCE}", result.stdout)
            self.assertNotIn("REUSED_GREEN_RUN_ID=", result.stdout)

            # Corrupt non-UTF-8 proof must not crash dispatch with UnicodeDecodeError.
            corrupt_gh = original_gh.replace(
                '(dest / "source-attestation.json").write_text(json.dumps(proofs[run_id]))',
                '(dest / "source-attestation.json").write_bytes(b"\\xff\\xfe")',
            )
            gh.write_text(corrupt_gh, encoding="utf-8")
            result = self.invoke("ensure", "--source-sha", SOURCE, "--builder-sha", BUILDER)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"DISPATCHED_SOURCE_ATTESTATION={SOURCE}", result.stdout)
            self.assertNotIn("Traceback", result.stderr)
        finally:
            gh.write_text(original_gh, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
