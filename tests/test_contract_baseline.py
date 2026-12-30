"""Bounded Git and subprocess tests for the trusted contract baseline path."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FLOOR = ROOT / "tests/fixtures/update-manifest-v1.json"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    if spec is None or spec.loader is None:
        raise RuntimeError("test module is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BASELINE = load("baseline", "contract-baseline.py")
RUNNER = load("runner", "flutter_coverage/runner.py")


class ContractBaselineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "负责人")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.hooksPath", "/dev/null")
        (self.root / "contract").write_text("v1\n")
        (self.root / "pubspec.yaml").write_text("version: 1.3.9+99\n")
        self.git("add", "contract", "pubspec.yaml")
        self.git("commit", "-qm", "baseline")
        self.baseline = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True,
                                       stderr=subprocess.PIPE).strip()

    def candidate(self):
        (self.root / "contract").write_text("v1\nv2\n")
        self.git("commit", "-qam", "candidate")

    def test_signed_reviewed_floor_selects_exact_source(self):
        path = ROOT / "tests/fixtures/update-manifest-v1.json"
        selected = BASELINE.select_baseline(path)
        self.assertEqual(selected, json.loads(path.read_text())["sourceCommit"])

    def test_missing_floor_fails(self):
        with self.assertRaises(FileNotFoundError):
            BASELINE.select_baseline(self.root / "missing.json")

    def test_tampered_signed_floor_fails(self):
        data = json.loads((ROOT / "tests/fixtures/update-manifest-v1.json").read_text())
        data["sourceCommit"] = self.baseline
        path = self.root / "tampered.json"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(BASELINE.VERIFIER.ManifestError, "signature is invalid"):
            BASELINE.select_baseline(path)

    def test_verified_archive_still_requires_an_exact_baseline_key(self):
        path = ROOT / "tests/fixtures/update-manifest-v1.json"
        for archive in (None, {}, {"sourceCommit": None}, {"sourceCommit": "HEAD"}):
            with (
                self.subTest(archive=archive),
                patch.object(BASELINE.VERIFIER, "verify_historical_archive", return_value=archive),
                self.assertRaisesRegex(ValueError, "exact source SHA"),
            ):
                BASELINE.select_baseline(path)

    def test_incomplete_git_output_cannot_validate_the_source(self):
        for missing in (1, 4, 5):
            outputs = [str(self.root), "b" * 40, self.baseline, "", "c" * 40, "d" * 40]
            outputs[missing] = ""
            with (
                self.subTest(missing=missing),
                patch.object(subprocess, "check_output", side_effect=outputs),
                self.assertRaises(ValueError),
            ):
                BASELINE.validate_baseline(self.root, self.baseline)

    def test_json_alias_and_usage_do_not_disclose_inputs(self):
        args = [sys.executable, str(ROOT / "scripts/contract-baseline.py")]
        plain = subprocess.run(args, capture_output=True, text=True, check=True, timeout=15)
        self.assertEqual(plain.stdout, BASELINE.select_baseline(
            ROOT / "tests/fixtures/update-manifest-v1.json"
        ) + "\n")
        for options, code, key in (
            ([], 0, "manifest_verified"),
            (["--manifest", str(self.root / "private.json")], 1, "manifest_rejected"),
            (["--manifest", str(self.root)], 1, "manifest_rejected"),
            (["--private-token"], 2, "usage"),
        ):
            with self.subTest(options=options):
                result = subprocess.run(
                    [*args, "--json", *options], capture_output=True, text=True, check=False, timeout=15
                )
                self.assertEqual(result.returncode, code)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), {
                    "check": "contract_baseline", "exit_code": code, "counts": {key: 1},
                })

    def test_legal_candidate_succeeds_and_worker_receives_baseline(self):
        self.candidate()
        BASELINE.validate_baseline(self.root, self.baseline)
        # The same function used for every Flutter invocation launches a real
        # subprocess; no Flutter SDK, full suite, or additional worktree needed.
        with (
            patch.dict(os.environ, {"YUELINK_CONTRACT_BASELINE": self.baseline}),
            (self.root / "worker.log").open("w") as log,
        ):
            result = RUNNER.run_flutter_worker([
                sys.executable, "-c",
                (
                    "import os,subprocess; b=os.environ['YUELINK_CONTRACT_BASELINE']; "
                    "subprocess.run(['git','cat-file','-e',b+'^{commit}'],check=True); print(b)"
                ),
            ], self.root, log)
        self.assertEqual(result.returncode, 0)
        self.assertEqual((self.root / "worker.log").read_text().strip(), self.baseline)

    def test_checks_committed_version_and_build_independently(self):
        pubspec = self.root / "pubspec.yaml"
        for version, error in (
            ("1.3.10+100", None),
            ("1.3.8+101", "version_rollback"),
            ("1.4.0+98", "build_rollback"),
            ("1.3.9+98", "build_rollback"),
        ):
            with self.subTest(version=version):
                pubspec.write_text(f"version: {version}\n")
                self.git("commit", "-qam", "candidate")
                pubspec.write_text("version: 9.9.9+999\n")
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        BASELINE.validate_baseline(self.root, self.baseline)
                else:
                    BASELINE.validate_baseline(self.root, self.baseline)

    def test_source_version_must_match_signed_baseline(self):
        self.candidate()
        with self.assertRaisesRegex(ValueError, "baseline_version_mismatch"):
            BASELINE.validate_baseline(self.root, self.baseline, "1.3.8")

    def test_signed_advance_and_invalid_reviewed_archive(self):
        floor = self.root / FLOOR.name
        previous = FLOOR.parent / "update-manifest-v1.3.210.json"
        newer = FLOOR.parent / "update-manifest-v1.3.211.json"
        floor.write_bytes(previous.read_bytes())
        with patch.object(BASELINE, "FLOOR", floor):
            self.assertEqual(BASELINE.select_baseline(newer), json.loads(newer.read_bytes())["sourceCommit"])
            for raw, issue in (
                (previous.read_bytes(), "floor_rollback"),
                (b"x" * (BASELINE.GUARD.MAX_BYTES + 1), "invalid_archive"),
            ):
                (self.root / previous.name).write_bytes(raw)
                with (
                    self.subTest(issue=issue),
                    patch.object(sys, "argv", ["contract-baseline.py", "--dry-run", "--json"]),
                    patch.object(sys, "stdout", new_callable=io.StringIO) as output,
                ):
                    self.assertEqual(BASELINE.main(), 1)
                    self.assertEqual(json.loads(output.getvalue())["issues"], [issue])

    def test_rejects_malformed_or_ambiguous_pubspec_in_either_commit(self):
        pubspec = self.root / "pubspec.yaml"
        for version in ("1.3", "1.3.010+100", "1.3.10-rc+100", "1.3.10", "1.3.10+",
                        "1.3.10+-1", "1.3.10+0", "1.3.10+01", "1.3.10+１２",
                        "1.3.10+100\nversion: broken"):
            with self.subTest(version=version):
                pubspec.write_text(f"version: {version}\n")
                self.git("commit", "-qam", "invalid")
                with self.assertRaisesRegex(ValueError, "invalid_candidate_version"):
                    BASELINE.validate_baseline(self.root, self.baseline)
        bad = self.git("rev-parse", "HEAD")
        pubspec.write_text("version: 1.3.10+100\n")
        self.git("commit", "-qam", "valid")
        with self.assertRaisesRegex(ValueError, "invalid_baseline_version"):
            BASELINE.validate_baseline(self.root, bad)

    def test_dry_run_uses_reviewed_minimum_and_redacts_failures(self):
        path = self.root / "private.json"
        current = FLOOR.read_bytes()
        older = (FLOOR.parent / "update-manifest-v1.3.211.json").read_bytes()
        for raw, code, issue in (
            (current, 0, None),
            (older, 1, "version_rollback"),
            (current + b" ", 1, "same_version_conflict"),
            (b"{", 1, "manifest_rejected"),
        ):
            with self.subTest(issue=issue):
                path.write_bytes(raw)
                result = subprocess.run(
                    [sys.executable, str(ROOT / "scripts/contract-baseline.py"), "--dry-run",
                     "--json", "--manifest", str(path)],
                    capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual((result.returncode, result.stderr), (code, ""))
                self.assertNotIn("private", result.stdout)
                self.assertNotIn(json.loads(current)["sourceCommit"], result.stdout)
                report = json.loads(result.stdout)
                self.assertTrue(report["dry_run"])
                self.assertEqual((report["exit_code"], report["ok"]), (code, code == 0))
                self.assertEqual(report["issues"], [issue] if issue else [])
                self.assertEqual(path.read_bytes(), raw)

    def test_missing_baseline_object_fails(self):
        self.candidate()
        with self.assertRaises(subprocess.CalledProcessError):
            BASELINE.validate_baseline(self.root, "a" * 40)

    def test_candidate_itself_fails(self):
        with self.assertRaisesRegex(ValueError, "candidate itself"):
            BASELINE.validate_baseline(self.root, self.baseline)

    def test_baseline_and_checkout_must_be_exact(self):
        self.candidate()
        child = self.root / "not-a-checkout"
        child.mkdir()
        with self.assertRaises(ValueError):
            BASELINE.validate_baseline(child, self.baseline)
        with patch.object(subprocess, "check_output") as git:
            for invalid in ("", "HEAD", "a" * 39, "A" * 40, "a" * 40 + "\n"):
                with self.assertRaises(ValueError):
                    BASELINE.validate_baseline(self.root, invalid)
            git.assert_not_called()

    def test_summary_checks_signature_and_source_without_disclosing_inputs(self):
        args = [sys.executable, str(ROOT / "scripts/contract-baseline.py")]
        summary = [*args, "--summary-json"]
        valid = subprocess.run(summary, capture_output=True, text=True, check=False, timeout=15)
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(json.loads(valid.stdout), {
            "check": "contract_baseline", "exit_code": 0, "counts": {"manifest_verified": 1},
        })
        rejected = subprocess.run([*summary, "--source", str(self.root)], capture_output=True, text=True, check=False, timeout=15)
        self.assertEqual(rejected.returncode, 1)
        self.assertEqual(rejected.stderr, "")
        self.assertEqual(json.loads(rejected.stdout)["counts"], {"manifest_verified": 1, "source_rejected": 1})
        plain = subprocess.run([*args, "--source", str(self.root)], capture_output=True, text=True, check=False, timeout=15)
        self.assertEqual(plain.returncode, 1)
        self.assertEqual(plain.stdout, "")
        self.assertNotIn("Traceback", plain.stderr)

        path = self.root / "private.json"
        manifest = json.loads((ROOT / "tests/fixtures/update-manifest-v1.json").read_text())
        manifest["sourceCommit"] = self.baseline
        for raw in (json.dumps(manifest).encode(), b"\xff", b'{"private":1,"private":2}'):
            path.write_bytes(raw)
            result = subprocess.run([*summary, "--manifest", str(path)], capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout)["counts"], {"manifest_rejected": 1})
        forbidden = subprocess.run([*args, "--manifest", str(path)], capture_output=True, text=True, check=False, timeout=15)
        self.assertEqual(forbidden.returncode, 2)
        self.assertEqual(forbidden.stdout, "")

    def test_different_commit_same_tree_fails(self):
        self.git("commit", "--allow-empty", "-qm", "same tree")
        with self.assertRaisesRegex(ValueError, "same tree"):
            BASELINE.validate_baseline(self.root, self.baseline)

    def test_non_ancestor_fails(self):
        self.candidate()
        future = self.git("rev-parse", "HEAD")
        self.git("checkout", "--detach", self.baseline)
        with self.assertRaises(subprocess.CalledProcessError):
            BASELINE.validate_baseline(self.root, future)


    def test_commit_graph_missing_link_is_not_ancestry(self):
        self.git("config", "gc.auto", "0")
        (self.root / "contract").write_text("v1\nv2\n")
        self.git("commit", "-qam", "middle")
        middle = self.git("rev-parse", "HEAD")
        (self.root / "contract").write_text("v1\nv2\nv3\n")
        self.git("commit", "-qam", "tip")
        self.git("commit-graph", "write", "--reachable")
        obj = self.root / ".git" / "objects" / middle[:2] / middle[2:]
        self.assertTrue(obj.is_file(), obj)
        obj.unlink()
        lied = subprocess.run(
            ["git", "-C", str(self.root), "merge-base", "--is-ancestor", self.baseline, "HEAD"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(lied.returncode, 0, lied.stderr)
        with self.assertRaises(subprocess.CalledProcessError):
            BASELINE.validate_baseline(self.root, self.baseline)

    def test_workflow_binds_selection_fetch_validation_and_worker(self):
        workflow = (ROOT / ".github/workflows/source-attestation.yml").read_text()
        selection = workflow.index("- name: Select signed reviewed contract baseline")
        fetch = workflow.index("- name: Fetch exact private contract baseline")
        validation = workflow.index("- name: Import and validate contract baseline object")
        receipt = workflow.index("- name: Capture executed Flutter gate identities")
        self.assertLess(selection, fetch)
        self.assertLess(fetch, validation)
        self.assertLess(validation, receipt)
        self.assertIn("ref: ${{ github.sha }}", workflow[:selection])
        self.assertIn("ref: ${{ steps.contract_baseline.outputs.sha }}", workflow[fetch:validation])
        self.assertIn("contract-baseline.py --source .", workflow[validation:receipt])
        self.assertIn("YUELINK_CONTRACT_BASELINE=%s", workflow[validation:receipt])
        self.assertIn('"$GITHUB_ENV"', workflow[validation:receipt])
        self.assertNotIn("- name: Run complete Flutter suite", workflow)


if __name__ == "__main__":
    unittest.main()
