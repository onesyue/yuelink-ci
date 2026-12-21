"""Exercise the real coverage orchestrator with bounded executable fixtures."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("coverage_runner", ROOT / "scripts/flutter_coverage/runner.py")
assert SPEC and SPEC.loader
RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER)



class CoverageDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.trace = Path(temp.name) / "test.info"

    def diagnostic(self, *args, code):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts/run-flutter-coverage.py"), "--json", *args],
            cwd=self.trace.parent, capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["ok"], code == 0)
        self.assertFalse((self.trace.parent / "coverage").exists())
        return data

    def test_threshold_uses_unrounded_ratio_and_distinct_lines(self):
        self.trace.write_text(
            "SF:lib/a.dart\nDA:1,0\nDA:2,1\nDA:3,0\nend_of_record\n"
            "SF:lib/a.dart\nDA:1,1\nend_of_record\n"
        )
        for minimum, code in (("66.67", 1), ("66.66", 0), ("100", 1), ("0", 0)):
            with self.subTest(minimum=minimum):
                data = self.diagnostic("--lcov", str(self.trace), "--min-line-percent", minimum, code=code)
                self.assertEqual(data["line_percent"], 66.67)
                check = data["thresholds"]["line_percent"]
                self.assertEqual(check["passed"], code == 0)
                self.assertEqual(check["minimum"], float(minimum))
                self.assertAlmostEqual(check["actual"], 200 / 3)
                self.assertEqual(data["thresholds"]["lines_found"]["actual"], 3)

    def test_zero_denominator_never_satisfies_a_threshold(self):
        self.trace.write_text("")
        data = self.diagnostic("--lcov", str(self.trace), "--min-line-percent=0", code=1)
        self.assertIsNone(data["line_percent"])
        self.assertFalse(data["thresholds"]["line_percent"]["passed"])
        self.assertEqual(data["thresholds"]["line_percent"]["reason"],
                         data["thresholds"]["lines_found"]["reason"])

    def test_exact_minimum_and_next_decimal(self):
        self.trace.write_text("SF:lib/a.dart\nDA:1,1\nDA:2,0\nend_of_record\n")
        for minimum, code in (("50.000000", 0), ("50.000001", 1)):
            data = self.diagnostic("--lcov", self.trace, "--min-line-percent", minimum, code=code)
            self.assertEqual(data["thresholds"]["line_percent"]["passed"], code == 0)

    def test_coverage_boundaries_report_failure_without_rounding(self):
        for hits, minimum, code in ((0, "0", 0), (0, "0.000001", 1),
                                    (1, "33.333333", 0), (1, "33.333334", 1), (3, "100", 0)):
            with self.subTest(hits=hits, minimum=minimum):
                counters = "".join(f"DA:{i},{int(i <= hits)}\n" for i in range(1, 4))
                self.trace.write_text(f"SF:lib/a.dart\n{counters}end_of_record\n")
                data = self.diagnostic("--lcov", self.trace, "--min-line-percent", minimum, code=code)
                check = data["thresholds"]["line_percent"]
                self.assertEqual(check["passed"], code == 0)
                self.assertEqual(data["per_file"]["lib/a.dart"]["lines_hit"], hits)
                if code:
                    self.assertIn("覆盖率", check["reason"])
                    self.assertEqual(check["minimum"], float(minimum))
                    self.assertLess(check["actual"], check["minimum"])
                else:
                    self.assertNotIn("reason", check)

    def test_json_does_not_expose_input_path(self):
        data = self.diagnostic("--lcov", self.trace.parent / "private-value", code=1)
        self.assertNotIn("private-value", json.dumps(data))
        self.assertEqual(data["error_type"], "FileNotFoundError")
        self.assertIn("不存在", data["error"])
        directory = self.diagnostic("--lcov", self.trace.parent, code=1)
        self.assertIn("目录", directory["error"])
        self.assertNotIn(str(self.trace.parent), json.dumps(directory))

    def test_unicode_in_a_machine_message_cannot_hide_a_failure(self):
        self.trace.write_text('{"type":"testDone","result":"failure","message":"a\u2028b"}\n')
        self.assertEqual(RUNNER.timeout_classification(self.trace), "recorded_failure")

    def test_invalid_control_characters_and_empty_branch_ids_are_rejected(self):
        for line in ("TN:bad\x00name", "# bad\x00comment", "BRDA:1,0, ,1",
                     "DA:2,1\vDA:3,1", "DA:2,1\u2028DA:3,1"):
            with self.subTest(line=line):
                prefix = line.startswith(("TN:", "#"))
                self.trace.write_text(
                    (line + "\n" if prefix else "") + "SF:lib/a.dart\nDA:1,1\n"
                    + ("" if prefix else line + "\n") + "end_of_record\n"
                )
                with self.assertRaisesRegex(ValueError, "LCOV"):
                    RUNNER.coverage_rows(self.trace, self.trace.parent)

    def test_ambiguous_arguments_and_invalid_percentages_are_usage_errors(self):
        for args in (["--json"], ["--lc"], ["--lcov"], ["--lcov=x", "--lcov=y"],
                     ["--min-line-percent=0", "--min-line-percent=1"]):
            with self.subTest(args=args):
                self.diagnostic(*args, code=2)
        for value in ("nan", "inf", "-1", "100.1", "1e2", "10%", "", "50.000000000000001", "100.000000000000001"):
            with self.subTest(value=value):
                self.diagnostic("--lcov", str(self.trace), "--min-line-percent=" + value, code=2)

    def test_malformed_metadata_and_paths_cannot_hide_behind_valid_lines(self):
        for entry in ("BRDA:1,0,0,1\nBRH:0", "BRF:1", "FNF:0\nFNH:1", "FNF:1\nFNF:1",
                      "FN:invalid", "FNDA:3, ", "FNL:bad", "FNA:bad", "TN:other", "DA:2,1, "):
            with self.subTest(entry=entry):
                self.trace.write_text(f"SF:lib/a.dart\nDA:1,1\n{entry}\nend_of_record\n")
                with self.assertRaisesRegex(ValueError, "LCOV"):
                    RUNNER.coverage_rows(self.trace, self.trace.parent)
        for source in ("lib/../bad", "lib/..\\bad", "lib/a\x00.dart", "lib/a.dart ", "lib/subdir/"):
            with self.subTest(source=source):
                self.trace.write_text(f"SF:{source}\nDA:1,1\nend_of_record\n")
                self.diagnostic("--lcov", str(self.trace), code=1)


class CoverageRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        names = [
            "services/user_custom_rules", "services/subscription_parser",
            "core/storage/persisted_schema", "core/storage/settings_service_schema",
            "governance/mihomo_fork_ledger",
            "core/storage/subscription_reset_operation_store", "core/storage/tun_datapath_accel_latch",
            "services/rotating_log_file",
            *[f"services/case_{i}" for i in range(492)],
        ]
        for name in names:
            path = self.root / "test" / (name + "_test.dart")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("void main() {}\n")
        (self.root / "lib").mkdir()
        (self.root / "lib/a.dart").write_text("void fixture() {}\n")
        (self.root / "pubspec.lock").write_text("fixture lock\n")
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run(["git", "add", "test", "lib", "pubspec.lock"], cwd=self.root, check=True)
        subprocess.run([
            "git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
            "commit", "-qm", "fixture",
        ], cwd=self.root, check=True)
        # Git worktrees, command execution, protocol parsing, source/cache
        # isolation and failure handling are real. Only expensive engines fake.
        self.executable("timeout", 'import os,sys\nos.execvp(sys.argv[4], sys.argv[4:])\n')
        self.executable("flutter", '''import json,os,sys
from pathlib import Path
args=sys.argv[1:]
if args==['--version','--machine']:
    print(json.dumps({k:('wrong' if os.environ.get('WRONG_SDK') else 'fixture') for k in ['frameworkVersion','frameworkRevision','engineRevision','dartSdkVersion']})); sys.exit(0)
if args[:2]==['pub','get']:
    assert args==['pub','get','--offline','--enforce-lockfile']
    if os.environ.get('PUBGET_FAILURE'): sys.exit(8)
    if os.environ.get('SLANG_LOG'):
        Path('.dart_tool').mkdir()
        Path('.dart_tool/fixture-pub-ready').touch()
    sys.exit(0)
assert args[:5]==['test','--no-pub','--coverage','--machine','--concurrency=1']
if os.environ.get('SLANG_LOG'):
    assert Path('lib/i18n/strings_g.dart').read_text()=='generated translations'
files=[a for a in args if a.startswith('test/')]
assert 1<=len(files)<=8
if os.environ.get('SUBMODULE_REQUIRED'):
    assert Path('core/mihomo/go.mod').read_text()=='module fixture\\n'
    assert Path('core/mihomo/dependency/leaf.txt').read_text()=='pinned dependency\\n'
    if os.environ.get('SUBMODULE_MUTATION'):
        Path('core/mihomo/go.mod').write_text('mutated')
cache=Path('build/test_cache')
isolated={
 'test/services/user_custom_rules_test.dart','test/services/subscription_parser_test.dart',
 'test/core/storage/persisted_schema_test.dart','test/core/storage/settings_service_schema_test.dart',
 'test/governance/mihomo_fork_ledger_test.dart','test/core/storage/subscription_reset_operation_store_test.dart',
 'test/core/storage/tun_datapath_accel_latch_test.dart',
 'test/services/rotating_log_file_test.dart',
}
ordinary=bool(files) and all(path not in isolated for path in files)
if os.environ.get('CACHE_LOG'):
    Path(os.environ['CACHE_LOG']).open('a').write(('1' if cache.exists() else '0')+' '+str(len(files))+' '+' '.join(files)+chr(10))
if os.environ.get('SPLIT_TIMEOUT')=='always' and len(files)>1:
    sys.exit(124)
if os.environ.get('SPLIT_TIMEOUT')=='once' and len(files)>1 and (not os.environ.get('SPLIT_SIZE') or len(files)==int(os.environ['SPLIT_SIZE'])):
    marker=Path('split-once')
    if not marker.exists():
        marker.write_text('1')
        if os.environ.get('BEFORE_TIMEOUT'):
            print(os.environ['BEFORE_TIMEOUT'], flush=True)
        sys.exit(int(os.environ.get('SPLIT_EXIT_CODE', '124')))
if os.environ.get('SINGLE_FAULT') and files==[os.environ['SINGLE_FAULT']]:
    marker=Path('single-fault-count')
    seen=int(marker.read_text()) if marker.exists() else 0
    if seen<int(os.environ.get('SINGLE_FAULT_TIMES','1')):
        marker.write_text(str(seen+1))
        print(os.environ['BEFORE_TIMEOUT'], flush=True)
        sys.exit(int(os.environ.get('SPLIT_EXIT_CODE', '124')))
if os.environ.get('HALF_ENGINE_TIMEOUT') and '.half' in args[args.index('--coverage-path')+1] and len(files)>int(os.environ.get('HALF_SUCCESS_SIZE', '0')):
    fault = len(files)<=int(os.environ.get('HALF_FAULT_SIZE', '8'))
    print(os.environ.get('HALF_TIMEOUT_EVENTS', os.environ['BEFORE_TIMEOUT']) if fault else os.environ['BEFORE_TIMEOUT'], flush=True)
    sys.exit(int(os.environ.get('HALF_EXIT_CODE', '124')) if fault else 124)
if not (os.environ.get('ALLOW_ORDINARY_CACHE') and ordinary):
    assert not cache.exists(), 'prior compiler kernel was reused'
cache.parent.mkdir(exist_ok=True)
if os.environ.get('CACHE_ESCAPE'):
    cache.symlink_to(os.environ['SENTINEL'])
else:
    cache.mkdir(exist_ok=True)
    (cache/'kernel').write_text('previous compilation')
report=Path(args[args.index('--coverage-path')+1])
if os.environ.get('TRACKED_MUTATION'):
    Path('lib/a.dart').write_text('changed source')
if not (os.environ.get('MISSING_COVERAGE') or (os.environ.get('HALF_MISSING_COVERAGE') and report.stem.endswith('.half0'))):
    report.write_text('SF:'+('/outside/a.dart' if os.environ.get('COVERAGE_ESCAPE') else str(Path.cwd()/'lib/a.dart'))+'\\nDA:1,1\\nend_of_record\\n')
if os.environ.get('COVERAGE_LOSS') and report.is_file(): report.write_text(report.read_text().replace('DA:1,1','DA:2,1'))
if os.environ.get('ALL_EMPTY_COVERAGE') or (os.environ.get('EMPTY_COVERAGE') and report.stem=='7'):
    report.write_text('')
print(json.dumps({'type':'start'}))
count=1 if os.environ.get('LOW_COUNT') else 5
if os.environ.get('OMIT_SECOND') and len(files)>1: files.pop(1)
if os.environ.get('OMIT_FILE'): files=[]
if os.environ.get('UNEXPECTED_FILE'): files[0]='test/unexpected_test.dart'
for suite,path in enumerate(files):
    record={'type':'suite','suite':{'id':suite,'path':str(Path.cwd()/path)},'worker':str(Path.cwd())}
    print(json.dumps(record))
    if os.environ.get('DUPLICATE_SUITE'): print(json.dumps(record))
    for case in range(count):
        i=suite*10+case
        record={'type':'testStart','test':{'id':i,'suiteID':suite,'name':f'case {case}'}}
        print(json.dumps(record))
        if os.environ.get('DUPLICATE_START'): print(json.dumps(record))
        record={'type':'testDone','testID':i,'result':'failure' if os.environ.get('FAILED_TERMINAL') else 'success','hidden':bool(os.environ.get('HIDE_CASE')),'skipped':bool(os.environ.get('CHANGED_SKIP')) or bool(os.environ.get('SKIP_ONE') and report.stem=='0' and case==0)}
        if not os.environ.get('MISSING_TERMINAL'): print(json.dumps(record))
        if os.environ.get('DUPLICATE_TERMINAL'): print(json.dumps(record))
if not (os.environ.get('MISSING_DONE') or (os.environ.get('HALF_MISSING_DONE') and report.stem.endswith('.half0'))): print(json.dumps({'type':'done','success':True}))
if os.environ.get('CANCEL_ENGINE'): os.kill(os.getpid(),15)
if os.environ.get('FLUTTER_FAILURE') or os.environ.get('FAIL_GROUP')==report.stem: sys.exit(7)
''')
        self.executable("dart", '''import os,sys
from pathlib import Path
assert sys.argv[1:]==['run','slang']
assert Path('.dart_tool/fixture-pub-ready').is_file()
worker=Path.cwd().name
with Path(os.environ['SLANG_LOG']).open('a') as log:
    print(worker, file=log)
if os.environ.get('SLANG_FAIL_WORKER')==worker: sys.exit(17)
generated=Path('lib/i18n/strings_g.dart')
assert not generated.exists()
generated.parent.mkdir(exist_ok=True)
generated.write_text('generated translations')
if os.environ.get('SLANG_TRACKED_MUTATION'):
    Path('lib/a.dart').write_text('changed by generator')
''')
        self.executable("lcov", '''import os,sys
from pathlib import Path
expected=int(os.environ['FIXTURE_GROUPS']) - bool(os.environ.get('EMPTY_COVERAGE'))
assert sys.argv.count('--add-tracefile')==expected
reports=[Path(sys.argv[i+1]) for i,a in enumerate(sys.argv) if a=='--add-tracefile']
assert len(set(reports))==expected and all(p.is_file() for p in reports)
assert all(p.read_text().startswith('SF:lib/a.dart\\n') for p in reports)
if os.environ.get('MERGE_FAILURE'): sys.exit(9)
if os.environ.get('MERGE_MISSING'): sys.exit(0)
line = 2 if os.environ.get('COVERAGE_LOSS') or os.environ.get('MERGE_DRIFT') else 1
Path(sys.argv[-1]).write_text(f'SF:lib/a.dart\\nDA:{line},500\\nend_of_record\\n')
''')

        self.tools = self.root / "tools"
        (self.tools / "scripts").mkdir(parents=True)
        (self.tools / "tests/fixtures").mkdir(parents=True)
        for name in (
            "count-flutter-machine-tests.py",
            "constants.py",
        ):
            shutil.copyfile(ROOT / "scripts" / name, self.tools / "scripts" / name)
        package = self.tools / "scripts" / "flutter_coverage"
        package.mkdir()
        for name in ("__init__.py", "runner.py"):
            shutil.copyfile(ROOT / "scripts" / "flutter_coverage" / name, package / name)
        self.plan_path = self.tools / "tests/fixtures/flutter-coverage-groups-20261028.json"
        self.refresh_plan()
        # Only the expensive engine and resource capacity are fixture controls.
        # The runner, Git worktrees, plan/protocol/coverage checks execute unchanged.
        self.entry = self.tools / "fixture-entry.py"
        self.entry.write_text("""import importlib.util,json,os
