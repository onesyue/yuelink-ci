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
import json
import re
import runpy
import sys
import urllib.request
from http.client import HTTPException, HTTPMessage
from pathlib import Path
from urllib.error import HTTPError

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


def _check_response(response) -> None:
    # urllib 也会放行 204 和 206，不能把空响应或部分响应当作完整产物。
    status = getattr(response, "status", 200)
    if status != 200:
        raise HTTPError("", status, "未返回完整文件", HTTPMessage(), None)


def _read_url(url: str) -> bytes:
    with _open(url) as resp:
        _check_response(resp)
        body = resp.read(MAX_SUMS_BYTES + 1)
        if len(body) > MAX_SUMS_BYTES:
            raise ValueError("SHA256SUMS exceeds 64 KiB")
        return body


def _sha256_of_url(url: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with _open(url) as resp:
        _check_response(resp)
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
    for line in body.decode("utf-8").splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) [ *]([A-Za-z0-9._-]+)", line)
        if match is None:
            raise ValueError("malformed SHA256SUMS entry")
        digest, filename = match.groups()
        if filename in entries:
            raise ValueError(f"duplicate SHA256SUMS filename: {filename}")
        entries[filename] = digest
    if set(entries) != expected:
        raise ValueError("SHA256SUMS must contain exactly the 19 release payloads")
    for name, spec in manifest["platforms"].items():
        filename = spec["url"].rsplit("/", 1)[1]
        if entries.get(filename) != spec["sha256"]:
            raise ValueError(f"{name}: SHA256SUMS filename/hash binding mismatch")
    return entries


def _release_base(manifest: dict) -> str:
    """取数前检查闭包依赖的字段，避免从缺失或畸形的平台条目推导下载地址。"""
    version = manifest.get("version")
    platforms = manifest.get("platforms")
    if (
        not isinstance(version, str)
        or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
        or not isinstance(platforms, dict)
        or platforms.keys() != manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS.keys()
    ):
        raise ValueError("发布清单的版本或平台列表无效")
    base = f"https://{manifest_verifier.ASSET_HOST}/v{version}/"
    for platform, suffix in manifest_verifier.EXPECTED_PLATFORM_ARTIFACTS.items():
        spec = platforms[platform]
        if (
            not isinstance(spec, dict)
            or spec.get("url") != f"{base}YueLink-{version}-{suffix}"
            or not isinstance(spec.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", spec["sha256"])
        ):
            raise ValueError("发布清单中的产物信息无效")
    return base


def verify_release(manifest: dict, *, diagnostic: dict | None = None) -> int:
    """Check payloads after the caller has authenticated the manifest."""
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError("发布清单格式错误")
    failures: list[str] = []
    grand_total = 0

    anchor = manifest.get("sha256SumsSha256")
    if not anchor:
        if diagnostic is None:
            print("FAIL: 清单没有 sha256SumsSha256，无法锚定 SHA256SUMS")
        else:
            diagnostic["error"] = "清单缺少校验和哈希锚"
        return 1
    if not isinstance(anchor, str) or not re.fullmatch(r"[0-9a-f]{64}", anchor):
        raise ValueError("清单的校验和哈希锚无效")
    base = _release_base(manifest)
    version = manifest["version"]
    if diagnostic is not None:
        diagnostic["stage"] = "校验和"
    # 🚨 文件名是 `YueLink-<版本>-SHA256SUMS`，不是裸 `SHA256SUMS`。猜错时 R2 返回的是
    # 一个 404 的 HTML 页（Python 默认 UA 还会先撞上 CDN 的 bot 拦截拿到 403）——那份
    # HTML 照样能算出一个 sha256，所以只有**核对哈希锚**才能把「取错了文件」和
    # 「取对了但内容不符」区分开。
    sums_url = f"{base}YueLink-{version}-SHA256SUMS"
    sums_body = _read_url(sums_url)
    got = hashlib.sha256(sums_body).hexdigest()
    if got != anchor:
        raise ValueError(f"SHA256SUMS 哈希锚不符: 期望 {anchor} 实得 {got}")
    # Hash membership alone misses exchanged filenames. Check the complete
    # filename -> digest relation before downloading any payload bytes.
    entries = _parse_sums(sums_body, manifest)
    if diagnostic is None:
        print(f"OK   SHA256SUMS  {len(sums_body)} bytes  {got}")
    else:
        diagnostic.update(stage="产物", checked=0, failed=0, bytes=0)

    # 逐件重算的对象是 **SHA256SUMS 的每一条**，不是只有 platforms 里那 9 个 URL。
    # 闭包还包含每个平台的 INSTALL-NOTICE.txt 与 RELEASE.json —— 只验安装包会漏掉
    # 一半条目，而「验了 9 件」和「验了 19 件」在结论里长得一样。
    for filename, want in entries.items():
        got, size = _sha256_of_url(base + filename)
        grand_total += size
        ok = size > 0 and got == want
        if not size:
            failures.append(f"{filename}: 文件为空")
        elif not ok:
            failures.append(f"{filename}: 期望 {want} 实得 {got}")
        if diagnostic is None:
            print(f"{'OK ' if ok else 'BAD'}  {filename:<48} {size:>12,} bytes  {got}")
        else:
            diagnostic["checked"] += 1
            diagnostic.update(failed=len(failures), bytes=grand_total)

    if diagnostic is not None:
        if failures:
            diagnostic["error"] = "产物为空或哈希不匹配"
        return int(bool(failures))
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
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
    if len(args) != 1 or "--json" in args:
        if as_json:
            print(json.dumps({"ok": False, "error": "请指定一个清单文件"}, ensure_ascii=False))
        else:
            print(__doc__, file=sys.stderr)
        return 99
    report: dict = {"stage": "清单"}
    code = 1
    try:
        limit = _LIMITS["MAX_UPDATE_MANIFEST_BYTES"]
        with Path(args[0]).open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("发布清单超过大小限制")
        manifest = manifest_verifier.verify(raw)
        if not as_json:
            report["stage"] = "发布文件"
        code = verify_release(manifest, diagnostic=report if as_json else None)
    except HTTPError as exc:
        exc.close()
        report["error"] = "文件不存在" if exc.code == 404 else "下载失败"
        if type(exc.code) is int and 100 <= exc.code <= 599:
            report["http_status"] = exc.code
            report["error"] += f"（HTTP {exc.code}）"
    except (OSError, HTTPException):
        report["error"] = "文件读取或下载失败"
    except (ValueError, RecursionError, TypeError, KeyError):
        # 未验签的键名、文件路径和网络异常都可能含有凭据。
        report["error"] = f"{report['stage']}校验失败"
    if as_json:
        print(json.dumps(dict(report, ok=code == 0), ensure_ascii=False, sort_keys=True))
    elif "error" in report:
        print(f"FAIL: {report['error']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
