from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / ".github/actions/setup-flutter/action.yml"
INSTALLER = ROOT / ".github/actions/setup-flutter/install_flutter_sdk.py"
HELPER = Path(os.environ.get("YUELINK_SOURCE", str(ROOT.parent / "yuelink"))) / "scripts/ci/link_platform_cache.py"


def _step_body(workflow: str, name: str) -> str:
    marker = f"- name: {name}\n"
    start = workflow.index(marker)
    rest = workflow[start + len(marker) :]
    match = re.search(r"\n      - (?:name|uses):", rest)
    return marker + (rest[: match.start()] if match else rest)


def _release_pipeline() -> str:
    from scripts.check_public_build import composed_text

    return composed_text(ROOT / ".github/workflows/build.yml")


def _setup_flutter_issues(workflow: str) -> list[str]:
    """Every setup-flutter use is a pinned SHA with the reviewed cache flag.

    The set is whatever the workflow contains. A new job may add a use.
    An unpinned ref, a missing cache flag, or cache: false is a failure.
    An empty set is a failure: the workflow always installs Flutter.
    YUELINK_FLUTTER_INSTALLER must name that same pin. The private source
    tree no longer has a workflow for attested_preflight to read.
    """
    issues: list[str] = []
    matches = list(
        re.finditer(
            r"uses:\s*(onesyue/yuelink-ci/\.github/actions/setup-flutter@\S+)",
            workflow,
        )
    )
    if not matches:
        return ["setup-flutter is absent"]
    pinned = re.compile(
        r"onesyue/yuelink-ci/\.github/actions/setup-flutter@[0-9a-f]{40}"
    )
    pinned_refs: list[str] = []
    for match in matches:
        ref = match.group(1)
        if pinned.fullmatch(ref) is None:
            issues.append(f"unpinned setup-flutter: {ref}")
            continue
        pinned_refs.append(ref)
        end = workflow.find("\n      - ", match.start())
        block = workflow[match.start() :] if end < 0 else workflow[match.start() : end]
        if re.search(r"(?m)^\s+cache: false\s*$", block):
            issues.append(f"setup-flutter cache is off: {ref}")
        elif re.search(r"(?m)^\s+cache: true\s*$", block) is None:
            issues.append(f"setup-flutter omits cache: true: {ref}")
    envs = re.findall(
        r"(?m)^[ ]*YUELINK_FLUTTER_INSTALLER:\s*(\S+)\s*$",
        workflow,
    )
    if not envs:
        issues.append("YUELINK_FLUTTER_INSTALLER is absent")
    elif set(envs) != set(pinned_refs) or len(set(pinned_refs)) != 1:
        issues.append(
            "YUELINK_FLUTTER_INSTALLER "
            f"{sorted(set(envs))} must match setup-flutter {sorted(set(pinned_refs))}"
        )
    return issues