from pathlib import Path
p=Path(__file__).parent/'scripts/flutter_coverage/runner.py'
s=importlib.util.spec_from_file_location('runner',p)
m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
m.resource_snapshot=lambda:json.loads(os.environ['FIXTURE_RESOURCES'])
m.GROUPED_PLAN_SHA256=os.environ['FIXTURE_GROUPED_PLAN_SHA256']
m.main()
""")

    def refresh_plan(self):
        inventory = RUNNER.partition(self.root)
        groups, batch = [], []
        for (path,) in inventory:
            if path == RUNNER.MACOS_TEST:
                continue
            if path in RUNNER.ISOLATED:
                if batch:
                    groups.append(batch)
                    batch = []
                groups.append([path])
            else:
                batch.append(path)
                if len(batch) == 8:
                    groups.append(batch)
                    batch = []
        if batch:
            groups.append(batch)
        rows = [[path, f"case {i}", False, 1] for (path,) in inventory
                if path != RUNNER.MACOS_TEST for i in range(5)]
        self.plan = {"schema": 1, "files": {path: hashlib.sha256((self.root / path).read_bytes()).hexdigest()
                                          for (path,) in inventory},
                     "groups": groups, "isolated": sorted(RUNNER.ISOLATED), "macos_test": RUNNER.MACOS_TEST,
                     "runtime_files": {"pubspec.lock": hashlib.sha256((self.root / "pubspec.lock").read_bytes()).hexdigest()}, "lib_tree": subprocess.check_output(
                         ["git", "rev-parse", "HEAD:lib"], cwd=self.root, text=True).strip(),
                     "sdk": {key: "fixture" for key in ("frameworkVersion", "frameworkRevision", "engineRevision", "dartSdkVersion")},
                     "baseline_union": {"cases_sha256": RUNNER.digest(sorted(rows)),
                                        "coverage_sha256": RUNNER.digest([
                                            ("lib/a.dart", "DA", "1", False), ("lib/a.dart", "DA", "1", True)]),
                                        "visible_cases": len(rows), "visible_skips": 0, "coverage_rows": 2}}
        self.plan["live_sdk"] = dict(self.plan["sdk"])
        self.plan_path.write_text(json.dumps(self.plan))
        self.grouped_digest = hashlib.sha256(self.plan_path.read_bytes()).hexdigest()

    def executable(self, name, body):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n" + body)
        path.chmod(0o755)

    def run_gate(self, *args, **overrides):
        env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
                   ALLOW_ORDINARY_CACHE="1",
                   FIXTURE_GROUPS=str(len(self.plan["groups"])),
                   FIXTURE_GROUPED_PLAN_SHA256=self.grouped_digest,
                   FIXTURE_RESOURCES=json.dumps({"effective_cpus": 4, "available_memory_bytes": 16 * RUNNER.GIB, "capacity_status": "VISIBLE_BOUNDS", "missing_interfaces": []}))
        env.pop("YUELINK_COVERAGE_MAX_WORKERS", None)
        env.update(overrides)
        return subprocess.run([sys.executable, str(self.entry), *args],
                              cwd=self.root, env=env, text=True, capture_output=True, timeout=40, check=False)

    def test_json_rejects_dirty_source_without_printing_the_diff(self):
        (self.root / "lib/a.dart").write_text("private-value\n")
        result = self.run_gate("--json")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertNotIn("private-value", result.stdout + result.stderr)

    def test_json_reports_test_floor_on_failure(self):
        result = self.run_gate("--json", LOW_COUNT="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        data = json.loads(result.stdout)
        self.assertFalse(data["ok"])
        self.assertTrue(data["thresholds"]["inventory_files"]["passed"])
        tests = data["thresholds"]["tests_observed"]
        self.assertEqual(tests["minimum"], RUNNER.MINIMUM_TESTS)
        self.assertLess(tests["actual"], tests["minimum"])
        self.assertFalse(tests["passed"])
        self.assertEqual(data["error"], tests["reason"])
        self.assertIn("测试", tests["reason"])

    def test_merge_success_requires_matching_lcov(self):
        for fault in ("MERGE_MISSING", "MERGE_DRIFT"):
            with self.subTest(fault=fault):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_gate("--json", COVERAGE_JOB_SHARD=f"0/{len(self.plan['groups'])}",
                                       FIXTURE_GROUPS="1", **{fault: "1"})
                self.assertEqual(result.returncode, 1)
                data = json.loads(result.stdout)
                self.assertFalse(data["ok"])
                if fault == "MERGE_MISSING":
                    self.assertIn("LCOV", data["error"])
                    self.assertNotIn(str(self.root), result.stdout)
                self.assertFalse((self.root / "coverage/lcov.info").exists())
                receipt = json.loads((self.root / "coverage/source-gate/execution.json").read_text())
                self.assertEqual(receipt["status"], "INCOMPLETE")

    def test_shard_defers_corpus_thresholds(self):
        result = self.run_gate("--json", COVERAGE_JOB_SHARD=f"0/{len(self.plan['groups'])}",
                               FIXTURE_GROUPS="1", ALL_EMPTY_COVERAGE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertTrue(data["thresholds"]["inventory_files"]["passed"])
        self.assertIsNone(data["thresholds"]["tests_observed"]["passed"])
        self.assertIsNone(data["thresholds"]["lines_found"]["passed"])

    def test_retry_missing_coverage_identifies_attempt_without_input_path(self):
        target = "test/services/rotating_log_file_test.dart"
        groups = self.prepare_timeout_groups()
        index = groups.index([target])
        result = self.run_gate(
            "--json", SINGLE_FAULT=target, BEFORE_TIMEOUT="", MISSING_COVERAGE="1",
            COVERAGE_JOB_SHARD=f"{index}/{len(groups)}", FIXTURE_GROUPS="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["error_type"], "FileNotFoundError")
        self.assertIn(f"{index}.retry", data["error"])
        self.assertNotIn(str(self.root), result.stdout)

    def reviewed_filename_corpus(self):
        # Use every formal filename and group with source-bound fixture bytes.
        # Only the expensive engine, coverage payload and capacity are synthetic.
        reviewed = json.loads(RUNNER.PLAN.read_text())
        shutil.rmtree(self.root / "test")
        for name in reviewed["files"]:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(("@TestOn('mac-os')\nlibrary;\n" if name == RUNNER.MACOS_TEST else "")
                            + "void main() {}\n")
        subprocess.run(["git", "add", "--", "test"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "complete reviewed filename corpus")
        self.refresh_plan()
        self.plan["groups"] = reviewed["groups"]
        self.plan["live_sdk"] = dict(self.plan["sdk"])
        self.plan_path.write_text(json.dumps(self.plan))
        self.grouped_digest = hashlib.sha256(self.plan_path.read_bytes()).hexdigest()
        return reviewed

    def test_complete_corpus_executes_once_with_independent_sources_and_kernels(self):
        reviewed = self.reviewed_filename_corpus()
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        evidence = self.root / "coverage/source-gate"
        groups = json.loads((evidence / "inventory.json").read_text())
        self.assertEqual([len(group) for group in groups], [1] * 509)
        actual = []
        workers = set()
        for report in evidence.glob("*.jsonl"):
            rows = [json.loads(line) for line in report.read_text().splitlines()]
            for row in rows:
                if row["type"] == "suite":
                    actual.append(str(Path(row["suite"]["path"]).relative_to(row["worker"])))
                    workers.add(row["worker"])
        self.assertEqual(sorted(actual), sorted(group[0] for group in groups
                                                if group[0] != RUNNER.MACOS_TEST))
        self.assertEqual(len(set(actual)), 508)
        self.assertEqual(len(workers), 4)
        receipt = json.loads((evidence / "execution.json").read_text())
        self.assertEqual(receipt["status"], "COMPLETE")
        self.assertEqual(receipt["groups"], self.plan["groups"])
        self.assertEqual(len(receipt["groups"]), 109)
        for index, assigned in enumerate(reviewed["groups"]):
            command = json.loads((evidence / f"{index}.execution.json").read_text())
            self.assertEqual([arg for arg in command["command"] if arg.startswith("test/")], assigned)
            self.assertEqual(command["exit_code"], 0)
            self.assertTrue((evidence / f"{index}.info").is_file())
        self.assertIsNone(receipt["aggregate_owned_job_peak_bytes"])
        assignments = json.loads((evidence / "platform-assignments.json").read_text())
        self.assertEqual(set(assignments), set(actual) | {RUNNER.MACOS_TEST})
        self.assertEqual(assignments[RUNNER.MACOS_TEST], "macos_integration")
        self.assertNotIn(str(self.root), workers)
        self.assertIn("Flutter tests observed: 2540", result.stdout)
        self.assertTrue((self.root / "coverage/lcov.info").is_file())
        for worker in workers:
            self.assertFalse(Path(worker).exists())

    def materialize_singletons(self):
        inventory = RUNNER.partition(self.root)
        self.singleton_path = self.tools / "tests/fixtures/flutter-coverage-singletons-20261026-v155.json"
        self.singleton = {
            "schema": 1, "execution_mode": "singletons",
            "source_sha": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root, text=True).strip(),
            "feature_ancestor": self.feature_ancestor,
            "source_repository": "onesyue/yuelink",
            "files": {path: hashlib.sha256((self.root / path).read_bytes()).hexdigest()
                      for (path,) in inventory},
            "lib_tree": subprocess.check_output(["git", "rev-parse", "HEAD:lib"], cwd=self.root, text=True).strip(),
            "runtime_files": dict(self.plan["runtime_files"]), "sdk": dict(self.plan["sdk"]),
            "macos_test": RUNNER.MACOS_TEST,
            "groups": [group for group in inventory if group != [RUNNER.MACOS_TEST]],
        }
        self.singleton_path.write_text(json.dumps(self.singleton))
        self.live_groups = RUNNER.directory_groups(inventory)

    def admitted_singleton_corpus(self):
        self.reviewed_filename_corpus()
        new_test = self.root / "test/modules/auth_login_single_submission_test.dart"
        new_test.write_text("void main() { /* newly admitted login contract */ }\n")
        (self.root / "lib/a.dart").write_text("void changedLogin() {}\n")
        subprocess.run(["git", "add", "test", "lib"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "admitted feature source")
        self.feature_ancestor = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root, text=True).strip()
        (self.root / "pubspec.yaml").write_text("version: 2.0.0+2\n")
        subprocess.run(["git", "add", "pubspec.yaml"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "final version metadata")
        self.materialize_singletons()

    def run_directory_groups(self, **overrides):
        return self.run_gate(**({"FIXTURE_GROUPS": str(len(self.live_groups))} | overrides))

    def test_live_tree_ignores_historical_singletons_and_keeps_frozen_sdk(self):
        self.admitted_singleton_corpus()
        workflow = self.root / ".github/workflows/ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("env:\n  FLUTTER_VERSION: '3.47.8'\n")
        historical_bytes = self.singleton_path.read_bytes()
        with patch.object(RUNNER, "PLAN", self.plan_path), \
                patch.object(RUNNER, "GROUPED_PLAN_SHA256", self.grouped_digest):
            inventory = RUNNER.partition(self.root)
            plan, groups, mode, path = RUNNER.execution_plan(self.root, inventory)
            self.assertEqual(mode, "directory_groups")
            self.assertEqual(groups, RUNNER.directory_groups(inventory))
            self.assertEqual(plan["sdk"], self.plan["sdk"])
            self.assertEqual(path, self.plan_path)
        self.assertEqual(self.singleton_path.read_bytes(), historical_bytes)

    def test_live_source_executes_complete_directory_groups_once(self):
        self.admitted_singleton_corpus()
        self.assertNotEqual(self.singleton["source_sha"], self.feature_ancestor)
        result = self.run_directory_groups()
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self.root / "coverage/source-gate"
        receipt = json.loads((out / "execution.json").read_text())
        self.assertEqual(receipt["execution_mode"], "directory_groups")
        self.assertEqual(receipt["union_comparison"], "directory_groups; no frozen-snapshot equivalence claim")
        self.assertEqual(receipt["plan_sha256"], self.grouped_digest)
        self.assertEqual(receipt["source_sha"], self.singleton["source_sha"])
        self.assertEqual(receipt["status"], "COMPLETE")
        self.assertTrue(receipt["tests_complete"] and receipt["cleanup_complete"])
        self.assertEqual(receipt["cleanup_errors"], [])
        expected = RUNNER.directory_groups(RUNNER.partition(self.root))
        self.assertEqual(receipt["groups"], expected)
        self.assertTrue(all(1 <= len(group) <= 8 for group in expected))
        executed, workers = [], set()
        for index, group in enumerate(expected):
            command = json.loads((out / f"{index}.execution.json").read_text())
            self.assertEqual(command["files"], group)
            self.assertEqual([arg for arg in command["command"] if arg.startswith("test/")], group)
            self.assertEqual(command["exit_code"], 0)
            rows = [json.loads(line) for line in (out / f"{index}.jsonl").read_text().splitlines()]
            for row in rows:
                if row["type"] == "suite":
                    executed.append(str(Path(row["suite"]["path"]).relative_to(row["worker"])))
                    workers.add(row["worker"])
        self.assertEqual(sorted(executed), sorted(path for group in expected for path in group))
        self.assertEqual(len(set(executed)), 509)
        self.assertIn("test/modules/auth_login_single_submission_test.dart", executed)
        assignments = json.loads((out / "platform-assignments.json").read_text())
        self.assertEqual(len(assignments), 510)
        self.assertEqual(assignments[RUNNER.MACOS_TEST], "macos_integration")
        self.assertEqual(receipt["union"]["visible_cases"], 2545)
        self.assertEqual(receipt["union"]["visible_skips"], 0)
        self.assertTrue((self.root / "coverage/lcov.info").is_file())
        self.assertEqual(len(workers), 4)
        self.assertTrue(all(not Path(worker).exists() for worker in workers))
        self.assertEqual(hashlib.sha256(self.plan_path.read_bytes()).hexdigest(), self.grouped_digest)

    def test_live_plan_requires_frozen_sdk_and_complete_groups(self):
        self.admitted_singleton_corpus()
        with patch.object(RUNNER, "PLAN", self.plan_path):
            inventory = RUNNER.partition(self.root)
            for sdk in (None, {}, {"frameworkVersion": "3.47.7"}):
                data = dict(self.plan, live_sdk=sdk)
                self.plan_path.write_text(json.dumps(data))
                with self.subTest(sdk=sdk), patch.object(
                        RUNNER, "GROUPED_PLAN_SHA256", hashlib.sha256(self.plan_path.read_bytes()).hexdigest()):
                    with self.assertRaisesRegex(ValueError, "missing the reviewed Flutter SDK"):
                        RUNNER.execution_plan(self.root, inventory)
            self.plan_path.write_text(json.dumps(self.plan))
            with patch.object(RUNNER, "GROUPED_PLAN_SHA256", self.grouped_digest), \
                    patch.object(RUNNER, "directory_groups", return_value=[]):
                with self.assertRaisesRegex(ValueError, "PLAN_INCOMPLETE"):
                    RUNNER.execution_plan(self.root, inventory)

    def test_directory_actual_source_drift_never_selects_a_reduced_corpus(self):
        self.admitted_singleton_corpus()
        source = self.singleton["source_sha"]
        test = self.root / "test/modules/auth_login_single_submission_test.dart"
        for fault in ("untracked", "required", "symlink", "annotation", "dirty_lib"):
            with self.subTest(fault=fault):
                if fault == "untracked": (test.parent / "untracked_test.dart").write_text("void main() {}")
                elif fault == "required": (self.root / sorted(RUNNER.REQUIRED_TESTS)[0]).unlink()
                elif fault == "symlink":
                    test.unlink()
                    test.symlink_to(self.root / sorted(RUNNER.REQUIRED_TESTS)[0])
                elif fault == "annotation": test.write_text("@TestOn('windows')\nlibrary;\nvoid main() {}")
                elif fault == "dirty_lib": (self.root / "lib/a.dart").write_text("void unboundRuntime() {}")
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_directory_groups()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(list((self.root / "coverage/source-gate").glob("*.jsonl")))
                subprocess.run(["git", "reset", "--hard", source], cwd=self.root, check=True, capture_output=True)
                (test.parent / "untracked_test.dart").unlink(missing_ok=True)

    def test_directory_engine_protocol_merge_and_sdk_failures_cannot_pass(self):
        self.admitted_singleton_corpus()
        for fault in ("FLUTTER_FAILURE", "MISSING_DONE", "MISSING_COVERAGE", "LOW_COUNT", "MERGE_FAILURE",
                      "PUBGET_FAILURE", "COVERAGE_ESCAPE", "TRACKED_MUTATION", "ALL_EMPTY_COVERAGE",
                      "CANCEL_ENGINE", "OMIT_FILE", "UNEXPECTED_FILE", "DUPLICATE_SUITE", "DUPLICATE_START",
                      "MISSING_TERMINAL", "DUPLICATE_TERMINAL", "FAILED_TERMINAL", "HIDE_CASE", "WRONG_SDK"):
            with self.subTest(fault=fault):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_directory_groups(**{fault: "1"})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertNotIn("Flutter tests observed:", result.stdout)
                out = self.root / "coverage/source-gate"
                receipt = json.loads((out / "execution.json").read_text())
                self.assertNotEqual(receipt["status"], "COMPLETE")
                self.assertFalse((self.root / "coverage/lcov.info").exists())
                if fault == "WRONG_SDK": self.assertFalse(list(out.glob("*.jsonl")))

    def test_singletons_record_actual_union_and_skips_without_old_baseline_relabeling(self):
        self.admitted_singleton_corpus()
        result = self.run_directory_groups(SKIP_ONE="1", COVERAGE_LOSS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self.root / "coverage/source-gate"
        receipt = json.loads((out / "execution.json").read_text())
        self.assertEqual(receipt["union"]["visible_skips"], 1)
        self.assertNotEqual(receipt["union"], self.plan["baseline_union"])
        self.assertEqual(receipt["union_comparison"], "directory_groups; no frozen-snapshot equivalence claim")
        rows = json.loads((out / "case-union.json").read_text())
        self.assertEqual(sum(row[-1] for row in rows if row[-2]), 1)
        self.assertEqual(sum(row[-1] for row in rows if not row[-2]), 2544)
        self.assertEqual(hashlib.sha256(self.plan_path.read_bytes()).hexdigest(), self.grouped_digest)

    def test_directory_cleanup_and_gitlink_failures_preserve_primary(self):
        self.admitted_singleton_corpus()
        self.add_recursive_native_fixture()
        self.materialize_singletons()
        result = self.run_directory_groups(SUBMODULE_REQUIRED="1", SUBMODULE_MUTATION="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.root / "core/mihomo/go.mod").read_text(), "module fixture\n")
        shutil.rmtree(self.root / "coverage", ignore_errors=True)
        real_git = shutil.which("git")
        self.executable("git", f"""import os,sys
