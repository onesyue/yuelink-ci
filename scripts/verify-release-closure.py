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
    python3 scripts/verify-release-closure.py [--json] <manifest.json>
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import runpy
import sys
import urllib.request
from collections import Counter
from email.message import Message
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin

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


class _SumsError(ValueError):
    """只携带可安全显示的校验结论和预期文件名。"""

    def __init__(self, message: str, *, status: str = "invalid", missing=()):
        super().__init__(message)
        self.status = status
        self.missing = missing


class _Summary:
    def __init__(self):
        self.checks: list[dict] = []
        self.missing_artifacts: list[str] = []

    def add(self, name: str, status: str = "passed", **details) -> None:
        self.checks.append(
            dict(name=name, status=status, ok=status == "passed", **details)
        )
        if status == "missing":
            self.missing_artifacts.append(name)

    def emit(self, code: int) -> int:
        print(
            json.dumps(
                {
                    "ok": code == 0,
                    "checks": self.checks,
                    "missing_artifacts": self.missing_artifacts,
                    "status_counts": Counter(item["status"] for item in self.checks),
                },
                ensure_ascii=False,
            )
        )
        return code


def _fetch_failure(
    name: str, exc: OSError | HTTPException | ValueError, summary: _Summary | None
) -> None:
    # 不转发异常文本、响应正文或 URL，它们可能带凭据。
    details = {}
    if isinstance(exc, HTTPError):
        exc.close()
    if (
        isinstance(exc, HTTPError)
        and isinstance(exc.code, int)
        and 100 <= exc.code <= 599
    ):
        status = "missing" if exc.code in (404, 410) else "http_error"
        message = f"HTTP {exc.code}"
        details["http_status"] = exc.code
    elif isinstance(exc, TimeoutError) or (
        isinstance(exc, URLError)
        and (isinstance(exc.reason, TimeoutError) or exc.reason == "timed out")
    ):
        status, message = "timeout", "下载超时"
    else:
        status, message = "network_error", "网络请求失败"
    if summary is None:
        print(f"FAIL: {name} 下载失败（{message}）", file=sys.stderr)
    else:
        summary.add(name, status, **details)


def _open(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    response = urllib.request.urlopen(
        req, timeout=_LIMITS["RELEASE_CLOSURE_FETCH_TIMEOUT_SECONDS"]
    )
    if getattr(response, "status", 200) != 200:
        # urllib 会接受 206 等响应，不能将局部内容当作完整文件。
        raise HTTPError(
            url,
            response.status,
            "下载未返回完整文件",
            Message(),
            response,
        )
    return response


def _read_url(url: str) -> bytes:
    with _open(url) as resp:
        body = resp.read(MAX_SUMS_BYTES + 1)
        if len(body) > MAX_SUMS_BYTES:
            raise _SumsError("SHA256SUMS exceeds 64 KiB")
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


def _parse_sums(body: bytes, manifest: dict) -> dict[str, str]:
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
    try:
        lines = body.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise _SumsError("SHA256SUMS 不是有效的 UTF-8 文件") from exc
    for line in lines:
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) [ *]([A-Za-z0-9._-]+)", line)
        if match is None:
            raise _SumsError("malformed SHA256SUMS entry")
        digest, filename = match.groups()
        if filename in entries:
            raise _SumsError("SHA256SUMS 文件名重复")
        entries[filename] = digest
    if set(entries) != expected:
        raise _SumsError(
            "SHA256SUMS must contain exactly the 19 release payloads",
            missing=sorted(expected - entries.keys()),
        )
    for name, spec in manifest["platforms"].items():
        filename = spec["url"].rsplit("/", 1)[1]
        if entries.get(filename) != spec["sha256"]:
            raise _SumsError(
                f"{name}: SHA256SUMS filename/hash binding mismatch", status="mismatch"
            )
    return entries


def _check_manifest(manifest: dict) -> None:
    """保护直接调用者，在取数前校验闭环依赖的字段。验签仍由共享入口负责。"""
    if not isinstance(manifest, dict):
        raise TypeError("发布清单必须是对象")
    version = manifest.get("version")
    manifest_verifier._stable_version(version)
    targets = manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS
    platforms = manifest.get("platforms")
    if not isinstance(platforms, dict) or platforms.keys() != targets.keys():
        raise ValueError("发布清单平台不完整")
    base = f"https://{manifest_verifier.ASSET_HOST}/v{version}/YueLink-{version}-"
    for platform, suffix in targets.items():
        spec = platforms[platform]
        if not isinstance(spec, dict) or spec.get("url") != base + suffix:
            raise ValueError("产物地址与版本或平台不符")
        digest = spec.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("产物摘要无效")
    anchor = manifest.get("sha256SumsSha256")
    if not isinstance(anchor, str) or not re.fullmatch("[0-9a-f]{64}", anchor):
        raise ValueError("SHA256SUMS 哈希锚无效")


