---
title: "E05 共享MIR与权限契约"
date: 2026-12-08
type: engineering-assignment
---
# E05

岗位：共享MIR与权限契约。一名工程师独立认领本文件。

## Goal Capsule

冻结算法、DGM 与模型共同使用的数据、证据、权限版本契约。

依据：SAE-00/01 / MM-00 / DGM共享接口。开工条件：立即开始；先设计评审，后契约实现。

## Baseline

主仓绝对路径：`/Users/vizhangkk/Desktop/strata memory/strata-memory-dev`。代码起点 `125ea91c624671170fc87e308d307ae5e78c56a2`；本派工文档版本见仓外交付副本 `HANDOFF.json`（提交后生成），其清单带文档哈希。正式制度：主仓 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。先读本文件、`00-协调与开工.md`、该制度指定版本。

材料位于工作区根 `/Users/vizhangkk/Desktop/strata memory`，准确文件名及SHA256见 `sources.json`；附件是规划输入，不自行授予云调用、下载模型、生产访问或发布权限。现有完整回归为363项通过，仅对应上述代码基线。

## Workspace

你的独立开发目录：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E05/strata-memory-dev`，分支 `engineer/e05`；E04 的独立Bench目录见下。目录由认领者建立，不在主仓执行checkout/reset，不让多人共用一个Git工作目录。使用完整本地clone（不使用shared/alternates）；初始化方式见总说明。只对自己的合成数据库、venv、服务和日志有管理权。

## Scope and Ownership

新增 strata_memory/algorithms/contracts.py、tests/test_algorithm_contracts.py、docs/设计/E05/；数据库迁移与既有模型 contracts.py 修改由 E00 集成。

新增模块路径是本次建议落点，设计审核后才创建。所有任务各自拥有 `docs/设计/E05/`、`docs/测试/E05/` 与任务报告；不改其他工程师目录。越界需求交 E00，不能通过“顺手重构”扩大改动。

## Implementation Units

映射当前 schema5 与 MIR：kind、正交状态、scope、subject、双时态、关系、来源、模型信号；定义 candidate与fact、prediction区分；定义 principal/policy revision、返回前再鉴权接口；给 E06–E10 发布带SHA契约和合成fixture。

先提交包含接口、输入输出、错误码、数据流、依赖、兼容和测试方案的设计，交 E11 审核后再实施。可以先做独立fixture和设计；依赖未冻结时不猜公共接口。功能实现、单元测试、集成测试、文档证据分别可追溯。

## Verification Contract

非法枚举/NaN/伪审批/跨scope/悬空关系拒绝；旧NULL语义保持，不默认为新unknown；迁移设计含dry-run/备份/失败回滚；不凭hash或commit授予审批；旧远程schema兼容。

参考现有命令：`PYTHONPATH=. /tmp/strata-explore-venv/bin/pytest -q`（该解释器仅本机当前可用；交付必须记录自己的隔离环境）；新增模块先定向测试，最终集成回归由 E00 运行。独立测试不得改低阈值以通过。失败留失败证据和修复建议。

## Definition of Done

交回设计与审查SHA、实现SHA、变更文件清单、定向测试/集成测试日志、环境与数据指纹、已知限制及回滚方法。交接报告存自己分支 `docs/测试/E05/handoff.md`，提交可cherry-pick的SHA给E00；不要自行合并主仓。任务完整验收且集成后才记完成；只有mock时明确标mock。每次进度报告给出已验收项/总项与百分比、阻塞项和下一步，不用测试数量代表项目进度。

## Reading

strata_memory/storage/truth_store.py；strata_memory/governance/project_access.py；strata_memory/intelligence/contracts.py；SAE§3/16

## OpenRouter JEV Update

2026-12-08用户已选择OpenRouter `typesafe/jev-1.14`，账户充值5美元。此增量取代此前后端未确定的表述；详见主仓 `docs/规划/2026-12-08-OpenRouter-JEV接入与预算变更.md`，版本以增量分发清单为准。

追加Decision typed questions/answers、model/provider/revision、usage.cost、预算预留和权限版本契约；不将云JEV映射为本地0.8B/2B已验收。接口由E06/E07共用。

代码基线和原文件归属保持，新增范围先设计审核；真实调用等待受控凭据及预算保护，不因账户开通增加完成百分比。
