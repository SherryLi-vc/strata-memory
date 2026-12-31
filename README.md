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

English · [简体中文](README.zh-CN.md)

**Project-scoped memory that agents can share, inspect, and trace.**

Strata Memory helps AI agents carry project knowledge across sessions: what was decided, why it was decided, and which sources were recorded. Agents using the same authorized project memory can retrieve that context instead of starting from scratch.

For example, one agent can record why a team chose SQLite. A later agent can recall that decision, inspect its source references, and follow the version history when the decision changes. Source references are recorded context, not proof that a claim is correct.

## What you can do

- Save project facts and decisions, including reasons and source references where supported.
- Recall short memory cards and expand them to inspect details and earlier versions.
- Inspect read-only Markdown views, forget memories, and export them as JSON.
- Reuse a project's memory across authorized agents while retaining project access boundaries.

## How it fits together

Strata stores memory in SQLite, the authoritative data store. Markdown files are read-only views, not a second database. Agents connect through the **Model Context Protocol (MCP)**, a standard interface for calling tools.

```text
Agent or host application — task execution and approvals
         |
         | MCP: local stdio, or an authenticated remote service
         v
Strata Memory — project access checks, memory retrieval and history
         |
         v
SQLite — authoritative memory store
         |
         +--> Read-only Markdown views / JSON export
```

For local use, the host starts Strata and communicates through its standard input/output (stdio). The optional remote service exposes a smaller, authenticated interface for shared project memory. [Paperclip integration](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/integrations/paperclip/README.md) is one host integration; Paperclip is not required for local use.

