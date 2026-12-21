"""Offline CLI contracts for bot, public workflow and release cache diagnostics."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import check_bot_handle as bot
from scripts import check_public_build as public
from scripts import release_cache_plan as cache

ROOT = Path(__file__).resolve().parents[1]
BOT = ROOT / "scripts/check_bot_handle.py"
PUBLIC = ROOT / "scripts/check_public_build.py"
CACHE = ROOT / "scripts/release_cache_plan.py"
BUILD = ROOT / ".github/workflows/build.yml"
SHA = "a" * 40


class DiagnosticTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "github-output"
        self.env = dict(os.environ, GITHUB_OUTPUT=str(self.output))

    def cli(
        self, script: Path, *args: str, status: int = 0
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, str(script), *args],
            cwd=self.root,
            env=self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result

    def diagnostic(self, script: Path, *args: str, status: int = 0) -> dict:
        result = self.cli(script, *args, status=status)
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertIs(data["ok"], status == 0)
        if script in (PUBLIC, BOT):
            self.assertEqual(data["exit_code"], status)
            self.assertEqual(data["check"], "public_build" if script == PUBLIC else "bot_handle")
        self.assertEqual(list(data), sorted(data))
        if status:
            self.assertTrue(data["issues"])
            self.assertEqual(data["issues"], sorted(data["issues"]))
        self.assertFalse(self.output.exists())
        return data

    def test_usage_still_returns_two(self) -> None:
        for script, args in ((BOT, ("a", "b")), (PUBLIC, ()), (CACHE, ("keys",))):
            with self.subTest(script=script):
                plain = self.cli(script, *args, status=2)
                self.assertEqual(plain.stdout, "")
                self.assertIn("usage:", plain.stderr)
                self.diagnostic(script, "--json", *args, status=2)

    def test_bot_floor_and_sorted_hits(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        for index in range(bot.MIN_FILES - 1):
            (scripts / f"{index}.py").touch()
        below = self.diagnostic(BOT, str(self.root), "--json", status=1)
        self.assertEqual(below["scanned"], bot.MIN_FILES - 1)
        self.assertIn("scanned only", below["issues"][0])
        (scripts / "z.py").touch()
        clean = self.diagnostic(BOT, "--json", str(self.root))
        self.assertEqual(clean["scanned"], clean["min_files"])
        self.assertEqual(clean["issues"], [])
        (scripts / "z.py").write_text(bot.RETIRED_URL.upper(), encoding="utf-8")
        (scripts / "a.py").write_text(bot.RETIRED_HANDLE, encoding="utf-8")
        (scripts / "b.py").write_bytes(b"\xff")
        bad = self.diagnostic(BOT, "--json", str(self.root), status=1)
        self.assertEqual(bad["errors"], ["scripts/b.py: not utf-8"])
        self.assertEqual(
            bad["hits"],
            [
                {"path": "scripts/a.py", "label": "retired-handle"},
                {"path": "scripts/z.py", "label": "retired-handle"},
                {"path": "scripts/z.py", "label": "retired-url"},
            ],
        )
        self.assertNotIn(bot.RETIRED_HANDLE, str(bad))

    def test_bot_invalid_arguments_and_incomplete_walk_are_distinct(self) -> None:
        for arg in ("", "  ", "--json", "--unknown"):
            self.diagnostic(BOT, "--json", arg, status=2)
        file = self.root / "private-fixture"
        file.touch()
        for path in (file, file.with_suffix(".missing")):
            report = self.diagnostic(BOT, "--json", str(path), status=1)
            self.assertEqual(report["scanned"], 0)
            self.assertTrue(report["errors"])
            self.assertNotIn(file.name, str(report))
        with patch.object(bot, "candidate_files", side_effect=PermissionError(file.name)):
            failed = bot.scan(self.root)
        self.assertTrue(failed.errors)
        self.assertNotIn(file.name, str(failed.errors))

    def test_bot_file_missing_after_enumeration(self) -> None:
        vanished = self.root / "scripts/gone.py"
        with patch.object(bot, "candidate_files", return_value=[vanished]):
            result = bot.scan(self.root)
        self.assertEqual(result.errors, ("scripts/gone.py: missing during scan",))

    def test_bot_missing_or_linked_root_never_scans_the_target(self) -> None:
        root = self.root / "private-fixture"
        missing = self.diagnostic(BOT, str(root), "--json", status=1)
        self.assertEqual(missing["errors"], ["scan root is missing"])
        root.symlink_to(ROOT, target_is_directory=True)
        linked = self.diagnostic(BOT, "--json", str(root), status=1)
        self.assertEqual(linked["scanned"], 0)
        self.assertEqual(linked["errors"], ["scan root is a symlink"])

    def test_bot_detects_uppercase_suffix_and_rejects_null_bytes(self) -> None:
        scripts = self.root / "scripts"
        scripts.mkdir()
        for index in range(bot.MIN_FILES):
            (scripts / f"{index}.py").touch()
        doc = scripts / "guide.MD"
        doc.write_text("@yuetoo_bot", encoding="utf-8-sig")
        clean = self.diagnostic(BOT, "--json", str(self.root))
        self.assertEqual(clean["scanned"], bot.MIN_FILES + 1)
        doc.write_text(bot.RETIRED_HANDLE.upper(), encoding="utf-8-sig")
        (scripts / "0.py").write_bytes(bot.RETIRED_HANDLE.encode("utf-16-le"))
        bad = self.diagnostic(BOT, str(self.root), "--json", status=1)
        self.assertEqual(bad["hits"], [{"path": "scripts/guide.MD", "label": "retired-handle"}])
        self.assertEqual(bad["errors"], ["scripts/0.py: null byte in UTF-8 text"])
        self.assertNotIn(bot.RETIRED_HANDLE, str(bad).lower())

    def test_public_default_and_json(self) -> None:
        plain = self.cli(PUBLIC, str(BUILD))
        self.assertEqual(plain.stdout, "public build workflow self-check passed\n")
        self.assertEqual(self.diagnostic(PUBLIC, str(BUILD), "--json")["issues"], [])
        relative = ".github/workflows/build.yml"
        missing_entry = self.diagnostic(PUBLIC, relative, "--json", status=1)
        self.assertEqual(missing_entry["workflow"], relative)
        entry = self.root / ".github/workflows/build.yml"
        entry.parent.mkdir(parents=True)
        entry.touch()
        plain = self.cli(PUBLIC, str(entry), status=1)
        self.assertEqual(plain.stdout, "")
        self.assertTrue(plain.stderr.startswith("::error::missing reusable workflow"))
        missing = self.diagnostic(PUBLIC, "--json", str(entry), status=1)
        self.assertEqual(
            missing["issues"],
            sorted(
                f"missing reusable workflow {name}" for name in public.CALLED.values()
            ),
        )
        for name in public.CALLED.values():
            (entry.parent / name).touch()
        for content in (b"  \n", b"\xff", b"bad\0text", b"jobs: {}"):
            with self.subTest(content=content):
                entry.write_bytes(content)
                self.diagnostic(PUBLIC, str(entry), "--json", status=1)
        entry.write_text("uses: ./.github/workflows/plan.yml\n", encoding="utf-8")
        self.assertIn(
            "plan.yml",
            self.diagnostic(PUBLIC, "--json", str(entry), status=1)["issues"][0],
        )

    def test_public_bom_and_missing_nested_reference_are_actionable(self) -> None:
        entry = self.root / ".github/workflows/build.yml"
        entry.parent.mkdir(parents=True)
        for name in public.CALLED.values():
            (entry.parent / name).write_text("jobs: {}\n", encoding="utf-8")
        entry.write_bytes(b"\xef\xbb\xbf")
        empty = self.diagnostic(PUBLIC, "--json", str(entry), status=1)
        self.assertEqual(empty["issues"], ["public build workflow is empty: build.yml"])
        entry.write_text("uses: ./.github/workflows/plan.yml\n", encoding="utf-8-sig")
        plan = entry.with_name("plan.yml")
        plan.write_text("# caller\n  uses : './.github/workflows/private-fixture.yml' # note\n")
        bad = self.diagnostic(PUBLIC, str(entry), "--json", status=1)
        self.assertEqual(bad["issues"], ["reusable workflow is missing: workflow (plan.yml:2)"])
        plain = self.cli(PUBLIC, str(entry), status=1)
        self.assertEqual(plain.stderr, f"::error::{bad['issues'][0]}\n")

    def test_public_job_and_traversal_agree_on_quoted_references(self) -> None:
        for quote in ("", "'", '"'):
            with self.subTest(quote=quote):
                call = f"    uses : {quote}./.github/workflows/plan.yml{quote}  # note\n"
                text = f"  plan:\n{call}"
                message = "build.yml plan job does not call plan.yml"
                self.assertNotIn(message, public.issues(text))
                self.assertIn(message, public.issues(text.replace("plan.yml", "plan.yml@ref")))
                self.assertIn(message, public.issues(text.replace(": ", ":")))

    def test_malformed_pin_cannot_hide_among_valid_pins(self) -> None:
        text = "  GO_VERSION: '1.2.3'\n  GO_VERSION: '..'\n"
        self.assertTrue(
            any(msg.startswith("GO_VERSION") for msg in public.issues(text))
        )
        installer = f"onesyue/yuelink-ci/.github/actions/setup-flutter@{SHA}"
        mixed = f"uses: {installer}f\nYUELINK_FLUTTER_INSTALLER: {installer}\n"
        self.assertTrue(
            any("expected one setup-flutter" in msg for msg in public.issues(mixed))
        )
        with self.assertRaises(cache.PlanError):
            cache.env_pin(text, "GO_VERSION")
        matrix = cache.BUILD_MATRIX.read_text(encoding="utf-8")
        pins = cache.toolchain(matrix)
        for name, bad in (("ndk", ".."), ("xcode", "26.")):
            with self.subTest(name=name), self.assertRaises(cache.PlanError):
                cache.toolchain(matrix.replace(pins[name], bad))

    def test_public_config_errors_never_echo_input_values(self) -> None:
        marker = "private-fixture"
        entry = self.root / marker / ".github/workflows/build.yml"
        entry.parent.mkdir(parents=True)
        for name in public.CALLED.values():
            (entry.parent / name).write_text("jobs: {}\n")
        installer = f"onesyue/yuelink-ci/.github/actions/setup-flutter@{marker}@{SHA}"
        entry.write_text(
            f"uses: {installer}\nYUELINK_FLUTTER_INSTALLER: {installer}\n"
            f"YUELINK_FLUTTER_INSTALLER: {marker} extra\n"
            f"uses: android-actions/setup-android@v3\n  packages: {marker}\n      - name: next\n"
        )
        plain = self.cli(PUBLIC, str(entry), status=1)
        report = self.diagnostic(PUBLIC, "--json", str(entry), status=1)
        for text in (plain.stderr, str(report)):
            self.assertNotIn(marker, text)
            self.assertIn("expected one setup-flutter", text)
            self.assertIn("YUELINK_FLUTTER_INSTALLER", text)
            self.assertIn("platform-tools", text)
        entry.write_bytes(b"\xff")
        self.assertNotIn(marker, str(self.diagnostic(PUBLIC, "--json", str(entry), status=1)))
        android = "uses: android-actions/setup-android@v3\n  packages: platform-tools{}\n      - name: next\n"
        for suffix, valid in ((" # comment", True), ("#invalid", False)):
            issues = public.issues(android.format(suffix))
            self.assertEqual(any("platform-tools" in item for item in issues), not valid)

    def test_matrix_rejects_invalid_json_rows_and_duplicates(self) -> None:
        row = {"platform": "android", "os": "ubuntu-24.04"}
        for literal in (
            "",
            "[",
            "{}",
            "[]",
            "[null]",
            "[1]",
            '[["os","platform"]]',
            json.dumps([row, row]),
            json.dumps([{**row, "os": "  "}]),
            json.dumps([{**row, "platform": None}]),
            json.dumps([{**row, "extra": ""}]),
        ):
            with self.subTest(literal=literal), self.assertRaises(cache.PlanError):
                cache.platform_matrix(f"ALL='{literal}'")

    def test_plan_json_is_sorted_and_default_preserves_matrix_order(self) -> None:
        args = ("plan", "--source-sha", SHA)
        rows = cache.platform_matrix(cache.PLAN.read_text(encoding="utf-8"))
        result = self.diagnostic(CACHE, "--json", *args)
        self.assertEqual(result["source_sha"], SHA)
        self.assertEqual(
            result["matrix"], sorted(rows, key=lambda row: row["platform"])
        )
        android = self.diagnostic(CACHE, *args, "--platform", "android", "--json")
        self.assertEqual(
            android["matrix"], [row for row in rows if row["platform"] == "android"]
        )
        for sha in ("", SHA[:-1], SHA.upper(), SHA + "a"):
            self.diagnostic(CACHE, "plan", "--json", "--source-sha", sha, status=1)
        self.assertEqual(self.cli(CACHE, *args).stdout, "")
        matrix = (
            self.output.read_text(encoding="utf-8")
            .split("matrix<<", 1)[1]
            .splitlines()[1]
        )
        self.assertEqual(json.loads(matrix), rows)

    def test_keys_have_structured_cache_fields_and_require_runner_inputs(self) -> None:
        self.env.update(
            CORE_SHA=SHA,
            CORE_ARCH_SCOPE="all",
            CORE_INPUTS_SHA="b" * 40,
            RUNNER_OS="Linux",
            RUNNER_ARCH="X64",
            RUNNER_TEMP=str(self.root),
            GITHUB_SHA="c" * 40,
        )
        args = ("keys", "--platform", "android")
        result = self.diagnostic(CACHE, *args, "--json")
        self.assertEqual(result["identity"]["CORE_SHA"], SHA)
        self.assertEqual(list(result["caches"]), sorted([*cache.CACHES, "gradle"]))
        self.assertEqual(
            result["caches"]["gocore"]["path"], "core/build\nservice/build"
        )
        self.diagnostic(CACHE, "keys", "--platform", "", "--json", status=1)
        for path in ("", "  ", "missing"):
            self.diagnostic(CACHE, *args, "--workspace", path, "--json", status=1)
        self.env.pop("RUNNER_OS")
        bad = self.diagnostic(CACHE, "--json", *args, status=1)
        self.assertIn("RUNNER_OS", bad["issues"][0])
        self.assertIn("::error::", self.cli(CACHE, *args, status=1).stderr)
        self.assertFalse(self.output.exists())

    def test_malformed_cache_step_fails_before_evaluating_other_steps(self) -> None:
        ctx = {"runner.os": "Linux", "matrix.platform": "android"}
        step = (
            "      - name: Restore built Go core\n"
            f"        uses: actions/cache/restore@{SHA}\n"
            "        with:\n          path: core/build\n          key: valid\n"
        )
        for value in ("", "''", "null", "# missing", "|\n            a\n            b"):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(cache.PlanError, "Restore built Go core"),
            ):
                cache.cache_plan(step.replace("valid", value), ctx, self.root)
        with self.assertRaisesRegex(cache.PlanError, "not an actions/cache step"):
            cache.cache_plan(step.replace(SHA, SHA + "f"), ctx, self.root)

    def test_json_recipes_match_verbatim_default_scripts(self) -> None:
        for args in (
            ("identity-script",),
            ("step-script", "Record Linux media identity"),
        ):
            script = self.cli(CACHE, *args).stdout
            self.assertTrue(script.strip())
            self.assertEqual(self.diagnostic(CACHE, *args, "--json")["script"], script)

    def test_unreadable_or_empty_cache_workflow_fails_without_outputs(self) -> None:
        script = self.root / "scripts" / CACHE.name
        script.parent.mkdir()
        shutil.copyfile(CACHE, script)
        matrix = self.root / ".github/workflows/build-matrix.yml"
        matrix.parent.mkdir(parents=True)
        self.diagnostic(script, "identity-script", "--json", status=1)
        for content in (
            b"\xff",
            b"",
            b"      - name: Record Go core cache identity\n        run: |\n",
        ):
            matrix.write_bytes(content)
            self.diagnostic(script, "identity-script", "--json", status=1)
