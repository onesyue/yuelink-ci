"""Offline regression checks for the policy CLIs. Replay writes use copies only."""

import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import check_flag_manifest as flags
import check_packaging_icons as icons
import check_public_build as public
import constants
import pytest

SCRIPTS = Path(__file__).resolve().parent
FIXTURES = SCRIPTS.parent / "tests/fixtures"
FLOOR = "update-manifest-v1.json"
OLD = "update-manifest-v1.3.210.json"
NEW = "update-manifest-v1.3.211.json"


def diagnostic(tmp_path, script, *args, status=0):
    result = subprocess.run(
        [sys.executable, SCRIPTS / script, "--json", *args],
        cwd=tmp_path,
        env={**os.environ, "REPLAY_FLOOR_FIXTURES_DIR": str(tmp_path)},
        text=True,
        capture_output=True,
        timeout=constants.ANTIFREEZE_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    assert result.returncode == status, (result.stdout, result.stderr)
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["ok"] is (status == 0)
    assert bool(report["issues"]) is (status != 0)
    assert report["issues"] == sorted(report["issues"])
    return report


@pytest.mark.parametrize("script", [
    "check_packaging_icons.py", "check_public_build.py", "check_flag_manifest.py",
    "advance-replay-floor.py",
])
@pytest.mark.parametrize("arg", ["--json", "--unknown", ""])
def test_packaging_policy_invalid_cli(tmp_path, script, arg):
    diagnostic(tmp_path, script, arg, status=2)


def test_packaging_json_keeps_builder_gate(tmp_path):
    clean = diagnostic(tmp_path, "check_packaging_icons.py")
    assert clean["counts"]["packaging_paths"] >= icons.BUILDER_ICON_FLOOR
    missing = diagnostic(tmp_path, "check_packaging_icons.py", "--builder-root", tmp_path, status=1)
    assert missing["counts"]["BUILDER-SURFACE-MISSING"] == 3
    assert missing["issues"] == ["BUILDER-SURFACE-MISSING"] * 3
    assert str(tmp_path) not in json.dumps(missing)
    for args in (("--builder-root", ""), ("--require-all-targets",), ("--summary-json",)):
        diagnostic(tmp_path, "check_packaging_icons.py", *args, status=2)


@pytest.mark.parametrize(("field", "value"), [
    ("path", "C:/outside.png"), ("path", "x/../icon.png"), ("path", "a\0.png"),
    ("size", True), ("size", [64, 0]), ("size", 2**31), ("variant", " "),
])
def test_packaging_rejects_malformed_manifest_targets(tmp_path, field, value):
    target = {"path": "icon.png", "variant": "full", "size": 64, "sha256": "a" * 64}
    target[field] = value
    manifest = tmp_path / icons.BRAND_MANIFEST_REL
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({"repo": "yuelink", "schema": 1, "targets": [target]}))
    with pytest.raises(icons.PackagingIconError, match="INVALID"):
        icons.load_brand_manifest(tmp_path)


def test_packaging_rejects_linked_checker_and_nested_catalog_names(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "scripts").symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "check_brand_parity.py").touch()
    with pytest.raises(icons.PackagingIconError, match="escapes root"):
        icons.run_compare_artifacts(source, {})
    catalog = source / "Contents.json"
    catalog.write_text('{"images":[{"filename":"/icon.png"}]}')
    with pytest.raises(icons.PackagingIconError, match="CATALOG-INVALID"):
        icons._parse_appiconset_catalog(catalog, "icons")


def test_packaging_checks_png_header_and_ico_frame_dimensions(tmp_path):
    ihdr = b"IHDR" + struct.pack(">IIBBBBB", 32, 32, 8, 6, 0, 0, 0)
    frame = icons.PNG_SIGNATURE + struct.pack(">I", 13) + ihdr + struct.pack(">I", zlib.crc32(ihdr))
    assert icons._png_dimensions(frame[:24], "preflight.png") == (32, 32)
    with pytest.raises(icons.PackagingIconError, match="checksum"):
        icons._png_dimensions(frame[:24], "short.png", require_crc=True)
    with pytest.raises(icons.PackagingIconError, match="checksum"):
        icons._png_dimensions(frame[:-1] + bytes([frame[-1] ^ 1]), "bad.png")
    header = struct.pack("<HHHBBBBHHII", 0, 1, 1, 64, 64, 0, 0, 1, 32, len(frame), 22)
    (tmp_path / "bad.ico").write_bytes(header + frame)
    manifest = {"targets": [{"path": "bad.ico", "variant": "full"}]}
    with pytest.raises(icons.PackagingIconError, match="dimensions"):
        icons.stage_compare_artifacts(tmp_path, manifest, tmp_path / "stage")


