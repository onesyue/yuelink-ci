# 桌面打包与签名预检

基线为 `yuelink-ci` 的 `cbd49844`。只交付到 `lane/codex-ylci-w7-desktop-bundle-lint`。

- 桌面核心探针启动前，核对当前版本的 macOS DMG、Windows 便携 ZIP 和安装程序、Linux AppImage。拒绝旧版、额外文件、大小写不符、空文件和软链接。Windows 媒体探针也按当前版本选包。
- 图标检查按平台核对复制命令与后续比对，拒绝注释掉的命令、吞掉失败的调用及重复或错平台的样本。补查 Windows 资源修饰符、空图标声明和带选项的 Linux 复制命令。
- 稳定版预检检查凭证组是否齐全，构建步骤另查空白值及无效的 macOS 签名身份。仍支持未配置证书时的 macOS 临时签名、Windows 无签名和 Linux 无签名。公证需要完整的 Developer ID 配置。

## 提交前验证

从工作树根执行以下命令。Ubuntu 24.04 使用当前改动的隔离副本。与公开 CI 一致，未挂载私有源码。签名测试使用本地替身，没有签署或发布客户端。

```sh
python3 -m pytest -q tests/test_packaging_icons.py tests/test_desktop_packaging.py --tb=short
python3 -m unittest discover -s scripts -p 'test_check_flag_manifest.py' -v
python3 scripts/check_flag_manifest.py
GITHUB_ACTIONS=true YUELINK_SOURCE="$PWD" YUELINK_SRC="$PWD" sandbox-exec -p "(version 1)(allow default)(deny file-read* (with errno 2) (subpath \"$HOME/Projects/yueto/yuelink\"))" scripts/check-policy.sh ci
python3 scripts/test-reconcile-yuelink-pin.py
python3 scripts/check_packaging_icons.py --json
python3 scripts/antifreeze_lint.py --git-owned --summary-json
pyright --pythonpath "$(command -v python3)" scripts/check_packaging_icons.py scripts/stable_preflight.py tests/test_desktop_packaging.py tests/test_packaging_icons.py tests/test_windows_release_signing.py
curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --tlsv1.2 --connect-timeout 5 --max-time 30 --retry 2 --retry-all-errors "$(python3 scripts/brand_literals.py URL_UPDATE_MANIFEST)" -o .lane/live.json
python3 scripts/verify-update-manifest.py .lane/live.json
```

macOS 作者门禁通过，开关测试 8 项通过，unittest 896 项通过、10 项跳过（7 项 PowerShell、3 项私有源码）。定向测试 17 项、独立脚本测试 16 项通过。图标检查扫描 91 个文件、10 个输入路径和 8 个比对样本。防冻结检查新增、增长、过期项均为零。项目 Python 环境下 Pyright 无报错或警告。线上签名清单 1.3.258 验证通过。

Ubuntu 24.04 容器使用 UTC、Python 3.12、PyYAML 6.0.3 和 PowerShell 7.7.1。工作流自检、机器人名称检查、actionlint 1.7.12 与 ShellCheck 0.11.0 均通过。

```sh
python3 scripts/check_flag_manifest.py
./sync-build.sh --check
python3 scripts/check_bot_handle.py
actionlint .github/workflows/*.yml
shellcheck --severity=warning ./*.sh scripts/*.sh
python3 -m pytest -q -rs --tb=short
```

pytest 全量收集 1,085 项。首轮通过 975 项，跳过 4 项，55 项失败、51 项报错。补齐 GPG、ssh-keygen、jq、gh 并允许 PowerShell 加载归档模块后，按失败用例标识重跑 106 项，85 项通过。再补齐 curl 后剩余 21 项全部通过。两轮均使用下列命令，failed 数组分别取上轮的失败和报错用例。

```sh
mapfile -t failed </opt/failed.txt
PYTHONPATH="$PWD/tests:$PYTHONPATH" python3 -m pytest -q -ra --tb=short "${failed[@]}"
```

同一份代码合计 1,081 项通过，含全部 7 项 Windows 签名测试。4 项跳过中，Bash 3 用例已在 macOS 通过，另外 3 项需要私有源码或历史记录。

暂存差异检查和 Gitleaks 8.30.1 扫描均通过。

```sh
git diff --cached --check
git checkout-index --all --force --prefix="$PWD/.lane/mirror/"
GITLEAKS_BIN="$(command -v gitleaks)" GITLEAKS_ROOT="$PWD/.lane/mirror" python3 scripts/gitleaks_scan.py --json
```
