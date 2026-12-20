from __future__ import annotations

import copy
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "release_closure", ROOT / "scripts/verify-release-closure.py"
)
assert SPEC and SPEC.loader
closure = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(closure)


class ReleaseClosureTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(
            (ROOT / "tests/fixtures/update-manifest-v1.json").read_bytes()
        )
        prefix = f"YueLink-{self.manifest['version']}-"
        self.entries = {
            item["url"].rsplit("/", 1)[1]: item["sha256"]
            for item in self.manifest["platforms"].values()
        }
        self.entries.update(
            (f"{prefix}{platform}-{suffix}", hashlib.sha256(platform.encode()).hexdigest())
            for platform in ("android", "ios", "linux", "macos", "windows")
            for suffix in ("INSTALL-NOTICE.txt", "RELEASE.json")
        )

    def body(self, entries=None):
        return "".join(
            f"{digest}  {name}\n"
            for name, digest in (entries or self.entries).items()
        ).encode()

    def test_complete_filename_bound_closure_checks_every_payload(self):
        body = self.body()
        self.manifest["sha256SumsSha256"] = hashlib.sha256(body).hexdigest()
        with (
            mock.patch.object(closure, "_read_url", return_value=body),
            mock.patch.object(
                closure, "_sha256_of_url",
                side_effect=lambda url: (self.entries[url.rsplit("/", 1)[1]], 10),
            ) as payload,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(closure.verify_release(self.manifest), 0)
        self.assertEqual(payload.call_count, 19)

    def test_unsigned_or_tampered_manifest_cannot_start_network_work(self):
        self.manifest["sig"] = "ed25519:" + "A" * 88
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps(self.manifest))
            with (
                mock.patch.object(closure.sys, "argv", ["verify", str(path)]),
                mock.patch.object(closure, "_read_url") as network,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(closure.main(), 1)
            network.assert_not_called()

    def test_wrong_anchor_stops_before_any_payload_request(self):
        with (
            mock.patch.object(closure, "_read_url", return_value=self.body()),
            mock.patch.object(closure, "_sha256_of_url") as payload,
        ):
            with self.assertRaisesRegex(ValueError, "哈希锚"):
                closure.verify_release(self.manifest)
        payload.assert_not_called()

    def test_expired_signed_manifest_stops_before_network(self):
        path = ROOT / "tests/fixtures/update-manifest-v1.json"
        with (
            mock.patch.object(closure.sys, "argv", ["verify", str(path)]),
            mock.patch.object(closure, "datetime", wraps=datetime) as clock,
            mock.patch.object(closure, "_open") as network,
            redirect_stderr(io.StringIO()),
        ):
            clock.now.return_value = datetime.fromisoformat(self.manifest["expiresAt"])
            self.assertEqual(closure.main(), 1)
            network.assert_not_called()

    def test_exchanged_digests_fail_even_when_hash_membership_is_unchanged(self):
        entries = copy.copy(self.entries)
        first, second = list(entries)[:2]
        entries[first], entries[second] = entries[second], entries[first]
        self.assertEqual(set(entries.values()), set(self.entries.values()))
        with self.assertRaisesRegex(ValueError, "filename/hash binding"):
            closure._parse_sums(self.body(entries), self.manifest)

    def test_duplicate_missing_extra_and_path_entries_are_rejected(self):
        first = next(iter(self.entries))
        mutations = [
            self.body() + self.body().splitlines(keepends=True)[0],
            self.body({k: v for k, v in self.entries.items() if k != first}),
            self.body() + b"a" * 64 + b"  extra.zip\n",
            self.body().replace(first.encode(), b"../payload.zip"),
        ]
        for body in mutations:
            with self.subTest(body=body[-100:]), self.assertRaises(ValueError):
                closure._parse_sums(body, self.manifest)

    def test_sum_download_is_bounded(self):
        with mock.patch.object(
            closure, "_open", return_value=io.BytesIO(b"x" * (closure.MAX_SUMS_BYTES + 1))
        ):
            with self.assertRaisesRegex(ValueError, "64 KiB"):
                closure._read_url("https://example.invalid/sums")

    def test_checksum_records_only_use_standard_line_endings(self):
        for separator in (b"\r", b"\v", b"\f", b"\n\n", b"\n \n", "\u2028".encode()):
            body = self.body().replace(b"\n", separator, 1)
            self.manifest["sha256SumsSha256"] = hashlib.sha256(body).hexdigest()
            with self.subTest(separator=separator), self.assertRaises(ValueError):
                closure._anchored_entries(self.manifest, body)
        binary = self.body().replace(b"  ", b" *").rstrip(b"\n").replace(b"\n", b"\r\n")
        self.assertEqual(closure._parse_sums(binary, self.manifest), self.entries)

    def test_stable_publish_checks_local_evidence_before_immutable_upload(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/publish.yml").read_text())
        steps = workflow["jobs"]["release"]["steps"]
        generate = next(s for s in steps if "consolidated SHA256SUMS" in s.get("name", ""))
        guard = next(s for s in steps if s.get("name") == "Validate unsigned stable manifest candidate")
        upload = next(s for s in steps if "publish_immutable_r2.sh" in s.get("run", ""))
        self.assertLess(steps.index(generate), steps.index(guard))
        self.assertLess(steps.index(guard), steps.index(upload))
        self.assertEqual(guard["if"], "env.SKIP_MANIFEST != '1'")
        candidate = dict(self.manifest)
        del candidate["sig"], candidate["promotionEvidence"]
        version = candidate["version"]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / ".release-builder").symlink_to(ROOT, target_is_directory=True)
            dist = work / "dist"
            dist.mkdir()
            for name, digest in self.entries.items():
                (dist / (name + ".sha256")).write_text(digest + "\n")
                if name.endswith((".json", ".txt")):
                    (dist / name).write_text(name.split("-")[2])
            path = work / "update.candidate.json"
            sums = dist / f"YueLink-{version}-SHA256SUMS"

            def run_guard():
                subprocess.run(
                    ["bash", "-ec", generate["run"]], cwd=work, capture_output=True, check=True,
                    env=dict(os.environ, RELEASE_COMPLETE="1", GITHUB_REF_NAME=f"v{version}"),
                )
                candidate["sha256SumsSha256"] = hashlib.sha256(sums.read_bytes()).hexdigest()
                path.write_text(json.dumps(candidate))
                return subprocess.run(
                    ["bash", "-c", guard["run"]], cwd=work, capture_output=True,
                    env=dict(os.environ, APP_VERSION=version, MANIFEST_NAME=path.name,
                             ATTESTED_SOURCE_COMMIT=candidate["sourceCommit"]),
                ).returncode

            self.assertEqual(run_guard(), 0)
            first = next(iter(self.entries))
            digest = self.entries[first]
            (dist / (first + ".sha256")).unlink()
            self.assertNotEqual(run_guard(), 0)
            (dist / (first + ".sha256")).write_text(digest[:32] + "\n" + digest[32:])
            self.assertNotEqual(run_guard(), 0)
            (dist / (first + ".sha256")).write_text(digest)
            self.assertEqual(run_guard(), 0)
            last = next(reversed(self.entries))
            sidecar = dist / (last + ".sha256")
            sidecar.unlink()
            self.assertNotEqual(run_guard(), 0)
            sidecar.write_text(self.entries[last] + "\n")
            (dist / last).write_bytes(b"changed")
            self.assertNotEqual(run_guard(), 0)


if __name__ == "__main__":
    unittest.main()
