"""Durable provenance cannot silently fall back or overwrite release evidence."""

import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "preserve", ROOT / "scripts/preserve-source-proof.py"
)
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
BINDING = {
    "tag": "v1.3.176",
    "source": "a" * 40,
    "builder": "b" * 40,
    "attestation_run": "123",
}


class DurableProofTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def test_durable_pair_verifies_exact_bytes(self):
        pair = {
            name: {"id": i, "size": 4}
            for i, name in enumerate((mod.PROOF, mod.BUNDLE), 1)
        }
        with (
            patch.object(mod, "assets", return_value=pair),
            patch.object(mod, "read", return_value=b"data"),
            patch.object(mod, "verify") as verify,
        ):
            self.assertEqual(mod.acquire(BINDING, 9, self.directory), "release-assets")
        verify.assert_called_once_with(
            BINDING, self.directory / mod.PROOF, self.directory / mod.BUNDLE
        )
        self.assertEqual((self.directory / mod.PROOF).read_bytes(), b"data")

    def test_partial_or_invalid_assets_never_fall_back(self):
        for pair in (
            {mod.PROOF: {"id": 1, "size": 4}},
            {
                name: {"id": i, "size": 4}
                for i, name in enumerate((mod.PROOF, mod.BUNDLE), 1)
            },
        ):
            with (
                self.subTest(pair=pair),
                patch.object(mod, "assets", return_value=pair),
                patch.object(mod, "read", return_value=b"data"),
                patch.object(
                    mod, "verify", side_effect=ValueError("bad signature")
                ) as verify,
                patch.object(mod.subprocess, "run") as run,
            ):
                with self.assertRaises(ValueError):
                    mod.acquire(BINDING, 9, self.directory)
                run.assert_not_called()
                self.assertLessEqual(verify.call_count, 1)

    def test_archive_survives_expired_artifact_without_download(self):
        archive = self.directory / "archive"
        tag = archive / BINDING["tag"]
        tag.mkdir(parents=True)
        for name in (mod.PROOF, mod.BUNDLE):
            (tag / name).write_bytes(b"original signed bytes")
        with (
            patch.object(mod, "ARCHIVE", archive),
            patch.object(mod, "assets", return_value={}),
            patch.object(mod, "verify") as verify,
            patch.object(mod.subprocess, "run") as run,
        ):
            self.assertEqual(
                mod.acquire(BINDING, 9, self.directory), "signed-migration-archive"
            )
            verify.assert_called_once_with(
                BINDING, self.directory / mod.PROOF, self.directory / mod.BUNDLE
            )
            run.assert_not_called()

    def test_incomplete_archive_fails_closed(self):
        archive = self.directory / "archive"
        (archive / BINDING["tag"]).mkdir(parents=True)
        with (
            patch.object(mod, "ARCHIVE", archive),
            patch.object(mod, "assets", return_value={}),
            self.assertRaisesRegex(ValueError, "incomplete migration"),
        ):
            mod.acquire(BINDING, 9, self.directory)

    def test_symlinked_archive_directory_fails_closed(self):
        archive = self.directory / "archive"
        real_dir = self.directory / "real-archive"
        real_dir.mkdir(parents=True)
        archive.mkdir(parents=True)
        for name in (mod.PROOF, mod.BUNDLE):
            (real_dir / name).write_bytes(b"original signed bytes")
        (archive / BINDING["tag"]).symlink_to(real_dir)
        with (
            patch.object(mod, "ARCHIVE", archive),
            patch.object(mod, "assets", return_value={}),
            self.assertRaisesRegex(ValueError, "incomplete migration"),
        ):
            mod.acquire(BINDING, 9, self.directory)

    def test_bundle_download_timeout_is_bounded_and_propagates(self):
        with (
            patch.object(mod, "ARCHIVE", self.directory / "absent"),
            patch.object(mod, "assets", return_value={}),
            patch.object(mod, "verify"),
            patch.object(
                mod.subprocess,
                "run",
                side_effect=mod.subprocess.TimeoutExpired("gh", 150),
            ) as run,
            self.assertRaises(mod.subprocess.TimeoutExpired),
        ):
            mod.acquire(BINDING, 9, self.directory)
        self.assertEqual(run.call_args.kwargs["timeout"], 150)

    def test_read_only_never_uploads(self):
        with (
            patch.object(mod, "acquire", return_value="signed-migration-archive"),
            patch.object(mod.subprocess, "run") as run,
        ):
            mod.preserve(BINDING, 9, self.directory, False)
            run.assert_not_called()

    def test_publication_no_clobber_and_readback_required(self):
        for name in (mod.PROOF, mod.BUNDLE):
            (self.directory / name).write_bytes(b"data")
        with (
            patch.object(
                mod, "acquire", side_effect=["actions-artifact", "actions-artifact"]
            ),
            patch.object(mod.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(ValueError, "absent after"):
                mod.preserve(BINDING, 9, self.directory, True)
            args = run.call_args.args[0]
            self.assertEqual(args[:4], ["gh", "release", "upload", BINDING["tag"]])
            self.assertNotIn("--clobber", args)

    def test_existing_durable_pair_does_not_upload(self):
        with (
            patch.object(mod, "acquire", return_value="release-assets"),
            patch.object(mod.subprocess, "run") as run,
        ):
            mod.preserve(BINDING, 9, self.directory, True)
            run.assert_not_called()

    def test_duplicate_asset_and_unfinished_upload_rejected(self):
        for values in (
            [None],
            [{"id": 1}],
            [{"id": 1, "name": mod.PROOF, "state": "uploaded", "size": True}],
            [{"id": 1, "name": mod.PROOF, "state": "uploaded"}],
            [{"id": 1, "name": mod.PROOF, "state": "new", "size": 4}],
            [
                {"id": 1, "name": mod.PROOF, "state": "uploaded", "size": 4},
                {"id": 2, "name": mod.PROOF, "state": "uploaded", "size": 4},
            ],
        ):
            with (
                self.subTest(values=values),
                patch.object(mod, "read", return_value=json.dumps(values).encode()),
                self.assertRaises(ValueError),
            ):
                mod.assets(9)

    def test_cli_rejects_bad_responses_without_disclosing_or_publishing(self):
        release = json.dumps({"tag_name": BINDING["tag"], "id": 9})
        binding = json.dumps(BINDING)
        for stage, responses in (
            ("release", [b"private-response"]),
            ("release", [b"[]"]),
            ("release", [b"{}"]),
            ("binding", [release, b"null"]),
            ("binding", [release, b"{}"]),
            ("proof", [release, binding, b'[{"id":1}]']),
            ("proof", [release, binding, OSError("private-path")]),
            (
                "proof",
                [release, binding, subprocess.TimeoutExpired("private-command", 1)],
            ),
        ):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                self.subTest(stage=stage),
                patch.object(mod.subprocess, "check_output", side_effect=responses),
                patch.object(mod.subprocess, "run") as run,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(
                    mod.main([*BINDING.values(), "--publish", "--json"]), 1
                )
                self.assertEqual(
                    json.loads(stdout.getvalue()),
                    {
                        "check": "preserve-source-proof",
                        "stage": stage,
                        "ok": False,
                        "exit_code": 1,
                    },
                )
                self.assertEqual(stderr.getvalue(), "")
                run.assert_not_called()

    def test_cli_keeps_plain_origin_and_silences_json_publication(self):
        origin = "actions-artifact"
        for extra in ([], ["--json"]):
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                self.subTest(extra=extra),
                patch.object(
                    mod,
                    "read",
                    return_value=json.dumps({"id": 9, "tag_name": BINDING["tag"]}),
                ),
                patch.object(
                    mod.subprocess, "check_output", return_value=json.dumps(BINDING)
                ),
                patch.object(
                    mod, "acquire", side_effect=[origin, "release-assets"]
                ) as acquire,
                patch.object(mod.subprocess, "run") as upload,
                patch.object(Path, "read_bytes", return_value=b"data"),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(mod.main([*BINDING.values(), "--publish", *extra]), 0)
                self.assertEqual(stderr.getvalue(), "")
                self.assertEqual(acquire.call_count, 2)
                if extra:
                    self.assertEqual(
                        json.loads(stdout.getvalue()),
                        {
                            "check": "preserve-source-proof",
                            "stage": origin,
                            "ok": True,
                            "exit_code": 0,
                        },
                    )
                    for stream in ("stdout", "stderr"):
                        self.assertEqual(
                            upload.call_args.kwargs[stream], subprocess.DEVNULL
                        )
                else:
                    self.assertEqual(stdout.getvalue(), origin + "\n")

    def test_workflow_preserves_before_promotion(self):
        text = (ROOT / ".github/workflows/publish.yml").read_text()
        self.assertLess(
            text.index("Preserve verified source proof before promotion"),
            text.index("- name: Sign root manifest and promote"),
        )
        self.assertIn('"$ATTESTATION_RUN" --publish', text)


if __name__ == "__main__":
    unittest.main()