@pytest.fixture
def workflow(tmp_path):
    directory = tmp_path / ".github/workflows"
    directory.mkdir(parents=True)
    for name in public.CALLED.values():
        (directory / name).write_text("jobs: {}\n")
    return directory / "build.yml"


@pytest.mark.parametrize("target", ["../plan.yml", "plan.yml@ref", "plan.yml/extra", "plan.yml#suffix"])
def test_public_build_rejects_partial_local_reference(tmp_path, workflow, target):
    workflow.write_text(f"uses: ./.github/workflows/{target}\n")
    report = diagnostic(tmp_path, "check_public_build.py", workflow, status=1)
    assert report["issues"] == ["invalid local workflow reference in build.yml"]


def test_public_build_resolves_shared_workflow_but_rejects_cycles_and_links(tmp_path, workflow):
    workflow.write_text(
        "# uses: ./.github/workflows/missing.yml\n"
        "uses: './.github/workflows/plan.yml' # note\n"
        "uses: ./.github/workflows/validate.yml\n"
    )
    plan = workflow.with_name("plan.yml")
    plan.write_text("shared marker\n")
    workflow.with_name("validate.yml").write_text("uses: ./.github/workflows/plan.yml\n")
    assert public.composed_workflow(workflow).count("shared marker") == 1
    with_relative_path = diagnostic(workflow.parent, "check_public_build.py", "build.yml", status=1)
    assert any("lost" in issue for issue in with_relative_path["issues"])
    plan.write_text("uses: ./.github/workflows/build.yml\n")
    cyclic = diagnostic(tmp_path, "check_public_build.py", workflow, status=1)
    assert "cyclic" in cyclic["issues"][0]
    plan.rename(tmp_path / "other.yml")
    plan.symlink_to(tmp_path / "other.yml")
    linked = diagnostic(tmp_path, "check_public_build.py", workflow, status=1)
    assert "regular workflow file" in linked["issues"][0]


@pytest.fixture
def policy(tmp_path):
    path = tmp_path / "policy/flags.json"
    path.parent.mkdir()
    path.write_text('{"workflows":{"build.yml":{"env":{"SKIP_BUILD":"1"}}},"variables":{}}')
    return path


def test_flag_manifest_json_and_default_run_mapping(tmp_path, workflow, policy):
    assert diagnostic(tmp_path, "check_flag_manifest.py")["check"] == "flag_manifest"
    workflow.write_text("defaults:\n  run:\n    shell: bash\nenv: {SKIP_BUILD: '1'}\n")
    assert flags.check(tmp_path) == []
    workflow.with_name("extra.yaml").write_text("env: {FORCE_UPLOAD: false}\n")
    assert flags.check(tmp_path) == ["extra.yaml env FORCE_UPLOAD: missing manifest row"]
    policy.unlink()
    assert "policy/flags.json" in flags.check(tmp_path)[0]


@pytest.mark.parametrize("bad", [
    b"\xff", b"[]", b"{}", b'{"workflows":{},"variables":{},"variables":{}}',
    b'{"workflows":{"build.yml":{"env":{"SKIP_BUILD":true}}},"variables":{}}',
    b'{"workflows":{},"variables":{"FEATURE":{"env_workflows":"build.yml","workflow_default":""}}}',
])
def test_flag_manifest_rejects_invalid_policy(tmp_path, policy, bad):
    policy.write_bytes(bad)
    assert "policy/flags.json" in flags.check(tmp_path)[0]


@pytest.mark.parametrize("bad", ["", "[]", "env: []", "env: {A: [1]}", "env: {A: x, A: y}", "x: &x [*x]"])
def test_flag_manifest_rejects_bad_yaml(tmp_path, policy, workflow, bad):
    workflow.write_text(bad)
    assert "build.yml: invalid workflow YAML" in flags.check(tmp_path)


