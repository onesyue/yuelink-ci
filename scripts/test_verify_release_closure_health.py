"""发布闭环和发布页的离线命令行回归测试。"""

import hashlib
import importlib.util
import io
import json
import sys
import urllib.request
from collections import Counter
from email.message import Message
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest


def _load(name):
    path = Path(__file__).with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


closure = _load("verify-release-closure")
health = _load("verify-release-page-health")
FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
MANIFEST = FIXTURES / "update-manifest-v1.json"
HEALTH = FIXTURES / "yue-to-download-health.json"
MARKER = "sensitive-test-marker"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("不应发起网络请求")

    monkeypatch.setattr(urllib.request, "urlopen", unexpected)


def invoke(module, monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", [module.__file__, *map(str, args)])
    code = module.main()
    out, err = capsys.readouterr()
    assert MARKER not in out + err
    return code, out, err


def summary(module, monkeypatch, capsys, *args, expected=1):
    code, out, err = invoke(module, monkeypatch, capsys, *args, "--json")
    assert code == expected
    assert not err
    data = json.loads(out)
    assert data["ok"] is (code == 0)
    assert data["checks"]
    assert all(c["ok"] for c in data["checks"]) is data["ok"]
    assert data["status_counts"] == Counter(c["status"] for c in data["checks"])
    return data


def _digest(body):
    return hashlib.sha256(body).hexdigest()


@pytest.fixture
def release(monkeypatch):
    manifest = json.loads(MANIFEST.read_bytes())
    files = {}
    for spec in manifest["platforms"].values():
        name = spec["url"].rsplit("/", 1)[1]
        files[name] = name.encode()
        spec["sha256"] = _digest(files[name])
    for platform in ("android", "ios", "linux", "macos", "windows"):
        for suffix in ("INSTALL-NOTICE.txt", "RELEASE.json"):
            name = f"YueLink-{manifest['version']}-{platform}-{suffix}"
            files[name] = name.encode()

    sums = "".join(
        f"{_digest(body)}  {name}\n" for name, body in files.items()
    ).encode()
    manifest["sha256SumsSha256"] = _digest(sums)
    files[f"YueLink-{manifest['version']}-SHA256SUMS"] = sums
    monkeypatch.setattr(closure.manifest_verifier, "verify", lambda raw: manifest)
    return manifest, files


def _serve(monkeypatch, files):
    calls = []

    def fetch(request, *, timeout):
        assert timeout == closure._LIMITS["RELEASE_CLOSURE_FETCH_TIMEOUT_SECONDS"]
        assert request.get_header("User-agent") == closure._UA
        name = request.full_url.rsplit("/", 1)[1]
        calls.append(name)
        value = files[name]
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, io.BytesIO):
            return value
        return io.BytesIO(value)

    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    return calls


@pytest.mark.parametrize("module,code", [(closure, 99), (health, 2)])
def test_usage(module, code, monkeypatch, capsys):
    assert invoke(module, monkeypatch, capsys)[0] == code
    assert summary(module, monkeypatch, capsys, expected=code)["status_counts"] == {
        "usage": 1
    }
    assert invoke(module, monkeypatch, capsys, "--json", "--json", MANIFEST)[0] == code


def test_complete_release_and_legacy_text(release, monkeypatch, capsys):
    manifest, files = release
    calls = _serve(monkeypatch, files)
    code, out, err = invoke(closure, monkeypatch, capsys, MANIFEST)
    assert code == 0 and not err
    assert out.startswith("OK   SHA256SUMS  ") and out.endswith("全部匹配\n")
    assert f"v{manifest['version']} · 19 件" in out
    assert len(calls) == 20
    data = summary(closure, monkeypatch, capsys, MANIFEST, expected=0)
    assert data["status_counts"] == {"passed": 21}
    assert data["missing_artifacts"] == []
    assert [c["name"] for c in data["checks"][2:]] == calls[1:20]


@pytest.mark.parametrize(
    "version",
    [
        None,
        2,
        "",
        "1.0",
        "v1.0.0",
        "01.0.0",
        "1.0.0-rc1",
        "1.0.0+2",
        "１.0.0",
        "1.0.0\n",
        "../1.0.0",
    ],
)
def test_invalid_version_before_download(release, version, monkeypatch, capsys):
    manifest, _ = release
    old = manifest["version"]
    manifest["version"] = version
    for spec in manifest["platforms"].values():
        spec["url"] = spec["url"].replace(old, str(version))
    data = summary(closure, monkeypatch, capsys, MANIFEST)
    assert data["checks"][0]["name"] == "manifest"
    assert data["status_counts"] == {"invalid": 1}


