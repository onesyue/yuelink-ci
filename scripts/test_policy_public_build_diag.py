"""Offline CLI contracts for policy attachment and public builder checks."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
ATTACH = SCRIPTS / "attach-client-support-policy.py"
PUBLIC = SCRIPTS / "check_public_build.py"
BOT = SCRIPTS / "check_bot_handle.py"
BUILD = ROOT / ".github/workflows/build.yml"
PRIVATE = "synthetic-private-marker"


def cli(directory, *args):
    return subprocess.run(
        [sys.executable, *args],
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def diagnosis(directory, *args, status=0):
    result = cli(directory, *args)
    assert result.returncode == status, result.stderr
    assert result.stderr == ""
    assert len(result.stdout.splitlines()) == 1
    assert PRIVATE not in result.stdout
    assert str(directory) not in result.stdout
    data = json.loads(result.stdout)
    assert data["ok"] is (status == 0)
    assert bool(data["errors"]) is (status != 0)
    assert all(re.search("[一-鿿]", error) for error in data["errors"])
    return data


@pytest.fixture
def policy_args(tmp_path):
    candidate = tmp_path / "candidate.json"
    candidate.write_text(
        json.dumps(
            {
                "version": "99.0.0",
                "publishedAt": "2099-01-01T00:00:00Z",
                "notes": PRIVATE,
            }
        )
    )
    policy = tmp_path / "policy.json"
    previous = tmp_path / "previous.json"
    shutil.copyfile(ROOT / "policy/client-support-policy.json", policy)
    shutil.copyfile(ROOT / "tests/fixtures/update-manifest-v1.json", previous)
    return (
        ATTACH,
        "--candidate",
        candidate,
        "--policy",
        policy,
        "--previous-manifest",
        previous,
    )


def test_policy_read_only_even_with_output(tmp_path, policy_args):
    output = tmp_path / "output.json"
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    report = diagnosis(tmp_path, *policy_args, "--json")
    assert report["check"] == "client-support-policy"
    assert report["checks"] == dict.fromkeys(
        ["candidate", "previous_manifest", "policy", "transition"], True
    )
    policy = json.loads(before[tmp_path / "policy.json"])
    assert report["summary"] == {
        "policy_revision": policy["policyRevision"],
        "release_count": len(policy["releases"]),
    }
    assert diagnosis(tmp_path, *policy_args, "--json", "--output", output) == report
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
    output.write_text(PRIVATE)
    assert diagnosis(tmp_path, *policy_args, "--output", output, "--json") == report
    assert output.read_text() == PRIVATE
    assert cli(tmp_path, *policy_args).returncode == 2


@pytest.mark.parametrize(
    ("name", "raw", "stage"),
    [
        ("candidate", b"{", "candidate"),
        ("candidate", b"\xff", "candidate"),
        ("candidate", b"[]", "candidate"),
        (
            "candidate",
            (
                '{"version":"99.0.0","publishedAt":"2099-01-01T00:00:00Z",'
                f'"{PRIVATE}": 1, "{PRIVATE}": 2}}'
            ).encode(),
            "candidate",
        ),
        ("policy", b'{"policyRevision":', "policy"),
        ("policy", b"null", "policy"),
        ("previous", b"[", "previous_manifest"),
    ],
)
def test_malformed_json(tmp_path, policy_args, name, raw, stage):
    (tmp_path / f"{name}.json").write_bytes(raw)
    output = tmp_path / "output.json"
    args = (*policy_args, "--output", output)
    assert diagnosis(tmp_path, *args, "--json", status=1)["checks"][stage] is False
    plain = cli(tmp_path, *args)
    assert plain.returncode == 1
    assert "Traceback" not in plain.stderr
    assert not output.exists()


@pytest.mark.parametrize(
    "field",
    [
        "",
        '"version": null,',
        '"version": false,',
        '"version": "01.2.3",',
        '"version": "1.2.3", "other": NaN,',
        '"version": "1.2.3", "other": 1e999,',
    ],
)
def test_candidate_invalid_or_missing_version_and_nonfinite_numbers(
    tmp_path, policy_args, field
):
    (tmp_path / "candidate.json").write_text(
        "{" + field + '"publishedAt": "2099-01-01T00:00:00Z"}'
    )
    output = tmp_path / "output.json"
    assert (
        diagnosis(tmp_path, *policy_args, "--json", status=1)["checks"]["candidate"]
        is False
    )
    assert cli(tmp_path, *policy_args, "--output", output).returncode == 1
    assert not output.exists()


def test_diagnostic_still_checks_signature_and_transition(tmp_path, policy_args):
    source = tmp_path / "policy.json"
    source.write_bytes(source.read_bytes() + b" ")
    assert (
        diagnosis(tmp_path, *policy_args, "--json", status=1)["checks"]["transition"]
        is False
    )
    previous = tmp_path / "previous.json"
    previous.write_text(
        json.dumps({**json.loads(previous.read_bytes()), "notes": PRIVATE})
    )
    assert (
        diagnosis(tmp_path, *policy_args, "--json", status=1)["checks"][
            "previous_manifest"
        ]
        is False
    )


def test_diagnostics_do_not_execute_custom_code_or_echo_paths(tmp_path, policy_args):
    verifier = tmp_path / f"{PRIVATE}.py"
    verifier.write_text(f"print({PRIVATE!r})\nraise SystemExit(0)")
    diagnosis(tmp_path, *policy_args, "--json", "--verifier", verifier, status=1)
    (tmp_path / "candidate.json").unlink()
    diagnosis(tmp_path, *policy_args, "--json", status=1)
    diagnosis(tmp_path, PUBLIC, "--json", tmp_path / PRIVATE, status=1)


def test_verifier_alias_uses_only_bundled_modules(tmp_path, policy_args):
    alias = tmp_path / "alias.py"
    alias.symlink_to(SCRIPTS / "verify-update-manifest.py")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib/client_support_policy.py").write_text(f"print({PRIVATE!r})")
    diagnosis(tmp_path, *policy_args, "--json", "--verifier", alias)


@pytest.mark.parametrize(
    ("script", "args"),
    [
        (ATTACH, ()),
        (ATTACH, ("--help",)),
        (BOT, (PRIVATE, PRIVATE)),
        (PUBLIC, ()),
        (BOT, ("--json",)),
        (PUBLIC, ("--json",)),
    ],
)
def test_json_usage_errors(tmp_path, script, args):
    diagnosis(tmp_path, script, "--json", *args, status=2)


@pytest.mark.parametrize(
    ("script", "args", "check", "plain"),
    [
        (BOT, (), "bot-handle", "bot-handle gate: scanned "),
        (PUBLIC, (BUILD,), "public-build", "public build workflow self-check passed\n"),
    ],
)
def test_deterministic_json_and_default_text(tmp_path, script, args, check, plain):
    report = diagnosis(tmp_path, script, "--json", *args)
    assert report["check"] == check
    repeated = cli(tmp_path, script, *args, "--json")
    assert (
        repeated.stdout == json.dumps(report, ensure_ascii=False, sort_keys=True) + "\n"
    )
    result = cli(tmp_path, script, *args)
    assert result.returncode == 0 and not result.stderr
    assert result.stdout.startswith(plain)


@pytest.fixture
def build(tmp_path):
    workflows = tmp_path / ".github/workflows"
    shutil.copytree(BUILD.parent, workflows)
    (tmp_path / "scripts").mkdir()
    matrix = SCRIPTS / "dial_platform_matrix.yml"
    shutil.copyfile(matrix, tmp_path / "scripts" / matrix.name)
    return workflows / "build.yml"


@pytest.mark.parametrize(
    ("file", "key", "replacement"),
    [
        ("build.yml", "GO_VERSION", ""),
        ("validate.yml", "FLUTTER_VERSION", "  FLUTTER_VERSION:"),
        ("plan.yml", "GO_VERSION", "  GO_VERSION: '1..2'"),
        ("publish.yml", "GO_VERSION", f"  GO_VERSION: '{PRIVATE}'"),
    ],
)
def test_one_bad_workflow_version_cannot_hide_behind_other_pins(
    tmp_path, build, file, key, replacement
):
    path = build.with_name(file)
    text, count = re.subn(rf"(?m)^  {key}:.*$", replacement, path.read_text())
    assert count == 1
    path.write_text(text)
    report = diagnosis(tmp_path, PUBLIC, build, "--json", status=1)
    assert "版本" in report["errors"][0]
    plain = cli(tmp_path, PUBLIC, build)
    assert plain.returncode == 1 and plain.stderr.startswith("::error::")
    assert key in plain.stderr


def test_version_comments_are_not_part_of_the_pin(tmp_path, build):
    build.write_text(
        re.sub(r"(?m)^(  GO_VERSION: .*)$", r"\1 # 版本说明", build.read_text())
    )
    diagnosis(tmp_path, PUBLIC, "--json", build)


def test_workflow_does_not_echo_values_or_decode_errors(tmp_path, build):
    build.write_text(build.read_text() + f"\n  YUELINK_FLUTTER_INSTALLER: {PRIVATE}\n")
    diagnosis(tmp_path, PUBLIC, "--json", build, status=1)
    build.write_bytes(b"\xff")
    diagnosis(tmp_path, PUBLIC, "--json", build, status=1)


@pytest.fixture
def tree(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for i in range(80):
        (scripts / f"{i}.py").touch()
    return scripts


@pytest.mark.parametrize(
    "value", ["''", "None", "'@yuetoo_bot'", repr(PRIVATE), "unknown()"]
)
def test_invalid_brand_handle(tmp_path, tree, value):
    brand = tree / "brand_literals.py"
    brand.write_text(f"TELEGRAM_BOT = {value}\n")
    report = diagnosis(tmp_path, BOT, "--json", tmp_path, status=1)
    assert report["summary"]["hits"] == 1
    assert cli(tmp_path, BOT, tmp_path).returncode == 1


def test_brand_handle_must_match_the_reviewed_name_without_running_source(
    tmp_path, tree
):
    brand = tree / "brand_literals.py"
    source = f'print({PRIVATE!r})\nTELEGRAM_BOT: str = "yuetoo_bot"\n'
    brand.write_text(source + 'TELEGRAM_BOT_HANDLE = "@yuetoo_bot"\n')
    diagnosis(tmp_path, BOT, "--json", tmp_path)
    for assignment in (
        'TELEGRAM_BOT_HANDLE = "@invalid"',
        'TELEGRAM_BOT_HANDLE = "\\z"',
        'TELEGRAM_BOT = "invalid"',
        'TELEGRAM_BOT += "invalid"',
        "TELEGRAM_BOT = (",
    ):
        brand.write_text(source + assignment)
        report = diagnosis(tmp_path, BOT, "--json", tmp_path, status=1)
        assert report["summary"]["hits"] == 1


def test_unreadable_scan_root_is_a_safe_failure(tmp_path):
    diagnosis(tmp_path, BOT, "--json", PRIVATE * 250, status=1)


def test_handle_variants_and_read_errors_are_counted_without_paths(tmp_path, tree):
    name = "YUE" + "_TO_BOT"
    path = tree / f"{PRIVATE}.py"
    path.write_text("https://t.me/" + name.replace("_", "\u200b＿"))
    (tree / "bad.py").write_bytes(b"\xff")
    report = diagnosis(tmp_path, BOT, tmp_path, "--json", status=1)
    assert report["summary"]["hits"] == 2
    assert report["summary"]["read_errors"] == 1
    report = diagnosis(tmp_path, BOT, "--json", tmp_path / PRIVATE, status=1)
    assert report["summary"]["scanned_files"] == 0