if sys.argv[1:3]==['worktree','remove']: sys.exit(19)
os.execv({real_git!r},[{real_git!r},*sys.argv[1:]])
""")
        result = self.run_directory_groups(SUBMODULE_REQUIRED="1")
        self.assertNotEqual(result.returncode, 0)
        receipt = json.loads((self.root / "coverage/source-gate/execution.json").read_text())
        self.assertEqual(receipt["status"], "INCOMPLETE")
        self.assertTrue(receipt["tests_complete"])
        self.assertFalse(receipt["cleanup_complete"])
        self.assertTrue(receipt["cleanup_errors"])

    def rejoin_contributors(self, plan):
        self.assertEqual(len(plan["groups"]), 109)
        boundaries = (
            (14, [3, 1, 4], "test/core/kernel/desktop_service_readiness_test.dart"),
            (35, [7, 1], "test/infrastructure/account_subscription_fallback_test.dart"),
            (49, [7, 1], "test/modules/force_upgrade_dialog_test.dart"),
            (60, [3, 1, 4], "test/modules/updater/update_dialog_handoff_test.dart"),
        )
        for start, sizes, contributor in reversed(boundaries):
            groups = plan["groups"][start:start + len(sizes)]
            self.assertEqual([len(group) for group in groups], sizes)
            self.assertEqual(groups[1], [contributor])
            plan["groups"][start:start + len(sizes)] = [[path for group in groups for path in group]]
        return plan

    def test_reviewed_singleton_splits_preserve_all_other_plan_inputs(self):
        historical = ROOT / "tests/fixtures/flutter-coverage-groups-20261020.json"
        plan = self.rejoin_contributors(json.loads(historical.read_text()))
        # Recover exact103: all99 other groups and every non-group field remain.
        self.assertEqual(
            hashlib.sha256((json.dumps(plan, indent=2) + "\n").encode()).hexdigest(),
            "876d05655fe79d103bc3d5f47f076bebd06c2114b12b56fe67c4eed8dbe68d19",
        )
        # Rejoin only failed64 and unstarted68/72/76 from the original77 groups.
        # Exact byte recovery also preserves every other group and input field.
        for start, width in reversed(((64, 8), (75, 8), (86, 8), (97, 6))):
            singletons = plan["groups"][start:start + width]
            self.assertEqual([len(group) for group in singletons], [1] * width)
            plan["groups"][start:start + width] = [[group[0] for group in singletons]]
        self.assertEqual(
            hashlib.sha256((json.dumps(plan, indent=2) + "\n").encode()).hexdigest(),
            "32d606bff6219109538421ab9d1f66ba937dd054b16d1984a61b6b33a8132646",
        )
        original_group = json.loads(
            (ROOT / "tests/fixtures/flutter-coverage-group25-20261020.json").read_text()
        )["files"]
        self.assertEqual(len(plan["groups"]), 77)
        self.assertEqual(plan["groups"][25:33], [[path] for path in original_group])
        # Rejoin only this boundary and recover the exact prior reviewed plan:
        # every file/blob, other group, native assignment and union stays fixed.
        plan["groups"][25:33] = [original_group]
        self.assertEqual(
            hashlib.sha256((json.dumps(plan, indent=2) + "\n").encode()).hexdigest(),
            "c7ec33a96ff89f22c8bad3a55b200231324b27bd7d4e010205a45aa21208252e",
        )

    def test_contributor_isolation_contract_and_actual_order_refusal(self):
        self.reviewed_filename_corpus()
        original = json.loads(self.plan_path.read_text())
        inventory = RUNNER.partition(self.root)
        with patch.object(RUNNER, "PLAN", self.plan_path):
            # Regrouping remains structurally valid to the unchanged runner,
            # but cannot satisfy the new reviewed contributor isolation contract.
            regrouped = json.loads(json.dumps(original))
            regrouped["groups"][14:16] = [[path for group in regrouped["groups"][14:16] for path in group]]
            self.plan_path.write_text(json.dumps(regrouped))
            _, groups = RUNNER.grouped_plan(self.root, inventory)
            self.assertEqual(len(groups), 108)
            with self.assertRaises(AssertionError):
                self.rejoin_contributors(regrouped)
            reordered = json.loads(json.dumps(original))
            reordered["groups"][14], reordered["groups"][15] = reordered["groups"][15], reordered["groups"][14]
            self.plan_path.write_text(json.dumps(reordered))
            with self.assertRaisesRegex(ValueError, "grouping inventory/blob/isolation plan mismatch"):
                RUNNER.grouped_plan(self.root, inventory)

    def add_slang_fixture(self, marker, contents):
        path = self.root / marker
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        (self.root / ".gitignore").write_text("/lib/i18n/strings_g*.dart\n")
        subprocess.run(["git", "add", "--", marker, ".gitignore"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "Slang inputs with ignored generated Dart")
        self.refresh_plan()
        return self.root / "slang-workers.log"

    def test_slang_runs_after_pub_get_and_before_tests_in_every_worker(self):
        log = self.add_slang_fixture("slang.yaml", "base_locale: en\n")
        result = self.run_gate(SLANG_LOG=str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_text().splitlines(), [f"source-{index}" for index in range(4)])
        out = self.root / "coverage/source-gate"
        for index in range(len(self.plan["groups"])):
            receipt = json.loads((out / f"{index}.execution.json").read_text())
            self.assertEqual(receipt["worker"], f"source-{index % 4}")
        self.assertFalse((self.root / "lib/i18n/strings_g.dart").exists())

    def test_slang_failure_aborts_before_dispatching_any_worker_tests(self):
        log = self.add_slang_fixture("lib/i18n/strings.i18n.json", '{"fixture":"translation"}')
        result = self.run_gate(SLANG_LOG=str(log), SLANG_FAIL_WORKER="source-1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dart run slang failed in coverage worker source-1", result.stderr)
        self.assertIn("exit status 17", result.stderr)
        self.assertEqual(log.read_text().splitlines(), ["source-0", "source-1"])
        out = self.root / "coverage/source-gate"
        self.assertFalse(list(out.glob("*.jsonl")))
        self.assertFalse((self.root / "coverage/lcov.info").exists())
        receipt = json.loads((out / "execution.json").read_text())
        self.assertEqual(receipt["status"], "INCOMPLETE")
        self.assertTrue(receipt["cleanup_complete"])

    def test_slang_cannot_change_tracked_worker_source(self):
        log = self.add_slang_fixture("slang.yaml", "base_locale: en\n")
        result = self.run_gate(SLANG_LOG=str(log), SLANG_TRACKED_MUTATION="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("changed by generator", result.stdout)
        self.assertIn("'diff', '--exit-code', 'HEAD'", result.stderr)
        self.assertFalse((self.root / "coverage/lcov.info").exists())
        self.assertEqual((self.root / "lib/a.dart").read_text(), "void fixture() {}\n")

    def test_every_failed_engine_protocol_dependency_or_merge_blocks_acceptance(self):
        for failure in ["FLUTTER_FAILURE", "MISSING_DONE", "MISSING_COVERAGE",
                        "LOW_COUNT", "MERGE_FAILURE", "PUBGET_FAILURE",
                        "COVERAGE_ESCAPE", "TRACKED_MUTATION", "ALL_EMPTY_COVERAGE", "COVERAGE_LOSS", "CANCEL_ENGINE"]:
            with self.subTest(failure=failure):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_gate(**{failure: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Flutter tests observed:", result.stdout)

    def test_source_only_contract_keeps_empty_report_and_merges_all_executed_lines(self):
        result = self.run_gate(EMPTY_COVERAGE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        evidence = self.root / "coverage/source-gate"
        self.assertEqual((evidence / "7.info").read_text(), "")
        self.assertEqual(len(list(evidence.glob("*.jsonl"))), len(self.plan["groups"]))
        self.assertTrue((self.root / "coverage/lcov.info").is_file())

    def test_late_failure_preserves_prior_evidence_and_never_merges(self):
        result = self.run_gate(FAIL_GROUP="8")
        self.assertNotEqual(result.returncode, 0)
        evidence = self.root / "coverage/source-gate"
        self.assertTrue((evidence / "4.info").is_file())
        self.assertTrue((evidence / "8.jsonl").is_file())
        self.assertFalse((evidence / f"{len(self.plan['groups']) - 1}.jsonl").exists())
        self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_cache_symlink_refuses_before_touching_its_target(self):
        sentinel = self.root / "outside"
        sentinel.mkdir()
        (sentinel / "keep").write_text("preserve")
        result = self.run_gate(CACHE_ESCAPE="1", SENTINEL=str(sentinel))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cache escaped", result.stderr)
        self.assertEqual((sentinel / "keep").read_text(), "preserve")
        self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_macos_file_is_assigned_to_required_native_job_without_counting_as_linux_pass(self):
        name = "test/core/storage/secure_storage_macos_keychain_test.dart"
        (self.root / name).write_text("@TestOn('mac-os')\nlibrary;\nvoid main() {}\n")
        subprocess.run(["git", "add", name], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                        "commit", "-qm", "native macOS assignment"], cwd=self.root, check=True)
        self.refresh_plan()
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        evidence = self.root / "coverage/source-gate"
        self.assertEqual(len(json.loads((evidence / "inventory.json").read_text())), 501)
        self.assertEqual(json.loads((evidence / "platform-assignments.json").read_text())[name], "macos_integration")
        self.assertEqual(len(list(evidence.glob("*.jsonl"))), len(self.plan["groups"]))
        self.assertIn("Flutter tests observed: 2500", result.stdout)
        workflow = (ROOT / ".github/workflows/source-attestation.yml").read_text()
        native = workflow.split("  macos_integration:", 1)[1].split("  windows_durability:", 1)[0]
        self.assertIn("flutter test --no-pub --machine " + name, native)
        self.assertIn("macos-keychain.jsonl", native)
        self.assertNotIn("--minimum", native)
        self.assertIn("set -euo pipefail", native)

    def test_unassigned_platform_annotation_refuses(self):
        (self.root / "test/services/case_0_test.dart").write_text("@TestOn('windows')\nvoid main() {}\n")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unassigned platform-specific test", result.stderr)

    def commit_fixture(self, repo, message):
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
                        "commit", "-qm", message], cwd=repo, check=True)

    def add_recursive_native_fixture(self):
        leaf = self.root / "leaf-source"
        parent = self.root / "native-source"
        for repo, name, value in [(leaf, "leaf.txt", "pinned dependency\n"),
                                  (parent, "go.mod", "module fixture\n")]:
            repo.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / name).write_text(value)
            subprocess.run(["git", "add", name], cwd=repo, check=True)
            self.commit_fixture(repo, "native source")
        subprocess.run(["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                        str(leaf), "dependency"], cwd=parent, check=True)
        self.commit_fixture(parent, "nested pinned dependency")
        subprocess.run(["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                        str(parent), "core/mihomo"], cwd=self.root, check=True)
        subprocess.run(["git", "-c", "protocol.file.allow=always", "submodule", "update",
                        "--init", "--recursive", "--quiet"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "pinned native Gitlink")

    def test_recursive_gitlinks_execute_from_owned_exact_worktrees(self):
        self.add_recursive_native_fixture()
        result = self.run_gate(SUBMODULE_REQUIRED="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        for repo in [self.root / "core/mihomo", self.root / "core/mihomo/dependency"]:
            listing = subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=repo, text=True)
            self.assertEqual(listing.count("worktree "), 1, listing)
        self.assertEqual((self.root / "core/mihomo/go.mod").read_text(), "module fixture\n")

    def test_wrong_primary_gitlink_pin_refuses_before_any_test(self):
        self.add_recursive_native_fixture()
        subprocess.run(["git", "checkout", "--detach", "HEAD~1"], cwd=self.root / "core/mihomo", check=True, capture_output=True)
        result = self.run_gate(SUBMODULE_REQUIRED="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Gitlink does not match", result.stderr)
        self.assertFalse(list((self.root / "coverage/source-gate").glob("*.jsonl")))

    def test_mutated_dependency_cannot_pass_or_modify_primary_source(self):
        self.add_recursive_native_fixture()
        result = self.run_gate(SUBMODULE_REQUIRED="1", SUBMODULE_MUTATION="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.root / "core/mihomo/go.mod").read_text(), "module fixture\n")
        self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_untracked_test_cannot_be_silently_omitted(self):
        (self.root / "test/extra_test.dart").write_text("void main() {}")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("test inventory differs", result.stderr)

    def test_missing_required_case_cannot_reduce_the_suite(self):
        (self.root / "test/services/user_custom_rules_test.dart").unlink()
        subprocess.run(["git", "add", "-u"], cwd=self.root, check=True)
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("scan floor", result.stderr)

    def test_release_attestation_no_longer_runs_the_full_suite(self):
        # 2026-10-30 Jim decision (plan B5): the runner stays for the coverage
        # pilot / daily CI, but the release Source attestation does not call it.
        workflow = (ROOT / ".github/workflows/source-attestation.yml").read_text()
        self.assertIn("ref: $" + "{{ github.sha }}", workflow)
        self.assertNotIn("run-flutter-coverage.py", workflow)
        self.assertNotIn("coverage_ratchet.dart --check", workflow)

    def test_missing_required_case_fails_even_when_file_floor_is_met(self):
        path = self.root / "test/services/user_custom_rules_test.dart"
        path.rename(path.with_name("replacement_test.dart"))
        subprocess.run(["git", "add", "-A", "test"], cwd=self.root, check=True)
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("required crash cases missing", result.stderr)

    def test_symlink_cannot_substitute_for_an_independent_test_file(self):
        path = self.root / "test/services/case_0_test.dart"
        path.unlink()
        path.symlink_to("case_1_test.dart")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("test paths are symlinks", result.stderr)

    def test_actual_tracked_add_rename_and_edit_require_reviewed_plan_refresh(self):
        baseline = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.root, text=True).strip()
        path = self.root / "test/services/case_0_test.dart"
        for change in ("add", "rename", "edit"):
            with self.subTest(change=change):
                if change == "add":
                    (path.parent / "added_test.dart").write_text("void main() {}")
                elif change == "rename":
                    path.rename(path.with_name("renamed_test.dart"))
                else:
                    path.write_text("void main() { /* changed */ }\n")
                subprocess.run(["git", "add", "-A", "test"], cwd=self.root, check=True)
                self.commit_fixture(self.root, change)
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                groups = RUNNER.directory_groups(RUNNER.partition(self.root))
                result = self.run_gate(ALLOW_ORDINARY_CACHE="1", FIXTURE_GROUPS=str(len(groups)))
                self.assertEqual(result.returncode, 0, result.stderr)
                receipt = json.loads((self.root / "coverage/source-gate/execution.json").read_text())
                self.assertEqual(receipt["execution_mode"], "directory_groups")
                self.assertFalse((self.tools / "tests/fixtures/flutter-coverage-singletons-20261026-v155.json").exists())
                # This repository is an owned temporary test fixture only.
                subprocess.run(["git", "reset", "--hard", baseline], cwd=self.root, check=True, capture_output=True)

    def test_cleanup_failure_cannot_emit_complete_after_successful_tests(self):
        real_git = shutil.which("git")
        self.executable("git", f"""import os,sys