def test_canonical_version_has_one_tag_prefix(release, monkeypatch, capsys):
    manifest, _ = release
    old = manifest["version"]
    manifest["version"] = "10.0.123"
    for spec in manifest["platforms"].values():
        spec["url"] = spec["url"].replace(old, manifest["version"])
    requests = []

    def missing(request, *, timeout):
        requests.append(request.full_url)
        raise _http_error(404)

    monkeypatch.setattr(urllib.request, "urlopen", missing)
    code, out, err = invoke(closure, monkeypatch, capsys, "--json", MANIFEST)
    assert code == 1 and not err
    assert len(requests) == 1
    assert requests[0].endswith("/v10.0.123/YueLink-10.0.123-SHA256SUMS")
    assert json.loads(out)["missing_artifacts"] == ["YueLink-10.0.123-SHA256SUMS"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("platforms", None),
        ("platforms", {}),
        ("platforms", {"ios": {}}),
        ("sha256SumsSha256", None),
        ("sha256SumsSha256", MARKER),
        ("url", f"https://user:{MARKER}@example.invalid/file"),
        ("sha256", []),
    ],
)
def test_partial_manifest_before_download(release, field, value, monkeypatch, capsys):
    manifest, _ = release
    target = manifest["platforms"]["ios"] if field in ("url", "sha256") else manifest
    target[field] = value
    assert summary(closure, monkeypatch, capsys, MANIFEST)["status_counts"] == {
        "invalid": 1
    }


@pytest.mark.parametrize("module", [closure, health])
@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        b"{",
        b"[]",
        b"[" * 1500 + b"]" * 1500,
        f'{{"{MARKER}":1,"{MARKER}":2}}'.encode(),
    ],
)
def test_corrupt_input_is_safe(module, raw, tmp_path, monkeypatch, capsys):
    path = tmp_path / MARKER
    path.write_bytes(raw)
    data = summary(module, monkeypatch, capsys, path)
    assert len(data["checks"]) == 1 and not data["missing_artifacts"]
    code, out, err = invoke(module, monkeypatch, capsys, path)
    assert code == 1 and not out and err


def test_only_trusted_sums_can_report_missing_files(release, monkeypatch, capsys):
    manifest, files = release
    sums = next(reversed(files))
    missing = next(iter(files))
    files[sums] = files[sums].split(b"\n", 1)[1]
    calls = _serve(monkeypatch, files)
    data = summary(closure, monkeypatch, capsys, MANIFEST)
    assert data["status_counts"]["mismatch"] == 1 and not data["missing_artifacts"]
    manifest["sha256SumsSha256"] = _digest(files[sums])
    data = summary(closure, monkeypatch, capsys, MANIFEST)
    assert data["missing_artifacts"] == [missing]
    assert data["status_counts"] == {"passed": 1, "invalid": 1, "missing": 1}
    assert calls == [sums, sums]


@pytest.mark.parametrize("body", [b"\xff", b"bad", b"x" * (closure.MAX_SUMS_BYTES + 1)])
def test_corrupt_sums_stop_before_payloads(release, body, monkeypatch, capsys):
    manifest, files = release
    sums = next(reversed(files))
    files[sums] = body
    manifest["sha256SumsSha256"] = _digest(body)
    calls = _serve(monkeypatch, files)
    data = summary(closure, monkeypatch, capsys, MANIFEST)
    assert data["checks"][-1] == {"name": sums, "status": "invalid", "ok": False}
    assert calls == [sums]


def _http_error(code):
    return HTTPError(
        f"https://example.invalid/?token={MARKER}", code, MARKER, Message(), None
    )


@pytest.mark.parametrize(
    "error,status",
    [
        (_http_error(403), "http_error"),
        (_http_error(503), "http_error"),
        (TimeoutError(MARKER), "timeout"),
        (URLError(TimeoutError(MARKER)), "timeout"),
        (URLError("timed out"), "timeout"),
        (URLError(MARKER), "network_error"),
        (IncompleteRead(b""), "network_error"),
    ],
)
def test_sums_fetch_failure_stops_downloads(
    release, error, status, monkeypatch, capsys
):
    _, files = release
    sums = next(reversed(files))
    files[sums] = error
    calls = _serve(monkeypatch, files)
    data = summary(closure, monkeypatch, capsys, MANIFEST)
    assert data["status_counts"] == {"passed": 1, status: 1}
    assert data["missing_artifacts"] == []
    assert invoke(closure, monkeypatch, capsys, MANIFEST)[0] == 1
    assert calls == [sums, sums]


