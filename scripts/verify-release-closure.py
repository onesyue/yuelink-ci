#!/usr/bin/env python3
"""逐件重算已签名清单里每个产物的 SHA-256，并核对 SHA256SUMS 的哈希锚。

## 为什么要有这个文件

v1.3.45 / v1.3.46 都做过这一轮核验，但**是手工做的**：命令散在会话里，结论进了文档，
过程没有留下可以再跑一次的东西。于是每发一版都要有人凭记忆重做，而「这一版没人做」
和「这一版做了且全过」在文档里长得一模一样。

## 判据

1. 直接调用 `verify-update-manifest.py` 的共享验签入口，再进行任何网络请求。
2. `sha256SumsSha256` 是清单对 `SHA256SUMS` 的哈希锚：先核对它，再核对每件产物。
   跳过这一步而只核产物，等于信任一份没有来源的清单。
3. 逐件**流式**下载重算，不落全量到内存。任一件不匹配即整体失败，不做"多数通过"。

用法：
    python3 scripts/verify-release-closure.py <manifest.json>
    python3 scripts/verify-release-closure.py --candidate-sums <unsigned.json> <SHA256SUMS>
    python3 scripts/verify-release-closure.py --verify-provenance <unsigned.json> <SHA256SUMS> <tag> <builder_commit>

第二种用法只检查签名前的本地文件，不下载产物，也不提供签名证明。
第三种用法在签名前流式拉取全部 9 件平台安装包，核对 SHA-256 并以 `gh attestation verify` 校验 SLSA 构建溯源。
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import runpy
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))

CHUNK = 1 << 20
MAX_SUMS_BYTES = _LIMITS["MAX_SUMS_BYTES"]
MAX_PAYLOAD_BYTES = _LIMITS["DESKTOP_PACKAGE_MAX_BYTES"]
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
BUILDER_REPOSITORY = "onesyue/yuelink-ci"
BUILD_MATRIX_SIGNER_WORKFLOW = f"{BUILDER_REPOSITORY}/.github/workflows/build-matrix.yml"

_spec = importlib.util.spec_from_file_location(
    "verify_update_manifest", Path(__file__).with_name("verify-update-manifest.py")
)
assert _spec and _spec.loader
manifest_verifier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(manifest_verifier)


# 🚨 必须显式带 UA：分发域名在 Cloudflare 后面，`Python-urllib/*` 会被 bot 拦截，
# 对**存在的**文件也回 403。不带 UA 时「产物真的不见了」和「取数的人被挡了」长得
# 一模一样，而后者会让这道核验永远红、进而被当成噪声关掉。
_UA = "yuelink-ci-release-closure-verifier/1"


def _require_same_asset_origin(request_url: str, final_url: str) -> None:
    requested = urllib.parse.urlsplit(request_url)
    if requested.hostname != manifest_verifier.ASSET_HOST:
        return
    final = urllib.parse.urlsplit(final_url)
    if (
        final.scheme != "https"
        or final.hostname != manifest_verifier.ASSET_HOST
        or final.username
        or final.password
        or final.port is not None
        or final.query
        or final.fragment
    ):
        raise ValueError("unexpected redirect target outside reviewed asset host")


def _open(url: str, *, timeout: float | None = None):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    effective_timeout = (
        _LIMITS["RELEASE_CLOSURE_FETCH_TIMEOUT_SECONDS"]
        if timeout is None
        else timeout
    )
    resp = urllib.request.urlopen(req, timeout=effective_timeout)
    geturl = getattr(resp, "geturl", None)
    if callable(geturl):
        final_url = geturl()
        if isinstance(final_url, str):
            try:
                _require_same_asset_origin(url, final_url)
            except ValueError:
                resp.close()
                raise
    return resp


def _read_url(url: str) -> bytes:
    with _open(url) as resp:
        body = resp.read(MAX_SUMS_BYTES + 1)
        if len(body) > MAX_SUMS_BYTES:
            raise ValueError("SHA256SUMS exceeds 64 KiB")
        return body


def _sha256_of_stream(stream, *, max_bytes: int = MAX_PAYLOAD_BYTES) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    while block := stream.read(CHUNK):
        total += len(block)
        if total > max_bytes:
            raise ValueError("release payload exceeds size limit")
        digest.update(block)
    return digest.hexdigest(), total


def _sha256_of_url(url: str) -> tuple[str, int]:
    with _open(url) as resp:
        return _sha256_of_stream(resp)


def _closure_base(manifest: dict) -> str:
    """Require the complete platform map even for direct and offline callers."""
    if not isinstance(manifest, dict):
        raise ValueError("清单必须是对象")
    version = manifest.get("version")
    manifest_verifier._stable_version(version)
    manifest_verifier._validate_platforms(manifest)
    return f"https://{manifest_verifier.ASSET_HOST}/v{version}/"


def _parse_sums(body: bytes, manifest: dict) -> dict[str, str]:
    _closure_base(manifest)
    version = manifest["version"]
    prefix = f"YueLink-{version}-"
    expected = {
        prefix + suffix
        for suffix in manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS.values()
    }
    expected.update(
        f"{prefix}{platform}-{suffix}"
        for platform in ("android", "ios", "linux", "macos", "windows")
        for suffix in ("INSTALL-NOTICE.txt", "RELEASE.json")
    )
    entries: dict[str, str] = {}
    # splitlines() also accepts separators that sha256sum does not recognize.
    records = body.decode("ascii").replace("\r\n", "\n").removesuffix("\n")
    for line in records.split("\n"):
        match = re.fullmatch(r"([0-9a-f]{64}) [ *]([A-Za-z0-9._-]+)", line)
        if match is None:
            raise ValueError("malformed SHA256SUMS entry")
        digest, filename = match.groups()
        if filename in entries:
            raise ValueError("duplicate SHA256SUMS filename")
        entries[filename] = digest
    if set(entries) != expected:
        raise ValueError("SHA256SUMS must contain exactly the 19 release payloads")
    for name, spec in manifest["platforms"].items():
        filename = spec["url"].rsplit("/", 1)[1]
        if entries.get(filename) != spec["sha256"]:
            raise ValueError(f"{name}: SHA256SUMS filename/hash binding mismatch")
    return entries


def _anchored_entries(manifest: dict, body: bytes) -> dict[str, str]:
    if len(body) > MAX_SUMS_BYTES or hashlib.sha256(body).hexdigest() != manifest.get("sha256SumsSha256"):
        raise ValueError("SHA256SUMS 哈希锚不符或文件过大")
    return _parse_sums(body, manifest)


def _payload_matches(want: str, got: object, size: object) -> bool:
    return type(size) is int and size > 0 and want == got and want != EMPTY_SHA256


def check_candidate_sums(candidate: Path, sums: Path) -> None:
    """Check locally available evidence before the immutable candidate upload."""
    manifest = manifest_verifier.decode_manifest(manifest_verifier.read_manifest_bytes(candidate))
    if "sig" in manifest or sums.name != f"YueLink-{manifest.get('version')}-SHA256SUMS":
        raise ValueError("expected unsigned candidate and matching checksum filename")
    with sums.open("rb") as stream:
        entries = _anchored_entries(manifest, stream.read(MAX_SUMS_BYTES + 1))
    for name, want in entries.items():
        # The workflow strips whitespace to assemble both the candidate and
        # SHA256SUMS. Compare the original sidecar bytes independently.
        digest = want.encode("ascii")
        with (sums.parent / (name + ".sha256")).open("rb") as stream:
            raw = stream.read(len(digest) + 3)
        if want == EMPTY_SHA256 or raw not in (digest, digest + b"\n", digest + b"\r\n"):
            raise ValueError("invalid candidate checksum sidecar")
        # Installers are already remote. The ten metadata files are local.
        if name.endswith(("-INSTALL-NOTICE.txt", "-RELEASE.json")):
            with (sums.parent / name).open("rb") as stream:
                if not _payload_matches(want, *_sha256_of_stream(stream)):
                    raise ValueError("candidate metadata checksum mismatch")


def _stream_url_to_path(url: str, destination: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with _open(url) as resp, destination.open("wb") as out:
        while block := resp.read(CHUNK):
            total += len(block)
            if total > MAX_PAYLOAD_BYTES:
                raise ValueError("release payload exceeds size limit")
            out.write(block)
            digest.update(block)
    return digest.hexdigest(), total


def _verify_artifact_attestation(artifact: Path, *, tag: str, builder_commit: str) -> None:
    retry_helper = Path(__file__).resolve().with_name("gh-read-retry.py")
    subprocess.run(
        [
            sys.executable,
            str(retry_helper),
            "gh",
            "attestation",
            "verify",
            str(artifact),
            "--repo",
            BUILDER_REPOSITORY,
            "--cert-oidc-issuer",
            _LIMITS["ACTIONS_OIDC_ISSUER"],
            "--predicate-type",
            _LIMITS["SLSA_PROVENANCE_PREDICATE"],
            "--signer-workflow",
            BUILD_MATRIX_SIGNER_WORKFLOW,
            "--source-ref",
            f"refs/tags/{tag}",
            "--source-digest",
            builder_commit,
            "--signer-digest",
            builder_commit,
            "--deny-self-hosted-runners",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def verify_candidate_provenance(
    candidate: Path, sums: Path, tag: str, builder_commit: str
) -> None:
    """Verify SHA-256 and SLSA build provenance for all 9 platform release artifacts."""
    if not re.fullmatch(_LIMITS["STABLE_TAG_PATTERN"], tag) or not re.fullmatch(
        r"[0-9a-f]{40}", builder_commit
    ):
        raise ValueError("invalid release tag or builder commit")
    check_candidate_sums(candidate, sums)
    manifest = manifest_verifier.decode_manifest(
        manifest_verifier.read_manifest_bytes(candidate)
    )
    if tag != f"v{manifest.get('version')}":
        raise ValueError("release tag does not match candidate version")
    platforms = manifest["platforms"]
    expected_count = len(manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS)
    verified = 0
    with tempfile.TemporaryDirectory(prefix="yuelink-provenance-") as tmpdir:
        scratch = Path(tmpdir)
        for platform_key, spec in sorted(platforms.items()):
            url = spec["url"]
            want = spec["sha256"]
            filename = url.rsplit("/", 1)[1]
            artifact = scratch / filename
            try:
                got, size = _stream_url_to_path(url, artifact)
                if not _payload_matches(want, got, size):
                    raise ValueError(f"{platform_key}: artifact checksum mismatch")
                _verify_artifact_attestation(
                    artifact, tag=tag, builder_commit=builder_commit
                )
                verified += 1
            finally:
                artifact.unlink(missing_ok=True)
    if verified != expected_count:
        raise ValueError("incomplete platform provenance verification")


def offline_closure(manifest: dict) -> str:
    """Compare synthetic observations only. No signature or transport operations."""
    try:
        _closure_base(manifest)
    except ValueError:
        return "invalid_platforms"
    sums = manifest.get("sha256Sums")
    if not isinstance(sums, str) or not manifest.get("sha256SumsSha256"):
        return "missing_sums_or_anchor"
    try:
        entries = _anchored_entries(manifest, sums.encode("utf-8"))
    except ValueError:
        return "invalid_anchored_sums"
    observed = manifest.get("artifacts")
    if not isinstance(observed, dict) or entries.keys() - observed.keys():
        return "missing_artifact"
    if observed.keys() - entries.keys():
        return "unexpected_artifact"
    for filename, want in entries.items():
        item = observed[filename]
        if not isinstance(item, dict) or not _payload_matches(want, item.get("sha256"), item.get("size")):
            return "invalid_artifact"
    return "closure_complete"


def verify_release(manifest: dict) -> int:
    """Check payloads after the caller has authenticated the manifest."""
    failures: list[str] = []
    grand_total = 0

    anchor = manifest.get("sha256SumsSha256")
    if not isinstance(anchor, str) or not re.fullmatch("[0-9a-f]{64}", anchor):
        print("FAIL: 清单缺少有效的 sha256SumsSha256，无法锚定 SHA256SUMS")
        return 1
    try:
        base = _closure_base(manifest)
    except ValueError:
        print("FAIL: 清单版本或平台产物无效")
        return 1
    version = manifest["version"]
    # 🚨 文件名是 `YueLink-<版本>-SHA256SUMS`，不是裸 `SHA256SUMS`。猜错时 R2 返回的是
    # 一个 404 的 HTML 页（Python 默认 UA 还会先撞上 CDN 的 bot 拦截拿到 403）——那份
    # HTML 照样能算出一个 sha256，所以只有**核对哈希锚**才能把「取错了文件」和
    # 「取对了但内容不符」区分开。
    sums_url = f"{base}YueLink-{version}-SHA256SUMS"
    sums_body = _read_url(sums_url)
    # Hash membership alone misses exchanged filenames. Check the complete
    # filename -> digest relation before downloading any payload bytes.
    entries = _anchored_entries(manifest, sums_body)
    print(f"OK   SHA256SUMS  {len(sums_body)} bytes  {anchor}")

    # 逐件重算的对象是 **SHA256SUMS 的每一条**，不是只有 platforms 里那 9 个 URL。
    # 闭包还包含每个平台的 INSTALL-NOTICE.txt 与 RELEASE.json —— 只验安装包会漏掉
    # 一半条目，而「验了 9 件」和「验了 19 件」在结论里长得一样。
    for filename, want in entries.items():
        got, size = _sha256_of_url(base + filename)
        grand_total += size
        ok = _payload_matches(want, got, size)
        if not ok:
            failures.append(f"{filename} 为空或摘要不匹配")
        print(f"{'OK ' if ok else 'BAD'}  {filename:<48} {size:>12,} bytes  {got}")

    print(f"\nv{version} · {len(entries)} 件 · 合计 {grand_total:,} 字节")
    if failures:
        print(f"\n失败 {len(failures)} 条：")
        for line in failures:
            print("  ·", line)
        return 1
    print("全部匹配")
    return 0


def main() -> int:
    if len(sys.argv) == 6 and sys.argv[1] == "--verify-provenance":
        try:
            verify_candidate_provenance(
                Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5]
            )
        except (OSError, HTTPException, ValueError, subprocess.SubprocessError):
            print(
                "FAIL: release artifact SLSA provenance verification failed",
                file=sys.stderr,
            )
            return 1
        print("OK   verified SLSA build provenance for all 9 platform artifacts")
        return 0
    if len(sys.argv) == 4 and sys.argv[1] == "--candidate-sums":
        try:
            check_candidate_sums(Path(sys.argv[2]), Path(sys.argv[3]))
        except (OSError, ValueError):
            print("FAIL: unsigned candidate checksum verification failed", file=sys.stderr)
            return 1
        print("OK   unsigned candidate checksums and local metadata")
        return 0
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 99
    try:
        raw = manifest_verifier.read_manifest_bytes(Path(sys.argv[1]))
        manifest = manifest_verifier.verify(raw, valid_at=datetime.now(timezone.utc))
        return verify_release(manifest)
    except (OSError, HTTPException, ValueError, RecursionError):
        # Transport and parsing errors can include untrusted URLs or field names.
        print("FAIL: 无法验证签名清单或完整下载并核对发布产物", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