if sys.argv[1:3]==['worktree','remove']: sys.exit(19)
os.execv({real_git!r},[{real_git!r},*sys.argv[1:]])
""")
        result = self.run_gate()
        self.assertNotEqual(result.returncode, 0)
        receipt = json.loads((self.root / "coverage/source-gate/execution.json").read_text())
        self.assertEqual(receipt["status"], "INCOMPLETE")
        self.assertFalse(receipt["cleanup_complete"])
        self.assertEqual(len(receipt["cleanup_errors"]), 4)
        self.assertNotIn("Flutter tests observed:", result.stdout)

    def test_group_file_case_skip_and_terminal_changes_refuse_real_commands(self):
        for fault in ("OMIT_SECOND", "UNEXPECTED_FILE", "DUPLICATE_SUITE", "DUPLICATE_START",
                      "MISSING_TERMINAL", "DUPLICATE_TERMINAL", "FAILED_TERMINAL", "HIDE_CASE", "CHANGED_SKIP"):
            with self.subTest(fault=fault):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_gate(**{fault: "1"})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertFalse((self.root / "coverage/lcov.info").exists())
                receipt = json.loads((self.root / "coverage/source-gate/execution.json").read_text())
                self.assertNotEqual(receipt["status"], "COMPLETE")

    def test_reviewed_plan_rejects_changed_blob_membership_and_isolation(self):
        original = json.loads(self.plan_path.read_text())
        for fault in ("blob", "missing", "duplicate", "isolated", "order", "lib", "lock", "sdk"):
            with self.subTest(fault=fault):
                data = json.loads(json.dumps(original))
                if fault == "blob":
                    data["files"][next(iter(data["files"]))] = "0" * 64
                elif fault == "missing":
                    data["groups"].pop()
                elif fault == "duplicate":
                    data["groups"].append(data["groups"][0])
                elif fault == "isolated":
                    data["groups"][0].extend(data["groups"].pop(1))
                elif fault == "order":
                    data["groups"].reverse()
                elif fault == "lib":
                    data["lib_tree"] = "0" * 40
                else:
                    data["runtime_files" if fault == "lock" else "sdk"] = {}
                self.plan_path.write_text(json.dumps(data))
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_gate()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(list((self.root / "coverage/source-gate").glob("*.jsonl")))

    def test_resource_default_unknown_capacity_limit_and_refusal_reach_entry(self):
        groups = self.plan["groups"]
        # Validate the complete plan while giving each possible worker a group.
        # Full-corpus execution has dedicated tests and dominates serial fixture time.
        shard_count = (len(groups) + 3) // 4
        indexes = list(range(0, len(groups), shard_count))
        self.assertEqual(len(indexes), 4)
        fixture_env = {"COVERAGE_JOB_SHARD": f"0/{shard_count}",
                       "FIXTURE_GROUPS": str(len(indexes))}
        out = self.root / "coverage/source-gate"
        for cpu, memory, limit, workers in ((4, 16 * RUNNER.GIB, None, 4),
                                           (2, 16 * RUNNER.GIB, "3", 2),
                                           (8, 6 * RUNNER.GIB, None, 2),
                                           (None, None, None, 1), (4, 16 * RUNNER.GIB, "1", 1)):
            with self.subTest(cpu=cpu, memory=memory, limit=limit):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                env = {"FIXTURE_RESOURCES": json.dumps({"effective_cpus": cpu, "available_memory_bytes": memory, "capacity_status": "UNKNOWN" if cpu is None or memory is None else "VISIBLE_BOUNDS", "missing_interfaces": ["fixture CPU/memory"] if cpu is None or memory is None else []})}
                if limit is not None:
                    env["YUELINK_COVERAGE_MAX_WORKERS"] = limit
                result = self.run_gate(**fixture_env, **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                receipt = json.loads((out / "execution.json").read_text())
                self.assertEqual(receipt["workers"], workers)
                self.assertEqual(receipt["groups"], groups)
                self.assertEqual(receipt["status"], "COMPLETE")
                shard = json.loads((out / "shard.json").read_text())
                self.assertEqual(shard["indexes"], indexes)
                self.assertEqual(shard["files"], [path for index in indexes for path in groups[index]])
                if memory is None:
                    self.assertEqual(receipt["resources_before"]["capacity_status"], "UNKNOWN")
                    self.assertEqual(receipt["worker_selection"], "CONSERVATIVE_UNKNOWN")
                    self.assertTrue(receipt["resources_before"]["missing_interfaces"])
                    self.assertIn("NOT_EVALUATED", receipt["resource_acceptance"])
        for env in ({"YUELINK_COVERAGE_MAX_WORKERS": "0"}, {"YUELINK_COVERAGE_MAX_WORKERS": "auto"},
                    {"FIXTURE_RESOURCES": json.dumps({"effective_cpus": 4, "available_memory_bytes": RUNNER.GIB, "capacity_status": "UNKNOWN", "missing_interfaces": ["fixture cgroup"]})}):
            shutil.rmtree(self.root / "coverage", ignore_errors=True)
            result = self.run_gate(**fixture_env, **env)
            self.assertNotEqual(result.returncode, 0)
            receipt = json.loads((out / "execution.json").read_text())
            self.assertEqual(receipt["status"], "RESOURCE_REFUSED")
            self.assertFalse(list(out.glob("*.jsonl")))

    def test_visible_linux_and_macos_capacity_interfaces_do_not_require_new_env(self):
        values = {"cpu.max": "200000 100000", "memory.max": str(8 * RUNNER.GIB),
                  "memory.current": str(RUNNER.GIB), "memory.peak": "12345", "memory.events": "oom 0",
                  "meminfo": "MemAvailable: 16777216 kB", "cgroup": "0::/",
                  "cgroup.controllers": "cpu memory"}
        with patch.object(RUNNER, "read_text", side_effect=lambda p: values.get(p.name)), \
                patch.object(RUNNER.os, "cpu_count", return_value=8), \
                patch.object(RUNNER.platform, "system", return_value="Linux"):
            result = RUNNER.resource_snapshot()
            self.assertEqual(result["effective_cpus"], 2)
            self.assertEqual(result["available_memory_bytes"], 7 * RUNNER.GIB)
            self.assertEqual(result["cgroup"][0]["peak_bytes"], "12345")
        with patch.object(RUNNER, "read_text", return_value=None), \
                patch.object(RUNNER.platform, "system", return_value="Darwin"), \
                patch.object(RUNNER.subprocess, "check_output", return_value=(
                    "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
                    "Pages free: 100000.\nPages inactive: 200000.\n")):
            result = RUNNER.resource_snapshot()
            self.assertEqual(result["available_memory_bytes"], 300000 * 16384)
            self.assertIsNone(result["cgroup"][0]["peak_bytes"])

    def test_real_cgroup_root_absence_does_not_hide_missing_child_or_namespace_limits(self):
        root = "/sys/fs/cgroup"
        values: dict[str, str | None] = {"/proc/self/cgroup": "0::/job",
                  "/proc/meminfo": "MemAvailable: 16777216 kB",
                  f"{root}/cgroup.controllers": "cpu memory",
                  f"{root}/job/cgroup.controllers": "",
                  f"{root}/job/cpu.max": "400000 100000",
                  f"{root}/job/memory.max": str(12 * RUNNER.GIB),
                  f"{root}/job/memory.current": str(RUNNER.GIB)}
        with patch.object(RUNNER, "read_text", side_effect=lambda p: values.get(str(p))), \
                patch.object(RUNNER.os, "cpu_count", return_value=8), \
                patch.object(RUNNER.os, "sched_getaffinity", return_value=set(range(8)), create=True), \
                patch.object(RUNNER.platform, "system", return_value="Linux"), \
                patch.object(RUNNER.os, "stat", side_effect=FileNotFoundError) as stat:
            result = RUNNER.resource_snapshot()
            stat.assert_called_once_with(Path(root) / "cgroup.events")
            self.assertEqual(result["capacity_status"], "VISIBLE_BOUNDS")
            self.assertTrue(result["cgroup"][-1]["root_limits_not_applicable"])
            self.assertEqual(RUNNER.worker_count(result), 4)
            # A fully measured leaf does not prove headroom at its finite parent.
            values[f"{root}/cpu.max"] = "max 100000"
            values[f"{root}/memory.max"] = str(8 * RUNNER.GIB)
            for unreadable in (None, "", "unavailable"):
                with self.subTest(memory_current=unreadable):
                    values[f"{root}/memory.current"] = unreadable
                    result = RUNNER.resource_snapshot()
                    self.assertEqual(result["capacity_status"], "UNKNOWN")
                    self.assertEqual(RUNNER.worker_count(result), 1)
            values[f"{root}/memory.max"] = str(2 * RUNNER.GIB)
            with self.assertRaisesRegex(ValueError, "insufficient visible memory"):
                RUNNER.worker_count(RUNNER.resource_snapshot())
            values[f"{root}/memory.max"] = "unreadable"
            self.assertEqual(RUNNER.resource_snapshot()["capacity_status"], "UNKNOWN")
            values[f"{root}/memory.max"] = "max"
            self.assertEqual(RUNNER.resource_snapshot()["capacity_status"], "VISIBLE_BOUNDS")
            del values[f"{root}/cpu.max"], values[f"{root}/memory.max"], values[f"{root}/memory.current"]
            for quota in ("", "invalid", "0 100000", "200000 0", "max malformed"):
                with self.subTest(cpu_max=quota):
                    values[f"{root}/job/cpu.max"] = quota
                    result = RUNNER.resource_snapshot()
                    self.assertEqual(result["capacity_status"], "UNKNOWN")
                    self.assertEqual(RUNNER.worker_count(result), 1)
            # The same root absence cannot excuse a missing child limit.
            del values[f"{root}/job/cpu.max"]
            result = RUNNER.resource_snapshot()
            self.assertEqual(result["capacity_status"], "UNKNOWN")
            self.assertEqual(RUNNER.worker_count(result), 1)
            values[f"{root}/job/memory.max"] = str(2 * RUNNER.GIB)
            with self.assertRaisesRegex(ValueError, "insufficient visible memory"):
                RUNNER.worker_count(RUNNER.resource_snapshot())
            # Direct membership of the genuine host root remains valid.
            values["/proc/self/cgroup"] = "0::/"
            result = RUNNER.resource_snapshot()
            self.assertEqual(result["capacity_status"], "VISIBLE_BOUNDS")
            self.assertEqual(RUNNER.worker_count(result), 4)
            # A namespace root has cgroup.events, even if its limits cannot be read.
            stat.side_effect = None
            self.assertEqual(RUNNER.resource_snapshot()["capacity_status"], "UNKNOWN")
            stat.side_effect = PermissionError
            self.assertEqual(RUNNER.resource_snapshot()["capacity_status"], "UNKNOWN")
            # Readable namespace-root limits must still constrain and refuse.
            values[f"{root}/cpu.max"] = "200000 100000"
            values[f"{root}/memory.max"] = str(2 * RUNNER.GIB)
            values[f"{root}/memory.current"] = str(RUNNER.GIB)
            result = RUNNER.resource_snapshot()
            self.assertEqual(result["effective_cpus"], 2)
            self.assertEqual(result["available_memory_bytes"], RUNNER.GIB)
            with self.assertRaisesRegex(ValueError, "insufficient visible memory"):
                RUNNER.worker_count(result)


    def test_live_sdk_matches_release_and_workflows_without_rewriting_baseline(self):
        reviewed = json.loads(RUNNER.PLAN.read_text())
        historical = json.loads((ROOT / "tests/fixtures/flutter-coverage-groups-20261020.json").read_text())
        self.assertEqual({k: reviewed[k] for k in historical}, historical)
        self.assertEqual(hashlib.sha256(RUNNER.PLAN.read_bytes()).hexdigest(), RUNNER.GROUPED_PLAN_SHA256)
        sdk = RUNNER.frozen_sdk({"sdk": reviewed["live_sdk"]})
        self.assertEqual(sdk, {
            "frameworkVersion": "3.47.8",
            "frameworkRevision": "737ba8f885dc774b53b442759999a312c9461e4e",
            "engineRevision": "cf636b1dfb818dd6a3ff16e390e93b1a036969c8",
            "dartSdkVersion": "3.13.7",
        })
        for workflow in ("source-attestation.yml", "build.yml"):
            self.assertIn("FLUTTER_VERSION: '" + sdk["frameworkVersion"] + "'",
                          (ROOT / ".github/workflows" / workflow).read_text())
        self.admitted_singleton_corpus()
        self.plan["live_sdk"] = sdk
        self.plan_path.write_text(json.dumps(self.plan))
        with patch.object(RUNNER, "PLAN", self.plan_path), patch.object(
                RUNNER, "GROUPED_PLAN_SHA256", hashlib.sha256(self.plan_path.read_bytes()).hexdigest()):
            plan, _, mode, _ = RUNNER.execution_plan(self.root, RUNNER.partition(self.root))
            self.assertEqual(mode, "directory_groups")
            self.assertEqual(plan["sdk"], sdk)
        with patch.object(RUNNER, "PLAN", self.plan_path):
            with self.assertRaisesRegex(ValueError, "control digest mismatch"):
                RUNNER.execution_plan(self.root, RUNNER.partition(self.root))

    def test_directory_groups_are_stable_and_refuse_a_dropped_or_mixed_file(self):
        reviewed = json.loads(RUNNER.PLAN.read_text())
        self.assertEqual(reviewed["sdk"]["frameworkVersion"], "3.47.7")
        inventory = RUNNER.partition(self.root)
        groups = RUNNER.directory_groups(inventory)
        self.assertEqual(groups, RUNNER.directory_groups(inventory))
        RUNNER.assert_directory_groups(groups, inventory)
        self.assertTrue(all(1 <= len(group) <= 8 for group in groups))
        self.assertTrue(all(len({str(Path(path).parent) for path in group}) == 1 for group in groups))
        self.assertTrue(all(group == [path] for group in groups for path in group if path in RUNNER.ISOLATED))
        trimmed = []
        removed = False
        for group in groups:
            current = list(group)
            if not removed:
                for index, path in enumerate(current):
                    if path.endswith("case_10_test.dart"):
                        del current[index]
                        removed = True
                        break
            if current:
                trimmed.append(current)
        self.assertTrue(removed)
        with self.assertRaisesRegex(ValueError, "PLAN_INCOMPLETE"):
            RUNNER.assert_directory_groups(trimmed, inventory)
        mixed = [["test/governance/mihomo_fork_ledger_test.dart", "test/services/case_0_test.dart"]]
        with self.assertRaisesRegex(ValueError, "isolated path inside a multi-file group"):
            RUNNER.assert_directory_groups(mixed, inventory)

    def test_ordinary_directory_groups_keep_the_compiler_cache(self):
        (self.root / "test/services/case_0_test.dart").write_text("void main() { /* live */ }\n")
        subprocess.run(["git", "add", "test"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "live tree")
        groups = RUNNER.directory_groups(RUNNER.partition(self.root))
        log = self.root / "cache-log.txt"
        result = self.run_gate(
            ALLOW_ORDINARY_CACHE="1", CACHE_LOG=str(log),
            FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads((self.root / "coverage/source-gate/execution.json").read_text())
        self.assertEqual(receipt["execution_mode"], "directory_groups")
        rows = [line.split() for line in log.read_text().splitlines()]
        ordinary = [row for row in rows if all(path not in RUNNER.ISOLATED for path in row[2:])]
        self.assertGreater(len(ordinary), 2)
        for left, right in zip(rows, rows[1:]):
            if all(path not in RUNNER.ISOLATED for path in right[2:]):
                self.assertEqual(right[0], "1")
            else:
                self.assertEqual(right[0], "0")

    def test_directory_group_timeout_splits_once_and_a_second_failure_stops(self):
        (self.root / "test/services/case_0_test.dart").write_text("void main() { /* live */ }\n")
        subprocess.run(["git", "add", "test"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "live tree")
        groups = RUNNER.directory_groups(RUNNER.partition(self.root))
        refused = self.run_gate(
            ALLOW_ORDINARY_CACHE="1", SPLIT_TIMEOUT="always",
            FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("infra-timeout", refused.stderr)
        self.assertNotIn("recorded a failure", refused.stderr)
        shutil.rmtree(self.root / "coverage", ignore_errors=True)
        accepted = self.run_gate(
            ALLOW_ORDINARY_CACHE="1", SPLIT_TIMEOUT="once",
            FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        out = self.root / "coverage/source-gate"
        originals = list(out.glob("*.initial.jsonl"))
        self.assertEqual(len(originals), 1)
        index = originals[0].name.split('.')[0]
        self.assertEqual(originals[0].read_bytes(), b"")
        self.assertEqual(json.loads((out / f"{index}.execution.json").read_text())["exit_code"], 124)
        for part in (0, 1):
            self.assertEqual(json.loads((out / f"{index}.half{part}.execution.json").read_text())["exit_code"], 0)

    def test_failure_before_timeout_cannot_be_replaced_by_green_halves(self):
        (self.root / "test/services/case_0_test.dart").write_text("void main() { /* live */ }\n")
        subprocess.run(["git", "add", "test"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "live tree")
        groups = RUNNER.directory_groups(RUNNER.partition(self.root))
        for event in ({"type": "error", "error": "first attempt failed"},
                      {"type": "testDone", "testID": 1, "result": "failure"},
                      {"type": "testDone", "testID": 1, "result": "error"},
                      {"type": "done", "success": False}):
            with self.subTest(event=event):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                raw = json.dumps(event)
                result = self.run_gate(
                    ALLOW_ORDINARY_CACHE="1", SPLIT_TIMEOUT="once", BEFORE_TIMEOUT=raw,
                    FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("recorded a failure", result.stderr)
                self.assertNotIn("infra-timeout", result.stderr)
                out = self.root / "coverage/source-gate"
                originals = list(out.glob("*.initial.jsonl"))
                self.assertEqual(len(originals), 1)
                original = originals[0]
                index = original.name.split('.')[0]
                self.assertEqual(original.read_bytes(), (raw + "\n").encode())
                self.assertEqual((out / f"{index}.jsonl").read_bytes(), original.read_bytes())
                self.assertEqual(json.loads((out / f"{index}.execution.json").read_text())["exit_code"], 124)
                self.assertFalse(list(out.glob("*.half*.jsonl")))
                self.assertNotEqual(json.loads((out / "execution.json").read_text())["status"], "COMPLETE")
                self.assertFalse((self.root / "coverage/lcov.info").exists())

    def engine_timeout_events(self, message):
        return [
            [{"event": "test.startedProcess", "params": {}}],
            {"type": "suite", "suite": {"id": 0, "path": "test/example_test.dart"}},
            {"type": "testStart", "test": {"id": 1, "suiteID": 0,
                                              "name": "loading test/example_test.dart"}},
            {"type": "testDone", "testID": 1, "result": "success"},
            {"type": "error", "testID": 1, "error": message, "isFailure": False},
        ]

    def prepare_timeout_groups(self, size=2):
        for name in "abcdefgh"[:size]:
            path = self.root / f"test/timeout/{name}_test.dart"
            path.parent.mkdir(exist_ok=True)
            path.write_text("void main() {}\n")
        subprocess.run(["git", "add", "test"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "live timeout corpus")
        return RUNNER.directory_groups(RUNNER.partition(self.root))

    def run_engine_timeout(self, groups, events, **extra):
        return self.run_gate(
            SPLIT_TIMEOUT="once", SPLIT_SIZE=extra.pop("SPLIT_SIZE", "2"),
            BEFORE_TIMEOUT="\n".join(json.dumps(event) for event in events),
            FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1", **extra)

    def test_engine_shutdown_timeout_recovers_with_auditable_halves(self):
        groups = self.prepare_timeout_groups()
        for message in sorted(RUNNER.ENGINE_SHUTDOWN_ERRORS):
            with self.subTest(message=message):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                events = self.engine_timeout_events(message)
                events.append({"type": "done", "success": False})
                result = self.run_engine_timeout(groups, events)
                self.assertEqual(result.returncode, 0, result.stderr)
                out = self.root / "coverage/source-gate"
                original, = out.glob("*.initial.jsonl")
                self.assertEqual([json.loads(line) for line in original.read_text().splitlines()], events)
                index = original.name.split('.')[0]
                self.assertEqual(json.loads((out / f"{index}.timeout.json").read_text()), {
                    "classification": "engine_shutdown_fault", "exit_code": 124, "report": original.name})
                for part in (0, 1):
                    attempt = json.loads((out / f"{index}.half{part}.execution.json").read_text())
                    self.assertEqual(attempt["exit_code"], 0)
                    self.assertEqual(len(attempt["files"]), 1)
                self.assertEqual(json.loads((out / "execution.json").read_text())["status"], "COMPLETE")

    def test_engine_shutdown_timeout_rejects_mixed_unknown_and_nonloading_errors(self):
        groups = self.prepare_timeout_groups()
        engine = self.engine_timeout_events("getSourceReport: (112) Service has disappeared")
        nonloading = json.loads(json.dumps(engine))
        nonloading[2]["test"]["name"] = "ordinary test"
        for events in (
            engine + [{"type": "testDone", "testID": 2, "result": "failure"}],
            engine + [{"type": "error", "testID": 1, "error": "real failure", "isFailure": True}],
            self.engine_timeout_events("getSourceReport: unknown error"),
            nonloading,
            [{"type": "done", "success": False}] + engine,
        ):
            with self.subTest(events=events):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_engine_timeout(groups, events)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("recorded a failure", result.stderr)
                out = self.root / "coverage/source-gate"
                self.assertFalse(list(out.glob("*.half*.jsonl")))
                self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_single_file_half_engine_timeout_stops_and_names_file(self):
        groups = self.prepare_timeout_groups()
        result = self.run_engine_timeout(groups, self.engine_timeout_events(
            "Shell subprocess crashed with segmentation fault."), HALF_ENGINE_TIMEOUT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("engine shutdown fault timed out for file test/timeout/a_test.dart", result.stderr)
        self.assertIn("single-file retry limit reached", result.stderr)
        out = self.root / "coverage/source-gate"
        self.assertEqual(len(list(out.glob("*.half*.initial.jsonl"))), 1)
        # The single file gets exactly one bounded retry; both faults are kept.
        first, = out.glob("*.half0.timeout.json")
        retry, = out.glob("*.half0.retry.timeout.json")
        self.assertEqual(len(list(out.glob("*.half*.timeout.json"))), 2)
        for classification in (first, retry):
            self.assertEqual(json.loads(classification.read_text())["classification"], "engine_shutdown_fault")
        self.assertFalse(list(out.glob("*.half0.retry.retry*")))
        self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_nested_engine_shutdown_timeouts_recover_from_successful_leaves(self):
        groups = self.prepare_timeout_groups(8)
        events = self.engine_timeout_events("getSourceReport: (112) Service has disappeared")
        result = self.run_engine_timeout(
            groups, events, SPLIT_SIZE="8", HALF_ENGINE_TIMEOUT="1", HALF_SUCCESS_SIZE="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = self.root / "coverage/source-gate"
        original, = [
            p for p in out.glob("*.initial.jsonl") if ".half" not in p.name]
        index = original.name.split(".")[0]
        for path in ("0", "1"):
            evidence = out / f"{index}.half{path}.initial.jsonl"
            self.assertEqual([json.loads(line) for line in evidence.read_text().splitlines()], events)
            self.assertEqual(json.loads((out / f"{index}.half{path}.timeout.json").read_text()), {
                "classification": "engine_shutdown_fault", "exit_code": 124, "report": evidence.name})
        for path in ("00", "01", "10", "11"):
            attempt = json.loads((out / f"{index}.half{path}.execution.json").read_text())
            self.assertEqual(attempt["exit_code"], 0)
            self.assertEqual(len(attempt["files"]), 2)
        rows = [json.loads(line) for line in (out / f"{index}.jsonl").read_text().splitlines()]
        for kind, key in (("suite", "suite"), ("testStart", "test")):
            ids = [row[key]["id"] for row in rows if row.get("type") == kind]
            self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(sum(row.get("type") == "start" for row in rows), 1)
        self.assertEqual(sum(row.get("type") == "done" for row in rows), 1)
        self.assertEqual((out / f"{index}.info").read_text().count("end_of_record"), 4)

    def test_nested_real_failure_and_non_timeout_exit_stop_recovery(self):
        groups = self.prepare_timeout_groups(8)
        events = self.engine_timeout_events("Shell subprocess crashed with segmentation fault.")
        for code, half_events in (("124", events + [{"type": "testDone", "testID": 2, "result": "failure"}]),
                                  ("7", events)):
            with self.subTest(code=code):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_engine_timeout(
                    groups, events, SPLIT_SIZE="8", HALF_ENGINE_TIMEOUT="1",
                    HALF_EXIT_CODE=code, HALF_FAULT_SIZE="2", HALF_TIMEOUT_EVENTS="\n".join(map(json.dumps, half_events)))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("CalledProcessError", result.stderr)
                out = self.root / "coverage/source-gate"
                self.assertEqual(len(list(out.glob("*.half00.execution.json"))), 1)
                self.assertFalse(list(out.glob("*.half000.execution.json")))
                if code == "124":
                    classification, = out.glob("*.half00.timeout.json")
                    self.assertEqual(json.loads(classification.read_text())["classification"], "recorded_failure")
                self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_engine_fault_with_generic_exit_one_recovers_with_auditable_halves(self):
        groups = self.prepare_timeout_groups()
        for message in sorted(RUNNER.ENGINE_SHUTDOWN_ERRORS):
            with self.subTest(message=message):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                events = self.engine_timeout_events(message) + [{"type": "done", "success": False}]
                result = self.run_engine_timeout(groups, events, SPLIT_EXIT_CODE="1")
                self.assertEqual(result.returncode, 0, result.stderr)
                out = self.root / "coverage/source-gate"
                original, = out.glob("*.initial.jsonl")
                index = original.name.split('.')[0]
                self.assertEqual(json.loads((out / f"{index}.timeout.json").read_text()), {
                    "classification": "engine_shutdown_fault", "exit_code": 1, "report": original.name})
                self.assertEqual(json.loads((out / f"{index}.execution.json").read_text())["exit_code"], 1)
                for part in (0, 1):
                    attempt = json.loads((out / f"{index}.half{part}.execution.json").read_text())
                    self.assertEqual(attempt["exit_code"], 0)
                self.assertEqual(json.loads((out / "execution.json").read_text())["status"], "COMPLETE")

    def test_generic_exit_one_without_engine_fault_never_recovers(self):
        groups = self.prepare_timeout_groups()
        engine = self.engine_timeout_events("Shell subprocess crashed with segmentation fault.")
        for events, needle in (
            ([], "CalledProcessError"),
            ([{"type": "done", "success": True}], "CalledProcessError"),
            (engine + [{"type": "testDone", "testID": 2, "result": "failure"}], "recorded a failure"),
            (self.engine_timeout_events("getSourceReport: unknown error"), "recorded a failure"),
        ):
            with self.subTest(events=events):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_engine_timeout(groups, events, SPLIT_EXIT_CODE="1")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(needle, result.stderr)
                out = self.root / "coverage/source-gate"
                original, = out.glob("*.initial.jsonl")
                self.assertTrue(original.with_name(original.name.replace(".initial.jsonl", ".timeout.json")).is_file())
                self.assertFalse(list(out.glob("*.half*.jsonl")))
                self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_isolated_single_file_engine_fault_retries_exactly_once(self):
        target = "test/services/rotating_log_file_test.dart"
        groups = self.prepare_timeout_groups()  # live tree: directory_groups mode
        events = self.engine_timeout_events("Shell subprocess crashed with segmentation fault.")
        for code in ("1", "124"):
            with self.subTest(code=code):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                for marker in self.root.glob("**/single-fault-count"):
                    marker.unlink()
                result = self.run_gate(
                    SINGLE_FAULT=target, SPLIT_EXIT_CODE=code,
                    BEFORE_TIMEOUT="\n".join(json.dumps(event) for event in events),
                    FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1")
                self.assertEqual(result.returncode, 0, result.stderr)
                out = self.root / "coverage/source-gate"
                index = groups.index([target])
                self.assertEqual(json.loads((out / f"{index}.timeout.json").read_text())["classification"],
                                 "engine_shutdown_fault")
                self.assertEqual(json.loads((out / f"{index}.retry.execution.json").read_text())["exit_code"], 0)
                self.assertEqual((out / f"{index}.jsonl").read_bytes(), (out / f"{index}.retry.jsonl").read_bytes())
                self.assertEqual(json.loads((out / "execution.json").read_text())["status"], "COMPLETE")
        shutil.rmtree(self.root / "coverage", ignore_errors=True)
        for marker in self.root.glob("**/single-fault-count"):
            marker.unlink()
        refused = self.run_gate(
            SINGLE_FAULT=target, SINGLE_FAULT_TIMES="2", SPLIT_EXIT_CODE="1",
            BEFORE_TIMEOUT="\n".join(json.dumps(event) for event in events),
            FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(f"engine shutdown fault timed out for file {target}", refused.stderr)
        self.assertIn("single-file retry limit reached", refused.stderr)
        self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_single_file_pure_timeout_retries_once_then_reports_infra_timeout(self):
        target = "test/services/rotating_log_file_test.dart"
        groups = self.prepare_timeout_groups()
        index = groups.index([target])
        recovered = self.run_gate(
            SINGLE_FAULT=target, SPLIT_EXIT_CODE="124", BEFORE_TIMEOUT="",
            FIXTURE_GROUPS=str(len(groups)), YUELINK_COVERAGE_MAX_WORKERS="1")
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertNotIn("infra-timeout", recovered.stderr)
        out = self.root / "coverage/source-gate"
        self.assertEqual(json.loads((out / f"{index}.retry.execution.json").read_text())["exit_code"], 0)
        shutil.rmtree(self.root / "coverage", ignore_errors=True)
        for marker in self.root.glob("**/single-fault-count"):
            marker.unlink()
        refused = self.run_gate(
            SINGLE_FAULT=target, SINGLE_FAULT_TIMES="2", SPLIT_EXIT_CODE="124",
            BEFORE_TIMEOUT="", FIXTURE_GROUPS=str(len(groups)),
            YUELINK_COVERAGE_MAX_WORKERS="1")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("infra-timeout", refused.stderr)
        self.assertNotIn("recorded a failure", refused.stderr)
        self.assertNotIn("engine shutdown fault", refused.stderr)
        self.assertFalse((self.root / "coverage/lcov.info").exists())

    def test_declaration_weight_isolates_a_heavy_file(self):
        timing = self.root / "test/timing"
        timing.mkdir()
        (timing / "a_test.dart").write_text("void main() {}\n")
        (timing / "b_test.dart").write_text("void main() {}\n")
        heavy = "void main() {\n" + "".join(
            f"  test('case {i}', () {{}});\n" for i in range(8)) + "}\n"
        (timing / "heavy_test.dart").write_text(heavy)
        subprocess.run(["git", "add", "test"], cwd=self.root, check=True)
        self.commit_fixture(self.root, "timing weight corpus")
        inventory = RUNNER.partition(self.root)
        light = ["test/timing/a_test.dart", "test/timing/b_test.dart"]
        heavy_path = "test/timing/heavy_test.dart"
        self.assertIn(light + [heavy_path], RUNNER.directory_groups(inventory))
        weighted = RUNNER.directory_groups(inventory, self.root)
        self.assertIn(light, weighted)
        self.assertIn([heavy_path], weighted)
        self.assertNotIn(light + [heavy_path], weighted)
        with patch.object(RUNNER, "PLAN", self.plan_path), \
                patch.object(RUNNER, "GROUPED_PLAN_SHA256", self.grouped_digest):
            _plan, groups, mode, _path = RUNNER.execution_plan(self.root, inventory)
        self.assertEqual(mode, "directory_groups")
        self.assertEqual(groups, weighted)

    def test_timeout_halves_must_each_have_terminal_and_coverage(self):
        self.admitted_singleton_corpus()
        for fault in ("HALF_MISSING_COVERAGE", "HALF_MISSING_DONE"):
            with self.subTest(fault=fault):
                shutil.rmtree(self.root / "coverage", ignore_errors=True)
                result = self.run_directory_groups(SPLIT_TIMEOUT="once", YUELINK_COVERAGE_MAX_WORKERS="1", **{fault: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.root / "coverage/lcov.info").exists())


if __name__ == "__main__":
    unittest.main()
