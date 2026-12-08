---
title: "E01 PC10独立UAT"
date: 2026-12-08
type: engineering-assignment
---
# E01

岗位：PC10独立UAT。一名工程师独立认领本文件。

## Goal Capsule

补齐 U01–U17 证据矩阵，独立判定 M1。

依据：PC-10 / U01–U17。开工条件：立即开始；最终结论等待 E02/E03/E12。

## Baseline

主仓绝对路径：`/Users/vizhangkk/Desktop/strata memory/strata-memory-dev`。代码起点 `125ea91c624671170fc87e308d307ae5e78c56a2`；本派工文档版本见仓外交付副本 `HANDOFF.json`（提交后生成），其清单带文档哈希。正式制度：主仓 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。先读本文件、`00-协调与开工.md`、该制度指定版本。

材料位于工作区根 `/Users/vizhangkk/Desktop/strata memory`，准确文件名及SHA256见 `sources.json`；附件是规划输入，不自行授予云调用、下载模型、生产访问或发布权限。现有完整回归为363项通过，仅对应上述代码基线。

## Workspace

你的独立开发目录：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E01/strata-memory-dev`，分支 `engineer/e01`；E04 的独立Bench目录见下。目录由认领者建立，不在主仓执行checkout/reset，不让多人共用一个Git工作目录。使用完整本地clone（不使用shared/alternates）；初始化方式见总说明。只对自己的合成数据库、venv、服务和日志有管理权。

## Scope and Ownership

新增 tests/uat_pc10/、scripts/uat_pc10/、docs/测试/E01/；不修改产品代码。

新增模块路径是本次建议落点，设计审核后才创建。所有任务各自拥有 `docs/设计/E01/`、`docs/测试/E01/` 与任务报告；不改其他工程师目录。越界需求交 E00，不能通过“顺手重构”扩大改动。

## Implementation Units

读取历史证据逐条标出 pass/partial/blocked；增加多进程同库竞争、提交后强制退出/重启、删除与恢复、吊销/刷新边界、索引故障测试；真实 Paperclip 场景由 E12 执行，交叉审核其证据。

先提交包含接口、输入输出、错误码、数据流、依赖、兼容和测试方案的设计，交 E11 审核后再实施。可以先做独立fixture和设计；依赖未冻结时不猜公共接口。功能实现、单元测试、集成测试、文档证据分别可追溯。

## Verification Contract

20 个独立进程同 key 仅一条，异 payload 冲突；崩溃无半写；旧删 key 不重建；每个 U 项有输入、断言、运行版本、结果。不能用线程测试代替多进程，也不能把任意报错当隔离成功。

参考现有命令：`PYTHONPATH=. /tmp/strata-explore-venv/bin/pytest -q`（该解释器仅本机当前可用；交付必须记录自己的隔离环境）；新增模块先定向测试，最终集成回归由 E00 运行。独立测试不得改低阈值以通过。失败留失败证据和修复建议。

## Definition of Done

交回设计与审查SHA、实现SHA、变更文件清单、定向测试/集成测试日志、环境与数据指纹、已知限制及回滚方法。交接报告存自己分支 `docs/测试/E01/handoff.md`，提交可cherry-pick的SHA给E00；不要自行合并主仓。任务完整验收且集成后才记完成；只有mock时明确标mock。每次进度报告给出已验收项/总项与百分比、阻塞项和下一步，不用测试数量代表项目进度。

## Reading

tests/test_remote_faults.py；tests/test_recovery.py；docs/integrations/paperclip.md
