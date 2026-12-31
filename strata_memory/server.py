"""Strata Memory MCP Server — Industrial AI Memory Base.

Core philosophy: LLM decides; deterministic code executes.

Tool surface (13, intent-aggregated):
  Setup:   strata_init
  Write:   commit_memory, promote_session
  Read:    recall_context, expand_memory_detail
  Forget:  forget_memory, export_memories
  Ops:     strata_doctor, strata_rebuild_index, strata_stats, strata_project,
           strata_digest, strata_hygiene

All descriptions follow: 作用 + 触发 + 禁忌 (three-part defensive contract).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from mcp.server import Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server
from mcp.types import (
    Resource,
    ResourcesCapability,
    ServerCapabilities,
    TextContent,
    Tool,
    ToolsCapability,
)

from . import __version__
from .audit import AuditLogger
from .config import (
    Config,
    api_key_status,
    embedding_requires_api_key,
    ensure_palace,
    is_initialized,
    is_usable_api_key,
    load_config,
    resolve_embedding_settings,
    save_config,
    truth_db_path,
)
from .embedder_stamp import expected_backend, log_effective_embedding
from .embedding import EmbeddingProvider
from .governance import ToolError, error_payload
from .ops import (
    dump_markdown_projection,
    strata_hygiene,
    strata_rebuild_index,
)
from .pipeline.commit import commit_memory as pipeline_commit
from .pipeline.commit import promote_session as pipeline_promote
from .pipeline.digest import run_digest
from .pipeline.export_json import export_memories as pipeline_export
from .pipeline.forget import forget_memories as pipeline_forget
from .pipeline.recall import expand_memory_detail as pipeline_expand
from .pipeline.recall import recall_context as pipeline_recall
from .storage.sqlite_vectors import SqliteVectorStore
from .storage.truth_store import TruthStore

# ── Global state ────────────────────────────────────────────────────────
_config: Optional[Config] = None
_embed_provider: Optional[EmbeddingProvider] = None
_embed_sig: Optional[tuple] = None
_chroma: Optional[SqliteVectorStore] = None
_store: Optional[TruthStore] = None
_auditor: Optional[AuditLogger] = None


# Three-part description helper
def _d(action: str, trigger: str, forbid: str) -> str:
    return f"作用：{action}\n触发：{trigger}\n禁忌：{forbid}"


def _opt_tool_str(args: dict, key: str) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _embed_signature(cfg: Config) -> tuple:
    key = cfg.embedding.api_key or ""
    digest = hashlib.sha256(key.encode()).hexdigest()[:12] if key else ""
    emb = cfg.embedding
    return (emb.provider, emb.model, emb.base_url, emb.dimension, digest)


def _ensure_embed_provider(config: Config) -> Optional[EmbeddingProvider]:
    """Create embedding provider or raise ToolError with how_to_fix.

    Re-reads provider, model, base URL, dimension, and key from the environment
    on every call so a host can change STRATA_EMBEDDING_* without a full restart
    after the next tool call.
    """
    global _embed_provider, _embed_sig
    config.embedding = resolve_embedding_settings(config.embedding)
    signature = _embed_signature(config)
    if _embed_provider is not None and _embed_sig == signature:
        return _embed_provider
    _embed_provider = None
    _embed_sig = None

    cfg = config.embedding
    key = cfg.api_key or ""
    status = api_key_status(key)
    provider = cfg.provider
    needs_key = embedding_requires_api_key(provider, cfg.base_url)
    if needs_key and not is_usable_api_key(key):
        raise ToolError(
            "EMBEDDING_API_KEY_MISSING",
            (
                f"Embedding provider '{provider}' has no usable API key "
                f"(status={status.get('reason')}, length={status.get('length', 0)}, "
                f"base_url={cfg.base_url})."
            ),
            fix=(
                "Set a full key in the MCP process environment (not in chat):\n"
                "  STRATA_EMBEDDING_API_KEY or STRATA_API_KEY\n"
                "SiliconFlow also reads SILICONFLOW_API_KEY. "
                "OpenAI and other compatible endpoints also read OPENAI_API_KEY.\n"
                "Reject keys containing '...'.\n"
                "The default provider is local and needs no API key.\n"
                "For a semantic in-process model: uv sync --extra local "
                "(otherwise local uses an offline hashing embedder).\n"
                "For a local server: STRATA_EMBEDDING_PROVIDER=openai_compatible "
                "and STRATA_EMBEDDING_BASE_URL=http://127.0.0.1:11434/v1 "
                "(loopback does not require a key).\n"
                "Verify: strata_doctor → summary.api_key.usable must be true."
            ),
            retry_safe=True,
            fields={"api_key_status": status, "provider": provider, "base_url": cfg.base_url},
        )

    try:
        _embed_provider = EmbeddingProvider.create(
            provider=cfg.provider,
            model=cfg.model,
            base_url=cfg.base_url,
            api_key=key,
            dimension=cfg.dimension,
        )
        _embed_sig = signature
    except Exception as e:
        raise ToolError(
            "EMBEDDING_PROVIDER_INIT_FAILED",
            f"Failed to create embedding provider '{provider}': {e}",
            fix=(
                "Check STRATA_EMBEDDING_PROVIDER, STRATA_EMBEDDING_BASE_URL, "
                "STRATA_EMBEDDING_MODEL, and STRATA_EMBEDDING_DIMENSION. "
                "Default provider is local (offline hashing, or fastembed with the local extra). "
                "siliconflow: model BAAI/bge-m3, base_url https://api.siliconflow.cn/v1. "
                "openai_compatible: any POST /embeddings server."
            ),
            retry_safe=True,
            fields={"provider": provider, "error": str(e)},
        ) from e
    return _embed_provider


def _get_state(
    *,
    require_embed: bool = False,
) -> tuple[Config, TruthStore, Optional[EmbeddingProvider], Optional[SqliteVectorStore], AuditLogger]:
    global _config, _embed_provider, _chroma, _store, _auditor
    if _config is None:
        _config = load_config()
    else:
        # Refresh provider, endpoint, and key from env (Hermes may inject env after boot).
        _config.embedding = resolve_embedding_settings(_config.embedding)

    palace = Path(_config.palace_path)
    if _store is None:
        ensure_palace(palace)
        _store = TruthStore(truth_db_path(palace))

    try:
        embed = _ensure_embed_provider(_config)
    except ToolError:
        if require_embed:
            raise
        # Non-vector tools (doctor/stats/commit without index) may proceed
        embed = None

    if _chroma is None:
        _chroma = SqliteVectorStore(palace / "l2_vector")
    if _auditor is None:
        _auditor = AuditLogger(palace)
    return _config, _store, embed, _chroma, _auditor


def _reset_state() -> None:
    global _config, _embed_provider, _embed_sig, _chroma, _store, _auditor
    _config = None
    _embed_provider = None
    _embed_sig = None
    _chroma = None
    _store = None
    _auditor = None


def _json(data: Any) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(data, indent=2, ensure_ascii=False))]


def _tool_error(e: Exception) -> list[TextContent]:
    if isinstance(e, ToolError):
        return _json(e.to_dict())
    return _json(
        error_payload(
            "INTERNAL_ERROR",
            str(e),
            fix="Inspect strata_doctor. If index-related, try strata_rebuild_index(confirm=true).",
            retry_safe=True,
        )
    )


# ── Server ──────────────────────────────────────────────────────────────
server = Server("strata-memory")


@server.list_tools()
async def handle_list_tools() -> list[Tool]:
    return [
        Tool(
            name="strata_init",
            description=_d(
                "初始化 Memory Palace：写入配置、创建 SQLite Truth Store 与向量目录。",
                "首次使用或重置部署时调用一次。",
                "禁止在已有生产数据上重复 init 覆盖配置而不备份；禁止把 API Key 写进对话日志。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["personal", "company"],
                        "description": "personal=CBT 冷却；company=多租户+审计。",
                        "default": "personal",
                    },
                    "api_key": {
                        "type": "string",
                        "description": (
                            "Embedding API key。优先 STRATA_EMBEDDING_API_KEY / STRATA_API_KEY，"
                            "可省略。不要把密钥写进对话。"
                        ),
                    },
                    "provider": {
                        "type": "string",
                        "description": (
                            "local（默认，离线，无需 API key）| siliconflow | openai | openai_compatible。"
                            "省略时用 STRATA_EMBEDDING_PROVIDER。"
                        ),
                    },
                    "model": {
                        "type": "string",
                        "description": "模型 id。省略时用 STRATA_EMBEDDING_MODEL 或该 provider 的默认模型。",
                    },
                    "base_url": {
                        "type": "string",
                        "description": (
                            "OpenAI 兼容 embeddings 根地址。省略时用 STRATA_EMBEDDING_BASE_URL。"
                            "SiliconFlow 默认 https://api.siliconflow.cn/v1。"
                            "本机回环地址不要求 API key。"
                        ),
                    },
                    "dimension": {
                        "type": "integer",
                        "description": (
                            "入库向量维度。省略时用 STRATA_EMBEDDING_DIMENSION。"
                            "SiliconFlow bge-m3 默认 384（截断）。换模型后需 rebuild。"
                        ),
                    },
                    "cbt_mode": {
                        "type": "string",
                        "enum": ["passive", "active", "off"],
                        "description": "personal 默认 passive；company 默认 off。",
                    },
                    "tenant_id": {
                        "type": "string",
                        "description": "company 模式必填租户 ID。",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="commit_memory",
            description=_d(
                "将萃取后的高价值事实持久化到 SQLite Truth Store（经 Quality Kernel 校验）。",
                "跨多轮对话确认的客观事实、用户显式偏好、可复用操作规程；或需暂存的 session scratch。",
                "拒绝写入临时情绪、假设推演、密码/Token/API Key；禁止模糊时间（刚才/昨天）；"
                "严禁把未经确认的推测写成 factual_truth。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {
                        "type": "string",
                        "description": "主体 ID（三维坐标之一）。必填。",
                    },
                    "memory_type": {
                        "type": "string",
                        "enum": [
                            "factual_truth",
                            "user_preference",
                            "procedure_rule",
                            "episodic_event",
                            "decision_record",
                        ],
                        "description": "严格类型；系统强制注入 TTL/status/validator_kind。",
                    },
                    "fact_claim": {
                        "type": "string",
                        "description": "高度压缩的第三人称事实陈述。禁止模糊时间与秘密。",
                    },
                    "confidence_score": {
                        "type": "number",
                        "minimum": 0.1,
                        "maximum": 1.0,
                        "description": "LLM 对事实真实性的自评 [0.1,1.0]。低于阈值将仅进 scratch。",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "会话 ID。scratch 或 company 隔离时建议必填。",
                    },
                    "tenant_id": {
                        "type": "string",
                        "description": "租户 ID。company 模式使用；默认取配置。",
                    },
                    "is_scratch": {
                        "type": "boolean",
                        "default": False,
                        "description": "true=仅会话暂存，需 promote_session 才晋升 durable。",
                    },
                    "room": {"type": "string", "default": "general"},
                    "context_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "状态依赖检索标签。",
                    },
                    "entity": {
                        "type": "string",
                        "description": "可选实体键，便于相关记忆关联。",
                    },
                    "supersede": {
                        "type": "boolean",
                        "default": True,
                        "description": "近重复时归档旧行并写版本链。有完整文档指针的写入不会走自动 Jaccard。",
                    },
                    "source_repo": {
                        "type": "string",
                        "description": (
                            "可定位的仓库（远程 URL 或约定的本地仓名）。决策/规程新写入须同时填 path 与 rev。"
                        ),
                    },
                    "source_path": {
                        "type": "string",
                        "description": "相对仓库根的文档路径。",
                    },
                    "source_rev": {
                        "type": "string",
                        "description": "40 位十六进制 Git commit，或显式标签前缀（如 tag:v1.0）。",
                    },
                    "source_anchor": {
                        "type": "string",
                        "description": "可选。标题或节锚点。不计入完整指针。",
                    },
                    "source_kind": {
                        "type": "string",
                        "description": "可选。文档性质，不是必填枚举。",
                    },
                    "source_logic_key": {
                        "type": "string",
                        "description": "可选。同一逻辑决策或规格条目的稳定键；不计入完整指针。",
                    },
                    "confirm_supersede": {
                        "type": "boolean",
                        "default": False,
                        "description": "确认按仓库、路径与 source_logic_key 取代唯一匹配旧行。默认 false。",
                    },
                    "supersedes_id": {
                        "type": "string",
                        "description": "显式指定要取代的旧记忆 id。有完整指针时须先校验再归档。",
                    },
                },
                "required": ["user_id", "memory_type", "fact_claim", "confidence_score"],
            },
        ),
        Tool(
            name="promote_session",
            description=_d(
                "将会话 Scratch Buffer 中已验证记忆晋升为 durable（L0/L2）并补建向量索引。",
                "会话结束、用户确认要点、或完成任务复盘后。",
                "禁止在未验证的噪音会话上批量 promote；禁止跨 session_id 调用。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "tenant_id": {"type": "string"},
                },
                "required": ["user_id", "session_id"],
            },
        ),
        Tool(
            name="recall_context",
            description=_d(
                "渐进式召回：L0 与其他层按查询相关度打分，返回 {id, summary, score} 卡片，并遵守 limit。",
                "新会话开始、需要相关记忆时。deep 检索全部层；shallow 只在 L0 与本会话 scratch 中排序。",
                "禁止把返回结果当作全文；需要细节时必须再调 expand_memory_detail。禁止无 query 的全库倾倒。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string"},
                    "query": {
                        "type": "string",
                        "description": "当前意图/问题，用于语义+全文匹配。",
                    },
                    "session_id": {"type": "string"},
                    "tenant_id": {"type": "string"},
                    "limit": {
                        "type": "integer",
                        "default": 8,
                        "minimum": 1,
                        "maximum": 20,
                    },
                    "context_depth": {
                        "type": "string",
                        "enum": ["shallow", "deep"],
                        "default": "deep",
                    },
                    "current_turn_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "true=优先当前 session，并且不注入 L0。",
                    },
                    "include_l0": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "true=L0（事实/偏好/规程）进入候选并按相关度排序。"
                            "false=从结果中排除 L0。两种情况都遵守 limit。"
                        ),
                    },
                },
                "required": ["user_id", "query"],
            },
        ),
        Tool(
            name="expand_memory_detail",
            description=_d(
                "按 memory_id 二次拉取完整 detail（渐进披露第二阶段）。",
                "recall_context 命中卡片后，模型判断需要原文细节时。",
                "禁止猜测 id；禁止用其他 user_id 读取（硬隔离）。单次 detail 上限 4000 字符。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string"},
                    "memory_id": {
                        "type": "string",
                        "description": "来自 recall_context hits[].id",
                    },
                    "tenant_id": {"type": "string"},
                },
                "required": ["user_id", "memory_id"],
            },
        ),
        Tool(
            name="forget_memory",
            description=_d(
                "按 id 或过滤条件物理删除记忆，并同步去掉可重建的向量索引，删除后 rebuild 不会复活。",
                "用户明确要求忘掉一条或一类记忆时。",
                "禁止跨 user_id / tenant_id。按过滤条件删除必须 confirm=true。禁止用遗忘代替 supersede 版本链。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string"},
                    "tenant_id": {"type": "string"},
                    "memory_id": {
                        "type": "string",
                        "description": "删除这一条。与过滤条件二选一。",
                    },
                    "memory_type": {"type": "string"},
                    "layer": {"type": "string"},
                    "session_id": {
                        "type": "string",
                        "description": "只删除该 session_id 的行，不影响其他会话。",
                    },
                    "query": {
                        "type": "string",
                        "description": "fact_claim 子串（大小写不敏感），限定在当前 user/tenant 内。",
                    },
                    "match_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "true=删除该 user/tenant 下全部记忆。必须同时 confirm=true。",
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": False,
                        "description": "过滤删除的确认门。按 id 删除不需要。",
                    },
                    "include_chain": {
                        "type": "boolean",
                        "default": True,
                        "description": "true=连 supersede 版本链一起删除。false=只删命中的行。",
                    },
                    "limit": {"type": "integer", "default": 2000, "minimum": 1, "maximum": 2000},
                    "offset": {"type": "integer", "default": 0, "minimum": 0},
                },
                "required": ["user_id"],
            },
        ),
        Tool(
            name="export_memories",
            description=_d(
                "把当前 user/tenant 范围内的记忆导出为 JSON。",
                "用户要备份、迁移或检查自己的记忆时。",
                "禁止导出其他 user_id 或 tenant_id 的行。这不是 Markdown 投影；投影仍用 strata_project。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string"},
                    "tenant_id": {"type": "string"},
                    "session_id": {"type": "string"},
                    "include_archived": {"type": "boolean", "default": False},
                    "limit": {"type": "integer", "default": 500, "minimum": 1, "maximum": 2000},
                    "offset": {"type": "integer", "default": 0, "minimum": 0},
                },
                "required": ["user_id"],
            },
        ),
        Tool(
            name="strata_doctor",
            description=_d(
                "一键巡检 SQLite SoT 与向量索引一致性（类似 git fsck）。",
                "部署后自检、召回异常、怀疑索引污染时。",
                "非对话记忆工具；不要在每轮用户闲聊时调用。",
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="strata_rebuild_index",
            description=_d(
                "从 SQLite 重建向量索引。无 tenant_id 重建全部租户；有 tenant_id 只重建该租户，其余保留。",
                "doctor 报 INDEX_INCOMPLETE/ORPHANS/EMBEDDER_UNSTAMPED、升级后首次使用、或换模型/维度后。",
                "必须 confirm=true。仅摧毁向量伴生层，绝不删除 SQLite 真相源。禁止在无 API Key 时强行 rebuild。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "confirm": {
                        "type": "boolean",
                        "description": "确认门：必须为 true 才执行。",
                        "default": False,
                    },
                    "tenant_id": {"type": "string"},
                },
                "required": [],
            },
        ),
        Tool(
            name="strata_stats",
            description=_d(
                "打印 L0–L3 Token 水位线、类型分布与工具调用轨迹摘要。",
                "预防上下文溢出、运维巡检、裁撤低效工具前的证据采集。",
                "不要当作业务记忆检索接口。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {
                        "type": "string",
                        "description": "可选：只看该用户的层级切片。",
                    },
                },
            },
        ),
        Tool(
            name="strata_project",
            description=_d(
                "从 SQLite 生成只读 Markdown 投影（人类/Obsidian 浏览用）。",
                "需要 Git diff、人工审阅或导出可读快照时。",
                "投影不可写回；禁止把投影目录当作数据库编辑。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_id": {"type": "string", "description": "可选：仅投影该用户。"},
                },
            },
        ),
        Tool(
            name="strata_digest",
            description=_d(
                "后台遗忘任务：按 TTL/分数将陈旧记忆 demote→L3 或 archive（不物理删除）。",
                "夜间 cron 或显式运维；不要在用户对话热路径自动频繁调用。",
                "dry_run=true 可先预览。禁止用此工具删除用户主动要求保留的核心身份。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "dry_run": {"type": "boolean", "default": True},
                },
            },
        ),
        Tool(
            name="strata_hygiene",
            description=_d(
                "运维卫生：扫描 hash 重复、secret 残留、过期 TTL；可选归档过期与重建 FTS。",
                "doctor 报警后、迁移后、或夜间巡检时。",
                "默认 dry_run=true。archive 过期需 dry_run=false。禁止把 secret_hits 原文贴进公开日志。",
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "dry_run": {"type": "boolean", "default": True},
                    "archive_expired": {"type": "boolean", "default": True},
                    "rebuild_fts": {"type": "boolean", "default": False},
                    "user_id": {"type": "string"},
                },
            },
        ),
    ]


@server.list_resources()
async def handle_list_resources() -> list[Resource]:
    resources = [
        Resource(
            uri="strata://onboarding/steps.md",
            name="Onboarding Guide",
            description="2.0 初始化与工具契约说明。",
            mimeType="text/markdown",
        ),
        Resource(
            uri="strata://stats",
            name="Memory Statistics",
            description="Truth Store + waterline JSON。",
            mimeType="application/json",
        ),
        Resource(
            uri="strata://architecture",
            name="Architecture Summary",
            description="SoT / projection / rebuildable index 说明。",
            mimeType="text/markdown",
        ),
    ]
    if is_initialized():
        resources.append(
            Resource(
                uri="strata://audit/logs",
                name="Audit Summary",
                description="最近审计与轨迹摘要。",
                mimeType="application/json",
            )
        )
    return resources


@server.call_tool()
async def handle_call_tool(name: str, arguments: dict) -> list[TextContent]:
    t0 = time.time()
    args = arguments or {}
    status = "ok"
    err_code = ""
    # A diagnostic must not construct writable stores just to record its own invocation.
    trace = name not in ("strata_doctor", "strata_stats", "strata_hygiene", "strata_digest")

    def maintenance_started():
        nonlocal trace
        trace = True

    try:
        if name == "strata_init":
            result = await _handle_init(args)
        elif name == "commit_memory":
            result = await _handle_commit(args)
        elif name == "promote_session":
            result = await _handle_promote(args)
        elif name == "recall_context":
            result = await _handle_recall(args)
        elif name == "expand_memory_detail":
            result = _handle_expand(args)
        elif name == "forget_memory":
            result = _handle_forget(args)
        elif name == "export_memories":
            result = _handle_export(args)
        elif name == "strata_doctor":
            result = _handle_doctor()
        elif name == "strata_rebuild_index":
            result = await _handle_rebuild(args)
        elif name == "strata_stats":
            result = _handle_stats(args)
        elif name == "strata_project":
            result = _handle_project(args)
        elif name in ("strata_digest", "strata_hygiene"):
            result = _maintenance(name.removeprefix("strata_"), args, started=maintenance_started)
        else:
            status = "error"
            err_code = "UNKNOWN_TOOL"
            result = error_payload(
                "UNKNOWN_TOOL",
                f"Unknown tool: {name}",
                fix=(
                    "Use one of: strata_init, commit_memory, promote_session, "
                    "recall_context, expand_memory_detail, forget_memory, export_memories, strata_doctor, "
                    "strata_rebuild_index, strata_stats, strata_project, "
                    "strata_digest, strata_hygiene."
                ),
            )
        if isinstance(result, dict) and result.get("status") in {"error", "partial"}:
            status = result["status"]
            err_code = result.get("error_code", "")
        out = _json(result) if isinstance(result, dict) else result
    except Exception as e:
        status = "error"
        err_code = getattr(e, "code", "INTERNAL_ERROR")
        out = _tool_error(e)
    finally:
        if trace:
            try:
                cfg, store, *_ = _get_state()
                store.log_trajectory(
                    name,
                    tenant_id=str(args.get("tenant_id") or cfg.tenant_id or ""),
                    user_id=str(args.get("user_id") or ""),
                    session_id=str(args.get("session_id") or ""),
                    args_digest=",".join(sorted(args.keys())),
                    result_status=status,
                    error_code=err_code,
                    latency_ms=int((time.time() - t0) * 1000),
                )
            except Exception:
                pass
    return out


@server.read_resource()
async def handle_read_resource(uri: str) -> str:
    uri = str(uri)  # MCP sends a validated URL object on the actual stdio wire.
    if uri == "strata://onboarding/steps.md":
        return _onboarding_md()
    if uri == "strata://architecture":
        return _architecture_md()
    if uri == "strata://stats":
        return json.dumps(_handle_stats({}), indent=2, ensure_ascii=False)
    if uri == "strata://audit/logs":
        return _audit_resource()
    raise ValueError("Unknown resource")


# ── Handlers ────────────────────────────────────────────────────────────


_fixed_local_model: str | None = None


async def _handle_init(args: dict) -> dict:
    if _fixed_local_model is not None:
        allowed = {"mode": "personal", "provider": "local", "model": _fixed_local_model, "dimension": 384}
        if any(k not in allowed or v != allowed[k] for k, v in args.items()):
            return error_payload("LOCAL_PROFILE_FIXED", "Fixed local profile.", fix="Omit initialization overrides.")
        return {"status": "ok", **allowed}
    mode = args.get("mode", "personal")
    tenant_id = args.get("tenant_id", "")
    try:
        embedding = resolve_embedding_settings(
            overrides={
                "provider": args.get("provider"),
                "model": args.get("model"),
                "base_url": args.get("base_url"),
                "dimension": args.get("dimension"),
                "api_key": args.get("api_key"),
            }
        )
    except (ValueError, TypeError) as exc:
        return error_payload(
            "EMBEDDING_CONFIG_INVALID",
            str(exc),
            fix=(
                "Set STRATA_EMBEDDING_PROVIDER to siliconflow, openai, "
                "openai_compatible, or local. "
                "STRATA_EMBEDDING_DIMENSION must be a positive integer."
            ),
        )
    provider = embedding.provider
    model = embedding.model
    base_url = embedding.base_url
    api_key = embedding.api_key
    key_stat = api_key_status(api_key)
    needs_key = embedding_requires_api_key(provider, base_url)

    if mode == "company" and not tenant_id:
        return error_payload(
            "TENANT_REQUIRED",
            "company mode requires tenant_id.",
            fix="Pass tenant_id='your_org_id' or use mode='personal'.",
        )

    if needs_key and not is_usable_api_key(api_key):
        return error_payload(
            "EMBEDDING_API_KEY_MISSING",
            (
                f"strata_init: no usable API key for {provider} "
                f"(status={key_stat.get('reason')}, length={key_stat.get('length', 0)}, "
                f"base_url={base_url})."
            ),
            fix=(
                "Set STRATA_EMBEDDING_API_KEY or STRATA_API_KEY in the environment "
                "(not in chat). SiliconFlow also reads SILICONFLOW_API_KEY; "
                "OpenAI-compatible endpoints also read OPENAI_API_KEY. "
                "Reject keys containing '...'. "
                "local needs no key (uv sync --extra local). "
                "A loopback STRATA_EMBEDDING_BASE_URL needs no key."
            ),
            fields={"api_key_status": key_stat, "provider": provider, "base_url": base_url},
        )

    cbt_default = args.get("cbt_mode") or ("off" if mode == "company" else "passive")
    palace_path = os.environ.get("STRATA_PALACE") or str(Path.home() / ".strata" / "palace")

    config = Config(
        mode=mode,
        tenant_id=tenant_id,
        version=__version__,
        storage_backend="sqlite",
        embedding={
            "provider": provider,
            "model": model,
            "api_key": api_key,
            "base_url": base_url,
            "dimension": embedding.dimension,
            "mode": embedding.mode,
        },
        cbt={
            "enabled": mode == "personal" and cbt_default != "off",
            "mode": cbt_default,
            "cooling_hours": 48,
            "detect_distortions": mode == "personal",
        },
        audit={
            "enabled": mode == "company",
            "log_to_db": True,
            "log_to_markdown": True,
            "retention_days": 365,
        },
        palace_path=palace_path,
    )
    palace = Path(palace_path)
    ensure_palace(palace)
    save_config(config)
    # Eager create SoT
    TruthStore(truth_db_path(palace))
    _reset_state()
    log_effective_embedding(
        provider,
        model,
        embedding.dimension,
        expected_backend(provider, model),
        base_url,
    )

    return {
        "status": "ok",
        "message": f"Strata Memory {__version__} initialized ({mode} mode).",
        "version": __version__,
        "palace": palace_path,
        "truth_db": str(truth_db_path(palace)),
        "embedding": f"{provider}/{model}",
        "embedding_provider": provider,
        "embedding_model": model,
        "embedding_backend": expected_backend(provider, model),
        "embedding_base_url": base_url,
        "embedding_dimension": embedding.dimension,
        "cbt": cbt_default,
        "tenant_id": tenant_id or None,
        "api_key_configured": is_usable_api_key(api_key),
        "api_key_required": needs_key,
        "api_key_status": key_stat,
        "next": [
            "strata_doctor() — confirm summary.api_key.usable=true",
            "commit_memory(...) to write facts",
            "recall_context(...) at session start",
        ],
    }


async def _handle_commit(args: dict) -> dict:
    # Embed preferred but not hard-required: SoT write still succeeds; index may lag.
    config, store, embed, chroma, _ = _get_state(require_embed=False)
    if not is_initialized():
        return error_payload(
            "NOT_INITIALIZED",
            "Strata not initialized.",
            fix="Call strata_init(mode='personal') first (API key via STRATA_API_KEY env recommended).",
        )
    embed_warning: Optional[dict] = None
    if embed is None:
        try:
            embed = _ensure_embed_provider(config)
        except ToolError as te:
            # SoT write still proceeds; chroma skipped with explicit warning
            embed_warning = te.to_dict()
    required = ["user_id", "memory_type", "fact_claim", "confidence_score"]
    missing = [p for p in required if p not in args or args.get(p) in (None, "")]
    if missing:
        return error_payload(
            "MISSING_PARAMS",
            f"Missing: {', '.join(missing)}",
            fix=(
                "commit_memory(user_id, memory_type, fact_claim, confidence_score). "
                "memory_type ∈ factual_truth|user_preference|procedure_rule|"
                "episodic_event|decision_record."
            ),
            fields={"missing": missing},
        )
    if "provenance" in args and args.get("provenance") is not None:
        return error_payload(
            "PROVENANCE_OBJECT_NOT_ALLOWED",
            "Unpartitioned provenance objects cannot be used to write document pointers.",
            fix=(
                "Pass source_repo, source_path, source_rev (and optional source_anchor, "
                "source_kind, source_logic_key) as dedicated parameters. Do not send a "
                "free provenance object."
            ),
        )
    result = await pipeline_commit(
        config=config,
        store=store,
        embed_provider=embed,
        chroma=chroma,
        user_id=str(args["user_id"]),
        memory_type=str(args["memory_type"]),
        fact_claim=str(args["fact_claim"]),
        confidence_score=float(args["confidence_score"]),
        tenant_id=str(args.get("tenant_id") or config.tenant_id or ""),
        session_id=str(args.get("session_id") or ""),
        room=str(args.get("room") or "general"),
        context_tags=args.get("context_tags") or [],
        is_scratch=bool(args.get("is_scratch", False)),
        entity=str(args.get("entity") or ""),
        supersede=bool(args.get("supersede", True)),
        source_repo=_opt_tool_str(args, "source_repo"),
        source_path=_opt_tool_str(args, "source_path"),
        source_rev=_opt_tool_str(args, "source_rev"),
        source_anchor=_opt_tool_str(args, "source_anchor"),
        source_kind=_opt_tool_str(args, "source_kind"),
        source_logic_key=_opt_tool_str(args, "source_logic_key"),
        confirm_supersede=bool(args.get("confirm_supersede", False)),
        supersedes_id=_opt_tool_str(args, "supersedes_id"),
    )
    if embed_warning:
        result["vector_index_warning"] = embed_warning
        result["indexed"] = False
        result["message"] = (
            result.get("message") or "ok"
        ) + " | Vector index skipped: fix STRATA_API_KEY then strata_rebuild_index(confirm=true)."
    return result


async def _handle_promote(args: dict) -> dict:
    config, store, embed, chroma, _ = _get_state()
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    if not args.get("user_id") or not args.get("session_id"):
        return error_payload(
            "MISSING_PARAMS",
            "user_id and session_id required.",
            fix="promote_session(user_id='...', session_id='...')",
        )
    return await pipeline_promote(
        store=store,
        config=config,
        embed_provider=embed,
        chroma=chroma,
        user_id=str(args["user_id"]),
        session_id=str(args["session_id"]),
        tenant_id=str(args.get("tenant_id") or config.tenant_id or ""),
    )


async def _handle_recall(args: dict) -> dict:
    # Hybrid RRF degrades to FTS-only if embed missing; still try to init loudly.
    try:
        config, store, embed, chroma, _ = _get_state(require_embed=False)
        if embed is None:
            try:
                embed = _ensure_embed_provider(config)
            except ToolError:
                embed = None  # FTS-only fallback
    except ToolError as e:
        return e.to_dict()
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    if not args.get("user_id") or not args.get("query"):
        return error_payload(
            "MISSING_PARAMS",
            "user_id and query required.",
            fix="recall_context(user_id='...', query='coding preferences')",
        )
    return await pipeline_recall(
        config=config,
        store=store,
        embed_provider=embed,
        chroma=chroma,
        user_id=str(args["user_id"]),
        query=str(args["query"]),
        tenant_id=str(args.get("tenant_id") or config.tenant_id or ""),
        session_id=str(args.get("session_id") or ""),
        limit=int(args.get("limit") or 8),
        context_depth=str(args.get("context_depth") or "deep"),
        current_turn_only=bool(args.get("current_turn_only", False)),
        include_l0=bool(args["include_l0"]) if "include_l0" in args else True,
    )


def _handle_expand(args: dict) -> dict:
    config, store, *_ = _get_state()
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    if not args.get("user_id") or not args.get("memory_id"):
        return error_payload(
            "MISSING_PARAMS",
            "user_id and memory_id required.",
            fix="expand_memory_detail(user_id='...', memory_id='<id from recall>')",
        )
    return pipeline_expand(
        store=store,
        memory_id=str(args["memory_id"]),
        user_id=str(args["user_id"]),
        tenant_id=str(args.get("tenant_id") or config.tenant_id or ""),
        config=config,
    )


def _handle_forget(args: dict) -> dict:
    config, store, _embed, chroma, _auditor = _get_state(require_embed=False)
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    if not args.get("user_id"):
        return error_payload(
            "MISSING_PARAMS",
            "user_id is required.",
            fix="forget_memory(user_id='...', memory_id='...')",
        )
    try:
        return pipeline_forget(
            store=store,
            chroma=chroma,
            user_id=str(args["user_id"]),
            tenant_id=str(args.get("tenant_id") or config.tenant_id or ""),
            memory_id=str(args.get("memory_id") or ""),
            memory_type=str(args.get("memory_type") or ""),
            layer=str(args.get("layer") or ""),
            session_id=str(args.get("session_id") or ""),
            query=str(args.get("query") or ""),
            match_all=bool(args.get("match_all", False)),
            confirm=bool(args.get("confirm", False)),
            include_chain=bool(args["include_chain"]) if "include_chain" in args else True,
            limit=int(args.get("limit") or 2000),
            offset=int(args.get("offset") or 0),
        )
    except ToolError as exc:
        return exc.to_dict()


def _handle_export(args: dict) -> dict:
    config, store, *_ = _get_state(require_embed=False)
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    if not args.get("user_id"):
        return error_payload(
            "MISSING_PARAMS",
            "user_id is required.",
            fix="export_memories(user_id='...')",
        )
    try:
        return pipeline_export(
            store=store,
            user_id=str(args["user_id"]),
            tenant_id=str(args.get("tenant_id") or config.tenant_id or ""),
            session_id=str(args.get("session_id") or ""),
            include_archived=bool(args.get("include_archived", False)),
            limit=int(args.get("limit") or 500),
            offset=int(args.get("offset") or 0),
        )
    except ToolError as exc:
        return exc.to_dict()


def _handle_doctor() -> dict:
    from .ops.inspection import inspect_local

    return inspect_local("doctor", expected=_config)


async def _handle_rebuild(args: dict) -> dict:
    try:
        config, store, embed, chroma, _ = _get_state(require_embed=True)
    except ToolError as e:
        return e.to_dict()
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    if embed is None:
        return error_payload(
            "NO_EMBEDDING_PROVIDER",
            "Embedding provider unavailable (missing or redacted API key).",
            fix=(
                "export STRATA_API_KEY='sk-...' with the FULL key (no '...'), "
                "update strata-wrapper.sh, restart Hermes MCP, then strata_doctor."
            ),
        )
    # rebuild returns new chroma — reset global so next call reopens
    result = await strata_rebuild_index(
        config=config,
        store=store,
        embed_provider=embed,
        chroma=chroma,  # type: ignore[arg-type]
        confirm=bool(args.get("confirm", False)),
        tenant_id=str(args.get("tenant_id") or config.tenant_id or ""),
    )
    if result.get("status") == "ok":
        global _chroma
        _chroma = None  # force reopen on wiped dir
    return result


def _handle_stats(args: dict) -> dict:
    from .ops.inspection import inspect_local

    return inspect_local("stats", expected=_config, user_id=str(args.get("user_id") or ""))


def _handle_project(args: dict) -> dict:
    config, store, *_ = _get_state()
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    palace = Path(config.palace_path)
    return dump_markdown_projection(
        store,
        palace,
        tenant_id=config.tenant_id or "",
        user_id=args.get("user_id") or None,
    )


def _handle_digest(args: dict) -> dict:
    return _maintenance("digest", args)


def _handle_hygiene(args: dict) -> dict:
    return _maintenance("hygiene", args)


def _maintenance(action: str, args: dict, *, started=None) -> dict:
    from .ops.inspection import inspect_local

    dry = args.get("dry_run", True)
    if type(dry) is not bool or any(
        type(args[key]) is not bool for key in ("archive_expired", "rebuild_fts") if key in args
    ):
        return error_payload("INVALID_ARGUMENT", "Maintenance flags must be booleans.")
    if not is_initialized():
        return error_payload("NOT_INITIALIZED", "Not initialized.", fix="Run strata_init first.")
    options = dict(
        archive_expired=args.get("archive_expired", True),
        rebuild_fts=args.get("rebuild_fts", False),
        user_id=str(args.get("user_id") or ""),
    )
    if dry:
        return inspect_local(action, expected=_config, **options)
    # Never apply a preview to another palace after a local configuration switch.
    live = load_config()
    root = Path(live.palace_path).resolve()
    truth = truth_db_path(root)
    if (
        not truth.is_file()
        or truth.is_symlink()
        or truth.parent.is_symlink()
        or truth.stat().st_nlink != 1
        or (_store is not None and _store.db_path.resolve() != truth)
        or (
            _config is not None
            and (
                Path(_config.palace_path).resolve() != root
                or (_config.mode, _config.tenant_id) != (live.mode, live.tenant_id)
            )
        )
    ):
        return error_payload("MAINTENANCE_UNAVAILABLE", "Recheck the active local store.")
    config, store, *_ = _get_state()
    if started is not None:
        started()
    if action == "digest":
        return run_digest(store, config, dry_run=False)
    return strata_hygiene(config=config, store=store, dry_run=False, **options)


def _onboarding_md() -> str:
    return """# Strata Memory 2.0 — Agent Onboarding

