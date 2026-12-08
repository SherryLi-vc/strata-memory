# E03 实现独立审查

- 日期：2026-12-08（Asia/Shanghai）。
- 审核人：独立子代理 `/root/e11_design_review`，用户授权本次 E11 审查角色；非实现作者。
- 仓库：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E03/strata-memory-dev`；分支 `engineer/e03`。
- 实现审查 SHA：`87969b4d449ed9e8ba5758828a36c49b6c5cc873`。
- 设计与设计审核 SHA：`3ca2bb56b57b0659d0023c08d73c101ca87e9a0c`。
- 范围：`scripts/accept_install/{run,probe,network_guard}.py`、`tests/test_install_contracts.py`，以及截至审查时完成的 E03 日志。未修改代码或运行产品测试。

## 结论

**needs_changes：发现一项重要实现问题，应修复并补反例测试后交回。** 安装探针正常由 runner 启动时的现有成功证据未被该问题否定，但修复后必须重新绑定源码与测试证据。E03 尚不能标完整验收：Markdown dry-run 产品缺陷仍在，I06 真实语义 embedding 无出站仍 blocked。本报告不替代 E00 集成与 E01 复核。

## R1：独立探针缺少 guard 时继续执行模型调用（重要、需修复）

位置：`scripts/accept_install/probe.py:37`、`:49`、`:80`。

设计把 probe.py 定义为独立接口，要求基础运行始终阻止网络且不下载新模型。实际直接运行时，`installed()` 中缺少 `network_guard` 的断言由 `check()` 捕获，仅记 fail；随后仍构造 `LocalEmbeddingProvider` 并执行 `embed()`。同样，检测到 fastembed/sentence-transformers 等运行时也只是记 fail 后继续。在装有 local extra 的解释器中直接执行且未设置 hash 时，真实实现可能尝试下载模型/联网。整体最后返回非零不能撤销已经发生的出站。

要求：在任何 Strata/模型工作前验证受控 guard 已实际安装及必要的隔离运行条件，缺失时立即写明确失败结果并退出，不继续执行。使独立入口安全失败；增加无 guard 的直接子进程回归，证明没有进行产品/模型调用、没有创建运行 palace。保留原始失败与修复后证据。正常 runner 注入环境路径也需复跑，确认没有破坏 base/remote 与 stdio。

## 已知产品阻断（不是本次新增工具的修复所有权）

`test_markdown_dry_run_does_not_create_database` 在本地定向日志中失败；dry-run 会初始化库，违反设计的“不写”判据。应保留失败并向 E00 提交公共修复建议，不能删除断言或降低验收阈值。不授权 E03 修改公共产品文件。

## 其余核查

- runner 创建不存在输出目录，独立 build/base/remote venv；wheel 安装、pip check/freeze、安装与运行网络阶段分开。命令失败优先于 blocked，无“失败算通过”的聚合问题。
- allowlist 环境去除继承凭据、代理、STRATA/PYTHONPATH 配置；运行时只加入 guard 路径及合成 palace。事件只记录类型与 pid，不记录正文、域名或密钥。明确 Python hook 不能证明 native 模型无出站，I06 未假通过。
- runner 超时杀自己创建的进程组；无删除外部目录或终止其他工程师服务逻辑。
- stdio 使用真实子进程与 MCP 握手，工具名与基线列表对照；CLI doctor 解析健康状态，不只看退出码。
- 合成旧库 SQL 独立于当前 DDL，包含 FTS 数据；升级数量/状态/来源/usage 与检索有断言；异常升级与未来 schema 的逻辑快照不变。未把合成 schema 2 宣称为所有历史版本。
- 缺依赖测试是独立 `-S` 负向场景，不会将 base/remote 安装失败改成 pass。

## 审查时可见证据

- `../runs/python-3.11-01/report.json` 与 `../runs/python-3.12-01/report.json`：均绑定实现 SHA `87969b4d449ed9e8ba5758828a36c49b6c5cc873`，build/base/remote 安装、probe 与 network 检查 pass；semantic-local-no-egress 为 blocked，整体退出码 2。
- `../contracts-second.log`：1 failed / 11 passed，失败为上述 dry-run 不写断言。
- `../full-regression-01.log`：5 failed / 369 passed / 1 error。此为已存在失败运行，后续重跑不应覆盖原证据；作者须在最终报告区分 HTTP 环境/依赖失败与产品失败，不可只给定向测试摘要。本审查未把尚未完成的后续运行计为通过。

以上相对路径均相对本仓库。作者的最终 handoff 应携带完整脱敏日志、命令/退出码及实际测试 SHA；后续修复与验证记录可追加单独文件或文档段落，不能回改本次审查对象 SHA 冒充审查了未来代码。
