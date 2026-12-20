#!/usr/bin/env python3
"""Join coverage shard manifests and enforce the corpus floor once."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_runner(here: Path):
    """Load the coverage runner itself.

    run-flutter-coverage.py is only a main() wrapper; partition,
    execution_plan and MINIMUM_TESTS live in flutter_coverage/runner.py.
    """
    return load_module(here / "flutter_coverage" / "runner.py", "flutter_coverage.runner")


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("分片清单包含重复字段")
    return fields


def manifests_from(directory: Path) -> list[dict]:
    found = sorted(directory.glob("*/shard.json"))
    if not found:
        raise SystemExit("coverage join has no shard manifest")
    if any(not path.with_name("shard.json").is_file() for path in directory.glob("*/lcov.info")):
        raise SystemExit("存在没有分片清单的覆盖率文件")
    loaded: list[dict] = []
    for path in found:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            raise SystemExit("分片清单必须是普通文件")
        try:
            item = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
        except (OSError, ValueError, RecursionError) as exc:
            raise SystemExit("无法读取分片清单或清单格式无效") from exc
        if not isinstance(item, dict):
            raise SystemExit("分片清单必须是对象")
        # Always derive this path locally, never take it from the manifest.
        item["_trace"] = path.with_name("lcov.info")
        loaded.append(item)
    return loaded


def planned_observation(manifests: list[dict], groups: list[list[str]]) -> int:
    """Match each producer's modulo partition, not just the aggregate corpus."""
    if not manifests:
        raise SystemExit("coverage join has no shard manifest")
    count = manifests[0].get("count")
    if type(count) is not int or count < 1:
        raise SystemExit("分片总数必须是正整数")
    seen: set[int] = set()
    source = manifests[0].get("source_sha")
    for item in manifests:
        if type(item.get("count")) is not int or item["count"] != count:
            raise SystemExit("分片总数不一致")
        shard = item.get("shard")
        if type(shard) is not int or not 0 <= shard < count:
            raise SystemExit("分片编号无效")
        if shard in seen:
            raise SystemExit(f"分片编号重复（{shard}）")
        seen.add(shard)
        schema = item.get("schema", 1)
        if type(schema) is not int or schema != 1:
            raise SystemExit("分片清单版本无效")
        if item.get("source_sha") != source or ("source_sha" in item and (
                not isinstance(source, str) or not re.fullmatch("[0-9a-f]{40}", source))):
            raise SystemExit("分片源码版本无效或不一致")
    # Unique, in-range numbers prove completeness without allocating range(count).
    if len(seen) != count:
        raise SystemExit("coverage join is missing a shard")

    observed = 0
    all_files: set[str] = set()
    for item in manifests:
        shard = item["shard"]
        indexes = item.get("indexes")
        files = item.get("files")
        tests = item.get("observed")
        planned = list(range(shard, len(groups), count))
        if (not planned or not isinstance(indexes, list) or any(type(i) is not int for i in indexes)
                or sorted(indexes) != planned):
            raise SystemExit(f"分片 {shard} 为空或测试组与计划不符")
        expected = [path for index in planned for path in groups[index]]
        if (not files or not isinstance(files, list) or not all(isinstance(f, str) for f in files)
                or sorted(files) != sorted(expected) or len(set(files)) != len(files)
                or not all_files.isdisjoint(files)):
            raise SystemExit(f"分片 {shard} 的测试文件重复或与计划不符")
        all_files.update(files)
        if type(tests) is not int or tests < 1:
            raise SystemExit(f"分片 {shard} 的测试数量必须是正整数")
        observed += tests
    return observed


def line_hits(path: Path, root: Path) -> dict[tuple[str, str], bool]:
    """Check LCOV record boundaries and combine hits across test names."""
    lines: dict[tuple[str, str], bool] = {}
    source = None
    try:
        with path.open(encoding="utf-8") as trace:
            for raw in trace:
                line = raw.rstrip("\n")
                if not line or (source is None and line.startswith("TN:")):
                    continue
                if line.startswith("SF:") and source is None:
                    candidate = Path(line[3:])
                    if candidate.is_absolute():
                        candidate = candidate.relative_to(root)
                    if ".." in candidate.parts or not str(candidate).startswith("lib/"):
                        raise ValueError
                    source = str(candidate)
                elif source is None or line.startswith("SF:"):
                    raise ValueError
                elif line == "end_of_record":
                    source = None
                elif line.startswith("DA:"):
                    row = re.fullmatch(r"DA:([1-9][0-9]*),([0-9]+)(?:,[^,]+)?", line)
                    if row is None:
                        raise ValueError
                    key = (source, row[1])
                    lines[key] = lines.get(key, False) or bool(row[2].strip("0"))
                elif ":" not in line:
                    raise ValueError
                # Leave version-specific function and branch records to lcov.
    except (OSError, ValueError) as exc:
        raise SystemExit("覆盖率文件无法读取或记录格式无效") from exc
    if source is not None or not lines:
        raise SystemExit("覆盖率文件缺少完整的应用行记录")
    return lines


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: stitch-coverage-shards.py SHARD_DIR")
    directory = Path(sys.argv[1])
    here = Path(__file__).resolve().parent
    runner = load_runner(here)
    root = Path.cwd()
    inventory = runner.partition(root)
    _, groups, _, _ = runner.execution_plan(root, inventory)
    manifests = manifests_from(directory)
    observed = planned_observation(manifests, groups)
    counter = load_module(here / "count-flutter-machine-tests.py", "machine_counter")
    try:
        counter.enforce_floor(observed, runner.MINIMUM_TESTS)
    except counter.ProtocolError as exc:
        raise SystemExit(f"测试数量不足，至少需要 {runner.MINIMUM_TESTS}，实际为 {observed}") from exc

    manifests.sort(key=lambda item: item["shard"])
    expected: dict[tuple[str, str], bool] = {}
    arguments: list[str] = []
    for item in manifests:
        path = item["_trace"]
        if path.is_symlink() or not path.is_file():
            raise SystemExit(f"分片 {item['shard']} 缺少有效的覆盖率文件")
        # Source-contract tests can legitimately exercise no application lines.
        if path.stat().st_size:
            for key, hit in line_hits(path, root).items():
                expected[key] = expected.get(key, False) or hit
            arguments.extend(["--add-tracefile", str(path)])
    if not arguments:
        raise SystemExit("coverage join collected no application lines")

    output = root / "coverage"
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        merged = Path(temporary) / "lcov.info"
        try:
            subprocess.run(["lcov", *arguments, "--output-file", str(merged)], check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise SystemExit("合并覆盖率文件失败") from exc
        lines = line_hits(merged, root)
        if lines != expected:
            raise SystemExit("合并后的覆盖行或命中情况与分片不符")
        summary = {
            "shards": [item["shard"] for item in manifests],
            "observed": observed,
            "groups": len(groups),
            "files": sum(len(group) for group in groups),
            "lines": len(lines),
            "hit": sum(lines.values()),
        }
        receipt = Path(temporary) / "shard-summary.json"
        receipt.write_text(json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8")
        merged.replace(output / merged.name)
        receipt.replace(output / receipt.name)
    print(f"stitched {len(manifests)} shards; tests observed: {observed}")


if __name__ == "__main__":
    main()
