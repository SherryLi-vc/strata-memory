# E03 安装兼容验收复跑

依据 `docs/设计/E03/install-compatibility.md` @ `3ca2bb56b57b0659d0023c08d73c101ca87e9a0c`，独立审核同笔提交。代码仅增加验收工具与测试，不修改产品、依赖或 CI。最终结果见 handoff.md 与 evidence/manifest.json。

## 干净安装

从本仓执行（解释器需已存在，输出目录必须新建）：

```sh
python3 scripts/accept_install/run.py --python /absolute/python3.12 --output /absolute/new-e03-run
```

runner 为每次运行创建 build/base/remote 三个独立 venv；构建 wheel、安装、pip check/freeze、仓外导入检查、旧配置、CLI、真实 stdio 与 hashing 探针。安装需要包索引网络；可用 `--wheelhouse /absolute/wheels` 改为离线依赖安装。该选项的端到端离线 wheelhouse 场景本次未测，不等同于已经验证的运行时断网。所有子进程带超时，输出目录不清理、不覆盖。

退出 0 表示所有检查通过，1 表示存在失败，2 表示 blocked/前置条件缺失。当前语义模型项固定 blocked，runner 的 2 不能报告成“全通过”。本工具没有接入真实模型验收入口；未来需先补设计审核。`probe.py` 只能在 runner 注入的 guard 下工作，无 guard 退出 2 且不创建 palace。

运行网络隔离为 Python socket hook，覆盖 Python connect/connect_ex/sendto/getaddrinfo；自检日志与正式流量日志分开。CLI 与 stdio 进程入口检查 guard 模块，真实 workload 零事件才可通过。**此证据不证明 native 库、其他进程、真实语义模型无出站**。仅 hashing 合成文本，无密钥、无真实用户库、无模型下载和付费调用。

## 契约与恢复测试

安装 pytest、pytest-asyncio 与基线 remote 依赖到自己的隔离测试环境，然后运行：

```sh
/path/to/own-venv/bin/python -m pytest tests/test_install_contracts.py tests/test_migrate_v02.py tests/test_recovery.py tests/test_embedding_providers.py -q
/path/to/own-venv/bin/python -m pytest -q
```

完整回归部分用例绑定临时 loopback 端口，需要宿主许可。安装矩阵仅用 stdio，不占服务端口。所有数据均临时合成。迁移/恢复单测从源码导入，安装探针从 wheel 导入，证据不会把两者混称。

当前保留严格失败 `test_markdown_dry_run_does_not_create_database`，不能加 xfail、删断言或修改阈值来过门。不是完整 suite green 的交付。修复建议见 public-fix-request.md，E00 处理后需重跑。

## 回滚与证据

撤销 E03 新增工具/测试可按 READY 列出的实现提交逆序 revert，不涉及数据 schema 改动。真实库不得以旧快照覆盖；受支持恢复要求当前权威源可读，新目标无凭据且禁用。安装 venv 和合成库保留在本角色 runs 目录，不进 Git、不交给 E00。

归档保留每轮失败与最终日志，manifest 列命令、退出码、实际源码版本、环境和文件 SHA256。第一次工具红灯是开发过程证据；最终源码测试另列。来源不明/未跑的版本一律 not_tested。恢复流程与 Gate B 仍由 E00/E01 独立集成复验。