def test_flag_manifest_script_is_local_and_parseable(tmp_path, policy, workflow):
    workflow.write_text("env: {SKIP_BUILD: '1'}\n")
    doc = json.loads(policy.read_text())
    row = {
        "env_workflows": [], "workflow_default": "", "script": "../rollout.py",
        "constant": "DEFAULT", "script_default": None,
    }
    doc["variables"]["FEATURE"] = row
    policy.write_text(json.dumps(doc))
    assert "invalid script binding" in flags.check(tmp_path)[0]
    row["script"] = "rollout.py"
    policy.write_text(json.dumps(doc))
    (tmp_path / "rollout.py").write_text("not valid python!")
    assert "rollout.py: cannot read or parse reviewed script" in flags.check(tmp_path)


def test_replay_floor_check_advance_and_idempotence(tmp_path):
    floor = tmp_path / FLOOR
    shutil.copyfile(FIXTURES / OLD, floor)
    candidate = tmp_path / "live"
    shutil.copyfile(FIXTURES / NEW, candidate)
    preview = diagnostic(tmp_path, "advance-replay-floor.py", candidate, "--check")
    assert preview["dry_run"] and [row["file"] for row in preview["writes"]] == [OLD, FLOOR]
    assert floor.read_bytes() == (FIXTURES / OLD).read_bytes()
    assert not (tmp_path / OLD).exists()
    applied = diagnostic(tmp_path, "advance-replay-floor.py", candidate)
    assert not applied["dry_run"] and applied["writes"] == preview["writes"]
    assert (tmp_path / OLD).read_bytes() == (FIXTURES / OLD).read_bytes()
    assert floor.read_bytes() == candidate.read_bytes()
    assert diagnostic(tmp_path, "advance-replay-floor.py", candidate)["writes"] == []
    diagnostic(tmp_path, "advance-replay-floor.py", tmp_path / OLD, status=2)
    assert floor.read_bytes() == candidate.read_bytes()


@pytest.mark.parametrize("failure", [
    "missing", "bad", "oversize", "archive", "link", "floor_link", "locked", "duplicate",
])
def test_replay_floor_refusal_leaves_files_intact(tmp_path, failure):
    floor = tmp_path / FLOOR
    shutil.copyfile(FIXTURES / OLD, floor)
    candidate = tmp_path / "live"
    shutil.copyfile(FIXTURES / NEW, candidate)
    extra = []
    if failure == "missing":
        candidate.unlink()
    elif failure == "bad":
        candidate.write_bytes(b"\xff")
    elif failure == "oversize":
        candidate.write_bytes(candidate.read_bytes() + b" " * (1024 * 1024))
    elif failure == "archive":
        (tmp_path / OLD).write_bytes(b"other bytes")
    elif failure == "link":
        (tmp_path / OLD).symlink_to(tmp_path / "absent")
    elif failure == "floor_link":
        floor.rename(tmp_path / "outside")
        floor.symlink_to(tmp_path / "outside")
    elif failure == "locked":
        (tmp_path / ".advance-replay-floor.lock").mkdir()
    elif failure == "duplicate":
        extra = ["--check", "--check"]

    def snapshot():
        return {p.name: p.read_bytes() if p.is_file() else None for p in tmp_path.iterdir()}

    before = snapshot()
    refused = diagnostic(tmp_path, "advance-replay-floor.py", candidate, *extra, status=2)
    assert refused["writes"] == []
    assert snapshot() == before


def test_replay_floor_rechecks_archive_and_rolls_back_failed_replace(tmp_path, monkeypatch):
    monkeypatch.setenv("REPLAY_FLOOR_FIXTURES_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("floor_test", SCRIPTS / "advance-replay-floor.py")
    assert spec and spec.loader
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    old, new = (FIXTURES / OLD).read_bytes(), (FIXTURES / NEW).read_bytes()
    archive = tmp_path / OLD
    (tmp_path / FLOOR).write_bytes(old)
    archive.write_bytes(old)
    writes = tool.plan(new, floor_raw=old, fixtures=tmp_path)
    archive.write_bytes(b"changed")
    with pytest.raises(SystemExit, match="changed"):
        tool.apply_plan(writes, old)
    assert archive.read_bytes() == b"changed"
    archive.unlink()
    writes = tool.plan(new, floor_raw=old, fixtures=tmp_path)

    def fail_replace(source, target):
        raise OSError("fixture write failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="fixture write failure"):
        tool.apply_plan(writes, old)
    assert list(tmp_path.iterdir()) == [tmp_path / FLOOR]
    assert (tmp_path / FLOOR).read_bytes() == old
