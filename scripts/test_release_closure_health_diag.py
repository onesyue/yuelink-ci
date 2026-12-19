"""发布闭包、页面健康与桌面包的离线诊断回归测试。"""

import hashlib
import importlib.util
import io
import json
import sys
from http.client import HTTPMessage, IncompleteRead
from pathlib import Path
from unittest.mock import MagicMock
from urllib.error import HTTPError, URLError

import pytest

SCRIPTS = Path(__file__).resolve().parent
FIXTURES = SCRIPTS.parent / "tests" / "fixtures"
SECRET = "private-test-credential"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


closure = load("verify-release-closure")
health = load("verify-release-page-health")
desktop = load("verify_linux_desktop")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("离线测试不得访问网络或启动应用")

    monkeypatch.setattr(closure.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(desktop.subprocess, "Popen", forbidden)


@pytest.fixture
def run_cli(monkeypatch, capsys):
    def invoke(module, *args, code=1):
        monkeypatch.setattr(sys, "argv", [module.__file__, *map(str, args)])
        assert module.main() == code
        out, err = capsys.readouterr()
        assert SECRET not in out + err
        if "--json" not in args:
            return out, err
        assert not err and len(out.splitlines()) == 1
        result = json.loads(out)
        assert result["ok"] is (code == 0)
        return result

    return invoke


@pytest.mark.parametrize("module,code", [(closure, 99), (health, 2), (desktop, 2)])
def test_json_usage(module, code, run_cli):
    run_cli(module, "--json", "--json", code=code)
    if module is not desktop:
        run_cli(module, "--json", code=code)
        out, err = run_cli(module, code=code)
        assert not out and err


@pytest.mark.parametrize("module", [closure, health])
@pytest.mark.parametrize("raw", [b"{", b"[]", b"\xff", b"[" * 1100 + b"]" * 1100])
def test_malformed_input_before_io(module, raw, run_cli, tmp_path):
    path = tmp_path / SECRET
    path.write_bytes(raw)
    run_cli(module, path, "--json")
    out, err = run_cli(module, path)
    assert not out and "Traceback" not in err and err


@pytest.mark.parametrize("module", [closure, health])
def test_missing_input_and_duplicate_secret_key(module, run_cli, tmp_path):
    path = tmp_path / SECRET
    run_cli(module, "--json", path)
    run_cli(module, path)
    path.write_text(f'{{"{SECRET}":1,"{SECRET}":2}}')
    run_cli(module, "--json", path)
    run_cli(module, path)


@pytest.mark.parametrize(
    "module,limit",
    [
        (closure, closure._LIMITS["MAX_UPDATE_MANIFEST_BYTES"]),
        (health, health.MAX_ENVELOPE_BYTES),
    ],
)
def test_oversized_input(module, limit, tmp_path, run_cli):
    path = tmp_path / "large"
    path.write_bytes(b" " * (limit + 1))
    run_cli(module, "--json", path)


@pytest.fixture
def release(monkeypatch):
    path = FIXTURES / "update-manifest-v1.json"
    manifest = json.loads(path.read_bytes())
    prefix = f"YueLink-{manifest['version']}-"
    files = {
        f"{prefix}{platform}-{suffix}": b"notice"
        for platform in ("android", "ios", "linux", "macos", "windows")
        for suffix in ("INSTALL-NOTICE.txt", "RELEASE.json")
    }
    for spec in manifest["platforms"].values():
        name = spec["url"].rsplit("/", 1)[1]
        files[name] = name.encode()
        spec["sha256"] = hashlib.sha256(files[name]).hexdigest()
    sums = "".join(
        f"{hashlib.sha256(body).hexdigest()}  {name}\n" for name, body in files.items()
    ).encode()
    files[prefix + "SHA256SUMS"] = sums
    manifest["sha256SumsSha256"] = hashlib.sha256(sums).hexdigest()
    monkeypatch.setattr(closure.manifest_verifier, "verify", lambda raw: manifest)

    def fetch(request, timeout):
        assert request.get_method() == "GET"
        return io.BytesIO(files[request.full_url.rsplit("/", 1)[1]])

    monkeypatch.setattr(closure.urllib.request, "urlopen", fetch)
    return path, manifest, files


def test_closure_matches_default_and_checks_every_file(release, run_cli):
    path, _, files = release
    result = run_cli(closure, "--json", path, code=0)
    assert result == run_cli(closure, path, "--json", code=0)
    assert result["checked"] == 19 and result["failed"] == 0
    out, err = run_cli(closure, path, code=0)
    assert out.startswith("OK   SHA256SUMS") and out.endswith("全部匹配\n") and not err
    files[next(iter(files))] = b"broken"
    result = run_cli(closure, "--json", path)
    assert result["checked"] == 19 and result["failed"] == 1


@pytest.mark.parametrize(
    "platforms", [None, [], {}, {"ios": None}, {"ios": {"url": 1}}]
)
def test_malformed_platforms_cannot_fetch(platforms, release, monkeypatch, run_cli):
    path, manifest, _ = release
    manifest["platforms"] = platforms
    monkeypatch.setattr(closure, "_open", lambda url: pytest.fail("清单无效时不能下载"))
    run_cli(closure, "--json", path)


@pytest.mark.parametrize("field", ["sha256SumsSha256", "version", "url", "sha256"])
def test_missing_manifest_field(field, release, monkeypatch, run_cli):
    path, manifest, _ = release
    target = manifest if field in manifest else manifest["platforms"]["ios"]
    del target[field]
    monkeypatch.setattr(closure, "_open", lambda url: pytest.fail("字段缺失时不能下载"))
    assert run_cli(closure, path, "--json")["stage"] == "清单"


def test_missing_sums_entry_stops_before_artifacts(release, run_cli):
    path, manifest, files = release
    name = next(key for key in files if key.endswith("SHA256SUMS"))
    files[name] = files[name].split(b"\n", 1)[1]
    manifest["sha256SumsSha256"] = hashlib.sha256(files[name]).hexdigest()
    assert run_cli(closure, "--json", path)["stage"] == "校验和"


def test_empty_artifact_fails_even_with_matching_digest(release, run_cli):
    path, manifest, files = release
    name = next(iter(files))
    sums = next(key for key in files if key.endswith("SHA256SUMS"))
    old = hashlib.sha256(files[name]).hexdigest().encode()
    files[name] = b""
    files[sums] = files[sums].replace(old, hashlib.sha256(b"").hexdigest().encode(), 1)
    manifest["sha256SumsSha256"] = hashlib.sha256(files[sums]).hexdigest()
    assert run_cli(closure, "--json", path)["failed"] == 1


@pytest.mark.parametrize("status", [204, 206])
def test_incomplete_http_response_closed(status, release, monkeypatch, run_cli):
    path, _, _ = release
    response = io.BytesIO(SECRET.encode())
    monkeypatch.setattr(response, "status", status, raising=False)
    monkeypatch.setattr(closure.urllib.request, "urlopen", lambda *a, **kw: response)
    result = run_cli(closure, path, "--json")
    assert result["http_status"] == status and response.closed


@pytest.mark.parametrize("status", [403, 404, 500])
@pytest.mark.parametrize("on_sums", [True, False])
def test_http_error_is_not_a_payload(status, on_sums, release, monkeypatch, run_cli):
    path, _, _ = release
    original = closure._open

    def fetch(url):
        if on_sums == url.endswith("SHA256SUMS"):
            raise HTTPError(
                f"{url}?token={SECRET}", status, SECRET, HTTPMessage(), io.BytesIO()
            )
        return original(url)

    monkeypatch.setattr(closure, "_open", fetch)
    result = run_cli(closure, "--json", path)
    assert result["http_status"] == status
    assert result["stage"] == ("校验和" if on_sums else "产物")
    _, err = run_cli(closure, path)
    assert str(status) in err


@pytest.mark.parametrize(
    "error", [URLError(SECRET), IncompleteRead(b"x"), TimeoutError(SECRET)]
)
def test_interrupted_download(error, release, monkeypatch, run_cli):
    path, _, _ = release

    def fail(url):
        raise error

    monkeypatch.setattr(closure, "_open", fail)
    run_cli(closure, path, "--json")


def test_health_missing_public_key(tmp_path, run_cli):
    path = FIXTURES / "yue-to-download-health.json"
    key = tmp_path / SECRET
    run_cli(health, "--json", path, key)
    run_cli(health, path, key)


def test_health_verified_fields_and_signed_http_status(monkeypatch, run_cli):
    path = FIXTURES / "yue-to-download-health.json"
    payload = json.loads(path.read_bytes())["payload"]

    def verified(envelope, *, public_key):
        assert envelope == path and public_key == health.DEFAULT_PUBLIC_KEY
        health._validate_policy(payload, now_unix=payload["checkedAtUnix"])
        return payload

    monkeypatch.setattr(health, "verify", verified)
    result = run_cli(health, path, "--json", code=0)
    assert result["http_status"] == 200 and result["bytes"] == payload["bytes"]
    assert "url" not in result and "signature" not in result
    out, err = run_cli(health, path, code=0)
    assert out.startswith("verified signed release-page health ") and not err
    payload["httpStatus"] = 503
    assert run_cli(health, "--json", path)["http_status"] == 503
    payload["httpStatus"] = SECRET
    run_cli(health, "--json", path)


def test_desktop_missing_appdir(monkeypatch, run_cli):
    monkeypatch.delenv("APPDIR", raising=False)
    run_cli(desktop, "--json")
    out, err = run_cli(desktop)
    assert not out and "APPDIR" in err


@pytest.fixture
def appdir(tmp_path, monkeypatch):
    appdir = tmp_path / SECRET
    monkeypatch.setenv("APPDIR", str(appdir))
    for name in (
        "AppRun",
        "usr/bin/yuelink",
        "usr/bin/lib/libapp.so",
        "usr/bin/lib/libflutter_linux_gtk.so",
    ):
        path = appdir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test")
        path.chmod(0o755)
    return appdir


def test_desktop_read_only_artifacts(appdir, tmp_path, run_cli):
    result = run_cli(desktop, "--json", code=0)
    assert result == run_cli(desktop, "--json", code=0)
    assert result["checked"] == 4
    (appdir / "AppRun").chmod(0o644)
    run_cli(desktop, "--json")
    (appdir / "AppRun").unlink()
    (appdir / "AppRun").symlink_to("usr/bin/yuelink")
    run_cli(desktop, "--json", code=0)
    path = appdir / "usr/bin/lib/libflutter_linux_gtk.so"
    external = tmp_path / "external"
    path.rename(external)
    run_cli(desktop, "--json")
    path.symlink_to(external)
    run_cli(desktop, "--json")


def test_missing_launcher_does_not_start_desktop(appdir, run_cli):
    (appdir / "AppRun").unlink()
    run_cli(desktop, "--json")
    out, err = run_cli(desktop)
    assert not out and "AppRun" in err


def test_default_desktop_still_measures_and_cleans_up(appdir, monkeypatch, run_cli):
    monkeypatch.setattr(desktop.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(desktop.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(Path, "read_text", lambda self: "\n\nlo: 0")
    launch = MagicMock()
    process = launch.return_value.__enter__.return_value
    process.poll.return_value = None
    measure = MagicMock()
    monkeypatch.setattr(desktop.subprocess, "Popen", launch)
    monkeypatch.setattr(desktop, "measure", measure)
    assert run_cli(desktop, code=0) == ("", "")
    measure.assert_called_once_with(process, appdir.resolve())
    process.kill.assert_called_once_with()
