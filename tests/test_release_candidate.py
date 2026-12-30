"""Exercise live patch allocation and both hosted release admission boundaries."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from scripts import check_packaging_icons as packaging_icons
from scripts import release_candidate as candidate
from scripts import stable_preflight
from test_packaging_icons import make_png

SOURCE = "a" * 40
BUILDER = "b" * 40
TAG = "v1.3.212"


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.dry_run: dict[str, object] = {
            "id": 17,
            "run_attempt": 2,
            "run_number": 5,
            "status": "completed",
            "conclusion": "success",
            "display_title": f"Release dry run {SOURCE}",
            "path": ".github/workflows/release-dry-run.yml",
            "event": "workflow_dispatch",
            "head_branch": "master",
            "head_sha": BUILDER,
            "repository": {"full_name": candidate.REPOSITORY},
        }
        self.runs = [self.dry_run]
        self.job = {"name": f"Pre-tag receipt {TAG} 41/3", "status": "completed", "conclusion": "success"}
        self.proof = {"status": "completed", "conclusion": "success", "run_attempt": 3}
        self.enterContext(patch.object(candidate, "github", side_effect=self.github))
        self.enterContext(patch.object(candidate, "live_tag", return_value=candidate.next_tag("1.3.211")))

    def github(self, endpoint):
        if endpoint.startswith("workflows/release-dry-run.yml/runs?"):
            self.assertIn(f"head_sha={BUILDER}", endpoint)
            self.assertNotIn("status=success", endpoint)
            return {"workflow_runs": self.runs}
        if endpoint == "runs/41":
            return self.proof
        self.assertTrue(endpoint.startswith("runs/17/attempts/2/jobs?"), endpoint)
        return {"jobs": [self.job]}

    def require(self, tag=TAG):
        candidate.require_receipt(tag, SOURCE, BUILDER, "41")

    def summary(self, *args, code=0):
        with (patch.object(sys, "argv", ["candidate", *args]),
              redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()) as output):
            self.assertEqual(candidate.main(), code)
        self.assertEqual(errors.getvalue(), "")
        for value in (SOURCE, BUILDER, "private-marker"):
            self.assertNotIn(value, output.getvalue())
        report = json.loads(output.getvalue())
        self.assertEqual((report["ok"], report["exit_code"]), (code == 0, code))
        return report

    def test_json_next_tag_and_receipt_preserve_default_tag_output(self):
        with patch.object(sys, "argv", ["candidate", "next-tag"]), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(candidate.main(), 0)
        self.assertEqual(output.getvalue(), TAG + "\n")
        self.assertEqual(self.summary("--json", "next-tag")["tag"], TAG)
        args = (SOURCE, BUILDER, "41", "--json")
        self.assertEqual(self.summary("require", TAG, *args)["issues"], [])
        for tag in ("v1.3.210", "v1.3.211", "v1.3.213"):
            with self.subTest(tag=tag), patch.object(candidate, "github") as lookup:
                self.assertEqual(self.summary("require", tag, *args, code=1)["issues"], ["not_next_patch"])
                lookup.assert_not_called()
        self.runs.clear()
        self.assertEqual(self.summary("require", TAG, *args, code=1)["issues"], ["missing_receipt"])

    def test_untrusted_manifest_and_receipt_errors_are_redacted(self):
        with patch.object(candidate, "live_tag", side_effect=ValueError("private-marker")):
            self.assertEqual(self.summary("next-tag", "--json", code=1)["issues"], ["unverified_candidate"])
        with patch.object(candidate, "github", side_effect=KeyError("private-marker")):
            result = self.summary("--json", "require", TAG, SOURCE, BUILDER, "41", code=1)
            self.assertEqual(result["issues"], ["unverified_candidate"])

    def test_same_tag_remains_admissible_until_it_is_live(self):
        self.assertEqual(candidate.next_tag("1.3.211"), TAG, "increment only the live patch")
        self.require()
        self.require()
        with (
            patch.object(candidate, "live_tag", return_value=candidate.next_tag("1.3.212")),
            self.assertRaisesRegex(ValueError, "live \\+ 1 patch"),
        ):
            self.require()

    def test_skip_and_live_reuse_are_refused(self):
        for tag in ("v1.3.213", "v1.3.211", "v1.4.0", "v1.3.0212"):
            with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "live \\+ 1 patch"):
                self.require(tag)

    def test_invalid_live_version_is_closed(self):
        for value in ("01.3.211", "1.03.211", "1.3.00", "1.3", "1.3.211-pre", "1.3.2+5",
                      "1.3.２", "1.3.2\n", True, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid live stable"):
                candidate.next_tag(value)
        self.assertEqual(candidate.next_tag("0.0.9"), "v0.0.10")

    def test_invalid_tag_does_not_read_live_root(self):
        with patch.object(candidate, "live_tag") as live:
            for tag in ("v1.3.0212", "x1.3.212", "v1.3.212\n", "v1.3.212+1"):
                with self.subTest(tag=tag), self.assertRaises(ValueError):
                    self.require(tag)
            live.assert_not_called()

    def test_run_numbers_cannot_select_an_older_green_receipt_lexically(self):
        self.runs[:] = [dict(self.dry_run, run_number="9"),
                        dict(self.dry_run, run_number="10", conclusion="failure")]
        with self.assertRaisesRegex(ValueError, "序号"):
            self.require()

    def test_ambiguous_run_numbers_fail_in_both_orders(self):
        self.runs.append(dict(self.dry_run, conclusion="failure"))
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "序号重复"):
                self.require()
            self.runs.reverse()

    def test_receipt_identifiers_must_be_positive_integers(self):
        for obj, key in ((self.dry_run, "id"), (self.dry_run, "run_number"),
                         (self.dry_run, "run_attempt"), (self.proof, "run_attempt")):
            for value in (True, 0, -1, 1.0, "3", None):
                with (self.subTest(field=key, value=value), patch.dict(obj, {key: value}),
                      self.assertRaisesRegex(ValueError, "序号")):
                    self.require()

    def test_untrusted_verifier_error_is_not_echoed(self):
        with (patch.object(sys, "argv", ["candidate", "next-tag"]),
              patch.object(candidate, "live_tag", side_effect=ValueError("private-marker")),
              redirect_stderr(io.StringIO()) as errors):
            self.assertEqual(candidate.main(), 1)
        self.assertNotIn("private-marker", errors.getvalue())

    def test_missing_or_different_source_builder_or_workflow_cannot_supply_receipt(self):
        self.runs.clear()
        with self.assertRaisesRegex(ValueError, "missing release dry-run receipt"):
            self.require()
        for field, value in (("display_title", f"Release dry run {BUILDER}"), ("head_sha", SOURCE),
                             ("event", "push"), ("head_branch", "side"), ("path", "other.yml"),
                             ("repository", {"full_name": "fixture/other"})):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "missing release dry-run receipt"):
                self.runs[:] = [{**self.dry_run, field: value}]
                self.require()

    def test_latest_red_or_pending_run_supersedes_green_receipt(self):
        for status, result in (("completed", "failure"), ("in_progress", None), ("completed", "cancelled")):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, "latest release dry run"):
                self.runs[:] = [self.dry_run, {**self.dry_run, "run_number": 6, "status": status, "conclusion": result}]
                self.require()

    def test_job_must_cover_tag_and_exact_green_attestation_attempt(self):
        for field, value in (("name", "Pre-tag receipt v1.3.213 41/3"),
                             ("name", f"Pre-tag receipt {TAG} 43/3"),
                             ("name", f"Pre-tag receipt {TAG} 41/2"), ("conclusion", "skipped")):
            with (
                self.subTest(value=value),
                patch.dict(self.job, {field: value}),
                self.assertRaisesRegex(ValueError, "missing successful receipt job"),
            ):
                self.require()
        with patch.dict(self.proof, conclusion="failure"), self.assertRaisesRegex(ValueError, "attestation is not green"):
            self.require()

    def test_bad_coordinates_are_rejected(self):
        for source, run_id, reason in (("HEAD", "41", "invalid receipt commit"),
                                       (SOURCE, "latest", "invalid attestation run")):
            with self.assertRaisesRegex(ValueError, reason):
                candidate.require_receipt(TAG, source, BUILDER, run_id)


class AbandonedTagTests(unittest.TestCase):
    def test_registry_records_only_unpublishable_releases(self):
        self.assertEqual(candidate.abandoned_tags(), frozenset({"v1.3.212", "v1.3.241", "v1.3.246", "v1.3.254", "v1.3.255", "v1.3.257", "v1.3.269", "v1.3.282"}))
        self.assertEqual(candidate.allocate_tag("1.3.240"), "v1.3.242")
        self.assertEqual(candidate.allocate_tag("1.3.244"), "v1.3.245")

    def test_cancelled_android_release_does_not_consume_an_extra_patch(self):
        expected = candidate.allocate_tag("1.3.245")
        self.assertEqual(expected, "v1.3.247")
        self.assertEqual(candidate.allocate_tag("1.3.247"), "v1.3.248")
        with patch.object(candidate, "live_tag", return_value=expected), patch.object(candidate, "pages") as pages:
            for tag in ("v1.3.246", "v1.3.248"):
                with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, r"live \+ 1 patch"):
                    candidate.require_receipt(tag, SOURCE, BUILDER, "41")
            pages.assert_not_called()

    def test_allocation_passes_only_over_recorded_abandoned_tags(self):
        burned = frozenset({"v1.3.212"})
        self.assertEqual(candidate.allocate_tag("1.3.211", burned), "v1.3.213")
        self.assertEqual(candidate.allocate_tag("1.3.211", frozenset()), "v1.3.212")
        self.assertEqual(candidate.allocate_tag("1.3.212", burned), "v1.3.213")
        self.assertEqual(candidate.allocate_tag("1.3.211", frozenset({"v1.3.212", "v1.3.213"})), "v1.3.214")
        # An unrecorded gap is still a skip: only listed tags are passed over.
        self.assertEqual(candidate.allocate_tag("1.3.211", frozenset({"v1.3.213"})), "v1.3.212")

    def test_live_tag_uses_the_registry_and_admission_refuses_other_numbers(self):
        with patch.object(candidate, "live_tag", return_value=candidate.allocate_tag("1.3.211")):
            self.assertEqual(candidate.live_tag(), "v1.3.213")
            for tag in ("v1.3.212", "v1.3.214", "v1.3.211"):
                with self.subTest(tag=tag), self.assertRaisesRegex(ValueError, "live \\+ 1 patch"):
                    candidate.require_receipt(tag, SOURCE, BUILDER, "41")

    def test_entries_need_reason_evidence_decision_and_unique_valid_tags(self):
        good = {"tag": "v1.3.212", "reason": "r", "evidence": "e", "decision": "d"}
        bad = [
            {**good, "reason": " "}, {**good, "evidence": ""}, {**good, "decision": None},
            {**good, "tag": "1.3.212"}, {**good, "tag": "v1.3.0212"}, {**good, "extra": "x"},
            {"tag": "v1.3.212"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "abandoned.json"
            for entry in bad:
                with self.subTest(entry=entry), self.assertRaises(ValueError):
                    path.write_text(json.dumps({"schema": 1, "abandoned": [entry]}))
                    candidate.abandoned_tags(path)
            for document in ({"schema": 2, "abandoned": []}, {"schema": 1}, [],
                             {"schema": True, "abandoned": [good]}, {"schema": 1.0, "abandoned": [good]}):
                with self.subTest(document=document), self.assertRaises(ValueError):
                    path.write_text(json.dumps(document))
                    candidate.abandoned_tags(path)
            path.write_text('{"schema":2,"schema":1,"abandoned":[]}')
            with self.assertRaises(ValueError):
                candidate.abandoned_tags(path)
            path.write_text(json.dumps({"schema": 1, "abandoned": [good, good]}))
            with self.assertRaisesRegex(ValueError, "duplicate"):
                candidate.abandoned_tags(path)


class LiveRootTests(unittest.TestCase):
    def test_signed_older_root_cannot_allocate_a_downgrade(self):
        old = (ROOT / "tests/fixtures/update-manifest-v1.3.210.json").read_bytes()
        with (patch.object(candidate, "read_live_manifest", return_value=old),
              self.assertRaisesRegex(ValueError, "below the reviewed minimum")):
            candidate.live_tag()

    def test_tampered_manifest_cannot_allocate_a_version(self):
        manifest = json.loads((ROOT / "tests/fixtures/update-manifest-v1.json").read_bytes())
        manifest["version"] = candidate.next_tag(manifest["version"])[1:]
        with (
            patch.object(candidate, "read_live_manifest", return_value=json.dumps(manifest).encode()),
            self.assertRaisesRegex(ValueError, "signature"),
        ):
            candidate.live_tag()

    def test_transport_failure_and_oversized_response_are_closed(self):
        with (
            patch.object(candidate.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "curl")),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            candidate.live_tag()
        with (
            patch.object(candidate, "read_live_manifest", return_value=b"a" * (candidate.MAX_UPDATE_MANIFEST_BYTES + 1)),
            self.assertRaisesRegex(ValueError, "exceeds size limit"),
        ):
            candidate.live_tag()


class PreflightTests(unittest.TestCase):
    def _write_manifest(self, entries: list[tuple[str, str, object]]) -> None:
        Path("brand").mkdir(exist_ok=True)
        targets = []
        for rel_path, variant, size in entries:
            digest = hashlib.sha256(Path(rel_path).read_bytes()).hexdigest()
            targets.append(
                {
                    "path": rel_path,
                    "variant": variant,
                    "size": size,
                    "sha256": digest,
                }
            )
        Path("brand/brand-assets.manifest.json").write_text(
            json.dumps({"schema": 1, "repo": "yuelink", "targets": targets}),
            encoding="utf-8",
        )

    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(root))
        self.iconset = Path("macos/Runner/Assets.xcassets/AppIcon.appiconset")
        self.iconset.mkdir(parents=True)
        images = [{"filename": f"app_icon_{size}.png"} for size in (16, 32, 64, 128, 256, 512, 1024)]
        (self.iconset / "Contents.json").write_text(json.dumps({"images": images}))
        Path("assets").mkdir()
        icon = make_png(1024, 1024)
        Path("assets/icon.png").write_bytes(icon)
        Path("assets/icon_desktop.png").write_bytes(icon)
        Path("assets/dmg_background.png").write_bytes(make_png(660, 400))
        manifest_entries: list[tuple[str, str, object]] = [
            ("assets/dmg_background.png", "dmg", [660, 400]),
            ("assets/icon.png", "full", 1024),
            ("assets/icon_desktop.png", "squircle", 1024),
        ]
        for image in images:
            path = self.iconset / image["filename"]
            size = int(path.stem.removeprefix("app_icon_"))
            path.write_bytes(make_png(size, size))
            manifest_entries.append((path.as_posix(), "squircle", size))
        self._write_manifest(manifest_entries)
        self.manifest_entries = manifest_entries
        self.env = {
            "GITHUB_REF": "refs/heads/master",
            "GITHUB_WORKFLOW": "Release dry run",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "RELEASE_TAG": TAG,
        }
        self.enterContext(patch.dict(os.environ, self.env))
        self.execute = self.enterContext(patch.object(stable_preflight.subprocess, "run"))

    def test_rehearsal_and_tag_run_the_same_stable_source_gate_and_packager(self):
        for ref in ("refs/heads/master", f"refs/tags/{TAG}"):
            with self.subTest(ref=ref), patch.dict(os.environ, GITHUB_REF=ref):
                self.execute.reset_mock()
                self.assertEqual(stable_preflight.main(), 0)
                release, compare_icons, icons = self.execute.call_args_list
                self.assertEqual(release.args[0], ["bash", "scripts/ci/release_preflight.sh"])
                self.assertEqual(release.kwargs["env"]["GITHUB_REF"], f"refs/tags/{TAG}")
                self.assertEqual(os.environ["GITHUB_REF"], ref)
                self.assertTrue(release.kwargs["check"], "source preflight failure must block receipt")
                self.assertEqual(
                    compare_icons.args[0][:5],
                    [sys.executable, "scripts/check_brand_parity.py", "--root", ".", "--compare-artifacts"],
                )
                self.assertTrue(compare_icons.kwargs["check"], "artifact comparison failure must block receipt")
                self.assertEqual(icons.args[0], ["dart", "run", "tool/round_appicon.dart"])
                self.assertTrue(icons.kwargs["check"], "packaging failure must block receipt")

    def test_failure_in_source_preflight_or_packager_blocks_the_receipt(self):
        failure = subprocess.CalledProcessError(1, "fixture")
        for results in ([failure], [None, failure], [None, None, failure]):
            with self.subTest(results=results), self.assertRaises(subprocess.CalledProcessError):
                self.execute.side_effect = results
                stable_preflight.main()

    def test_untrusted_rehearsal_context_does_not_start_the_source_gate(self):
        for field, value in (("GITHUB_REF", "refs/heads/side"), ("GITHUB_WORKFLOW", "Build YueLink"),
                             ("GITHUB_EVENT_NAME", "push")):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {field: value}),
                self.assertRaisesRegex(ValueError, "requires the release dry-run workflow on master"),
            ):
                stable_preflight.main()
            self.execute.assert_not_called()

    def test_missing_packaging_input_or_catalog_entry_blocks_preflight(self):
        icon = self.iconset / "app_icon_512.png"
        icon.write_bytes((self.iconset / "app_icon_32.png").read_bytes())
        with self.assertRaisesRegex(ValueError, "dimensions or format differ: app_icon_512"):
            stable_preflight.main()
        icon.unlink()
        with self.assertRaisesRegex(ValueError, "missing packaging icon"):
            stable_preflight.main()
        (self.iconset / "Contents.json").write_text('{"images":[]}')
        with self.assertRaisesRegex(ValueError, "icon catalog differs"):
            stable_preflight.main()

    def test_unmanaged_or_retired_packaging_icon_blocks_preflight(self):
        filtered = [row for row in self.manifest_entries if row[0] != "assets/dmg_background.png"]
        self._write_manifest(filtered)
        with self.assertRaisesRegex(ValueError, "UNMANAGED-PACKAGING-ICON: assets/dmg_background.png"):
            stable_preflight.main()

        self._write_manifest(self.manifest_entries)
        manifest_path = Path("brand/brand-assets.manifest.json")
        retired_sha = next(iter(packaging_icons.RETIRED_LOGO_SHA256))
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        doc["targets"][0]["sha256"] = retired_sha
        manifest_path.write_text(json.dumps(doc), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "RETIRED-LOGO-HASH"):
            stable_preflight.main()

        manifest_path.unlink()
        with self.assertRaisesRegex(ValueError, "BRAND-MANIFEST-MISSING"):
            stable_preflight.main()

    def test_invalid_stable_tag_never_starts_source_gates(self):
        for tag in ("", "pre", TAG + "-pre", "v1.3.0212", TAG + "\n"):
            for ref in ("refs/heads/master", f"refs/tags/{tag}"):
                with self.subTest(tag=tag, ref=ref), patch.dict(os.environ, RELEASE_TAG=tag, GITHUB_REF=ref):
                    with self.assertRaisesRegex(ValueError, "stable tag"):
                        stable_preflight.main()
                    self.execute.assert_not_called()


class WorkflowTests(unittest.TestCase):
    def jobs(self, name):
        return yaml.safe_load((ROOT / ".github/workflows" / name).read_text())["jobs"]

    def test_receipt_is_downstream_of_shared_validation(self):
        dry = self.jobs("release-dry-run.yml")
        build = self.jobs("build.yml")
        for job in ("plan", "validate"):
            self.assertEqual(dry[job]["uses"], build[job]["uses"])
        self.assertEqual(set(dry["receipt"]["needs"]), {"plan", "version", "validate"}, "receipt needs validation")
        self.assertIn("needs.version.outputs.tag", dry["validate"]["with"]["intended_tag"])
        self.assertIn("test \"$KIND\" = stable", dry["receipt"]["steps"][0]["run"])
        steps = self.jobs("validate.yml")["preflight"]["steps"]
        gate = next(s for s in steps if s.get("name") == "Run in-workflow release gates")
        self.assertIn("stable_preflight.py", gate["run"])
        self.assertIn("github.workflow == 'Release dry run'", gate["env"]["REUSE_SOURCE_GATES"])
        self.assertIn("inputs.intended_tag || github.ref_name", gate["env"]["RELEASE_TAG"])

    def test_tag_plan_and_publication_both_require_receipt(self):
        plan = self.jobs("plan.yml")
        steps = plan["source_binding"]["steps"]
        guard = steps[-1]
        self.assertIn("release_candidate.py require", guard["run"], "tag plan must require a green dry-run receipt")
        self.assertIn("startsWith(github.ref, 'refs/tags/')", guard["if"])
        self.assertIn("steps.bind.outputs.attestation_run_id", guard["env"]["ATTESTATION"])
        self.assertIn("source_binding", plan["prepare"]["needs"])
        publish = self.jobs("publish.yml")["release"]["steps"]
        index = next(i for i, step in enumerate(publish) if "release_candidate.py require" in step.get("run", ""))
        self.assertLess(index, next(i for i, step in enumerate(publish) if "promote" in step.get("name", "").lower()))
        self.assertIn("needs.plan.result == 'success'", self.jobs("build.yml")["publish"]["if"])
