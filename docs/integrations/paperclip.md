# Paperclip 适配与本机联调

日期：2026-12-08（Asia/Shanghai）。本模块对应 PC-09，依据设计文档 `docs/设计/2026-12-08-Paperclip适配与真实联调设计.md` @ `763ede6`，合成 ADR 与 Agent 指南 @ `8c62820a85a13baac75e53b57cc7b2bf87e211ec`。正式工程制度为 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。

## 交付与职责

[英文安装和复现说明](../../integrations/paperclip/README.md)、[Agent 指南](../../integrations/paperclip/agent-instructions.md)、[合成决策](../../integrations/paperclip/examples/synthetic-decisions.md)、`run_acceptance.py`、`agent.py` 和 `common.py` 构成适配交付。复用官方 Custom MCP，没有修改 Paperclip 核心、增加插件或复制 Strata 引擎。Strata 维护记忆，Paperclip/ACP 维护各自控制状态，正式仓库和批准文档提供工程事实；两个产品独立。

## 兼容基线

| 项目 | 实测范围 |
|---|---|
| Paperclip | 官方 SHA `39ab339c76103f7731d7c6a9e81910985f3516a5`，server 0.3.1，原版 tracked worktree |
| 环境 | macOS arm64，Node 24.22.1，pnpm 9.15.4，embedded PostgreSQL 18.1 |
| Strata | 2.2.1；remote extra 固定 MCP 1.27.2；仅 loopback HTTP |
| Agent/审批 | 官方 process adapter、真实 heartbeat run、issue-scoped Gateway session、board REST 审批 |
| 明确未测 | 模型推理质量、人工浏览器 UI、Paperclip Cloud、公网 TLS、其他版本/操作系统 |

用户明确选择隔离本机官方实例。测试创建全新受限目录、独立数据库/secret store、合成公司和任务；无生产数据和模型费用。local_trusted/private 是固定上游正式允许回环地址的模式，没有关闭 SSRF 策略。它不能代表生产认证强度。

连接使用 bearer secret store，按项目独立 palace/binding/token；同项目两个 Agent 共享连接。Provider 只认证绑定，不声称独立识别 Agent。指南要求实际 Git source pointer、reason、caller_asserted 来源语义，不把记忆当执行权限。

## 实际兼容点

- Gateway session 使用 `x-paperclip-tool-gateway-token`；Agent 创建 session 则使用运行时注入的 bearer API key。
- Ask first 需要关联真实 issue 的 active run/session。合成任务必须正确分配给执行 Agent。写入还可能需要 formal approval。
- 当前上游批准 action request 时直接执行已签名参数；再次调用并不是首次执行路径。验收用落库计数、已执行审批状态和 Gateway 读回验证，再验证审批重放不增写。
- Gateway 将 provider 的 MCP `isError` 转为 HTTP 502 / `tool_error`，其 error 字符串含结构化 JSON。验收仅解析已知 schema/status/code，不把任意 502 当权限拒绝，不记录原始正文。
- 来源 ADR 为实际合成文件和固定提交，不用当前仓库 HEAD 指向尚未提交的来源。
- 测试脚本不改变默认 provider 限流；父进程、后代及自有进程组均须退出，清理失败使总结果失败。

## 验收范围及发布门槛

PC-09 场景包括：三工具发现、无 grant 不可发现/调用、remember 初始 Off、审批前不增写/拒绝不写/批准一条、审批重放、重启后 A2 继承 A1 理由、决策替代与历史链、B 公司 query/ID/scope/替代隔离、refresh 后仍 Ask first、服务宕机时 host 健康和任务查询、恢复读取及凭据撤销。

| 计划项 | 本模块证据范围 |
|---|---|
| U02、U04–U08、U17 | 本机真实 Gateway 自动化场景 |
| U03 | 本模块覆盖真实 Gateway 撤销；缺失/过期凭据见远程服务单元/集成测试，不能称均经 Paperclip 实跑 |
| U12 | 本机服务停机、host 查询继续、Agent 明确失败及恢复读取 |
| U01、U09–U11、U13–U16 | 保留既有产品回归；完整独立 UAT 矩阵、压力/响应丢失、备份恢复等须 PC-10 单独归档 |
| 模型/性能与发布 | 30 问质量对比、1k/10k 负载、20 次跨界门槛、UI 截图/演示、release candidate 尚未完成 |

本批通过不等于 M1 Gate B（U01–U17）整体通过；下一步按计划补 PC-10 独立 UAT 和 PC-11 发布材料，之后才可开始 M2。没有发布、推送或对外联络。

## 操作与归档

按英文 README 在精确上游 checkout 安装锁文件依赖，使用新 `--state-root` 启动验收。测试只接入自己创建的回环实例。每次结束禁用连接、吊销 provider/Gateway 凭据、停止 Agent/run 和本批服务。恢复和回滚不删除 provider 记忆。

临时目录含密钥和日志，不得整体上传；只归档白名单 `evidence.json`、测试汇总和版本/文件哈希。代码审核必须覆盖错误判据和进程清理。最终提交号和实际结果以同批 `docs/测试/2026-12-08-paperclip/` 归档为准。
