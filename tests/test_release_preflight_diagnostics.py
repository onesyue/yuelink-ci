"""Offline checks of synthetic release inputs and the production failure paths."""

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from scripts import release_drift as drift
from scripts import release_preflight as preflight

SPEC = importlib.util.spec_from_file_location("release_closure", SCRIPTS / "verify-release-closure.py")
assert SPEC and SPEC.loader
closure = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(closure)
verifier = closure.manifest_verifier


def synthetic_manifest():
    version = "0.2.10"
    prefix = f"YueLink-{version}-"
    platforms = {}
    names = []
    for target, suffix in verifier.EXPECTED_PLATFORM_ARTIFACTS.items():
        name = prefix + suffix
        names.append(name)
        platforms[target] = {
            "url": f"https://{verifier.ASSET_HOST}/v{version}/{name}",
            "sha256": hashlib.sha256(name.encode()).hexdigest(),
        }
    names.extend(
        f"{prefix}{system}-{suffix}"
        for system in ("android", "ios", "linux", "macos", "windows")
        for suffix in ("INSTALL-NOTICE.txt", "RELEASE.json")
    )
    artifacts = {
        name: {"sha256": hashlib.sha256(name.encode()).hexdigest(), "size": len(name)} for name in names
    }
    sums = "".join(f"{item['sha256']}  {name}\n" for name, item in artifacts.items())
    return {
        "tag": f"v{version}",
        "version": version,
        "platforms": platforms,
        "artifacts": artifacts,
        "sha256Sums": sums,
        "sha256SumsSha256": hashlib.sha256(sums.encode()).hexdigest(),
    }


class OfflineDiagnosticTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(root, "synthetic.json")
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("subprocess")))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("network")))
        self.enterContext(patch("socket.socket", side_effect=AssertionError("socket")))
        self.enterContext(patch.dict("os.environ", {}, clear=True))

    def diagnose(self, raw, status, *, summary=False):
        if raw is not None:
            self.path.write_bytes(raw)
        argv = ["preflight", "diagnose", str(self.path)]
        if summary:
            argv.append("--json")
        with (
            patch.object(sys, "argv", argv),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            code = preflight.main()
        self.assertEqual(errors.getvalue(), "")
        self.assertNotIn("private-marker", output.getvalue())
        self.assertEqual(code, int(status == "fail"))
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], status)
        if summary:
            self.assertEqual(report["exit_code"], code)
            self.assertEqual(report["ok"], code == 0)
            self.assertEqual(report["issues"], ["invalid_artifact"])
        return report["checks"]

    def test_missing_artifact_fields_are_rejected_without_echoing_observations(self):
        for field in ("size", "sha256"):
            with self.subTest(field=field):
                manifest = synthetic_manifest()
                artifact = next(iter(manifest["artifacts"].values()))
                del artifact[field]
                artifact["notes"] = "private-marker"
                checks = self.diagnose(json.dumps(manifest).encode(), "fail", summary=True)
                self.assertEqual(checks["closure"]["reasons"], ["invalid_artifact"])

    def test_complete_manifest_and_time_boundary(self):
        manifest = synthetic_manifest()
        manifest["notes"] = "private-marker"
        checks = self.diagnose(json.dumps(manifest).encode(), "pass")
        self.assertEqual(set(checks), {"preflight", "drift", "closure"})
        self.assertTrue(all(item["status"] == "pass" for item in checks.values()))
        self.assertEqual(checks["closure"]["reasons"], ["closure_complete"])
        manifest.update(first_shipped_at=1, observed_at=86401)
        checks = self.diagnose(json.dumps(manifest).encode(), "warn")
        self.assertEqual(checks["drift"], {"status": "warn", "reasons": ["untagged_recent"]})
        manifest["observed_at"] += 1
        checks = self.diagnose(json.dumps(manifest).encode(), "fail")
        self.assertEqual(checks["drift"]["reasons"], ["untagged_overdue"])

    def test_fail_dominates_warning(self):
        manifest = synthetic_manifest()
        manifest.update(first_shipped_at=1, observed_at=2)
        manifest["artifacts"].popitem()
        checks = self.diagnose(json.dumps(manifest).encode(), "fail")
        self.assertEqual(checks["drift"]["status"], "warn")
        self.assertEqual(checks["closure"]["reasons"], ["missing_artifact"])

    def test_tag_format_and_both_drift_directions_fail_independently(self):
        manifest = synthetic_manifest()
        manifest["tag"] = "v0.02.10"
        checks = self.diagnose(json.dumps(manifest).encode(), "fail")
        self.assertEqual(checks["preflight"]["reasons"], ["invalid_tag"])
        self.assertEqual(checks["closure"]["status"], "pass")
        for tag in ("v0.2.9", "v0.2.11"):
            manifest["tag"] = tag
            checks = self.diagnose(json.dumps(manifest).encode(), "fail")
            self.assertEqual(checks["drift"]["reasons"], ["channel_mismatch"])
            self.assertEqual(checks["preflight"]["status"], "pass")
            self.assertEqual(checks["closure"]["status"], "pass")

    def test_invalid_input_is_structured_and_bounded(self):
        for raw in (
            None,
            b"[]",
            b"{",
            b"\xff",
            b'{"private-marker":NaN}',
            b'{"a":{"key":0,"key":1}}',
            b"[" * 2000 + b"]" * 2000,
            b"{}" + b" " * drift._LIMITS["MAX_UPDATE_MANIFEST_BYTES"],
        ):
            checks = self.diagnose(raw, "fail")
            self.assertEqual(checks["preflight"]["reasons"], ["invalid_manifest"])

    def test_closure_rejects_partial_and_inconsistent_evidence(self):
        for field, value, reason in (
            ("platforms", {}, "invalid_platforms"),
            ("sha256Sums", None, "missing_sums_or_anchor"),
            ("sha256SumsSha256", "a" * 64, "invalid_anchored_sums"),
            ("sha256Sums", "\ud800", "invalid_anchored_sums"),
            ("artifacts", None, "missing_artifact"),
        ):
            with self.subTest(field=field):
                manifest = synthetic_manifest()
                manifest[field] = value
                self.assertEqual(closure.offline_closure(manifest), reason)
        manifest = synthetic_manifest()
        artifacts = manifest["artifacts"]
        artifacts["extra"] = {}
        self.assertEqual(closure.offline_closure(manifest), "unexpected_artifact")
        del artifacts["extra"]
        last = next(reversed(artifacts))
        for item in (
            None,
            {},
            {"size": 1, "sha256": "0" * 64},
            *[dict(artifacts[last], size=size) for size in (True, 0, -1, "1")],
        ):
            artifacts[last] = item
            self.assertEqual(closure.offline_closure(manifest), "invalid_artifact")

    def test_swapped_sidecars_and_reanchored_partial_sums_fail(self):
        manifest = synthetic_manifest()
        items = manifest["artifacts"]
        first, second = list(items)[-2:]
        items[first], items[second] = items[second], items[first]
        self.assertEqual(closure.offline_closure(manifest), "invalid_artifact")
        sums = manifest["sha256Sums"].splitlines(keepends=True)
        manifest["sha256Sums"] = "".join(sums[:-1])
        manifest["sha256SumsSha256"] = hashlib.sha256(manifest["sha256Sums"].encode()).hexdigest()
        self.assertEqual(closure.offline_closure(manifest), "invalid_anchored_sums")


