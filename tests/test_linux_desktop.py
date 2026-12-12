"""Acceptance boundaries for a fresh, signed Linux desktop package."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from scripts import verify_linux_desktop as desktop

ROOT = Path(__file__).resolve().parents[1]


class DesktopTests(unittest.TestCase):
    def test_alpha_padding_and_decorations_do_not_make_a_blank_window_pass(self):
        pixels = bytearray(b"\0\0\0\xff" * 900 * 600)
        pixels[: 900 * 60 * 4] = bytes(range(256)) * (900 * 60 * 4 // 256) + bytes(192)
        pixels[3::4] = bytes(i % 256 for i in range(900 * 600))
        self.assertFalse(desktop.populated(desktop.frame_stats(900, 600, 24, pixels)))

    def test_progress_indicator_alone_is_insufficient(self):
        pixels = bytearray(900 * 600 * 4)
        pixels[900 * 90 * 4 : 900 * 91 * 4] = bytes(range(180)) * 20
        self.assertFalse(desktop.populated(desktop.frame_stats(900, 600, 24, pixels)))

    def test_colorful_interior_passes(self):
        pixels = bytes(range(252)) * (900 * 600 * 4 // 252 + 1)
        self.assertTrue(
            desktop.populated(desktop.frame_stats(900, 600, 24, pixels[:2160000]))
        )

    def test_small_unexpected_or_truncated_frames_fail(self):
        for width, height, depth in [
            (800, 600, 24),
            (900, 599, 24),
            (900, 600, 32),
            (900, 600, 24),
        ]:
            with (
                self.subTest(frame=(width, height, depth)),
                self.assertRaises(ValueError),
            ):
                desktop.frame_stats(width, height, depth, b"")

    def test_owned_window_requires_matching_pid_title_and_close_protocol(self):
        self.assertTrue(desktop.owned_window(42, [42], "YueLink", True))
        for pids, title, close in [
            ([], "YueLink", True),
            ([7], "YueLink", True),
            ([42, 7], "YueLink", True),
            ([42], "YueLink Helper", True),
            ([42], "YueLink", False),
        ]:
            self.assertFalse(desktop.owned_window(42, pids, title, close))

    def test_native_mapping_requires_exact_bundle_paths(self):
        binary = Path("/app/usr/bin/yuelink")
        paths = {
            str(binary),
            "/app/usr/bin/lib/libapp.so",
            "/app/usr/bin/lib/libflutter_linux_gtk.so",
        }
        self.assertTrue(desktop.mapped(binary, paths))
        for path in paths:
            self.assertFalse(
                desktop.mapped(binary, (paths - {path}) | {path + " (deleted)"})
            )
        self.assertFalse(desktop.mapped(Path("/system/yuelink"), paths))

    def test_system_child_and_detached_bundle_child_both_count_as_remaining(self):
        exes = [Path(f"/proc/{pid}/exe") for pid in (45, 46, 47, 48)]
        with (
            patch.object(Path, "glob", return_value=exes),
            patch.object(
                Path,
                "readlink",
                side_effect=[
                    Path("/usr/bin/sleep"),
                    Path("/app/usr/bin/helper"),
                    Path("/usr/bin/Xvfb"),
                ],
            ),
            patch.object(
                desktop.os,
                "getsid",
                create=True,
                side_effect=[42, 46, 10, ProcessLookupError()],
            ),
        ):
            self.assertEqual(desktop.remaining(Path("/app"), 42), [45, 46])

    def test_close_rejects_crashes_lingering_windows_and_children(self):
        desktop.check_exit(0, False, [])
        for code, visible, children in [
            (-11, False, []),
            (1, False, []),
            (0, True, []),
            (0, False, [81]),
        ]:
            with self.assertRaises(RuntimeError):
                desktop.check_exit(code, visible, children)

    def test_manual_read_only_job_does_not_take_an_executable_url(self):
        workflow = yaml.load(
            (ROOT / ".github/workflows/policy-ci.yml").read_text(),
            Loader=yaml.BaseLoader,
        )
        if not isinstance(workflow, dict):
            self.fail("expected a workflow mapping")
        inputs = workflow["on"]["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["linux_appimage"]["type"], "boolean")
        self.assertEqual(inputs["linux_appimage"]["default"], "false")
        job = workflow["jobs"]["linux_appimage"]
        self.assertEqual(
            job["if"],
            "github.event_name == 'workflow_dispatch' && inputs.linux_appimage",
        )
        self.assertEqual(job["needs"], "manifest_contract")
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertNotIn("permissions", job)
        self.assertNotIn("secrets.", str(job))
        self.assertEqual(job["steps"][0]["with"]["persist-credentials"], "false")
        self.assertEqual(job["steps"][-1]["run"], "scripts/check-linux-desktop.sh")

    def test_signature_and_digest_precede_isolated_execution(self):
        text = (ROOT / "scripts/check-linux-desktop.sh").read_text()
        checks = [
            "verify-update-manifest.py",
            "cmp ",
            "sha256sum --check",
            "unshare --net",
            "setpriv",
            "--appimage-extract",
            "verify_linux_desktop.py",
        ]
        positions = [text.index(check) for check in checks]
        self.assertEqual(positions, sorted(positions))
        for flag in [
            "--clear-groups",
            "--no-new-privs",
            "env -i",
            "-nolisten tcp",
            "timeout",
        ]:
            self.assertIn(flag, text)
