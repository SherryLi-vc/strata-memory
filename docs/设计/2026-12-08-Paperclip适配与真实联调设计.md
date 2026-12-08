# Paperclip Custom MCP 适配与真实联调设计

2026-12-08。仓库 strata-memory-dev，基线7c6001b，分支codex/reliable-memory-foundation。现行制度 docs/文档为唯一依据.md @ d161a3d30b701c256fd275963baab6a876edb1b2；依据用户本轮明确授权及 Paperclip Integration Plan §9/PC-09/U02–U08/U12/U17。本批为 M1；M1 完整验收之前不做 M2 插件，不修改 Paperclip 核心或 ACP。

## 1. 已核验环境

无用户提供的 Paperclip 测试实例/固定 checkout，已询问目标；在无其他指定时使用隔离本机官方源码测试实例。官方仓库 https://github.com/paperclipai/paperclip.git 固定 SHA `39ab339c76103f7731d7c6a9e81910985f3516a5`，位于工作区同级 paperclip-upstream-test，server版本0.3.1、Node24.22.1、packageManager pnpm9.15.4。安装只用锁文件，不跟踪上游移动分支；不把版本号0.3.1视为所有同版本发布均兼容。

源码核对：server/src/services/tool-gateway.ts 的 allowPrivateRemoteEndpoints 按 deploymentMode/exposure 决定；local_trusted/private 正式允许本机地址，同时保留 guardedRemoteHttpFetch。remote MCP bearer 接入的官方字段为 link/name/authMode='bearer'/credentialValues['credentials.authorization']，见 generic-mcp-connection.test.ts 与 tool-access 路由。完成连接使用 enabledCatalogEntryIds/askFirstCatalogEntryIds/access.agentIds；Gateway session 需要真实且活跃的 heartbeatRuns，同公司/Agent/run逐项核验，不伪造runId。

## 2. 交付范围及接口

在 integrations/paperclip/ 保存英文README、Agent instructions、合成决策fixtures、可执行Python联调脚本；docs/integrations/paperclip.md 记录中文操作、版本矩阵与待验项目。适配采用已有 Custom MCP，不造未经验证的manifest，不写转发worker。三工具契约以当前 remote/contracts.py 为准。

运行入口为受控本机验收脚本，接受固定官方checkout、隔离state-root、独占loopback端口等参数；禁止默认连接已有实例。创建带唯一测试标识的两个公司与A1/A2/B测试Agent；使用官方process adapter运行受控Python场景脚本，无云模型/计费/真实业务数据。Python脚本仅通过官方 REST/Gateway API连接Paperclip，记忆只经Gateway调用Strata；管理员在测试器中配置连接、审批合成写入、读Strata本机SQLite核验副作用。测试审批是管理员API行为，不能冒称人工UI点击。

API边界：POST /api/companies，POST /api/companies/:id/agents，POST /api/agents/:id/heartbeat/invoke；创建/完成Custom MCP连接使用 /api/companies/:id/tools/apps/connect 与 /api/companies/:id/tools/apps/:connectionId/finish；刷新 /api/tool-connections/:id/catalog/refresh。Agent使用运行时注入PAPERCLIP_API_KEY/RUN_ID建立 /api/tool-gateway/sessions，再以session token访问 /api/tool-gateway/tools 与 /api/tool-gateway/tools/call。审批/拒绝为 /api/tool-gateway/action-requests/:id/approve|decline。若实际响应包装与文档不同，以固定SHA的validator/type实现解析；不通过修改上游/直接写其DB绕过审批。

## 3. 数据流、测试生命周期

测试器→本机官方Paperclip API→真实process Agent run→Gateway权限与Ask first→Strata MCP→项目服务→独立palace。测试场景通过只含合成数据的场景文件给process Agent；Agent输出仅通过标志、memory_id/request_id等必要证据，不打印token、原始异常或HTTP响应。Agent记录task控制状态的操作仅属于Paperclip，无Strata授权推导。

Strata使用两个独立binding/palace和高熵凭证，文件权限0600，注入Paperclip secret store，不写命令行/Git。服务监听回环、明确Host；不降低安全中间件，限流若达到真实协议握手开销则在测试器中按正式settings配置足够可解释的配额并记录。Paperclip独立PAPERCLIP_HOME、config、嵌入Postgres目录/端口和本机加密secret目录，禁telemetry/announcements/update check/定时Agent heartbeat；仅手动测试run。依赖安装脚本先禁用，必要的官方构建/嵌入DB初始化按源码核验后单独执行。

在finally关闭本批启动的Agent run、Strata与Paperclip测试进程/嵌入DB；不操作用户其他服务。禁用测试连接、吊销provider凭证和Gateway session；临时数据含secret，保留在受限测试目录，不提交原始日志/DB。证据只收集白名单字段和计数；重跑用新测试空间，禁止删除已有用户目录。若环境不能完成启动，记录准确阻塞，不将模拟或单服务通过标为平台实跑。

## 4. 验收场景

1. 正常官方MCP协议协商和仅三工具发现；未授权Agent不发现/不能调用；只开放recall/get，remember先Off。
2. remember设Ask first：请求前后SQLite零条；拒绝后零条；新请求批准后恰好一条。审批重放不增加事实；记录provider request_id与host run/action request ID。
3. A1记录SQLite决策、理由和实际合成ADR的Git source pointer。重启Strata并启动A2新run，召回并展开原理由。新PostgreSQL决策显式supersedes旧ID，当前召回仅新方案、旧get仍可见同scope链。
4. B公司绑定独立palace：同query为空；A的直接ID不可见；scope override拒绝；不能跨scope替代。
5. refresh后remember仍Ask first、工具集合不扩张；吊销凭证阻止调用；Strata停机时Paperclip自身健康/任务查询继续有效。恢复后读取既有事实。

真实process Agent不是模型智能评测；UI人工操作、云Paperclip、TLS公网部署、性能大样本、U01–U17全部门槛若未执行则明确pending。只在实际通过范围内给结论，不因M1局部通过提前做M2。

## 5. 测试和审核顺序

先文档独立审核提交；再编写脚本参数/输出脱敏/响应解析单元测试与合成fixtures；执行真实服务联调，发现Strata协议兼容问题先追加设计再修产品。保留现有300测试基线，新增代码执行相应Ruff/pytest。联调记录固定上游SHA/锁文件哈希、两个服务版本、环境、run/审批/工具证据及未测项；独立代码与文档复审后提交。

## 6. 实测前置补充：任务作用域与严格拒绝判据

固定SHA的requestApprovalForRecordedToolCall明确要求issue-scoped session；无issue的真实run返回approval_path_missing且不产生可审批记录。测试器须通过POST /api/companies/:id/issues为每个测试Agent创建独立合成任务，手动heartbeat的payload携issueId；session携同issueId，由上游核验公司/run上下文。若需checkout则由Agent使用官方接口完成，不直写DB。对应已批准写入只可由原Agent/run/issue执行，不换身份代执行。

安全验收不能把任意HTTP失败当通过：跨公司须核验NOT_FOUND_OR_FORBIDDEN；吊销须核验明确认证拒绝且不包含已完成/重放的provider成功结果，网络或格式错误记失败/未验。刷新后除工具集合外还要重新发起remember、核对pending审批且SQLite不变，然后拒绝。每次断线/重放成功判断必须包含上游replayed语义，不能把状态非completed当失败。清理需记录成功/失败，不吞掉错误后宣称清理完成。