## Architecture (read this)

- **SQLite** = Single Source of Truth (`palace/truth/strata.db`)
- **SQLite chroma** = rebuildable vector companion (`palace/l2_vector/`)
- **Markdown** = read-only projection (`strata_project`)

## First-time setup

1. Optional `STRATA_PALACE`. The embedding provider defaults to `local` (offline, no API key).
   A semantic model is `uv sync --extra local`; otherwise local uses a hashing embedder.
   Cloud providers (`siliconflow`, `openai`, `openai_compatible`) need a key and receive memory text.
2. Call `strata_init(mode="personal")` or company with `tenant_id`
3. `strata_doctor()` — expect healthy / address warnings
4. Write: `commit_memory(user_id, memory_type, fact_claim, confidence_score)`
5. Read: `recall_context` → optional `expand_memory_detail`
6. Forget: `forget_memory` (id, or filter with confirm=true)
7. Export: `export_memories` or `strata-memory export`

## Memory types

| type | meaning | default layer |
|------|---------|---------------|
| factual_truth | verified objective fact | L0 |
| user_preference | stable preference | L0 |
| procedure_rule | how-to / SOP | L0 |
| episodic_event | time-bound episode | L2 (TTL 90d) |

## Forbidden writes

- secrets / API keys / passwords
- pure emotion without fact
- speculation as factual_truth
- relative time (刚才 / yesterday) — use ISO dates

## Progressive recall

Never dump full library. `recall_context` returns cards; expand only what you need.
"""


def _architecture_md() -> str:
    return """# Strata Memory 2.0 Architecture

```
LLM ──commit_memory──► Quality Kernel ──► CBT Middleware ──► SQLite (SoT)
                                              │
                                              └─► SQLite chroma (companion, rebuildable)

LLM ──recall_context──► Hybrid RRF (vector+FTS) ──► {id,summary,score}
LLM ──expand_memory_detail(id)──► full detail (scope-checked)

Ops: doctor | rebuild_index | stats | project | digest | forget_memory | export_memories
```

Principle: **LLM decides; deterministic code owns metadata, TTL, safety, and storage.**
"""


def _audit_resource() -> str:
    from .ops.inspection import inspect_local

    return json.dumps(inspect_local("audit", expected=_config), indent=2, ensure_ascii=False)


async def run() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="strata-memory",
                server_version=__version__,
                capabilities=ServerCapabilities(
                    tools=ToolsCapability(listChanged=None),
                    resources=ResourcesCapability(listChanged=None),
                ),
            ),
        )
