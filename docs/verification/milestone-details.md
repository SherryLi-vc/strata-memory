# M1 internal evidence terminology and recorded detail

This appendix retains the detailed milestone summary previously shown in the README. Internal labels identify work slices, not separate public products or additional acceptance. For an external overview, start with the [verification index](README.md). Historical results and exclusions are unchanged. “Independent” means separate internal reviewers or validation agents, not a third-party audit. 文中的“独立”指项目内部不同审核或验证角色，并非第三方审计。

## English

Recorded on 2026-12-08.

The latest accepted milestone is on [`milestone/m1-offline-integration`](https://github.com/SherryLi-vc/strata-memory/tree/milestone/m1-offline-integration). M1 has completed scoped offline technical acceptance. The default `main` branch displays this progress summary; the M1 implementation has not been merged into `main`. It is not a published release. The goal is to retain a user's project memory when switching agents; shared identity and permission boundaries still apply.

| Scope | Current evidence |
|---|---|
| Baseline 08 | Fixed source `15f2877a06f1fba9325e467ef2d40ea9a43e89f0`; wheel and 13 independent installed checks accepted within their stated scope |
| Included baseline modules | Decision/Budget and evidence representations, local profiles, experimental control/configuration, private evidence consumer, R2 recall ranking and source annotations |
| S3-P1 | Integrated after scoped source review. Control preparation and abort only, with no business-data APPLY |
| RS1 W-A/B/C | Integrated after scoped source review; synthetic inputs and MockTransport only. Default controller remains disabled; no live model validation in M1 |
| M1 artifact | New wheel built and installed: 210 affected source checks and 17 installed smoke checks passed. Five final independent installed checks passed; E11 scoped acceptance complete |

M1 product source: `4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`. New wheel SHA-256: `4b16e1591dd5716f5231f7b0beda73d103fb8d1968e51404c559b4b627643c87`. See [M1 integration evidence and synchronization instructions](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E00/M1/handoff.md). The installed smoke initially failed before execution due to a harness syntax error; the corrected harness passed against the same wheel. Both logs are retained. Author checks and final independent acceptance are recorded separately: see [final acceptance](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/审查/E11/20261208-81-M1-final/handoff.md) and [independent installation evidence](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E03/20261208-m1-install/handoff.md).

Baseline wheel SHA-256: `86efddbd11f2fe0bda7010f9f686ddacbcab9b5cf791c31aa935120bc9e8d0d1`. See [baseline source and author evidence](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E00/20261208-combination-08/handoff.md). The separate internal scoped review does not certify production readiness.

M1 excludes B2 production trust activation, real model calls, capacity claims, Gate B promotion and a quality-benchmark pass. The internal configuration and evidence types do not confer production authorization. After the M1 handoff, further development requires the user's next direction. The target repository is [SherryLi-vc/strata-memory](https://github.com/SherryLi-vc/strata-memory). The delivery branch is `milestone/m1-offline-integration`; no release tag or PyPI release is included.


## 中文

记录日期：2026-12-08。

最新已验收节点位于 [`milestone/m1-offline-integration`](https://github.com/SherryLi-vc/strata-memory/tree/milestone/m1-offline-integration)，已完成 M1 离线范围的限定技术验收。默认 `main` 展示当前进度说明，M1 实现尚未合入 `main`；未发布正式 release。目标是在相同用户、项目和记忆库下切换 Agent 时继承记忆，同时保留身份与权限边界。

| 范围 | 当前证据 |
|---|---|
| 08 基线 | 固定源码 `15f2877a06f1fba9325e467ef2d40ea9a43e89f0`；wheel 及安装后 13 项独立检查已获限定验收 |
| 基线已包含 | Decision/Budget 与证据表示、本地 profiles、实验控制与配置、私有证据消费、R2 召回排序和来源标注 |
| S3-P1 | 限定源码审核通过后已集成；仅控制预留与中止，不含业务数据 APPLY |
| RS1 W-A/B/C | 限定源码审核通过后已集成；仅合成输入与 MockTransport，默认控制器关闭，M1 不做真实模型验证 |
| M1 制品 | 新 wheel 已构建安装：210 项受影响源码检查、17 项安装 smoke 通过；最终独立安装 5 项检查通过，E11 已完成限定验收 |

M1 产品源码：`4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`。新 wheel SHA-256：`4b16e1591dd5716f5231f7b0beda73d103fb8d1968e51404c559b4b627643c87`。[M1 集成证据与同步说明](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E00/M1/handoff.md)。首次安装 smoke 因验证脚本语法错误未执行测试；修正后复用同一 wheel 通过，失败与通过日志均保留。作者验证与最终独立验收分别记录，见[最终验收](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/审查/E11/20261208-81-M1-final/handoff.md)及[独立安装证据](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E03/20261208-m1-install/handoff.md)。

08 wheel SHA-256：`86efddbd11f2fe0bda7010f9f686ddacbcab9b5cf791c31aa935120bc9e8d0d1`。[基线来源与作者证据](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E00/20261208-combination-08/handoff.md)。相关内部限定审核不代表生产就绪。

M1 不包含 B2 生产信任启用、真实模型调用、容量结论、Gate B 晋升或质量评测通过。内部配置及证据类型不等于生产授权。M1 交回后暂停，等待用户安排。目标仓库已确认为 [SherryLi-vc/strata-memory](https://github.com/SherryLi-vc/strata-memory)。交付分支为 `milestone/m1-offline-integration`；没有 release tag 或 PyPI 发布。


## Additional label mapping

The recorded quality baseline is internally labelled `PC30 v2`: 14/30 correct against a 27/30 target. A corrected single-case diagnostic does not change the aggregate. `S3` denotes control preparation/abort, and `RS1 W-A/B/C` denotes experimental controller slices using synthetic inputs and MockTransport. Neither establishes live inference or business-data apply acceptance.
