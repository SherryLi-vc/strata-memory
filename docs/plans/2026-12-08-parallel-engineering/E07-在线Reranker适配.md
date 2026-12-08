---
title: "E07 在线Reranker适配"
date: 2026-12-08
type: engineering-assignment
---
# E07

岗位：在线Reranker适配。一名工程师独立认领本文件。

## Goal Capsule

实现可选 rerank adapter 的离线契约与可控传输，准备真实调用。

依据：MM-02 / MM-03前置。开工条件：立即设计及mock样本；实现等待 E06 接口冻结。

## Baseline

主仓绝对路径：`/Users/vizhangkk/Desktop/strata memory/strata-memory-dev`。代码起点 `125ea91c624671170fc87e308d307ae5e78c56a2`；本派工文档版本见仓外交付副本 `HANDOFF.json`（提交后生成），其清单带文档哈希。正式制度：主仓 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。先读本文件、`00-协调与开工.md`、该制度指定版本。

材料位于工作区根 `/Users/vizhangkk/Desktop/strata memory`，准确文件名及SHA256见 `sources.json`；附件是规划输入，不自行授予云调用、下载模型、生产访问或发布权限。现有完整回归为363项通过，仅对应上述代码基线。

## Workspace

你的独立开发目录：`/Users/vizhangkk/Desktop/strata memory/parallel-development/E07/strata-memory-dev`，分支 `engineer/e07`；E04 的独立Bench目录见下。目录由认领者建立，不在主仓执行checkout/reset，不让多人共用一个Git工作目录。使用完整本地clone（不使用shared/alternates）；初始化方式见总说明。只对自己的合成数据库、venv、服务和日志有管理权。

## Scope and Ownership

拥有 strata_memory/intelligence/providers/reranker.py、tests/test_reranker_provider.py、docs/设计/E07/；不改recall.py，集成由E00。

新增模块路径是本次建议落点，设计审核后才创建。所有任务各自拥有 `docs/设计/E07/`、`docs/测试/E07/` 与任务报告；不改其他工程师目录。越界需求交 E00，不能通过“顺手重构”扩大改动。

## Implementation Units

明确request/response schema、候选ID映射、批次/长度/token限制、超时、重试和成本记录；使用注入HTTP传输测试；只重排已获授权且有效候选；秘密引用配置，不硬编码凭据。

先提交包含接口、输入输出、错误码、数据流、依赖、兼容和测试方案的设计，交 E11 审核后再实施。可以先做独立fixture和设计；依赖未冻结时不猜公共接口。功能实现、单元测试、集成测试、文档证据分别可追溯。

## Verification Contract

乱序/重复/缺失ID、NaN/越界分数、空响应、429/5xx/超时均不引入新事实或越权候选；关闭无调用；失败保留已验证基线顺序。真实 SiliconFlow 调用待受控凭据及费用边界具备，mock完成不等于MM-02全部完成。

参考现有命令：`PYTHONPATH=. /tmp/strata-explore-venv/bin/pytest -q`（该解释器仅本机当前可用；交付必须记录自己的隔离环境）；新增模块先定向测试，最终集成回归由 E00 运行。独立测试不得改低阈值以通过。失败留失败证据和修复建议。

## Definition of Done

交回设计与审查SHA、实现SHA、变更文件清单、定向测试/集成测试日志、环境与数据指纹、已知限制及回滚方法。交接报告存自己分支 `docs/测试/E07/handoff.md`，提交可cherry-pick的SHA给E00；不要自行合并主仓。任务完整验收且集成后才记完成；只有mock时明确标mock。每次进度报告给出已验收项/总项与百分比、阻塞项和下一步，不用测试数量代表项目进度。

## Reading

strata_memory/intelligence/contracts.py；MM V2.1§4；strata_memory/pipeline/recall.py

## OpenRouter JEV Update

2026-12-08用户已选择OpenRouter `typesafe/jev-1.14`，账户充值5美元。此增量取代此前后端未确定的表述；详见主仓 `docs/规划/2026-12-08-OpenRouter-JEV接入与预算变更.md`，版本以增量分发清单为准。

岗位扩展为在线模型适配，优先新增JEV，再推进原Reranker。独占新增 strata_memory/intelligence/providers/openrouter_jev.py 与 tests/test_openrouter_jev.py；接 /api/alpha/decisions 而非chat/completions。严格验证noul/choice/score、模型版本和usage；预算/secret由E06契约控制。合成mock先行，真实运行由E00统一执行，凭据不进入工作副本。两adapter分提交，不以JEV取代Reranker。

代码基线和原文件归属保持，新增范围先设计审核；真实调用等待受控凭据及预算保护，不因账户开通增加完成百分比。