def _installer_module():
    spec = importlib.util.spec_from_file_location("install_flutter_sdk", INSTALLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _workflow_flutter_versions() -> set[str]:
    versions: set[str] = set()
    for name in ("build.yml", "source-attestation.yml"):
        text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        found = re.findall(r"(?m)^  FLUTTER_VERSION:\s*'([^']+)'", text)
        if not found:
            raise AssertionError(f"{name} does not declare FLUTTER_VERSION")
        versions.update(found)
    if not versions:
        raise AssertionError("workflow Flutter versions are empty")
    return versions


def _release_format_issues(
    releases: dict[tuple[str, ...], tuple[str, str]],
    *,
    required: set[tuple[str, ...]],
    platforms: set[str],
    arm64: bool,
) -> list[str]:
    """Check release rows by shape. Digests stay in the installer, not here."""
    issues: list[str] = []
    if not releases:
        issues.append("release table is empty")
    missing = sorted(required - set(releases))
    if missing:
        issues.append(f"workflow Flutter versions are missing: {missing}")
    prefixes = {
        "Linux": "stable/linux/",
        "Darwin": "stable/macos/",
        "Windows": "stable/windows/",
    }
    for key, (archive, digest) in releases.items():
        version = key[0]
        platform = key[1]
        if platform not in platforms or platform not in prefixes:
            issues.append(f"unexpected platform in {key}")
            continue
        if not archive.startswith(prefixes[platform]) or version not in archive:
            issues.append(f"archive path does not match {key}: {archive}")
        if ".." in archive or archive.startswith(("/", "\\")):
            issues.append(f"archive path is not relative: {archive}")
        if arm64 and "arm64" not in archive:
            issues.append(f"apple silicon archive is not arm64: {archive}")
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            issues.append(f"digest for {key} is not 64 hex characters")
    return issues

class PinnedFlutterActionTests(unittest.TestCase):
    def test_composite_action_has_no_mutable_nested_action(self) -> None:
        source = ACTION.read_text(encoding="utf-8")
        refs = re.findall(r"(?m)^\s*uses:\s*([^\s#]+)", source)
        assert refs
        pinned = re.compile(r"actions/cache(?:/restore|/save)?@[0-9a-f]{40}")
        for ref in refs:
            assert pinned.fullmatch(ref), ref
        assert "subosito/flutter-action" not in source
        assert "runner.tool_cache" in source
        mutable = source + "\n      uses: actions/cache@v1\n"
        mutable_refs = re.findall(r"(?m)^\s*uses:\s*([^\s#]+)", mutable)
        assert any(pinned.fullmatch(ref) is None for ref in mutable_refs)

    def test_release_table_covers_workflow_versions_and_digest_format(self) -> None:
        installer = _installer_module()
        assert installer.BASE_URL == (
            "https://storage.googleapis.com/flutter_infra_release/releases/"
        )
        versions = _workflow_flutter_versions()
        required = {
            (version, platform)
            for version in versions
            for platform in ("Linux", "Darwin", "Windows")
        }
        platforms = {"Linux", "Darwin", "Windows"}
        assert _release_format_issues(
            installer.RELEASES,
            required=required,
            platforms=platforms,
            arm64=False,
        ) == []
        broken = dict(installer.RELEASES)
        key = next(iter(broken))
        archive, _digest = broken[key]
        broken[key] = (archive, "not-a-digest")
        assert _release_format_issues(
            broken, required=required, platforms=platforms, arm64=False
        )
        shrunk = dict(installer.RELEASES)
        removed = next(item for item in shrunk if item in required)
        del shrunk[removed]
        assert _release_format_issues(
            shrunk, required=required, platforms=platforms, arm64=False
        )

    def test_archive_member_validation_rejects_traversal_and_absolute_paths(self) -> None:
        installer = _installer_module()
        for unsafe in ("../escape", "flutter/../../escape", "/absolute", "C:\\escape"):
            assert installer._safe_member(unsafe) is False
        for safe in ("flutter/bin/flutter", "flutter/bin/cache/dart-sdk"):
            assert installer._safe_member(safe) is True

    def test_tar_links_allow_only_targets_resolving_inside_archive_root(self) -> None:
        installer = _installer_module()
        # Present in Flutter 3.47.2's official Linux archive: the target resolves
        # to flutter/engine/src/flutter/lib/web_ui/test/webparagraph/... .
        assert installer._safe_tar_link(
            "flutter/engine/src/flutter/lib/web_ui/test/ui/paragraph_performance_test.dart",
            "../webparagraph/paragraph_performance_test.dart",
            hard_link=False,
        )
        assert installer._safe_tar_link(
            "flutter/bin/cache/example", "flutter/bin/flutter", hard_link=True
        )

        for link_name in (
            "../../../../../../../../etc/passwd",
            "/etc/passwd",
            "C:\\Windows\\system.ini",
        ):
            assert not installer._safe_tar_link(
                "flutter/bin/cache/link", link_name, hard_link=False
            )
        assert not installer._safe_tar_link(
            "flutter/bin/cache/link", "../escape", hard_link=True
        )

    def test_cache_receipt_binds_platform_arch_version_and_archive_hash(self) -> None:
        installer = _installer_module()
        expected = installer.receipt("3.47.2", "Linux", "X64", "a" * 64)
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        target = Path(temp_dir.name) / "flutter"
        (target / "bin").mkdir(parents=True)
        (target / "bin/flutter").write_text("runtime", encoding="utf-8")
        (target / installer.RECEIPT_NAME).write_text(
            __import__("json").dumps(expected), encoding="utf-8"
        )
        assert installer.valid_cached_sdk(target, expected, "Linux") is True
        assert installer.valid_cached_sdk(
            target, {**expected, "runner_arch": "ARM64"}, "Linux"
        ) is False

    def test_sdk_download_bounds(self) -> None:
        installer = _installer_module()
        self.assertEqual(installer.SDK_DOWNLOAD_TIMEOUT_SECONDS, 60)
        self.assertEqual(installer.SDK_DOWNLOAD_CHUNK_BYTES, 1024 * 1024)
        url = "https://example.test/sdk"
        digest = hashlib.sha256(b"abcdef").hexdigest()
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.multiple(
                installer, SDK_DOWNLOAD_TIMEOUT_SECONDS=7, SDK_DOWNLOAD_CHUNK_BYTES=4
            ),
            mock.patch.object(installer.urllib.request, "urlopen") as urlopen,
        ):
            response = urlopen.return_value.__enter__.return_value
            response.geturl.return_value = url
            response.read.side_effect = [b"abcd", b"ef", b""]
            destination = Path(directory) / "sdk"
            installer.download(url, destination, digest)
            self.assertEqual(destination.read_bytes(), b"abcdef")
        urlopen.assert_called_once_with(mock.ANY, timeout=7)
        self.assertEqual(response.read.call_args_list, [mock.call(4)] * 3)

    def test_runtime_diagnostic_tail_bounds(self) -> None:
        installer = _installer_module()
        self.assertEqual(installer.RUNTIME_DIAGNOSTIC_TAIL_CHARS, 500)
        result = subprocess.CompletedProcess(
            [], 0, stdout="prefixäbc\n", stderr="prefix界yz\r"
        )
        with (
            mock.patch.object(installer, "RUNTIME_DIAGNOSTIC_TAIL_CHARS", 4),
            mock.patch.object(installer.subprocess, "run", return_value=result),
            self.assertRaises(SystemExit) as failure,
        ):
            installer.verify_runtime(Path("sdk"), "3.47.2", "Linux")
        stdout_tail = "äbc\\n"
        stderr_tail = "界yz\\r"
        self.assertTrue(
            str(failure.exception).endswith(
                f"stdout_tail={stdout_tail!r}; stderr_tail={stderr_tail!r}"
            )
        )

    def test_windows_runtime_probe_uses_command_processor_and_call(self) -> None:
        installer = _installer_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            # Exercise Windows' most failure-prone case: a tool-cache path that
            # requires cmd.exe quoting.
            target = Path(temp_dir) / "SDK Root"
            executable = target / "bin" / "flutter.bat"
            executable.parent.mkdir(parents=True)
            executable.write_text("@exit /b 0\n", encoding="utf-8")
            command_processor = Path(temp_dir) / "cmd.exe"
            command_processor.write_bytes(b"runner command processor")
            observed: list[list[str]] = []

            def run(
                command: list[str], **kwargs: object
            ) -> subprocess.CompletedProcess[str]:
                observed.append(command)
                assert kwargs == {
                    "check": True,
                    "capture_output": True,
                    "text": True,
                }
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=(
                        "Resolving dependencies...\n"
                        "Got dependencies.\n"
                        '{"frameworkVersion":"3.47.2"}\n'
                    ),
                    stderr="Building flutter tool...\nRunning pub upgrade...\n",
                )

            with mock.patch.dict(os.environ, {"COMSPEC": str(command_processor)}):
                with mock.patch.object(installer.subprocess, "run", run):
                    installer.verify_runtime(target, "3.47.2", "Windows")

            assert observed == [
                [
                    str(command_processor),
                    "/d",
                    "/s",
                    "/c",
                    "call "
                    + subprocess.list2cmdline(
                        [str(executable), "--version", "--machine"]
                    ),
                ]
            ]

    def test_windows_runtime_probe_fails_closed_without_command_processor(self) -> None:
        installer = _installer_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "sdk"
            (target / "bin").mkdir(parents=True)
            (target / "bin/flutter.bat").write_text("@exit /b 0\n", encoding="utf-8")
            environment = dict(os.environ)
            environment.pop("COMSPEC", None)
            with mock.patch.dict(os.environ, environment, clear=True):
                try:
                    installer.verify_runtime(target, "3.47.2", "Windows")
                except SystemExit as exc:
                    assert "Windows command processor is absent" in str(exc)
                else:  # pragma: no cover - fail-closed assertion
                    raise AssertionError("missing COMSPEC was accepted")

    def test_windows_runtime_probe_rejects_command_metacharacters(self) -> None:
        installer = _installer_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            command_processor = Path(temp_dir) / "cmd.exe"
            command_processor.write_bytes(b"runner command processor")
            for unsafe in ("SDK%TEMP%", "SDK!VAR!", "SDK&next", "SDK(test)"):
                target = Path(temp_dir) / unsafe
                (target / "bin").mkdir(parents=True)
                (target / "bin/flutter.bat").write_text(
                    "@exit /b 0\n", encoding="utf-8"
                )
                with mock.patch.dict(os.environ, {"COMSPEC": str(command_processor)}):
                    try:
                        installer.verify_runtime(target, "3.47.2", "Windows")
                    except SystemExit as exc:
                        assert "command-processor metacharacters" in str(exc)
                    else:  # pragma: no cover - fail-closed assertion
                        raise AssertionError(f"unsafe Windows path {unsafe!r} was accepted")

    def test_machine_document_parser_is_closed_after_the_final_object(self) -> None:
        installer = _installer_module()
        assert installer.parse_machine_document(
            'first-run progress\n{"frameworkVersion":"3.47.2"}\r\n'
        ) == {"frameworkVersion": "3.47.2"}

        for invalid in (
            "first-run progress only\n",
            '[{"frameworkVersion":"3.47.2"}]\n',
            '{"frameworkVersion":"3.47.2"}\ntrailing output\n',
            '{"frameworkVersion":"3.47.2"}\n{"frameworkVersion":"3.47.2"}\n',
        ):
            try:
                installer.parse_machine_document(invalid)
            except ValueError:
                pass
            else:  # pragma: no cover - fail-closed assertion
                raise AssertionError(f"invalid Flutter machine output was accepted: {invalid!r}")

    def test_native_apple_silicon_sdk_covers_workflow_versions(self) -> None:
        installer = _installer_module()
        versions = _workflow_flutter_versions()
        required = {(version, "Darwin", "ARM64") for version in versions}
        assert _release_format_issues(
            installer.ARCH_RELEASES,
            required=required,
            platforms={"Darwin"},
            arm64=True,
        ) == []
        broken = dict(installer.ARCH_RELEASES)
        key = next(iter(required))
        archive, _digest = broken[key]
        broken[key] = (archive.replace("arm64", "x64"), "zz")
        assert _release_format_issues(
            broken, required=required, platforms={"Darwin"}, arm64=True
        )


