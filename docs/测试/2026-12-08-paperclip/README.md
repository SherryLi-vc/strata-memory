# Paperclip 本机真实联调证据

2026-12-08（Asia/Shanghai）。仓库 `strata-memory-dev`；实现提交 `2e5702901b404ddda23f2d8626758183e7800386`，操作指南提交 `38c6855`，设计 `763ede6`。正式制度 `docs/文档为唯一依据.md` @ `d161a3d30b701c256fd275963baab6a876edb1b2`。

结果：最终隔离实例运行（私有目录 acceptance-13）35 个检查通过，cleanup passed；完整回归 **315 passed in 39.36s**，新增验收 helper/清理测试 15 项；Ruff 通过。官方 Paperclip tracked worktree 无修改，固定 SHA 和锁文件哈希见 evidence.json。

运行开始时 HEAD 为 `8c62820a85a13baac75e53b57cc7b2bf87e211ec`；执行期间将已审核代码原样提交为 `2e5702901b404ddda23f2d8626758183e7800386`，没有改动运行文件。归档逐文件比对该提交并保存 SHA256，避免把启动 HEAD 误称测试代码版本。ADR source pointer 固定于 8c62820 的真实合成文件。

所有事实写入经真实 Paperclip Gateway；管理员 SQLite 只读计数/查询验证副作用。两个公司使用独立 Strata binding/palace；A1、A2、无 grant Agent、B Agent 使用真实 process adapter/run/session。审批由 board API 执行，非人工 UI；不涉及模型推理。`verification_request_id` 是批准后的 Gateway get 请求 ID，不冒充原写入 request ID。

检查涵盖三工具发现、grant、Off/Ask first、拒绝/批准/审批重放、重启换 Agent 继承、决策替代链、跨公司 query/ID/scope override/supersede、刷新保留审批、服务宕机与恢复、撤销 provider 凭据。错误断言匹配明确机器码，不把任意失败当隔离成功。

独立代码审核发现的进程组残留误报已通过新增失败测试复现并修复：父进程消失后仍验证自有 PGID，必要时升级终止，无法清理则总结果失败；复审通过。文档独立审核已修正备份恢复表述，明确自动删除记录恢复重放未实现。

本归档仅含白名单合成 ID、检查结果、测试输出和哈希，不含原始服务日志、私有数据库、Gateway session token 或 provider credential。测试 finally 已禁用连接、吊销凭据/session、停止自有服务和进程组。原始受限目录仅留本机用于排障，不应发布。

本结果完成本轮 PC-09 范围，不宣称完整 M1 Gate B 或生产发布就绪。PC-10 完整独立 UAT、备份恢复/压力与性能门槛、模型质量对比，以及 PC-11 UI/演示和 release candidate 仍待完成；M2 尚未开始。完整对应关系见 `docs/integrations/paperclip.md` @ `38c6855`。
