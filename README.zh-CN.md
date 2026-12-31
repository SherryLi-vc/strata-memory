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

Strata Memory 帮助 AI Agent 在不同会话之间延续项目知识：做过什么决定、为什么这样决定，以及记录了哪些来源。获得同一项目记忆访问权限的 Agent 可以检索这些上下文，不必每次重新开始。

例如，一个 Agent 记录团队为什么选择 SQLite；后来的 Agent 可以召回这项决定、查看来源引用，并在决定发生变化时追溯版本历史。来源引用提供线索，不代表内容已经被证实。

[English](README.md) · **简体中文**

## 可以用它做什么

- 保存项目事实与决定，并在支持的接口中记录理由和来源。
- 召回简短的记忆卡片，展开查看详细内容与历史版本。
- 查看只读 Markdown 视图，删除记忆，或导出为 JSON。
- 让获得授权的不同 Agent 复用项目记忆，同时保留项目访问边界。

## 它如何工作

Strata 将记忆保存在 SQLite 中，以数据库为准。Markdown 文件是只读视图，不是第二份数据库。Agent 通过**模型上下文协议（MCP）**连接；这是调用工具的一种标准接口。

```text
Agent 或宿主应用 — 执行任务、审批操作
         |
         | MCP：本地标准输入输出，或经过认证的远程服务
         v
Strata Memory — 项目访问检查、记忆检索与历史版本
         |
         v
SQLite — 记忆的权威存储
         |
         +--> 只读 Markdown 视图 / JSON 导出
```

本地使用时，宿主启动 Strata，通过标准输入输出（stdio）与它通信。可选的远程服务提供范围更小、需要认证的接口，用于共享项目记忆。[Paperclip 集成](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/integrations/paperclip/README.md)是其中一种宿主集成方式；本地使用不依赖 Paperclip。

任务执行和操作审批仍由 Agent 或宿主负责。记忆内容不授予执行权限，正式项目仓库仍是工程事实的依据。本地与远程接口的工具集合和检索行为不同，具体边界见[远程服务说明](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/remote-memory-service.md)。

## V1.2 R1 开发分支

本版源码位于 `development/v1.2-r1`。V1.2 R1 是工程规划版本，软件包仍报告 **2.2.1**。请用提交号和文件校验值区分构建。本分支没有 release tag 或 PyPI 发布。

- **个人记忆**。SQLite 保留跨会话的记忆。可以查来源、修订决策、回看历史和删除记录。使用本地 hash 配置时按共同词语召回，无需调用模型。
- **工程交接**。把 Git 工作断点和下一步写入项目记录，切换客户端前可以检查代码变化、预览恢复内容。[用临时仓库试跑](docs/development-checkpoint.md)。
- **项目访问**。可选远程服务和 [Node 客户端](sdk/typescript/README.md)使用单独的项目绑定。个人配置适用于同一位受信任的操作者。

[复现 R1 开发验证](docs/verification/development-r1.md)，覆盖删除、索引一致性和 REST 客户端输入限制。

[工程验证索引](docs/verification/README.md)保留了 M1 和 Paperclip 的历史结果。当前开发版仍需分别完成真实宿主、模型质量、容量、生产授权和用户验收。

## 源码安装

使用 Python 3.11 或 3.12 和 [uv](https://docs.astral.sh/uv/)。已有开发版源码时，在仓库根目录从 `uv sync` 开始。分支同步到 GitHub 后才可使用下面的克隆命令。

```bash
git clone --branch development/v1.2-r1 --single-branch https://github.com/SherryLi-vc/strata-memory.git strata-memory-r1
cd strata-memory-r1
uv sync --locked
.venv/bin/strata-memory-mcp --help
.venv/bin/strata-memory-mcp handoff --help
```

安装依赖可能联网。首次使用建议单独建立临时库，避免影响已有数据。下列命令从当前检出目录启动服务，进程会等待客户端从标准输入发送 MCP 消息。

```bash
demo_palace="$(mktemp -d)" &&
STRATA_PALACE="$demo_palace" STRATA_EMBEDDING_PROVIDER=local STRATA_LOCAL_EMBED_BACKEND=hash .venv/bin/strata-memory-mcp
```

## 配置宿主

### Claude Code 与 Codex 共用本地记忆

安装完成后，在同一份源码目录下用 POSIX Shell 执行一次。以下命令新建一个私有临时目录，生成两份启动配置。试用期间需保留该目录。要长期使用，请在生成配置前改用持久磁盘上的空目录，权限设为仅当前用户可访问。

```bash
set -eu
palace="$(mktemp -d)"
palace="$(cd "$palace" && pwd -P)"
cli=.venv/bin/strata-memory-mcp
"$cli" setup --host codex --capabilities
"$cli" setup --host claude-code --offline-hash --palace "$palace" --check
"$cli" setup --host claude-code --offline-hash --palace "$palace"
"$cli" setup --host codex --offline-hash --palace "$palace"
```

将 JSON 里的服务条目合并到 Claude Code 配置，将 TOML 条目合并到 Codex 配置。保留命令和数据目录的绝对路径，两端使用相同的 `user_id`。个人配置只适用于同一位受信任的操作者，没有独立的项目授权边界。首次启动会初始化记忆库。`--check` 只检查路径兼容性和配置生成，不会替你写入宿主设置。

后续沿用同一目录。启动器会拒绝配置不匹配、符号链接或其他用户可访问的目录。请勿放宽检查或直接替换已有库。移动解释器后需重新生成配置。本地 hash 记忆服务无需下载模型或调用外部 API，无法拦截编辑器内部的每个动作。客户端自身仍可能使用在线服务。

### 其他启动方式

新库使用本地嵌入，默认目录为 `~/.strata/palace`。使用旧库前请核实配置，旧库可能指定了在线提供方。以下旧版 `setup --host` 命令生成的 Git 启动配置跟随仓库默认分支。要运行当前开发版，请将命令指定为本仓库 `.venv/bin/strata-memory-mcp` 的绝对路径，并使用专用数据目录。请只合并所需配置，保留宿主已有条目。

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

## 工具（13 个）— 本地 stdio MCP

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

- M1 是离线集成节点，不代表生产通过。实验控制功能仅支持预留和中止，不能应用业务写入；控制器使用合成数据与模拟通信验证，未验收真实推理链路。
- 上面的 13 个工具属于本地 stdio 服务，不是远程 Gateway 的工具清单。已测试的 Gateway 记忆接口是 remember/recall/get；真实 Agent 的最终工具列表和投毒验收仍未完成。
- 项目访问和租户隔离已有限定技术证据，不等于企业级安全认证。输入检查及借鉴认知行为疗法的规则不等于临床验证或心理安全保证；未明确核验的来源仍是调用者声明。
- 已记录的质量评测基线仍为 14/30 正确，未达到 27/30 目标。单题修复诊断不改写总分，也不代表完整质量评测通过。
- 独立 Mac mini 的正式容量结果待回传。真实本地模型、真实宿主和人工签认仍有未完成项。
- 本地 hash 召回匹配共同词语，不等于语义等价。可选模型和远程提供方需分别配置、验证；M1 完成不证明其质量。
- 导出记忆 JSON 不等于包含授权凭据、控制状态及所有副本的完整灾难恢复备份；删除也不等于清除了历史备份和外部副本。

## 许可

MIT — 见 [LICENSE](LICENSE)