class LinkPlatformCacheTests(unittest.TestCase):
    def test_generated_workflow_splits_go_cache_and_bounds_apt(self) -> None:
        workflow = _release_pipeline()
        starts = [
            match.start()
            for match in re.finditer(r"- uses: actions/setup-go@", workflow)
        ]
        # preflight and the release build. Dial setup-go lives in dial-gate.yml.
        assert len(starts) == 2
        for start in starts:
            end = workflow.find("\n      - ", start)
            block = workflow[start:end]
            assert "cache: false" in block
            assert "cache: true" not in block
            assert "cache-dependency-path" not in block
        dial = (ROOT / ".github" / "workflows" / "dial-gate.yml").read_text(
            encoding="utf-8"
        )
        dial_starts = [
            match.start()
            for match in re.finditer(r"- uses: actions/setup-go@", dial)
        ]
        assert dial_starts
        for start in dial_starts:
            end = dial.find("\n      - ", start)
            block = dial[start:end if end > start else None]
            assert "cache: false" in block
            assert "cache: true" not in block
        java = workflow.index("- name: Set up Java for native ownership tests")
        restore = workflow.index("- name: Restore Go module cache\n")
        between = [start for start in starts if java < start < restore]
        assert len(between) == 1

        for name in (
            "Restore Go module cache",
            "Restore Go module cache (Windows)",
            "Restore Go compiler cache",
            "Restore Go compiler cache (Windows)",
            "Restore Gradle dependency caches",
            "Restore built Go core",
        ):
            assert "continue-on-error: true" in _step_body(workflow, name)
        core = _step_body(workflow, "Build & install Go core")
        assert "uses: actions/cache" not in core
        assert "steps.go_core_build.outputs.cache-hit" in core
        assert core.count("cache-hit") == 1

        linux = _step_body(workflow, "Install Linux build dependencies")
        assert "sudo timeout --signal=KILL 180 apt-get" in linux
        assert "apt_bounded update -q" in linux
        assert "apt_bounded install -y --no-install-recommends" in linux
        assert "link_platform_cache.py apt-result" in linux
        # v1.3.231: a slow mirror hit the 180 s bound twice. apt retries stalled
        # fetches itself and the second bounded attempt moves to the other archive.
        assert "-o Acquire::Retries=3 -o Acquire::http::Timeout=20" in linux
        assert "-o Acquire::https::Timeout=20" in linux
        assert linux.count("select-ubuntu-https-mirror.py --rotate || true") == 1
        assert linux.index("apt-result") < linux.index("--rotate") < linux.index("apt_bounded update")
        assert workflow.count("apt_bounded()") == 1

        gradle = _step_body(workflow, "Restore Gradle dependency caches")
        assert workflow.index("- name: Restore Gradle dependency caches") < workflow.index(
            "- name: Decode Android keystore"
        )
        paths = [
            line.strip()
            for line in gradle.splitlines()
            if line.strip().startswith("~/") or "github.workspace" in line.lower()
        ]
        assert paths == ["~/.gradle/caches", "~/.gradle/wrapper"]
        assert "configuration-cache" not in workflow
        assert "android/gradle/wrapper/gradle-wrapper.properties" in gradle
        for gradle_file in (
            "android/settings.gradle",
            "android/build.gradle",
            "android/app/build.gradle",
        ):
            assert f"hashFiles('{gradle_file}')" in gradle
        gradle_key = next(
            line.strip()[len("key: "):]
            for line in gradle.splitlines()
            if line.strip().startswith("key: ")
        )
        gradle_prefix = next(
            line.strip()
            for line in gradle.split("restore-keys: |", 1)[1].splitlines()
            if line.strip()
        )
        assert gradle_key.startswith(gradle_prefix)
        assert gradle_prefix.endswith("-yue-gradle-v1-${{ runner.os }}-")

        assert "COMPILATION_CACHE_ENABLE_CACHING = YES" in workflow
        assert "XCODE_XCCONFIG_FILE=$cache_config" in workflow
        assert "CLANG_ENABLE_PROJECT_PREFIX_MAPPING = YES" in workflow
        assert "SWIFT_ENABLE_PROJECT_PREFIX_MAPPING = YES" in workflow
        key = (
            "yue-xcode-cc-v1-${{ runner.os }}-${{ runner.arch }}"
            "-${{ matrix.platform }}-${{ github.sha }}"
        )
        prefix = (
            "yue-xcode-cc-v1-${{ runner.os }}-${{ runner.arch }}"
            "-${{ matrix.platform }}-"
        )
        restore_xcode = _step_body(workflow, "Restore Xcode compilation cache")
        save = _step_body(workflow, "Save Xcode compilation cache")
        decide = _step_body(workflow, "Decide Xcode compilation cache save")
        assert key in restore_xcode and key in save
        assert prefix in restore_xcode
        assert "actions/cache/save@" in save
        assert "steps.xcode_cache_save.outputs.save == 'true'" in save
        script = decide.split("run: |", 1)[1]
        assert "${{" not in script
        assert "xcode-save --bytes" in script
        assert 'tar -cf - -C "$cache" .' in script
        assert "bytes + bytes / 100 + 1048576" in script

        sums = (
            "${{ hashFiles('core/go.sum') }}-"
            "${{ hashFiles('core/mihomo/go.sum') }}-"
            "${{ hashFiles('service/go.sum') }}"
        )
        gomod = _step_body(workflow, "Restore Go module cache")
        assert "path: ~/go/pkg/mod" in gomod
        assert (
            "yue-gomod-v1-${{ runner.os }}-${{ runner.arch }}"
            "-${{ matrix.platform }}-${{ env.GO_VERSION }}-"
            + sums
        ) in gomod
        assert (
            "yue-gomod-v1-${{ runner.os }}-${{ runner.arch }}"
            "-${{ matrix.platform }}-${{ env.GO_VERSION }}-"
        ) in gomod
        assert "github.sha" not in gomod
        windows_mod = _step_body(workflow, "Restore Go module cache (Windows)")
        assert "path: ~\\go\\pkg\\mod" in windows_mod
        assert sums in windows_mod
        assert "github.sha" not in windows_mod
        compiler = _step_body(workflow, "Restore Go compiler cache")
        assert "runner.os == 'macOS' && '~/Library/Caches/go-build'" in compiler
        assert "|| '~/.cache/go-build'" in compiler
        assert (
            "yue-gocache-v1-${{ runner.os }}-${{ runner.arch }}"
            "-${{ matrix.platform }}-${{ env.GO_VERSION }}-"
            + sums
        ) in compiler
        assert "github.sha" not in compiler
        windows_compiler = _step_body(workflow, "Restore Go compiler cache (Windows)")
        assert "path: ~\\AppData\\Local\\go-build" in windows_compiler
        assert sums in windows_compiler
        assert "github.sha" not in windows_compiler
        assert "runner.os" in compiler

        assert _setup_flutter_issues(workflow) == []

    def test_each_setup_flutter_pin_is_mutation_sensitive(self) -> None:
        workflow = _release_pipeline()
        matches = list(
            re.finditer(
                r"onesyue/yuelink-ci/\.github/actions/setup-flutter@[0-9a-f]{40}",
                workflow,
            )
        )
        assert matches
        checked_uses = 0
        for match in matches:
            mutated = (
                workflow[: match.start()]
                + "onesyue/yuelink-ci/.github/actions/setup-flutter@v1"
                + workflow[match.end() :]
            )
            assert _setup_flutter_issues(mutated)
            prefix = workflow[max(0, match.start() - 24) : match.start()]
            if re.search(r"uses:\s*$", prefix) is None:
                continue
            checked_uses += 1
            end = workflow.find("\n      - ", match.start())
            assert end > match.start()
            block = workflow[match.start() : end]
            assert "cache: true" in block
            removed = block.replace("cache: true", "cache: omitted", 1)
            dropped = workflow[: match.start()] + removed + workflow[end:]
            assert any(
                "omits cache: true" in issue for issue in _setup_flutter_issues(dropped)
            )
        assert checked_uses >= 1
    def test_dependency_cache_actions_keys_and_restore_prefixes(self) -> None:
        workflow = _release_pipeline()
        self._assert_cache_identity(workflow)

    def _assert_cache_identity(self, workflow: str) -> None:
        # The kernel cache moved into the shared dial workflow. Identity still
        # has to see that block together with the release caches.
        if "yue-dialkernel-v1-" not in workflow:
            workflow += "\n" + (ROOT / ".github/workflows/dial-gate.yml").read_text()
        sdk = json.loads((ROOT / "tests/fixtures/flutter-coverage-groups-20261028.json").read_text())["live_sdk"]
        fields = ("frameworkVersion", "frameworkRevision", "engineRevision", "dartSdkVersion")
        identity = "-sdk-" + "-".join(sdk[field] for field in fields)
        blocks = re.split(r"(?m)^      - ", workflow)
        caches = [
            block
            for block in blocks
            if re.search(r"(?m)^(?:        )?uses: actions/cache", block)
        ]
        dial = [block for block in caches if "yue-dialkernel-v1-" in block]
        output_caches = [block for block in caches if "yue-gocore-v1-" in block]
        media = [block for block in caches if "yue-linux-media-v1-" in block]
        dial_saves = [block for block in caches if block.startswith("name: Save dial kernels on master\n")]
        assert len(media) == 1 and len(dial_saves) == 1
        for block in media:
            assert "${{ env.LINUX_MEDIA_INPUTS_SHA }}" in block
            assert "${{ runner.os }}" in block and "${{ runner.arch }}" in block
            assert "restore-keys" not in block
            assert "path: ${{ runner.temp }}/linux-media/prefix\n" in block
        for block in dial_saves:
            assert "if: github.ref == 'refs/heads/master' && " in block
            assert "key: ${{ steps.dial_kernel_cache.outputs.cache-primary-key }}\n" in block
            assert "restore-keys" not in block
            assert "path: dial-out/kernel-cache\n" in block
        windows_restore = [b for b in caches if b.startswith("name: Restore Windows dial build caches\n")]
        windows_save = [b for b in caches if b.startswith("name: Save Windows dial build caches\n")]
        assert len(windows_restore) == len(windows_save) == 1
        for block in windows_restore + windows_save:
            assert "runner.os == 'Windows'" in block
            assert "continue-on-error: true" in block
            assert re.search(r"path: \|\n            \$\{\{ steps.windows_go.outputs.modules \}\}\n"
                             r"            \$\{\{ steps.windows_go.outputs.objects \}\}\n          key:", block)
        prefix = "yue-dial-go-v1-${{ runner.os }}-${{ runner.arch }}-${{ env.GO_VERSION }}-"
        assert "key: " + prefix + "${{ steps.windows_go.outputs.candidate }}-${{ needs.baseline_binding.outputs.baseline_source }}\n" in windows_restore[0]
        assert "restore-keys: |\n            " + prefix + "\n" in windows_restore[0]
        assert "if: github.ref == 'refs/heads/master' && " in windows_save[0]
        assert "key: ${{ steps.windows_dial_cache.outputs.cache-primary-key }}\n" in windows_save[0]
        go_caches = [
            block
            for block in caches
            if "yue-gomod-v1-" in block or "yue-gocache-v1-" in block
        ]
        dependency_caches = [
            block
            for block in caches
            if "yue-dialkernel-v1-" not in block and "yue-gocore-v1-" not in block
            and block not in media and block not in dial_saves
            and block not in windows_restore and block not in windows_save
            and block not in go_caches
        ]
        assert dial and output_caches and go_caches and dependency_caches
        assert len(go_caches) == 6
        # Matrix Flutter/Xcode/Gradle dependency caches (restore + Xcode save),
        # plus the preflight pub restore and the coverage shard/join pub restores.
        # CocoaPods caches are removed (SwiftPM replaced CocoaPods), and Go
        # caches are decoupled from pubspec.lock so Dart updates do not bust Go.
        assert len(dependency_caches) == 8
        assert "Restore CocoaPods cache" not in workflow
        assert "yue-cocoapods-v1" not in workflow
        go_sums = (
            "${{ hashFiles('core/go.sum') }}-"
            "${{ hashFiles('core/mihomo/go.sum') }}-"
            "${{ hashFiles('service/go.sum') }}"
        )
        for block in go_caches:
            key = re.search(r"(?m)^          key: (.+)$", block)
            assert key is not None
            assert "pubspec.lock" not in block
            assert identity not in block
            assert "${{ runner.os }}" in key[1]
            assert "${{ runner.arch }}" in key[1]
            assert "${{ env.GO_VERSION }}" in key[1]
            assert go_sums in key[1]
            assert "restore-keys:" in block
            prefixes = re.findall(r"(?m)^            (\S.*)$", block.split("restore-keys: |\n", 1)[1])
            assert prefixes
            for prefix in prefixes:
                assert "pubspec.lock" not in prefix
                assert identity not in prefix
                assert prefix.startswith((
                    "yue-gomod-v1-${{ runner.os }}-${{ runner.arch }}-",
                    "yue-gocache-v1-${{ runner.os }}-${{ runner.arch }}-",
                ))
                assert "-${{ env.GO_VERSION }}-" in prefix
                assert key[1].startswith(prefix)
        for block in dial:
            assert "steps.dial_kernel.outputs.key" in block
            assert "${{ env.GO_VERSION }}" in block
            assert "restore-keys" not in block
            assert "continue-on-error: true" in block
            assert "path: dial-out/kernel-cache" in block
            assert identity not in block
            assert "${{ hashFiles('pubspec.lock') }}" not in block
        for block in output_caches:
            key = re.search(r"(?m)^          key: (.+)$", block)
            assert key is not None
            assert "${{ env.CORE_SHA }}" in key[1]
            assert "${{ env.CORE_INPUTS_SHA }}" in key[1]
            assert "restore-keys:" not in block
        for block in dependency_caches:
            key = re.search(r"(?m)^          key: (.+)$", block)
            assert key is not None
            assert identity in key[1]
            assert "${{ hashFiles('pubspec.lock') }}" in key[1]
            if "restore-keys:" in block:
                prefixes = re.findall(r"(?m)^            (\S.*)$", block.split("restore-keys: |\n", 1)[1])
                assert prefixes
                for prefix in prefixes:
                    assert identity in prefix
                    assert "${{ hashFiles('pubspec.lock') }}" in prefix
                    assert key[1].startswith(prefix)
        for source in (workflow, ACTION.read_text()):
            for ref in re.findall(r"uses:\s*(actions/cache[^\s#]*)", source):
                assert re.fullmatch(r"actions/cache(?:/restore|/save)?@[0-9a-f]{40}", ref)

    def test_preflight_and_coverage_restore_linux_matrix_keys(self) -> None:
        workflow = _release_pipeline()
        pairs = (
            ("Restore Go module cache", "Restore preflight Go module cache"),
            ("Restore Go compiler cache", "Restore preflight Go compiler cache"),
            ("Restore pub cache (lockfile-verified)", "Restore preflight pub cache"),
            ("Restore pub cache (lockfile-verified)", "Restore coverage pub cache"),
            ("Restore pub cache (lockfile-verified)", "Restore coverage join pub cache"),
        )

        def keyed(body: str) -> str:
            return next(
                line.strip()[len("key: "):]
                for line in body.splitlines()
                if line.strip().startswith("key: ")
            )

        for matrix_name, other_name in pairs:
            matrix = _step_body(workflow, matrix_name)
            other = _step_body(workflow, other_name)
            expected = keyed(matrix).replace("${{ matrix.platform }}", "linux")
            assert keyed(other) == expected, other_name
            if "restore-keys:" in matrix:
                matrix_prefix = next(
                    line.strip()
                    for line in matrix.split("restore-keys: |", 1)[1].splitlines()
                    if line.strip()
                )
                other_prefix = next(
                    line.strip()
                    for line in other.split("restore-keys: |", 1)[1].splitlines()
                    if line.strip()
                )
                assert other_prefix == matrix_prefix.replace("${{ matrix.platform }}", "linux")
                assert keyed(other).startswith(other_prefix)

    def test_native_media_identity_and_master_dial_save_reject_drift(self) -> None:
        workflow = _release_pipeline()
        if "yue-dialkernel-v1-" not in workflow:
            workflow += "\n" + (ROOT / ".github/workflows/dial-gate.yml").read_text()
        self._assert_cache_identity(workflow)
        for before, after in (
            ("${{ env.LINUX_MEDIA_INPUTS_SHA }}", "unbound"),
            ("path: ${{ runner.temp }}/linux-media/prefix", "path: dist"),
            ("key: ${{ steps.dial_kernel_cache.outputs.cache-primary-key }}", "key: unrelated"),
            ("if: github.ref == 'refs/heads/master' && steps.dial_kernel.outputs.key", "if: steps.dial_kernel.outputs.key"),
        ):
            mutated = workflow.replace(before, after)
            self.assertNotEqual(mutated, workflow)
            with self.assertRaises(AssertionError):
                self._assert_cache_identity(mutated)

    def test_cache_paths_cannot_restore_release_or_attestation_outputs(self) -> None:
        workflow = _release_pipeline()
        self._assert_cache_boundary(workflow)

    def _assert_cache_boundary(self, workflow: str) -> None:
        allowed = {
            "~/Library/Developer/Xcode/DerivedData/CompilationCache.noindex",
            "~/go/pkg/mod", r"~\go\pkg\mod",
            "${{ runner.os == 'macOS' && '~/Library/Caches/go-build' || '~/.cache/go-build' }}",
            r"~\AppData\Local\go-build", "~/.pub-cache", r"~\AppData\Local\Pub\Cache",
            "~/.gradle/caches", "~/.gradle/wrapper",
            "core/build", "service/build",
            "${{ runner.temp }}/linux-media/prefix",
        }
        blocks = re.split(r"(?m)^      - ", workflow)
        seen = set()
        for block in blocks:
            if re.search(r"(?m)^(?:        )?uses: actions/cache", block):
                if "yue-dialkernel-v1-" in block:
                    dial_path = block.split("          path: ", 1)[1].split("          key:", 1)[0].strip()
                    assert dial_path == "dial-out/kernel-cache"
                    continue
                path = block.split("          path: ", 1)[1].split("          key:", 1)[0].strip()
                paths = path[1:].splitlines() if path.startswith("|") else [path]
                for item in paths:
                    if item.strip():
                        assert item.strip() in allowed
                        seen.add(item.strip())
            title = block.splitlines()[0]
            if re.search(r"sign|attest|provenance|promot", title, re.IGNORECASE):
                assert "actions/cache" not in block
                assert "cache-hit" not in block
                for path in allowed:
                    assert path not in block
        assert seen == allowed
        attest = _step_body(workflow, "Attest build provenance")
        assert "subject-path: 'dist/*'" in attest
        assert "continue-on-error" not in attest
        assert "cache-hit" not in _step_body(
            workflow, "Verify exact attested source checkout"
        )
        core = _step_body(workflow, "Build & install Go core")
        assert "uses: actions/cache" not in core
        assert core.count("cache-hit") == 1

    def test_cache_contract_rejects_anonymous_output_restore_and_broad_fallback(self) -> None:
        workflow = _release_pipeline()
        unsafe = (
            workflow
            + "\n      - uses: actions/cache@"
            + ("ab" * 20)
            + "\n        with:\n          path: dist\n          key: unsafe\n"
        )
        with self.assertRaises(AssertionError):
            self._assert_cache_boundary(unsafe)
        with self.assertRaises(AssertionError):
            self._assert_cache_identity(unsafe)
        unsafe = workflow.replace("          restore-keys: |\n", "          restore-keys: |\n            yue-\n", 1)
        with self.assertRaises(AssertionError):
            self._assert_cache_identity(unsafe)

    def test_cache_identity_rejects_mutable_actions_and_missing_identity(self) -> None:
        workflow = _release_pipeline()
        sdk = json.loads(
            (ROOT / "tests/fixtures/flutter-coverage-groups-20261028.json").read_text()
        )["live_sdk"]
        current = re.search(r"actions/cache/restore@[0-9a-f]{40}", workflow)
        assert current is not None
        needle = "${{ hashFiles('pubspec.lock') }}"
        first = workflow.index(needle)
        start = workflow.rfind("\n", 0, first) + 1
        end = workflow.find("\n", first)
        stripped = workflow[start:end].replace(needle, "unbound")
        assert stripped != workflow[start:end]
        single_at = first
        while workflow.count(needle, workflow.rfind("\n", 0, single_at) + 1, workflow.find("\n", single_at)) != 1:
            single_at = workflow.index(needle, single_at + len(needle))
        mutations = [
            workflow.replace(current.group(0), "actions/cache/restore@v6", 1),
            workflow[:start] + stripped + workflow[end:],
            workflow[:single_at] + "unbound" + workflow[single_at + len(needle):],
        ]
        mutations.extend(workflow.replace(value, "unbound", 1) for value in (
            "-" + sdk[field] + "-" for field in (
                "frameworkVersion", "frameworkRevision", "engineRevision", "dartSdkVersion"
            )
        ))
        for unsafe in mutations:
            with self.assertRaises(AssertionError):
                self._assert_cache_identity(unsafe)

    def test_apt_shell_maps_kill_and_retries_without_errexit(self) -> None:
        workflow = _release_pipeline()
        linux = _step_body(workflow, "Install Linux build dependencies")
        function = textwrap.dedent(linux.split("run: |\n", 1)[1].split("          apt_bounded update", 1)[0])
        # Execute the actual function with command stand-ins; no sudo/network.
        for statuses, expected, attempts in (("137 137", 124, 2), ("137 0", 0, 2), ("100 0", 0, 2), ("0", 0, 1)):
            script = r'''set -euo pipefail
count=0
sudo() {
  test "$1 $2 $3 $4" = 'timeout --signal=KILL 180 apt-get'
  count=$((count + 1))
  eval "return \${status_$count}"
}
python3() {
  # The mirror rotation calls python3 with fewer arguments.
  echo "helper:${4:-}:${6:-}"
  if [ "${4:-}:${6:-}" = "2:124" ]; then echo APT_TIMEOUT; return 2; fi
  return 1
}
'''
            script += "\n".join(f"status_{i}={status}" for i, status in enumerate(statuses.split(), 1)) + "\n"
            result = subprocess.run(["bash", "-c", script + function + "\napt_bounded update -q\necho calls=$count\n"], check=False, capture_output=True, text=True)
            assert result.returncode == expected, result.stderr
            assert ("APT_TIMEOUT" in result.stdout) == (expected == 124)
            # The archive rotates between attempts only, never after the last or on success.
            assert result.stdout.count("helper::") == (0 if statuses == "0" else 1)
            if expected == 0:
                assert f"calls={attempts}" in result.stdout
            else:
                assert "helper:1:124" in result.stdout
                assert "helper:2:124" in result.stdout

    @unittest.skipUnless(
        HELPER.is_file(), "private helper is absent from this checkout"
    )
    def test_second_apt_timeout_and_xcode_size_gate(self) -> None:
        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, str(HELPER), *args],
                check=False,
                capture_output=True,
                text=True,
            )

        timeout = run("apt-result", "--attempt", "2", "--status", "124")
        assert timeout.returncode == 2
        assert timeout.stdout.strip() == "APT_TIMEOUT"
        retry = run("apt-result", "--attempt", "1", "--status", "124")
        assert retry.returncode == 1
        assert "APT_TIMEOUT" not in retry.stdout
        assert run("apt-result", "--attempt", "1", "--status", "0").returncode == 0
        two_gib = 2 * 1024 * 1024 * 1024
        assert run("xcode-save", "--bytes", str(two_gib)).returncode == 0
        over = run("xcode-save", "--bytes", str(two_gib + 1))
        assert over.returncode == 3
        assert "skip Xcode cache save" in over.stdout
