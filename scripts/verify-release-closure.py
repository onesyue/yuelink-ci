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
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import runpy
import sys
import urllib.request
from http.client import HTTPException
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))

CHUNK = 1 << 20
MAX_SUMS_BYTES = _LIMITS["MAX_SUMS_BYTES"]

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


def _open(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    return urllib.request.urlopen(req, timeout=_LIMITS["RELEASE_CLOSURE_FETCH_TIMEOUT_SECONDS"])


def _read_url(url: str) -> bytes:
    with _open(url) as resp:
        body = resp.read(MAX_SUMS_BYTES + 1)
        if len(body) > MAX_SUMS_BYTES:
            raise ValueError("SHA256SUMS exceeds 64 KiB")
        return body


def _sha256_of_url(url: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with _open(url) as resp:
        while True:
            block = resp.read(CHUNK)
            if not block:
                break
            digest.update(block)
            total += len(block)
    return digest.hexdigest(), total


def _closure_base(manifest: dict) -> str:
    """Require the complete platform map even for direct and offline callers."""
    version = manifest.get("version")
    manifest_verifier._stable_version(version)
    platforms = manifest.get("platforms")
    expected = manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS
    if not isinstance(platforms, dict) or platforms.keys() != expected.keys():
        raise ValueError("清单的平台集合不完整或有多余项")
    base = f"https://{manifest_verifier.ASSET_HOST}/v{version}/"
    for name, suffix in expected.items():
        asset = platforms[name]
        if (not isinstance(asset, dict)
                or asset.get("url") != f"{base}YueLink-{version}-{suffix}"
                or not isinstance(asset.get("sha256"), str)
                or not re.fullmatch("[0-9a-f]{64}", asset["sha256"])):
            raise ValueError("平台产物路径或摘要无效")
    return base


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
    for line in body.decode("utf-8").splitlines():
        if not line.strip():
            continue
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
    return (type(size) is int and size > 0 and want == got
            and want != hashlib.sha256(b"").hexdigest())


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
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 99
    try:
        with Path(sys.argv[1]).open("rb") as stream:
            limit = _LIMITS["MAX_UPDATE_MANIFEST_BYTES"]
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("清单超过大小限制")
        manifest = manifest_verifier.verify(raw)
        return verify_release(manifest)
    except (OSError, HTTPException, ValueError, RecursionError):
        # Transport and parsing errors can include untrusted URLs or field names.
        print("FAIL: 无法验证签名清单或完整下载并核对发布产物", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
