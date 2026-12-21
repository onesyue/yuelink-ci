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

import json
import os
import runpy
import stat
import sys
from dataclasses import asdict, dataclass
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
    def walk_error(error: OSError) -> None:
        # A partial walk could still clear the minimum file count.
        raise error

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
        for directory, dirs, files in os.walk(path, onerror=walk_error):
            dirs[:] = [name for name in dirs if name not in EXCLUDE_DIRS]
            parent = Path(directory)
            found.extend(parent / name for name in dirs if (parent / name).is_symlink())
            for name in files:
                file = parent / name
                if file.suffix.lower() in SUFFIXES:
                    found.append(file)
    return sorted(found)


def needle_labels(text: str) -> tuple[str, ...]:
    folded = text.casefold()
    return tuple(label for label, needle in NEEDLES if needle.casefold() in folded)


def scan(root: Path) -> ScanResult:
    paths: list[str] = []
    hits: list[Hit] = []
    errors: list[str] = []
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        return ScanResult((), (), ("scan root is missing",))
    except (OSError, ValueError):
        return ScanResult((), (), ("cannot inspect scan root",))
    if stat.S_ISLNK(mode):
        return ScanResult((), (), ("scan root is a symlink",))
    if not stat.S_ISDIR(mode):
        return ScanResult((), (), ("scan root is not a directory",))
    try:
        candidates = candidate_files(root)
    except (OSError, ValueError, RecursionError):
        return ScanResult((), (), ("cannot enumerate scan files",))
    for file in candidates:
        relative = file.relative_to(root).as_posix()
        paths.append(relative)
        try:
            mode = file.lstat().st_mode
            if stat.S_ISLNK(mode):
                errors.append(f"{relative}: symlink")
                continue
            if not stat.S_ISREG(mode):
                errors.append(f"{relative}: not a regular file")
                continue
            text = file.read_text(encoding="utf-8")
        except UnicodeError:
            errors.append(f"{relative}: not utf-8")
            continue
        except FileNotFoundError:
            errors.append(f"{relative}: missing during scan")
            continue
        except OSError:
            errors.append(f"{relative}: unreadable")
            continue
        if "\0" in text:
            errors.append(f"{relative}: null byte in UTF-8 text")
            continue
        for label in needle_labels(text):
            hits.append(Hit(relative, label))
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


def main(argv: list[str] | None = None) -> int:
    args = (sys.argv if argv is None else argv)[1:]
    as_json = "--json" in args
    if as_json:
        args.remove("--json")
    if len(args) > 1 or (args and (not args[0].strip() or args[0].startswith("--"))):
        usage = "usage: check_bot_handle.py [root] [--json]"
        if as_json:
            print(json.dumps({"check": "bot_handle", "ok": False, "exit_code": 2,
                              "issues": [usage]}, sort_keys=True))
        else:
            print(usage, file=sys.stderr)
        return 2
    root = Path(args[0]) if args else ROOT
    result = scan(root)
    problems = evaluate(result)
    if as_json:
        hits = sorted(result.hits, key=lambda hit: (hit.path, hit.label))
        print(json.dumps({
            "check": "bot_handle",
            "ok": not problems,
            "exit_code": int(bool(problems)),
            "scanned": result.count,
            "min_files": MIN_FILES,
            "hits": [asdict(hit) for hit in hits],
            "errors": sorted(result.errors),
            "issues": sorted(problems),
        }, sort_keys=True))
        return int(bool(problems))
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 1
    print(f"bot-handle gate: scanned {result.count} first-party files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
