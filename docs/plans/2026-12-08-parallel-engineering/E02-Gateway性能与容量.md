---
title: "E02 Gateway性能与容量"
date: 2026-12-08
type: engineering-assignment
---
# E02

岗位：Gateway性能与容量。一名工程师独立认领本文件。

## Goal Capsule

分层量化 Core、remote 与真实 Gateway 的延迟和资源瓶颈。

依据：PC-10 §13.2 / SM-003。开工条件：立即开始；真实 Gateway 时段与 E12 协调。

## Baseline

主仓绝对路径：`/Users/vizhangkk/Desktop/strata memory/strata-memory-dev`。代码起点 `125ea91c624671170fc87e308d307ae5e78c56a2`；本派工文档版本见仓外交付副本 `HANDOFF.json`（提交后生成），其清单带文档哈希。正式制度：主仓 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。先读本文件、`00-协调与开工.md`、该制度指定版本。

材料位于工作区根 `/Users/vizhangkk/Desktop/strata memory`，准确文件名及SHA256见 `sources.json`；附件是规划输入，不自行授予云调用、下载模型、生产访问或发布权限。现有完整回归为363项通过，仅对应上述代码基线。

## Workspace

你的独立开发目录：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E02/strata-memory-dev`，分支 `engineer/e02`；E04 的独立Bench目录见下。目录由认领者建立，不在主仓执行checkout/reset，不让多人共用一个Git工作目录。使用完整本地clone（不使用shared/alternates）；初始化方式见总说明。只对自己的合成数据库、venv、服务和日志有管理权。

## Scope and Ownership

新增 scripts/bench_gateway/、tests/test_bench_gateway.py、docs/测试/E02/；产品性能修复仅提交建议给 E00。

新增模块路径是本次建议落点，设计审核后才创建。所有任务各自拥有 `docs/设计/E02/`、`docs/测试/E02/` 与任务报告；不改其他工程师目录。越界需求交 E00，不能通过“顺手重构”扩大改动。

## Implementation Units

复用合成数据生成思路；1k/10k × 5/20 并发，冷/热分开，固定请求集与重复次数；通过实际 Gateway 测量 E2E；区分成功、429、503、超时，不把拒绝计为快速成功。

先提交包含接口、输入输出、错误码、数据流、依赖、兼容和测试方案的设计，交 E11 审核后再实施。可以先做独立fixture和设计；依赖未冻结时不猜公共接口。功能实现、单元测试、集成测试、文档证据分别可追溯。

## Verification Contract

报告 p50/p95、错误率、吞吐、CPU/RSS/磁盘、索引覆盖、截断、样本数、硬件/模型/配置与原始脱敏数据；Core warm 10k/5 的建议500ms门槛单独判定；超标定位并登记，不擅改门槛。

参考现有命令：`PYTHONPATH=. /tmp/strata-explore-venv/bin/pytest -q`（该解释器仅本机当前可用；交付必须记录自己的隔离环境）；新增模块先定向测试，最终集成回归由 E00 运行。独立测试不得改低阈值以通过。失败留失败证据和修复建议。

## Definition of Done

交回设计与审查SHA、实现SHA、变更文件清单、定向测试/集成测试日志、环境与数据指纹、已知限制及回滚方法。交接报告存自己分支 `docs/测试/E02/handoff.md`，提交可cherry-pick的SHA给E00；不要自行合并主仓。任务完整验收且集成后才记完成；只有mock时明确标mock。每次进度报告给出已验收项/总项与百分比、阻塞项和下一步，不用测试数量代表项目进度。

## Reading

scripts/pc10_baseline.py；docs/测试/2026-12-08-pc10-baseline；strata_memory/remote/server.py