Your agent or host remains responsible for executing tasks and approving actions. Stored memory does not grant permission to act, and the project repository remains the authority for engineering facts. Local and remote interfaces have different tool sets and retrieval behavior; the [remote service guide](https://github.com/SherryLi-vc/strata-memory/blob/milestone/m1-offline-integration/docs/remote-memory-service.md) describes those boundaries.

## Development branch · V1.2 R1

Use `development/v1.2-r1` to develop against this checkout. V1.2 R1 identifies the engineering plan. The distribution still reports **2.2.1**. Identify builds by commit and checksum. This branch has no release tag or PyPI release.

- **Personal memory.** Keep a local SQLite record across sessions. Inspect provenance, update a decision, recall its history or delete a memory. The hash profile matches shared terms without a model.
- **Engineering handoff.** Capture a Git checkpoint and the next step, inspect changes made since capture and review the recovery packet before switching clients. [Try a disposable repository](docs/development-checkpoint.md).
- **Project access.** The optional remote service and [Node client](sdk/typescript/README.md) use separate project bindings. The personal profile assumes one trusted operator.

[Reproduce the R1 development checks](docs/verification/development-r1.md) for deletion, index consistency and REST client limits.

The [engineering verification index](docs/verification/README.md) preserves historical M1 and Paperclip results. Those checks do not certify this checkout. Live-agent quality, production authorization, capacity and user acceptance remain outside the development claim.

## Install from source

Use Python 3.11 or 3.12 and [uv](https://docs.astral.sh/uv/). If you already have the development tree, start at `uv sync` in its root. The clone command applies once the branch is on GitHub.

```bash
git clone --branch development/v1.2-r1 --single-branch https://github.com/SherryLi-vc/strata-memory.git strata-memory-r1
cd strata-memory-r1
uv sync --locked
.venv/bin/strata-memory-mcp --help
.venv/bin/strata-memory-mcp handoff --help
```

Dependency installation may use the network. Keep a new store separate from existing user data. To try the stdio server in a disposable directory, run the following from the checkout. It waits for MCP input until the client disconnects.

```bash
demo_palace="$(mktemp -d)" &&
STRATA_PALACE="$demo_palace" STRATA_EMBEDDING_PROVIDER=local STRATA_LOCAL_EMBED_BACKEND=hash .venv/bin/strata-memory-mcp
```

## Configure a host

### Shared local memory for Claude Code and Codex

After installation, run these commands once from the same checkout in a POSIX shell. They create one private directory and print two launch configurations. Keep that directory for the lifetime of this experiment. For durable use, choose an empty, owner-only directory on persistent storage before generating the configurations.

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

Merge the JSON server entry into Claude Code and the TOML server entry into Codex. Keep the absolute paths intact. Both clients must supply the same `user_id`. This profile is for one trusted operator. It has no project authorization boundary. The first launch initializes the store. `--check` validates the directory and rendering only. Configuration generation does not change host settings.

Use the same directory on subsequent launches. An incompatible profile, a symbolic link or a directory accessible to others will be refused. Do not weaken these conditions or replace a store in place. Recreate the snippets if the interpreter moves. The hash profile uses no model downloads or API calls. It cannot intercept individual editor actions. The clients themselves may use online services.

### Other launchers

A new store defaults to local embeddings. The default directory is `~/.strata/palace`. An existing configuration may select a remote provider. Review it before sending data. The legacy `setup --host` commands below generate Git-based launchers that follow the repository default branch. To run this specific development build, use the absolute checkout path as shown below.

```bash
uv run strata-memory-mcp setup --host cursor
uv run strata-memory-mcp setup --host claude-code
uv run strata-memory-mcp setup --host claude-desktop
```

| Host | Config |
|------|--------|
| Cursor | `~/.cursor/mcp.json` or `.cursor/mcp.json` |
| Claude Code | `.mcp.json` or `mcpServers` in `~/.claude.json` |
| Claude Desktop | Settings → Developer → Edit Config |
| Hermes | `~/.hermes/config.yaml` — see [skills/strata-memory/references/hermes-config.yaml](skills/strata-memory/references/hermes-config.yaml) |

Example for this checkout (edit the absolute paths; generated setup snippets may use a different launcher):

```json
{
  "mcpServers": {
    "strata-memory": {
      "type": "stdio",
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/this/checkout", "run", "strata-memory-mcp"],
      "env": {
        "STRATA_PALACE": "/absolute/path/to/palace",
        "STRATA_EMBEDDING_PROVIDER": "local",
        "STRATA_LOCAL_EMBED_BACKEND": "hash"
      }
    }
  }
}
```

Claude Desktop's snippet is the same shape and is valid JSON. Desktop does not expand `${VAR}`; edit the palace path in that file if you need to. Use an absolute checkout path in the host configuration.

Then call `strata_init` once and `strata_doctor`. Both report the effective embedding provider, model, and backend. With the default provider, `summary.api_key.usable` is true because no key is required.

## Examples

Commit a preference:

```json
{
  "user_id": "user_001",
  "memory_type": "user_preference",
  "fact_claim": "User prefers the Monokai Pro theme with dark mode in VS Code.",
  "confidence_score": 0.92
}
```

Recall cards. `limit` applies to L0, scratch, and every other tier. `include_l0` defaults to true.

```json
{
  "user_id": "user_001",
  "query": "Monokai Pro theme dark mode",
  "limit": 3,
  "include_l0": true
}
```

Expand one id:

```json
{ "user_id": "user_001", "memory_id": "<id from hits>" }
```

Forget one memory, or a filtered set. A filter does nothing until `confirm` is true. The row is removed from SQLite and from the vector index, so `strata_rebuild_index` cannot bring it back.

```json
{ "user_id": "user_001", "memory_id": "<id>" }
```

```json
{ "user_id": "user_001", "memory_type": "episodic_event", "confirm": true }
```

Export JSON (MCP `export_memories`, or the CLI):

```bash
uv run strata-memory-mcp export --user user_001 --out memories.json
```

## What the default embedder is

`local` tries fastembed, then sentence-transformers. If neither is installed, it uses a deterministic hashing embedder: offline, no download, no key. Hashing matches shared words. It does not match paraphrases. `scripts/recall_benchmark.py` reports literal-overlap and paraphrase scores separately, and it runs the semantic backend only when fastembed is installed.

For a semantic model:

```bash
uv sync --extra local
uv run strata-memory-mcp
```

That pulls the optional `local` extra (fastembed / ONNX). The first run downloads `sentence-transformers/all-MiniLM-L6-v2` and needs a network. Offline, that download fails quickly and tells you to set `STRATA_LOCAL_EMBED_BACKEND=hash` (or `STRATA_EMBEDDING_HASH_FALLBACK=1`) instead of hanging. After a successful download the weights stay on the machine. The index stores the embedder identity. A provider or model change refuses vector reads and writes until `strata_rebuild_index(confirm=true)`.

Cloud endpoints are opt-in. They receive memory text and recall queries.

| Variable | Role |
|----------|------|
| `STRATA_EMBEDDING_PROVIDER` | `local` (default), `siliconflow`, `openai`, `openai_compatible` |
| `STRATA_EMBEDDING_BASE_URL` | OpenAI-compatible `POST /embeddings` root. SiliconFlow is `https://api.siliconflow.cn/v1` |
| `STRATA_EMBEDDING_MODEL` | Model id |
| `STRATA_EMBEDDING_DIMENSION` | Vector length. Default 384 |
| `STRATA_EMBEDDING_API_KEY` or `STRATA_API_KEY` | Required for non-loopback HTTP providers |

A `config.json` that already names `siliconflow` keeps that provider. Set `STRATA_EMBEDDING_PROVIDER=local` to switch, then rebuild.

## Tools (13) — local stdio MCP

| Tool | Use |
|------|-----|
| `strata_init` | Create the palace and SQLite store |
| `commit_memory` | Write one validated memory record |
| `promote_session` | Promote that session's scratch rows |
| `recall_context` | Ranked cards. `limit` covers every tier. `include_l0` controls L0 |
| `expand_memory_detail` | Full text for one id |
| `forget_memory` | Delete by id, or by filter with `confirm=true` |
| `export_memories` | JSON for one user and tenant |
| `strata_doctor` | SQLite vs index, and whether a key is required |
| `strata_rebuild_index` | Rebuild vectors from SQLite. `confirm=true` |
| `strata_stats` | Layer counts |
| `strata_project` | Read-only Markdown view |
| `strata_digest` | Demote or archive. Default dry-run |
| `strata_hygiene` | Expired rows, hash duplicates, secret scan |

`memory_type` is `factual_truth`, `user_preference`, `procedure_rule`, `episodic_event`, or `decision_record`. The first three default to L0.

## FAQ

**Where do memories live?**  
SQLite under `STRATA_PALACE` (default `~/.strata/palace`) stores the source of truth and rebuildable vector index. Markdown from `strata_project` is a read-only view.

**Does this phone home?**  
The explicit local hash backend does not send memory text to a model service. Optional local semantic backends may download weights; configured cloud providers receive memory text and queries. Check the effective configuration with `strata_doctor`.

**Why is a fact different from last month?**  
Look at `decision_record` rows and at `supersedes_id` / `superseded_by` on the expanded card. The old row is archived, not destroyed, unless you `forget_memory`.

**Can I delete something?**  
Yes. `forget_memory` by id, or by `memory_type` / `layer` / `session_id` / `query` with `confirm=true`. Deletion is scoped to `user_id` and `tenant_id`. A rebuild will not restore deleted rows.

**How do I back up?**  
`export_memories` or `strata-memory-mcp export --user USER --out memories.json` exports memory records. This is not a complete disaster-recovery backup of access credentials, control state, and every data copy. `strata_project` produces a read-only Markdown view.

**Does recall dump the whole palace?**  
No. You pass a query and a `limit` (1–20). L0 facts, preferences, and procedures are ranked against that query. They are not pinned to the front of the list with a score of 1.

**Will it store a password or an API key?**  
Detection is best-effort, not a guarantee. By default the local `commit_memory` path masks a detected secret before anything is stored, embedded or audited: `key AKIA…` becomes `key [redacted:aws_access_key_id]`, and the response lists what was masked in `secrets_redacted`. Set `"on_secret": "reject"` in the palace `config.json` (or `STRATA_ON_SECRET=reject`) to refuse such writes with `SECRET_DETECTED` instead. Detection is pattern-based (cloud and API keys, tokens, private keys, JWTs, passwords, credentials in URLs), so it can miss a secret with no recognizable shape. The quality kernel also rejects emotion-only text, fuzzy times (`yesterday`, `刚才`), and speculation stored as `factual_truth`. Other memory tools also block or redact secrets; this is a write-time check, not a claim that the feature is unique.

**The doctor says the key is missing.**  
You selected a cloud provider. Set the key in the host environment, not in chat. Or switch `STRATA_EMBEDDING_PROVIDER` back to `local`.

## Breaking changes in 2.2

- New installs default to `STRATA_EMBEDDING_PROVIDER=local`. A saved `config.json` that names `siliconflow` (or another provider) is unchanged. A palace file with no embedding block stays on SiliconFlow, which was the historical default.
- `recall_context` ranks L0 and scratch with everything else and applies `limit` to that list. Scores are no longer a constant 1.0. `include_l0` is on the MCP tool (default true). `current_turn_only` still leaves L0 out.
- The distribution name is `strata-memory-mcp`. `uvx strata-memory` installs a different project.

## Upgrading from an older version

Indexes built before 2.2.1 have no embedder stamp (`l2_vector/embedder.json`). After upgrading:

1. `recall_context` keeps working, but on the lexical path only. The reply carries `fusion.vector_skipped = "EMBEDDER_UNSTAMPED"` and a warning. `commit_memory` still writes to SQLite; it skips the vector until the index is stamped.
2. Run `strata_rebuild_index` with `confirm=true` once. It re-embeds every active memory from SQLite and writes the stamp. With a cloud provider this re-embeds every row, which costs API calls.
3. Run `strata_doctor`. `embedder_stamp` and `vector_coverage` should both be ok.

`strata_rebuild_index` without `tenant_id` rebuilds every tenant. With `tenant_id` it deletes and re-adds only that tenant's vectors; other tenants are untouched. If the index is unstamped or was built by another embedder, a tenant-scoped call rebuilds all tenants instead (`scope: "all"`, `escalated_from_tenant`), because the other vectors are unusable anyway. Changing the embedding provider or model still requires a rebuild before vector recall resumes (`EMBEDDER_MISMATCH`).

## Acceptance boundaries and remaining work

- M1 is an offline integration milestone, not production approval. The experimental controls only prepare or abort reservations; they cannot apply business writes. Controller checks used synthetic data and mocked transport, not live inference.
- The 13 tools above describe the local stdio server, not the remote Gateway. The tested Gateway memory surface is remember/recall/get; its final real-agent tool-schema and poisoning acceptance remain incomplete.
- Project access and tenant isolation have scoped technical evidence; this is not a blanket enterprise-security certification. Input checks and rules inspired by cognitive behavioral therapy are not clinical validation or psychological-safety guarantees. Source labels remain caller assertions unless explicitly verified.
- The recorded quality-evaluation baseline remains 14/30 correct, below the 27/30 target. A corrected single-case diagnostic does not update that aggregate; no full quality pass is claimed.
- Formal capacity results from the separate Mac mini run are pending. Real local-model acceptance, real-host acceptance and human sign-off remain incomplete.
- Local hash retrieval matches shared words, not semantic equivalence. Optional models and remote providers require their own configuration and validation. M1 completion does not establish their quality.

## Develop

```bash
cd /absolute/path/to/this/checkout
uv sync --locked --extra dev
uv run pytest -v --deselect=tests/test_fusion_eval.py::test_held_out_fusion_eval_is_deterministic --deselect=tests/test_fusion_eval.py::test_generate_held_out_summary
```

Packaging check: `uv build` and `uvx twine check dist/*`. Publishing is a maintainer action through PyPI Trusted Publishing (see DEVELOPMENT.md, "Releasing"). This repo does not contain a PyPI token.

Architecture: [docs/architecture.md](docs/architecture.md) · Tools: [docs/tools.md](docs/tools.md) · Security: [SECURITY.md](SECURITY.md) · 中文: [README.zh-CN.md](README.zh-CN.md)

## License

MIT — see [LICENSE](LICENSE)
