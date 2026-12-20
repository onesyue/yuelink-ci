# 更新灰度与客户端支持策略

## 变更与验收

- `00fbeb6` 只接受未签名的稳定渠道 v1 候选，拒绝无效平台、制品和越界灰度比例。`--dry-run --json` 校验拟写入内容并隐藏盐值。`would_change` 表示计划变更，`changed` 表示已写入。无变更时保留原始字节。
- `48cd1ab` 每次附加都验证上一清单签名、最低版本和策略变更规则。保留策略源文件原始字节的 SHA-256 摘要，按键排序输出 UTF-8 JSON。相同策略可重复附加，已有输出仅在字节一致时复用。新文件通过同目录硬链接发布，拒绝覆盖冲突文件及符号链接。
- 本车道独占两个脚本及其测试。独立只读审阅通过，Ruff 和 Pyright 未报告问题。未部署。末行指向包含两项改动的签名源码提交，报告单独签名。

## 测试

新增用例 16 项全部通过。两个批次的相关套件在本机和 Linux 各通过 111 项，均无跳过。新增用例已计入套件。

```sh
# 最终验收，16/16
python3 -m unittest tests/test_update_rollout_dry_run.py tests/test_support_policy_idempotency.py

# 本机，依次为 89/89、22/22
python3 -m unittest tests/test_update_rollout_dry_run.py tests/test_apply_update_rollout.py tests/test_release_preflight_diagnostics.py tests/test_update_manifest_verifier.py
python3 -m unittest tests/test_support_policy_idempotency.py tests/test_attach_client_support_policy.py tests/test_client_support_policy.py

# Linux，依次为 89/89、22/22
docker run --rm --network none -e TZ=UTC -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD:/repo:ro" -w /repo ylci-diag:ubuntu2404-openssl python3 -m unittest tests/test_update_rollout_dry_run.py tests/test_apply_update_rollout.py tests/test_release_preflight_diagnostics.py tests/test_update_manifest_verifier.py
docker run --rm --network none -e TZ=UTC -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD:/repo:ro" -w /repo ylci-diag:ubuntu2404-openssl python3 -m unittest tests/test_support_policy_idempotency.py tests/test_attach_client_support_policy.py tests/test_client_support_policy.py
```

修复前两项单测分别复现了预演参数被拒和重复执行报文件已存在。两项均已在最终验收中通过。

```sh
# 修复前各 0/1
python3 -m unittest tests.test_update_rollout_dry_run.RolloutPreviewTests.test_preview_and_apply_agree_at_both_bounds
python3 -m unittest tests.test_support_policy_idempotency.SupportPolicyIdempotencyTests.test_repeating_the_command_or_reattaching_preserves_exact_output
# 灰度首轮回归，22/22，随后补入自定义校验器用例
python3 -m unittest tests/test_update_rollout_dry_run.py tests/test_apply_update_rollout.py
```

LANE-DONE 48cd1abb14ae22048df46a4b79c7c27bb0085384
