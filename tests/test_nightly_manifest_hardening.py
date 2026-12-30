"""Regression checks for nightly.yml manifest_check transport and size bounds."""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NIGHTLY = ROOT / ".github/workflows/nightly.yml"


def _manifest_check_block(workflow: str) -> str:
    return workflow.split("\n  manifest_check:\n", 1)[1].split("\n  audit:\n", 1)[0]


class NightlyManifestHardeningTests(unittest.TestCase):
    def assert_hardened(self, workflow: str) -> None:
        block = _manifest_check_block(workflow)
        self.assertNotIn("--location", block)
        self.assertNotIn("--proto-redir", block)
        self.assertIn(
            "if curl --silent --show-error \\\n"
            "            --proto '=https' --max-redirs 0 \\\n"
            "            --tlsv1.1 --tls-max 1.1",
            block,
        )
        self.assertIn("--tls-max 1.2 --max-redirs 0 --max-filesize 1048576", block)
        self.assertIn("--proto '=https' --tlsv1.2 --max-redirs 0 --max-filesize 1024", block)
        self.assertGreaterEqual(block.count("--max-redirs 0"), 5)

    def test_manifest_check_forbids_redirects_bounds_sizes_and_probes_tls11_without_fail(self) -> None:
        self.assert_hardened(NIGHTLY.read_text(encoding="utf-8"))

    def test_mutations_fail_contract(self) -> None:
        text = NIGHTLY.read_text(encoding="utf-8")
        for needle, replacement in (
            ("--max-filesize 1048576", ""),
            ("--max-filesize 1024", ""),
            ("--proto '=https' --max-redirs 0 \\\n            --tlsv1.1", "--fail --tlsv1.1"),
            ("--proto '=https' --tlsv1.2 --max-redirs 0", "--location --proto '=https' --tlsv1.2"),
        ):
            with self.subTest(needle=needle):
                mutated = text.replace(needle, replacement, 1)
                self.assertNotEqual(mutated, text)
                with self.assertRaises(AssertionError):
                    self.assert_hardened(mutated)


if __name__ == "__main__":
    unittest.main()
