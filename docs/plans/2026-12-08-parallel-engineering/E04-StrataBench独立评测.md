---
title: "E04 StrataBench独立评测"
date: 2026-12-08
type: engineering-assignment
---
# E04

岗位：StrataBench独立评测。一名工程师独立认领本文件。

## Goal Capsule

建立可供其他记忆系统参加的独立评测原型，先验证基线质量。

依据：SM-006 / SAE-12 / PC-10质量 / MM-10评测协议。开工条件：立即开始。

## Baseline

主仓绝对路径：`/Users/vizhangkk/Desktop/strata memory/strata-memory-dev`。代码起点 `125ea91c624671170fc87e308d307ae5e78c56a2`；本派工文档版本见仓外交付副本 `HANDOFF.json`（提交后生成），其清单带文档哈希。正式制度：主仓 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。先读本文件、`00-协调与开工.md`、该制度指定版本。

材料位于工作区根 `/Users/vizhangkk/Desktop/strata memory`，准确文件名及SHA256见 `sources.json`；附件是规划输入，不自行授予云调用、下载模型、生产访问或发布权限。现有完整回归为363项通过，仅对应上述代码基线。

## Workspace

你的独立开发目录：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E04/strata-memory-dev`，分支 `engineer/e04`；E04 的独立Bench目录见下。目录由认领者建立，不在主仓执行checkout/reset，不让多人共用一个Git工作目录。使用完整本地clone（不使用shared/alternates）；初始化方式见总说明。只对自己的合成数据库、venv、服务和日志有管理权。

## Scope and Ownership

独立目录 parallel-development/E04/stratabench（独立 Git 项目）；主仓仅交付 docs/测试/E04/ 报告，不向 Core 加依赖。

新增模块路径是本次建议落点，设计审核后才创建。所有任务各自拥有 `docs/设计/E04/`、`docs/测试/E04/` 与任务报告；不改其他工程师目录。越界需求交 E00，不能通过“顺手重构”扩大改动。

## Implementation Units

定义 versioned dataset/adapter/result 契约与可重复 runner；首批人工可核验中英混合30个当前/历史决策问题；冲突、删除、跨scope安全样本另设独立集合，不混入这30题分母；统一预算和固定seed；隔离训练/调参/验收集；为 LoCoMo/LongMemEval 留显式适配边界。

先提交包含接口、输入输出、错误码、数据流、依赖、兼容和测试方案的设计，交 E11 审核后再实施。可以先做独立fixture和设计；依赖未冻结时不猜公共接口。功能实现、单元测试、集成测试、文档证据分别可追溯。

## Verification Contract

决策集合≥27/30正确且当前有效性零错误按 PC 提案逐项报告，安全/删除集合单独报告且零泄漏；加入故意错误 adapter 证明评分器能判失败；记录 recall/nDCG适用条件、来源归因、时效、泄漏、延迟；现有 exact-marker 命中不能替代语义质量。真实数据集下载/许可核实单列，未运行不得宣称适配完成。

参考现有命令：`PYTHONPATH=. /tmp/strata-explore-venv/bin/pytest -q`（该解释器仅本机当前可用；交付必须记录自己的隔离环境）；新增模块先定向测试，最终集成回归由 E00 运行。独立测试不得改低阈值以通过。失败留失败证据和修复建议。

## Definition of Done

交回设计与审查SHA、实现SHA、变更文件清单、定向测试/集成测试日志、环境与数据指纹、已知限制及回滚方法。交接报告存自己分支 `docs/测试/E04/handoff.md`，提交可cherry-pick的SHA给E00；不要自行合并主仓。任务完整验收且集成后才记完成；只有mock时明确标mock。每次进度报告给出已验收项/总项与百分比、阻塞项和下一步，不用测试数量代表项目进度。

## Reading

docs/测试/2026-12-08-pc10-baseline；总体路线§10；SAE§19

## OpenRouter JEV Update

2026-12-08用户已选择OpenRouter `typesafe/jev-1.14`，账户充值5美元。此增量取代此前后端未确定的表述；详见主仓 `docs/规划/2026-12-08-OpenRouter-JEV接入与预算变更.md`，版本以增量分发清单为准。

为MM-05-OR/MM-10-OR建立规则/Null/在线JEV固定标签对照；分类macro-F1、重要记忆recall、适用校准/延迟/成本单列。使用E00统一运行结果，不自行重复付费；PC30题和模型专项集仍分开。

代码基线和原文件归属保持，新增范围先设计审核；真实调用等待受控凭据及预算保护，不因账户开通增加完成百分比。