class ReleaseSummaryTests(unittest.TestCase):
    def test_usage_errors_do_not_echo_arguments(self):
        for name in ("release_preflight", "release_drift", "release_candidate", "apply-update-rollout",
                     "advance-replay-floor", "release_cache_plan"):
            with self.subTest(script=name):
                result = subprocess.run(
                    [sys.executable, SCRIPTS / f"{name}.py", "--json", "--private-marker"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual((result.returncode, result.stderr), (2, ""))
                self.assertNotIn("private-marker", result.stdout)
                self.assertEqual(json.loads(result.stdout)["issues"], ["usage"])

    def summary(self, *argv, code=0):
        with (
            patch.object(sys, "argv", ["preflight", *argv]),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(preflight.main(), code)
        self.assertEqual(errors.getvalue(), "")
        for value in ("private-marker", "a" * 40, "b" * 40, "123456789"):
            self.assertNotIn(value, output.getvalue())
        report = json.loads(output.getvalue())
        self.assertEqual(report["exit_code"], code)
        self.assertEqual(report["ok"], code == 0)
        return report

    def test_capability_and_coverage(self):
        with patch.object(preflight.platform, "system", return_value="unavailable"):
            result = self.summary("capability", "linux", "--json", code=1)
            self.assertEqual(result["issues"], ["linux"])
        result = self.summary("--json", "coverage", "a" * 40, "a" * 40)
        self.assertEqual(result["checks"], {"coverage_sha": True})
        result = self.summary("coverage", "private-marker", "b" * 40, "--json", code=1)
        self.assertEqual(result["issues"], ["coverage_sha"])

    def test_binding_reports_only_verified_steps_and_never_publishes_diagnostics(self):
        args = ("release", "--json", "--tag", "v1.2.3", "--builder", "a" * 40,
                "--resolver", "private-marker", "--verifier", "private-marker")
        binding = {
            "tag": "v1.2.3",
            "tag_object": "c" * 40,
            "source": "b" * 40,
            "builder": "a" * 40,
            "attestation_run": "123456789",
        }
        resolved = subprocess.CompletedProcess([], 0, json.dumps(binding))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "output")
            for code in (0, 1):
                proof = subprocess.CompletedProcess([], code, "private-marker", "private-marker")
                with (patch.dict("os.environ", GITHUB_OUTPUT=str(output)),
                      patch.object(subprocess, "run", side_effect=[resolved, proof])):
                    result = self.summary(*args, code=code)
                self.assertEqual(result["issues"], ["source_attestation"] if code else [])
                self.assertTrue(result["checks"]["tag_binding"])
                self.assertFalse(output.exists())


class DriftTests(unittest.TestCase):
    def monitor(self, **changes):
        summary = changes.pop("summary", False)
        channel = changes.pop("channel", b'{"version":"1.2.3"}')
        history = {"sha": "a" * 40, "version": "1.2.4", "tag": "v1.2.3", "first_shipped_at": None}
        history.update(changes)
        report = subprocess.CompletedProcess([], 0, json.dumps(history))
        with (
            patch.object(sys, "argv", ["drift", "--no-fetch"] + (["--json"] if summary else [])),
            patch.object(subprocess, "run", return_value=report),
            patch.object(drift.time, "time", return_value=100000),
            patch.object(drift.urllib.request, "urlopen", return_value=io.BytesIO(channel)),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            result = drift.main()
        return result, output.getvalue(), errors.getvalue()

    def test_summary_distinguishes_regression_drift_warning_and_unknown(self):
        for changes, status, issues in (
            ({"version": "1.2.10"}, "pass", []),
            ({"version": "1.2.3"}, "pass", []),
            ({"version": "1.2.3", "first_shipped_at": 99999}, "fail", ["source_version_unchanged"]),
            ({"version": "1.2.3", "first_shipped_at": 0},
             "fail", ["source_version_unchanged", "untagged_overdue"]),
            ({"tag": "v1.2.10", "version": "1.2.9", "channel": b'{"version":"1.2.10"}'},
             "fail", ["source_regression"]),
            ({"first_shipped_at": 13600}, "warn", []),
            ({"version": "1.2.2"}, "fail", ["source_regression"]),
            ({"channel": b'{"version":"1.2.2"}', "first_shipped_at": 1},
             "fail", ["channel_mismatch", "untagged_overdue"]),
            ({"channel": b'{"version":"1.2.3","private-marker":1e999}'}, "unknown", ["channel_manifest"]),
            ({"sha": "private-marker"}, "unknown", ["source_history"]),
            ({"first_shipped_at": True}, "unknown", ["source_history"]),
            ({"first_shipped_at": 100001}, "unknown", ["source_history"]),
        ):
            with self.subTest(status=status, issues=issues):
                code, output, errors = self.monitor(summary=True, **changes)
                self.assertEqual((code, errors), (int(bool(issues)), ""))
                self.assertNotIn("a" * 40, output)
                self.assertNotIn("private-marker", output)
                report = json.loads(output)
                self.assertEqual((report["status"], report["issues"]), (status, issues))
                self.assertEqual(report["exit_code"], code)
        self.assertEqual(self.monitor(version="1.2.2")[0], 1)
        code, _, errors = self.monitor(version="1.2.3", first_shipped_at=99999)
        self.assertEqual(code, 1)
        self.assertIn("without a pubspec version bump", errors)

    def test_drift_is_symmetric_and_combines_independent_failures(self):
        for tag, version in (("v1.2.10", "1.2.9"), ("v1.2.9", "1.2.10")):
            self.assertEqual(
                drift.drift_reasons(tag, version, 1, 86402), ["channel_mismatch", "untagged_overdue"]
            )
        self.assertEqual(self.monitor(first_shipped_at=13600)[0], 0)
        self.assertEqual(drift.drift_reasons("v1.2.3", "1.2.3", 1, 86401.1), ["untagged_overdue"])

    def test_malformed_history_and_channel_fail_closed_without_echo(self):
        for bad in (
            {"tag": "x1.2.3"},
            {"tag": "v1.02.3"},
            {"tag": "v1.2.3\n"},
            {"sha": "private-marker"},
            {"version": "1.2.4+2"},
            {"first_shipped_at": True},
            {"first_shipped_at": 100001},
            {"first_shipped_at": float("nan")},
            {"channel": b'{"version":"private-marker","version":"1.2.3"}'},
            {"channel": b'{"version":"01.2.3"}'},
            {"channel": b'{"version":null}'},
        ):
            code, output, errors = self.monitor(**bad)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("UNKNOWN", errors)
            self.assertNotIn("private-marker", errors)


class ClosureFailureTests(unittest.TestCase):
    def test_bad_platform_map_stops_before_network(self):
        with patch.object(closure, "_open") as network, redirect_stdout(io.StringIO()):
            for key in ("missing", "extra", "url", "digest"):
                manifest = synthetic_manifest()
                platforms = manifest["platforms"]
                if key == "missing":
                    platforms.popitem()
                elif key == "extra":
                    platforms["extra"] = {}
                elif key == "url":
                    platforms["ios"]["url"] = platforms["android-universal"]["url"]
                else:
                    platforms["ios"]["sha256"] = None
                self.assertEqual(closure.verify_release(manifest), 1)
            network.assert_not_called()

    def test_last_empty_payload_never_completes_closure(self):
        manifest = synthetic_manifest()
        items = manifest["artifacts"]
        last = next(reversed(items))
        empty_digest = hashlib.sha256(b"").hexdigest()
        sums = manifest["sha256Sums"].replace(items[last]["sha256"], empty_digest).encode()
        manifest["sha256SumsSha256"] = hashlib.sha256(sums).hexdigest()

        def payload(url):
            name = url.rsplit("/", 1)[1]
            return io.BytesIO(b"" if name == last else name.encode())

        with (
            patch.object(closure, "_read_url", return_value=sums),
            patch.object(closure, "_open", side_effect=payload) as download,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(closure.verify_release(manifest), 1)
        self.assertEqual(download.call_count, 19)
        self.assertNotIn("全部匹配", output.getvalue())

    def test_incomplete_download_returns_failure_without_transport_details(self):
        manifest = synthetic_manifest()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "fixture.json")
            path.write_text(json.dumps(manifest))
            for error in (OSError("private-marker"), IncompleteRead(b"private-marker")):
                with (
                    patch.object(sys, "argv", ["verify", str(path)]),
                    patch.object(verifier, "verify", return_value=manifest),
                    patch.object(closure, "_read_url", return_value=manifest["sha256Sums"].encode()),
                    patch.object(closure, "_sha256_of_url", side_effect=error),
                    redirect_stdout(io.StringIO()) as output,
                    redirect_stderr(io.StringIO()) as errors,
                ):
                    self.assertEqual(closure.main(), 1)
                self.assertIn("FAIL", errors.getvalue())
                self.assertNotIn("private-marker", output.getvalue() + errors.getvalue())
