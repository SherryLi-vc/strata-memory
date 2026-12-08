# 远程项目记忆服务与 Python SDK

本模块在项目绑定服务上提供 MCP Streamable HTTP。三个工具为 `strata_remember`、`strata_recall`、`strata_get`；旧 stdio 入口保留原有 13 个工具。设计依据：`docs/设计/2026-12-08-通用远程接口与SDK设计.md`，2050782 与 fd77e6e。

## 安装与启动

在受控环境安装 `pip install '.[remote]'`，验证版本为 MCP 1.27.2、Uvicorn 0.49.0、Starlette 1.2.1、jsonschema 4.26.0。管理员须先按 [项目身份服务指南](project-memory-service.md) 注册空 palace、绑定身份并签发凭证。注册库及项目目录属于可信管理边界；不向 Agent 开放注册、删除或导出接口。

```sh
strata-memory-remote --registry /absolute/path/access.db --host 127.0.0.1 --port 8765
```

源码也可用 `python -m strata_memory.remote.server` 加相同参数启动。CLI 只允许回环地址，关闭 access log 和代理头信任。`GET /healthz` 只说明进程存活；`GET /readyz` 要求有效项目凭证，检查可用权限与存储身份。业务端点 `/mcp` 每次请求都要求 `Authorization: Bearer ...`，不接受 query 参数或 session ID。浏览器默认无允许的 Origin。

ASGI `create_app(registry, RemoteSettings(...))` 可配置明确 Host/Origin 白名单及资源上限。默认请求体 64 KiB、读取超时 5 秒、并发 8、每 binding 每 60 秒 60 次请求、最多 1024 个活跃限流条目。限流包括协议握手和工具发现；它是单进程限流，不是分布式配额。`429/503` 提供 `Retry-After`；客户端不自动重试 HTTP 错误。

非回环访问仍需独立 TLS/代理部署验证。这里采用管理员签发 Bearer，不提供 OAuth discovery 或动态注册，不声称公网生产部署完成。

## Python SDK

```python
import os
from strata_memory.client import StrataClient

async def use_memory():
    async with StrataClient(
        "http://127.0.0.1:8765/mcp",
        os.environ["STRATA_PROJECT_TOKEN"],
    ) as memory:
        saved = await memory.remember(
            idempotency_key="deployment-fact-001",
            memory_type="factual_truth",
            fact_claim="The API gateway uses amber deployment configuration on port 8017.",
            confidence_score=0.95,
            reason="Avoid conflict with the legacy listener.",
            source={"kind": "issue_comment", "ref": "issue:42"},
            context_tags=["gateway"],
        )
        cards = await memory.recall("gateway amber port")
        detail = await memory.get(saved["memory_id"])
        return cards, detail
```

凭证从受控配置注入，不放 URL、源码或日志。HTTPS 或字面回环 HTTP 可用；SDK 不使用环境代理、不跟随重定向。不同 Agent 使用同 binding 下的不同凭证即可继承同一记忆库，凭证权限仍分别生效。

`decision_record` 必须提供 reason；`decision_record` 和 `procedure_rule` 还必须提供完整工程指针 `source_repo/source_path/source_rev`，revision 使用实际 Git 版本。issue comment 的来源引用不能替代工程指针。远程读取不访问调用方指定的本地 Git 仓库，始终报告 `source_verification=not_checked`。

## 数据与错误语义

schema 5 新增结构化 annotations，reason/source 与事实、幂等 ledger 在同一事务提交，删除事实时级联清理。旧 schema 3/4 会原子升级；请按正式存储升级流程备份。没有新元数据字段的旧请求保持原 digest。相同 key 不同内容返回 `IDEMPOTENCY_CONFLICT`；已删除事实的旧 key 返回 `MEMORY_DELETED`。

相同正文命中旧记录但元数据不同或缺失时，返回 `CONFLICT_REQUIRES_REVIEW`，不静默补写理由。即使提供完整指针，正文与指针相同也可能由 core 去重；仅增加 `supersedes_id` 不保证变成新版本。应审核事实/版本变化，不能换 key 强行覆盖。

响应的 `schema_version=1.0` 属于本产品接口，不是 MCP 协议版本。每次调用有新的 request_id；它不影响业务幂等性。错误通过 MCP `isError=true` 及结构化稳定错误码返回，SDK 抛 `StrataRemoteError`。默认不重试；`max_attempts=2` 或 `3` 只对明确可重试的工具错误做短退避，保持原 payload/key。网络异常和凭证吊销返回 `TRANSPORT_ERROR`，不自动重连。断线可能发生在提交之后；恢复后应以相同 key 重试，不能自动生成新 key。

召回目前使用 SQLite 词法检索，显式 `indexed=false`、`vector_unavailable=true`。卡片按字符估算的 JSON 预算不超过 2000 tokens，截断原因随结果返回。`include_history=true` 明确拒绝；不支持按 memory_types 过滤。来源可信度仅表示 caller_asserted/unknown，不表示独立验证。get 返回有界正文、理由、来源、标签、状态和可读版本链。

get 与 recall 对同一记录沿用相同来源声明判定：存在 source 注解或 source_repo 声明即为 `caller_asserted`，两者均无则为 `unknown`。虚构或未验证的来源也仅是调用方声明，`source_verification` 仍为 `not_checked`。recall 不因此公开原始 source、仓库路径或内部存在性字段，也不新增可信判定。

R2 分数迁移：`strata_recall` 卡片的 `score` 现在表示四位小数的查询相关性，不再是旧多信号乘积，不能与旧 score 混比。卡片新增闭集 `score_breakdown`，恰含 `ranking_policy: "relevance_first_v1"` 和数值 `secondary_score` 两键；后者是含 session 因子的旧完整乘积，仅用于精确相关性同分时排序。policy 是分数语义版本，封套 `schema_version=1.0` 不证明旧来源具有这一语义。排序使用未舍入值，展示同分不代表内部同分。

facade 只从已验证的上游字段投影这两键，不默认补 policy，不公开完整 breakdown、why、usage、recency、importance、候选/过滤 ID 或内部 source。缺失或未知 policy，以及缺失、非数值、bool、NaN/Infinity 的 score/secondary_score，整次调用固定返回 `TEMPORARY_UNAVAILABLE`，不返回此前累积的卡片或内部错误内容。输入 schema 不变；现有 Python SDK 返回普通 dict，没有逐卡片闭集类型或输出 schema 需要扩展。

新增投影计入现有 `json.dumps(cards, ensure_ascii=False)` 的 6000 字符预算，等于 6000 可返回，超出即停止追加；`facade_budget_dropped` 记录丢弃数量。上游 recall 已发生的 touch 不因远程二次裁剪回滚或改变。本增量依据 E11 `R2-REMOTE-01`（审核提交 `98e5ab7`），不包含生产发布或 Bench repin。

## 验证范围与下一步

测试覆盖真实回环 HTTP、官方 MCP 初始化/发现/调用、项目隔离、同项目换凭证继承、吊销、未知工具日志脱敏、请求体/Host/Origin/限流、SDK 重定向拒绝/超时/队列关闭，以及元数据事务与旧 digest 兼容。

这些通用接口测试与平台联调分开记录。2026-12-08 已在固定版本的真实 Paperclip checkout、Gateway 和 board API 上完成历史集成运行，35 条检查记录通过；受测 Strata 版本、运行步骤和限制见[英文验证索引](verification/README.md)。这不等于后续 M1 产品重新通过同一联调，也不包含模型推理、浏览器 UI、公网部署或生产验收。Strata 负责记忆，任务执行与审批由宿主平台负责，正式仓库仍是工程事实依据。