def verify_release(manifest: dict, *, summary: _Summary | None = None) -> int:
    """Check payloads after the caller has authenticated the manifest."""
    if isinstance(manifest, dict) and not manifest.get("sha256SumsSha256"):
        if summary is None:
            print("FAIL: 清单没有 sha256SumsSha256，无法锚定 SHA256SUMS")
        else:
            summary.add("manifest", "invalid")
        return 1
    _check_manifest(manifest)
    if summary is not None:
        summary.add("manifest")
    version = manifest["version"]
    platforms = manifest["platforms"]

    failures: list[str] = []
    grand_total = 0

    anchor = manifest["sha256SumsSha256"]
    # 🚨 文件名是 `YueLink-<版本>-SHA256SUMS`，不是裸 `SHA256SUMS`。猜错时 R2 返回的是
    # 一个 404 的 HTML 页（Python 默认 UA 还会先撞上 CDN 的 bot 拦截拿到 403）——那份
    # HTML 照样能算出一个 sha256，所以只有**核对哈希锚**才能把「取错了文件」和
    # 「取对了但内容不符」区分开。
    any_url = next(iter(platforms.values()))["url"]
    sums_name = f"YueLink-{version}-SHA256SUMS"
    try:
        sums_body = _read_url(urljoin(any_url, sums_name))
        got = hashlib.sha256(sums_body).hexdigest()
        if got != anchor:
            raise _SumsError(
                f"SHA256SUMS 哈希锚不符: 期望 {anchor} 实得 {got}", status="mismatch"
            )
        # 下载前校验文件名和摘要的绑定，防止两份产物互换。
        entries = _parse_sums(sums_body, manifest)
    except _SumsError as exc:
        if summary is None:
            raise
        summary.add(sums_name, exc.status)
        for filename in exc.missing:
            summary.add(filename, "missing", source="SHA256SUMS")
        return 1
    except (OSError, HTTPException, ValueError) as exc:
        _fetch_failure(sums_name, exc, summary)
        return 1
    if summary is None:
        print(f"OK   SHA256SUMS  {len(sums_body)} bytes  {got}")
    else:
        summary.add(sums_name)

    # 逐件重算的对象是 **SHA256SUMS 的每一条**，不是只有 platforms 里那 9 个 URL。
    # 闭包还包含每个平台的 INSTALL-NOTICE.txt 与 RELEASE.json —— 只验安装包会漏掉
    # 一半条目，而「验了 9 件」和「验了 19 件」在结论里长得一样。
    base = any_url.rsplit("/", 1)[0] + "/"
    for filename, want in entries.items():
        try:
            got, size = _sha256_of_url(base + filename)
        except (OSError, HTTPException, ValueError) as exc:
            _fetch_failure(filename, exc, summary)
            if summary is None:
                return 1
            continue
        grand_total += size
        ok = got == want
        if summary is not None:
            summary.add(filename, "passed" if ok else "mismatch", bytes=size)
            continue
        if not ok:
            failures.append(f"{filename}: 期望 {want} 实得 {got}")
        print(f"{'OK ' if ok else 'BAD'}  {filename:<48} {size:>12,} bytes  {got}")

    if summary is not None:
        return int(any(not item["ok"] for item in summary.checks))
    print(f"\nv{version} · {len(entries)} 件 · 合计 {grand_total:,} 字节")
    if failures:
        print(f"\n失败 {len(failures)} 条：")
        for line in failures:
            print("  ·", line)
        return 1
    print("全部匹配")
    return 0


def main() -> int:
    args = sys.argv[1:]
    summary = _Summary() if "--json" in args else None
    if summary is not None:
        args.remove("--json")
    if len(args) != 1 or "--json" in args:
        if summary is not None:
            summary.add("arguments", "usage")
            return summary.emit(99)
        print(__doc__, file=sys.stderr)
        return 99
    try:
        manifest = manifest_verifier.verify(Path(args[0]).read_bytes())
        code = verify_release(manifest, summary=summary)
    except _SumsError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, RecursionError, OverflowError):
        if summary is None:
            print("FAIL: 发布清单读取或验证失败", file=sys.stderr)
        else:
            summary.add("manifest", "invalid")
        code = 1
    return summary.emit(code) if summary is not None else code


if __name__ == "__main__":
    raise SystemExit(main())
