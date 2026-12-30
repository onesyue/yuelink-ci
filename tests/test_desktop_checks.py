"""Offline CLI contracts for the copy and Linux desktop checks."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class DesktopChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(
            prefix="desktop checks ", dir="/tmp" if os.geteuid() == 0 else None
        )
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.scripts = self.root / "ci checkout" / "scripts"
        self.scripts.mkdir(parents=True)
        self.runner = self.root / "runner temp"
        self.runner.mkdir()
        self.bin = self.root / "fake tools"
        self.bin.mkdir()
        for name in ("antifreeze-copy", "linux-desktop"):
            shutil.copy(SCRIPTS / f"check-{name}.sh", self.scripts)

    def invoke(self, name, *args, **env):
        # Exercise the real non-root guard even in root-owned test containers.
        uid = 65534 if os.geteuid() == 0 else None
        if uid is not None:
            self.root.chmod(0o711)
            for path in self.root.rglob("*"):
                os.chown(path, uid, uid, follow_symlinks=False)
        result = subprocess.run(
            ["bash", self.scripts / f"check-{name}.sh", *args],
            cwd=self.root,
            env={
                "PATH": f"{self.bin}:/usr/bin:/bin",
                "RUNNER_TEMP": str(self.runner),
                **env,
            },
            user=uid,
            group=uid,
            extra_groups=[] if uid is not None else None,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(list(self.runner.iterdir()), [], result.stderr)
        return result

    def assert_summary(self, result, check, stage, code):
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {"check": check, "stage": stage, "ok": code == 0, "exit_code": code},
        )

    def test_copy(self):
        checkout = self.root / 'pinned "copy"'
        target = checkout / "scripts" / "antifreeze_lint.py"
        target.parent.mkdir(parents=True)
        source = self.scripts / target.name
        source.write_text("same\n")
        for content, code in [(None, 2), ("same\n", 0), ("diff\n", 1)]:
            with self.subTest(content=content):
                if content is not None:
                    target.write_text(content)
                plain = self.invoke("antifreeze-copy", f"{checkout}/")
                self.assertEqual(plain.returncode, code, plain.stderr)
                if code == 0:
                    self.assertEqual((plain.stdout, plain.stderr), ("", ""))
                elif code == 1:
                    self.assertIn(target.name, plain.stdout)
                else:
                    self.assertIn(target.name, plain.stderr)
                summary = self.invoke("antifreeze-copy", "--json", checkout)
                self.assert_summary(summary, "antifreeze-copy", "compare", code)
                self.assertEqual(summary.stderr, plain.stdout + plain.stderr)
        source.unlink()
        self.assert_summary(
            self.invoke("antifreeze-copy", checkout, "--json"),
            "antifreeze-copy",
            "compare",
            2,
        )

    def test_copy_usage(self):
        plain = self.invoke("antifreeze-copy")
        self.assertEqual(plain.returncode, 2)
        self.assertEqual(plain.stdout, "")
        self.assertEqual(
            plain.stderr,
            "usage: bash scripts/check-antifreeze-copy.sh <pinned-yuelink-checkout>\n",
        )
        self.assert_summary(
            self.invoke("antifreeze-copy", "--json"), "antifreeze-copy", "usage", 2
        )

    def linux_fixtures(self):
        fixture = self.scripts.parent / "tests/fixtures/update-manifest-v1.json"
        fixture.parent.mkdir(parents=True)
        fixture.write_text("manifest\n")
        (self.scripts / "verify_linux_desktop.py").touch()
        tools = {
            "uname": 'echo "Linux x86_64"',
            "python3": """
                case "$1" in
                    scripts/constants.py) echo 1024 ;;
                    scripts/brand_literals.py)
                        if [[ ${2-} == ASSET_HOST ]]; then
                            echo example.invalid
                        else
                            echo https://example.invalid/update.json
                        fi
                        exit "${URL_RC:-0}" ;;
                    scripts/verify-update-manifest.py)
                        [[ $2 == --enforce-expiry ]]
                        test -s "$3"
                        echo verified ;;
                    *) exit 91 ;;
                esac""",
            "curl": """
                echo fetching >&2
                while [[ $1 != --output ]]; do shift; done
                if [[ $4 == https://example.invalid/update.json ]]; then
                    echo manifest > "$2"
                else
                    echo "$4" > "$2"
                fi
                printf '%s' "${CURL_EFFECTIVE_URL:-$4}" """,
            "jq": """
                case "$2" in
                    *.url) echo https://example.invalid/v1.0.0/YueLink.AppImage ;;
                    *.sha256) printf '%064d' 0 ;;
                    *) echo metadata ;;
                esac""",
            "sha256sum": 'if [[ $1 == --check ]]; then read -r digest path; test -s "$path"; fi; echo hashed',
            "stat": """
                if [[ ${1-} == "--format=%s" ]]; then
                    wc -c < "$2" | tr -d '[:space:]'
                else
                    echo size
                fi""",
            "sudo": """
                test -f "${!#}"
                echo guest
                exit "${GUEST_RC:-0}" """,
        }
        for name, body in tools.items():
            tool = self.bin / name
            tool.write_text("#!/bin/bash -eu\n" + body + "\n")
            tool.chmod(0o755)
        return fixture

    def test_linux_success(self):
        self.linux_fixtures()
        plain = self.invoke("linux-desktop")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(
            plain.stdout, "verified\nhashed\nmetadata\nhashed\nsize\nguest\n"
        )
        summary = self.invoke("linux-desktop", "--json", RUNNER_TEMP=self.runner.name)
        self.assert_summary(summary, "linux-desktop", "guest", 0)
        self.assertIn("guest", summary.stderr)

    def test_linux_missing_fixture_stops_before_fetch(self):
        self.linux_fixtures().unlink()
        result = self.invoke("linux-desktop", "--json")
        self.assert_summary(result, "linux-desktop", "fixture", 2)
        self.assertIn("update-manifest-v1.json", result.stderr)
        self.assertNotIn("fetching", result.stderr)

    def test_linux_setup_failure(self):
        self.linux_fixtures()
        result = self.invoke("linux-desktop", "--json", RUNNER_TEMP="")
        self.assert_summary(result, "linux-desktop", "setup", 1)
        self.assertIn("RUNNER_TEMP", result.stderr)

    def test_linux_propagates_failures(self):
        self.linux_fixtures()
        for key, stage, code in [
            ("URL_RC", "manifest-url", 37),
            ("GUEST_RC", "guest", 42),
        ]:
            with self.subTest(stage=stage):
                env = {key: str(code)}
                plain = self.invoke("linux-desktop", **env)
                self.assertEqual(plain.returncode, code, plain.stderr)
                summary = self.invoke("linux-desktop", "--json", **env)
                self.assert_summary(summary, "linux-desktop", stage, code)
                if key == "URL_RC":
                    self.assertNotIn("fetching", summary.stderr)


if __name__ == "__main__":
    unittest.main()