def test_mixed_artifact_failures(release, monkeypatch, capsys):
    _, files = release
    a, b, c, d, e, f = list(files)[:6]
    files.update(
        {
            a: _http_error(404),
            b: _http_error(410),
            c: _http_error(403),
            d: URLError(TimeoutError(MARKER)),
            e: b"damaged",
            f: ValueError(MARKER),
        }
    )
    calls = _serve(monkeypatch, files)
    data = summary(closure, monkeypatch, capsys, MANIFEST)
    assert len(calls) == 20
    assert data["missing_artifacts"] == [a, b]
    assert data["status_counts"] == {
        "passed": 15,
        "missing": 2,
        "http_error": 1,
        "timeout": 1,
        "mismatch": 1,
        "network_error": 1,
    }
    assert data["checks"][2]["http_status"] == 404
    assert data["checks"][7] == {"name": f, "status": "network_error", "ok": False}
    assert invoke(closure, monkeypatch, capsys, MANIFEST)[0] == 1
    assert len(calls) == 22


@pytest.mark.parametrize("status", [206, 500, 200])
def test_partial_response_and_timeout_during_read(release, status, monkeypatch, capsys):
    _, files = release
    first = next(iter(files))
    sums = next(reversed(files))

    class Response(io.BytesIO):
        headers = Message()
        status: int

        def read(self, size: int | None = -1):
            if status == 200:
                raise TimeoutError(MARKER)
            return super().read(size)

    response = Response(files[first])
    response.status = status
    files[first] = response
    calls = _serve(monkeypatch, files)
    data = summary(closure, monkeypatch, capsys, MANIFEST)
    assert calls[:2] == [sums, first]
    assert response.closed
    assert data["checks"][2]["status"] == ("timeout" if status == 200 else "http_error")


@pytest.fixture
def health_at_probe_time(monkeypatch):
    payload = json.loads(HEALTH.read_bytes())["payload"]
    original = health.verify
    monkeypatch.setattr(
        health,
        "verify",
        lambda *a, **kw: original(*a, now_unix=payload["checkedAtUnix"], **kw),
    )
    return payload


def test_real_signed_health_and_legacy_text(health_at_probe_time, monkeypatch, capsys):
    payload = health_at_probe_time
    code, out, err = invoke(health, monkeypatch, capsys, HEALTH)
    assert code == 0 and not err
    assert out.startswith("verified signed release-page health ")
    data = summary(health, monkeypatch, capsys, HEALTH, expected=0)
    assert set(payload["checks"]) <= {c["name"] for c in data["checks"]}
    assert not data["missing_artifacts"]


@pytest.mark.parametrize(
    "http,error,status",
    [
        (503, MARKER, "http_error"),
        (0, "timeout", "timeout"),
        (200, "none", "invalid"),
    ],
)
def test_health_policy_and_individual_probes(
    health_at_probe_time, http, error, status, tmp_path, monkeypatch, capsys
):
    envelope = json.loads(HEALTH.read_bytes())
    payload = envelope["payload"]
    payload.update(httpStatus=http, errorCode=error)
    payload["checks"]["canonical"] = False
    envelope["payloadSha256"] = _digest(
        health._canonical_payload(json.dumps(envelope).encode())
    )
    # 仅此组合测试替换签名验证，实际验签另用仓库内的原始签名样本覆盖。
    monkeypatch.setattr(health, "_verify_signature", lambda *args: None)
    path = tmp_path / MARKER
    path.write_text(json.dumps(envelope))
    data = summary(health, monkeypatch, capsys, path, health.DEFAULT_PUBLIC_KEY)
    checks = {item["name"]: item for item in data["checks"]}
    assert checks["policy"]["status"] == status
    assert not checks["canonical"]["ok"]
    assert checks["yueLink"]["ok"]
    assert not data["missing_artifacts"]


def test_never_report_unverified_health_checks(tmp_path, monkeypatch, capsys):
    envelope = json.loads(HEALTH.read_bytes())
    envelope["payload"]["checks"]["canonical"] = False
    path = tmp_path / MARKER
    path.write_text(json.dumps(envelope))
    data = summary(health, monkeypatch, capsys, path)
    assert [c["name"] for c in data["checks"]] == ["envelope"]
