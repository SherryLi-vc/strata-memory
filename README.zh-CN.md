# strata-memory

<p align="center">
  <a href="./assets/brand/README.md">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="./assets/brand/extensions/lockup_dark_transparent.svg">
      <img alt="strata-memory" src="./assets/brand/extensions/lockup_light_transparent.svg" width="420">
    </picture>
  </a>
</p>

[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-Compatible-blue)](https://modelcontextprotocol.org)

**让不同 Agent 共享、查看并追溯同一项目的记忆。**

Strata 以 SQLite 为真相源，提供只读 Markdown 视图、MCP 接口、记忆版本链和项目级访问检查。Strata 负责记忆，ACP 负责任务控制，正式项目仓库负责工程事实。

事实变化时，旧行不会被覆盖。旧记忆归档，并用 `supersedes_id` / `superseded_by` 串成版本链。`decision_record` 留下决定、日期，以及它取代了什么。之后的会话可以解释「为什么现在这条才算数」。

[English](README.md) · **简体中文**

## M1 集成状态 — 2026-12-08

最新已验收节点位于 [`milestone/m1-offline-integration`](https://github.com/SherryLi-vc/strata-memory/tree/milestone/m1-offline-integration)，已完成 M1 离线范围的限定技术验收。默认 `main` 展示当前进度说明，M1 实现尚未合入 `main`；未发布正式 release。**Strata 负责记忆，ACP 负责任务控制，项目正式仓库负责工程事实。** 目标是在相同用户、项目和记忆库下切换 Agent 时继承记忆，同时保留身份与权限边界。

| 范围 | 当前证据 |
|---|---|
| 08 基线 | 固定源码 `15f2877a06f1fba9325e467ef2d40ea9a43e89f0`；wheel 及安装后 13 项独立检查已获限定验收 |
| 基线已包含 | Decision/Budget 与证据表示、本地 profiles、实验控制与配置、私有证据消费、R2 召回排序和来源标注 |
| S3-P1 | 限定源码审核通过后已集成；仅控制预留与中止，不含业务数据 APPLY |
| RS1 W-A/B/C | 限定源码审核通过后已集成；仅合成输入与 MockTransport，默认控制器关闭，M1 不做真实模型验证 |
| M1 制品 | 新 wheel 已构建安装：210 项受影响源码检查、17 项安装 smoke 通过；最终独立安装 5 项检查通过，E11 已完成限定验收 |

M1 产品源码：`4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`。新 wheel SHA-256：`4b16e1591dd5716f5231f7b0beda73d103fb8d1968e51404c559b4b627643c87`。[M1 集成证据与同步说明](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E00/M1/handoff.md)。首次安装 smoke 因验证脚本语法错误未执行测试；修正后复用同一 wheel 通过，失败与通过日志均保留。作者验证与最终独立验收分别记录，见[最终验收](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/审查/E11/20261208-81-M1-final/handoff.md)及[独立安装证据](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E03/20261208-m1-install/handoff.md)。

08 wheel SHA-256：`86efddbd11f2fe0bda7010f9f686ddacbcab9b5cf791c31aa935120bc9e8d0d1`。[基线来源与作者证据](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/测试/E00/20261208-combination-08/handoff.md)。E11 在 `60c55975eb87414601dba6fb05b1263249c193f2` 接受限定独立验收，不代表生产就绪。

M1 不包含 B2 生产信任启用、真实模型调用、容量结论、Gate B 晋升或质量评测通过。内部配置及证据类型不等于生产授权。M1 交回后暂停，等待用户安排。目标仓库已确认为 [SherryLi-vc/strata-memory](https://github.com/SherryLi-vc/strata-memory)。交付分支为 `milestone/m1-offline-integration`；没有 release tag 或 PyPI 发布。

## 获取本里程碑

获取此交付分支：

```bash
git clone --branch milestone/m1-offline-integration --single-branch https://github.com/SherryLi-vc/strata-memory.git strata-memory-m1
cd strata-memory-m1
uv sync
STRATA_EMBEDDING_PROVIDER=local STRATA_LOCAL_EMBED_BACKEND=hash uv run strata-memory-mcp
```

也可使用已提供的本地检出目录。准确复现受测产品请检出 `4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`；后续提交仅补文档与证据。S3 独立五项、W-C 独立七项证据分别获 E11 `ea56ccbfe445663b6d0caab4c981f99e8ca500e1`、`1263a3d27ef2add85e58d7280ef58bc263bf8677` 接受；最终 M1 组合制品已通过 E03 独立安装与 E11 `c7d6656e896cc4f4be8d1dbcfada2d7fdeb6000c` 限定验收。

## 本地 MCP 用法（在 M1 检出目录中）

需要 Python 3.11+ 和 [uv](https://docs.astral.sh/uv/)。上面的显式本地 hash 配置不需要 API key，也不调用模型服务。安装依赖可能联网；已有配置或可选模型后端可能启用权重下载或远程提供方。

```bash
uv run strata-memory-mcp
```

请在本地检出目录运行。发行包名为 `strata-memory-mcp`；未固定版本的包仓库或 Git 安装不能复现本里程碑。

数据目录是 `STRATA_PALACE`（默认 `~/.strata/palace`）。新 palace 默认 `local`。已经写了提供方的 `config.json` 保持原样。配置片段不会设置 `STRATA_EMBEDDING_PROVIDER`。

给宿主打印一段配置，合并进现有文件，不要整文件覆盖：

```bash
uv run strata-memory-mcp setup --host cursor
uv run strata-memory-mcp setup --host claude-code
uv run strata-memory-mcp setup --host claude-desktop
```

然后调用一次 `strata_init`，再调用 `strata_doctor`。默认提供方下 `summary.api_key.usable` 为 true，因为不需要密钥。

`strata-memory-mcp` 是同一个服务器，已有配置可以继续用这个命令。

## 例子

写入一条偏好：

```json
{
  "user_id": "user_001",
  "memory_type": "user_preference",
  "fact_claim": "User prefers the Monokai Pro theme with dark mode in VS Code.",
  "confidence_score": 0.92
}
```

召回。`limit` 对 L0、scratch 和其他层一起生效。`include_l0` 默认 true。

```json
{
  "user_id": "user_001",
  "query": "Monokai Pro theme dark mode",
  "limit": 3,
  "include_l0": true
}
```

忘掉一条，或按过滤条件删除。过滤删除必须 `confirm=true`。SQLite 行和向量 id 都会去掉，之后 `strata_rebuild_index` 不会把它们找回来。

```json
{ "user_id": "user_001", "memory_id": "<id>" }
```

导出 JSON：

```bash
uv run strata-memory-mcp export --user user_001 --out memories.json
```

## 默认嵌入

`local` 会先尝试 fastembed，再尝试 sentence-transformers。两个都没装时，使用确定性的哈希嵌入：离线、不下载、不需要 key。哈希匹配的是相同的词，不是改写后的句子。

语义模型：

```bash
uv sync --extra local
uv run strata-memory-mcp
```

这会安装可选的 `local` extra。第一次可能下载 `sentence-transformers/all-MiniLM-L6-v2`，之后留在本机。换提供方、模型或维度后要重建索引。

云端端点是可选项。一旦选用，记忆正文和召回查询会发到那个端点。SiliconFlow 的地址是 `https://api.siliconflow.cn/v1`，模型 `BAAI/bge-m3`。已经写了 `siliconflow` 的 `config.json` 不会被改掉。

## 本地 stdio MCP 工具（13 个）

| 工具 | 用途 |
|------|------|
| `strata_init` | 创建 palace 和 SQLite |
| `commit_memory` | 写入一条通过输入校验的记忆 |
| `promote_session` | 把该会话的 scratch 晋升为持久记忆 |
| `recall_context` | 按相关度排序的卡片。`limit` 覆盖所有层 |
| `expand_memory_detail` | 按 id 展开全文 |
| `forget_memory` | 按 id 删除，或带 `confirm=true` 按过滤条件删除 |
| `export_memories` | 导出当前用户和租户的 JSON |
| `strata_doctor` | SQLite 与索引是否一致，以及是否需要 key |
| `strata_rebuild_index` | 从 SQLite 重建向量。必须 `confirm=true` |
| `strata_stats` | 分层计数 |
| `strata_project` | 只读 Markdown |
| `strata_digest` | 降级或归档。默认 dry-run |
| `strata_hygiene` | 过期、重复、秘密残留扫描 |

`memory_type`：`factual_truth`、`user_preference`、`procedure_rule`、`episodic_event`、`decision_record`。前三类默认进 L0。

## 常见问题

**记忆存在哪？**  
`STRATA_PALACE` 下的 SQLite。向量索引位于 `l2_vector/vectors.sqlite3`，可从 SQLite 真相源重建。`strata_project` 的 Markdown 只是只读视图。

**会把正文发出去吗？**  
显式本地 hash 后端不向模型服务发送正文。可选本地语义后端可能下载权重，配置的云端提供方会收到正文和查询。请用 `strata_doctor` 核对实际生效配置。

**为什么这条事实和上个月不一样？**  
看 `decision_record`，以及展开后的 `supersedes_id` / `superseded_by`。旧行是归档，不是删除，除非调用了 `forget_memory`。

**能删除吗？**  
可以。按 id，或按 `memory_type` / `layer` / `session_id` / `query` 且 `confirm=true`。范围限定在 `user_id` 和 `tenant_id`。重建索引不会恢复已删除的行。

**召回会把整个库倒出来吗？**  
不会。必须带 query 和 `limit`（1–20）。L0 的事实、偏好、规程按查询排序，不再固定排在最前面、分数也不再恒为 1。

**会存密码或 API key 吗？**  
检测尽力而为，不保证识别全部秘密。本地 `commit_memory` 默认在存储、向量化和写审计之前就把识别到的密钥替换掉：`key AKIA…` 会变成 `key [redacted:aws_access_key_id]`，返回里的 `secrets_redacted` 列出替换了哪些。如果想直接拒绝这类写入，在 palace 的 `config.json` 里设 `"on_secret": "reject"`（或环境变量 `STRATA_ON_SECRET=reject`），会返回 `SECRET_DETECTED`。识别基于规则（云和 API 密钥、token、私钥、JWT、密码、URL 里的凭据），没有明显格式的密钥可能漏掉。Quality Kernel 还会拒绝纯情绪、模糊时间（`yesterday`、`刚才`），以及写成 `factual_truth` 的推测。别的记忆工具也会拒绝或脱敏。这是写入时检查，不是独有能力。

## 2.2 的行为变化

- 新安装默认 `STRATA_EMBEDDING_PROVIDER=local`。`config.json` 里已经写了 `siliconflow` 或其他提供方的，保持原样。
- `recall_context` 把 L0 和 scratch 放进同一排序，`limit` 作用在这张名单上。`include_l0` 出现在 MCP 参数里（默认 true）。`current_turn_only` 仍然不注入 L0。
- 发行包名是 `strata-memory-mcp`。`uvx strata-memory` 装到的是另一个项目。

## 从旧版本升级

2.2.1 之前建的向量索引没有嵌入器标记（`l2_vector/embedder.json`）。升级后：

1. `recall_context` 照常可用，但只走词法召回。返回里有 `fusion.vector_skipped = "EMBEDDER_UNSTAMPED"` 和一条提示。`commit_memory` 照常写 SQLite，在索引打上标记之前不写向量。
2. 执行一次 `strata_rebuild_index`（`confirm=true`）。它从 SQLite 重新嵌入全部有效记忆并写入标记。用云端提供方时会把每一行重新嵌入一遍，会产生调用费用。
3. 执行 `strata_doctor`，`embedder_stamp` 和 `vector_coverage` 两项都应为 ok。

`strata_rebuild_index` 不带 `tenant_id` 时重建所有租户。带 `tenant_id` 时只删除并重建该租户的向量，其他租户不动。如果索引没有标记、或由别的嵌入器建成，按租户的调用会改为重建全部租户（返回 `scope: "all"` 和 `escalated_from_tenant`），因为其他租户的向量本来也不能用。更换嵌入提供方或模型后，仍需 rebuild 才能恢复向量召回（`EMBEDDER_MISMATCH`）。

## 验收边界与剩余工作

- M1 是离线集成节点，不代表生产通过。S3 仅控制预留和中止，不能 APPLY 业务写入；RS1 W-A/B/C 使用合成数据与 MockTransport 验证，未验收真实推理链路。
- 上面的 13 个工具属于本地 stdio 服务，不是远程 Gateway 的工具清单。已测试的 Gateway 记忆接口是 remember/recall/get；真实 Agent 的最终工具列表和投毒验收仍未完成。
- 项目访问和租户隔离已有限定技术证据，不等于企业级安全认证。输入检查及 CBT 相关规则不等于临床验证或心理安全保证；未明确核验的来源仍是调用者声明。
- PC30 v2 已记录基线仍为 14/30 正确，未达到 27/30 目标。单题修复诊断不改写总分，也不代表完整质量评测通过。
- 独立 Mac mini 的正式容量结果待回传。真实本地模型、真实宿主和人工签认仍有未完成项。
- 本地 hash 召回匹配共同词语，不等于语义等价。可选模型和远程提供方需分别配置、验证；M1 完成不证明其质量。
- 导出记忆 JSON 不等于包含授权凭据、控制状态及所有副本的完整灾难恢复备份；删除也不等于清除了历史备份和外部副本。
- 后续模块开发已暂停，等待用户安排；M1 没有创建 release tag 或发布 PyPI 包。

## 许可

MIT — 见 [LICENSE](LICENSE)
