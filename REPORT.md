# 发布产物体积预算检查

`scripts/check_artifact_size_budget.py` 离线对比基线与候选，按文件检查字节和百分比增长。两个上限可单独使用，也可同时使用。等于上限通过，任一超限退出 1，输入无效或缺件退出 2。未修改发布流程。

清单示例为 `{"artifacts":{"YueLink-1.2.3-ios.ipa":{"size":1000000}}}`。候选目录仅检查基线列出的文件，候选清单要求产物集合一致。版本可变，平台、架构和大小写须匹配。运行示例为 `python3 scripts/check_artifact_size_budget.py --baseline previous.json --candidate dist/ --max-growth-bytes 50000 --max-growth-percent 3.5 --json`。

## 提交前验证

从工作树根目录执行以下验证命令。macOS 定向测试 14 项和 22 个子用例通过。Ubuntu 24.04 断网容器中 11 项检查器测试全部通过。开关测试 8 项通过，防冻结检查新增、增长、过期均为零。Ruff、Pyright、Gitleaks 和暂存差异检查通过。

仓库离线门禁结束码为 0。unittest 共 957 项，通过 947 项，跳过 10 项（7 项需要 PowerShell，3 项需要私有源码）。公开构建自检、机器人名称检查、actionlint 和 ShellCheck 通过。

```sh
ruff format scripts/check_artifact_size_budget.py tests/test_artifact_size_budget.py
ruff check scripts/check_artifact_size_budget.py tests/test_artifact_size_budget.py
ruff format --check scripts/check_artifact_size_budget.py tests/test_artifact_size_budget.py
pyright --pythonpath "$(command -v python3)" scripts/check_artifact_size_budget.py tests/test_artifact_size_budget.py
TZ=UTC python3 -m pytest -q tests/test_artifact_size_budget.py tests/test_policy_discovery_contract.py --tb=short
docker run --rm --network none -e TZ=UTC -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD/scripts:/repo/scripts:ro" -v "$PWD/tests:/repo/tests:ro" -w /repo ylci-diag:ubuntu2404-openssl python3 -m pytest -p no:cacheprovider -q tests/test_artifact_size_budget.py --tb=short
set -eo pipefail
python3 -m unittest discover -s scripts -p 'test_check_flag_manifest.py' -v 2>&1 | tail -4
python3 scripts/check_flag_manifest.py
python3 scripts/antifreeze_lint.py --git-owned --summary-json
mkdir -p .lane
nohup env TZ=UTC GITHUB_ACTIONS=true YUELINK_SOURCE="$PWD" YUELINK_SRC="$PWD" sandbox-exec -p "(version 1)(allow default)(deny file-read* (with errno 2) (subpath \"$HOME/Projects/yueto/yuelink\"))" scripts/check-policy.sh ci >.lane/policy.log 2>&1 </dev/null &
policy_pid=$!
echo "$policy_pid" >.lane/policy.pid
wait "$policy_pid"
GITLEAKS_BIN="$(command -v gitleaks)" python3 scripts/gitleaks_scan.py --json
git diff --cached --check
```

末行指向代码与测试提交，已用 `git verify-commit HEAD` 验签。报告另作签名提交。

LANE-DONE db6e5f5fca240fe9ce786387f94c5b8b583b973e
