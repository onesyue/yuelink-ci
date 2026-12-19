#!/usr/bin/env python3
"""Fail if first-party builder paths regress to the retired Telegram bot.

t1218u: the official handle is @yuetoo_bot. This scan rejects that handle's
retired predecessor and the t.me URL that uses it. The group yue_to and the
channel yueto_news are different strings and stay allowed.

The guarded layer is this public builder. policy-ci checks out yuelink-ci,
not the private application tree. Historical fixtures, release proofs,
reviews and reports are outside the scan, so a frozen artifact cannot
satisfy the file floor or hide a hit in a path this gate claims to cover.
A missing root, an empty walk, an unreadable file, or a symlink fails closed.
"""

from __future__ import annotations

import ast
import json
import runpy
import sys
import unicodedata
import warnings
from dataclasses import dataclass
from pathlib import Path

_LIMITS = runpy.run_path(str(Path(__file__).resolve().with_name("constants.py")))

# Split so this file does not itself contain the retired handle.
RETIRED_HANDLE = "yue" + "_to_bot"
RETIRED_URL = "t.me/" + RETIRED_HANDLE
NEEDLES = (
    ("retired-url", RETIRED_URL),
    ("retired-handle", RETIRED_HANDLE),
)
MIN_FILES = _LIMITS["MIN_FILES"]
SUFFIXES = frozenset({
    ".py",
    ".sh",
    ".yml",
    ".yaml",
    ".md",
    ".json",
    ".txt",
    ".patch",
    ".gradle",
    ".toml",
})
EXCLUDE_DIRS = frozenset({"fixtures", "release-proofs", "__pycache__"})
ROOT_ENTRIES = (
    Path(".github"),
    Path("scripts"),
    Path("policy"),
    Path("docs"),
    Path("tests"),
    Path("README.md"),
    Path("FINDINGS.md"),
    Path("release.sh"),
    Path("sync-build.sh"),
)
ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Hit:
    path: str
    label: str


@dataclass(frozen=True)
class ScanResult:
    paths: tuple[str, ...]
    hits: tuple[Hit, ...]
    errors: tuple[str, ...]

    @property
    def count(self) -> int:
        return len(self.paths)


def candidate_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for entry in ROOT_ENTRIES:
        path = root / entry
        if path.is_symlink():
            found.append(path)
            continue
        if path.is_file():
            found.append(path)
            continue
        if not path.is_dir():
            continue
        for file in path.rglob("*"):
            if not file.is_symlink() and not file.is_file():
                continue
            relative = file.relative_to(root)
            if any(part in EXCLUDE_DIRS for part in relative.parts):
                continue
            if file.suffix not in SUFFIXES:
                continue
            found.append(file)
    return sorted(found)


def needle_labels(text: str) -> tuple[str, ...]:
    folded = unicodedata.normalize("NFKC", text).casefold().replace("\u200b", "")
    return tuple(label for label, needle in NEEDLES if needle.casefold() in folded)


def valid_brand_handle(text: str) -> bool:
    """Inspect the configured literal without executing code in the scanned tree."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            body = ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    values = {}
    for node in body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if not isinstance(target, ast.Name) or target.id not in {"TELEGRAM_BOT", "TELEGRAM_BOT_HANDLE"}:
                continue
            if target.id in values or isinstance(node, ast.AugAssign):
                return False
            values[target.id] = node.value
    bot = values.get("TELEGRAM_BOT")
    if not isinstance(bot, ast.Constant) or bot.value != "yuetoo_bot":
        return False
    if "TELEGRAM_BOT_HANDLE" not in values:
        return True
    handle = values["TELEGRAM_BOT_HANDLE"]
    if isinstance(handle, ast.Constant):
        return handle.value == f"@{bot.value}"
    # The public module derives the handle from the reviewed bot name.
    expected = ast.parse('f"@{TELEGRAM_BOT}"', mode="eval").body
    return handle is not None and ast.dump(handle) == ast.dump(expected)


def scan(root: Path) -> ScanResult:
    paths: list[str] = []
    hits: list[Hit] = []
    errors: list[str] = []
    for file in candidate_files(root):
        relative = file.relative_to(root).as_posix()
        paths.append(relative)
        if file.is_symlink():
            errors.append(f"{relative}: symlink")
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeError:
            errors.append(f"{relative}: not utf-8")
            continue
        except OSError:
            errors.append(f"{relative}: unreadable")
            continue
        for label in needle_labels(text):
            hits.append(Hit(relative, label))
        if relative == "scripts/brand_literals.py" and not valid_brand_handle(text):
            hits.append(Hit(relative, "机器人账号配置无效"))
    return ScanResult(tuple(paths), tuple(hits), tuple(errors))


def evaluate(result: ScanResult, *, min_files: int = MIN_FILES) -> list[str]:
    problems: list[str] = []
    if result.count < min_files:
        counted = "file" if result.count == 1 else "files"
        problems.append(
            f"scanned only {result.count} first-party {counted}; need at least {min_files}"
        )
    problems.extend(result.errors)
    problems.extend(f"{hit.path}: {hit.label}" for hit in result.hits)
    return problems


def report(errors: list[str], **summary: int) -> None:
    print(json.dumps({
        "check": "bot-handle", "ok": not errors, "summary": summary, "errors": errors,
    }, ensure_ascii=False, sort_keys=True))


def main(argv: list[str] | None = None) -> int:
    args = (sys.argv if argv is None else argv)[1:]
    diagnostic = "--json" in args
    if diagnostic:
        args.remove("--json")
    if len(args) > 1 or "--json" in args:
        if diagnostic:
            report(["请最多指定一个扫描目录。"])
        else:
            print("usage: check_bot_handle.py [root]", file=sys.stderr)
        return 2
    root = Path(args[0]) if args else ROOT
    try:
        result = scan(root)
    except OSError:
        if diagnostic:
            report(["无法读取扫描目录。"])
        else:
            print("无法读取扫描目录。", file=sys.stderr)
        return 1
    problems = evaluate(result)
    if diagnostic:
        errors = []
        if result.count < MIN_FILES:
            errors.append("扫描文件数不足，请检查仓库目录。")
        if result.errors:
            errors.append("存在符号链接、读取失败或编码无效的文件。")
        if result.hits:
            errors.append("存在已停用的机器人账号或无效的账号配置。")
        report(errors, scanned_files=result.count, min_files=MIN_FILES,
               hits=len(result.hits), read_errors=len(result.errors))
        return int(bool(problems))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print(f"bot-handle gate: scanned {result.count} first-party files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
