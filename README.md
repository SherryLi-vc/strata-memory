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

Strata uses SQLite as its source of truth and exposes read-only Markdown views. It provides access through the Model Context Protocol (MCP), versioned memories, and project-scoped access checks. Strata saves and retrieves memory; your agent or orchestration platform executes tasks and approves actions. The project repository remains the authority for engineering facts.

When a fact changes, strata does not overwrite the row. The previous memory is archived and linked (`supersedes_id` / `superseded_by`). A `decision_record` keeps the choice, the date, and what it replaced, so a later session can explain why the current fact is the current fact.

```json
{
  "user_id": "user_001",
  "memory_type": "decision_record",
  "fact_claim": "On 2026-08-10 the team decided SQLite is the memory source of truth, replacing the Markdown drawers.",
  "confidence_score": 0.95
}
```

Recall returns a short card. `expand_memory_detail` loads the chain: the new claim, `supersedes_id`, and the archived predecessor.

---

**Engineering evidence:** The [English verification index](docs/verification/README.md) separates the historical 35 Paperclip check records from M1 offline verification. “Independent” below and in archived reports means separate internal reviewers or validation agents, not a third-party audit, Paperclip endorsement or production certification.

## M1 integration status — 2026-12-08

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

## Obtain this milestone

Get the delivery branch:

```bash
git clone --branch milestone/m1-offline-integration --single-branch https://github.com/SherryLi-vc/strata-memory.git strata-memory-m1
cd strata-memory-m1
uv sync
STRATA_EMBEDDING_PROVIDER=local STRATA_LOCAL_EMBED_BACKEND=hash uv run strata-memory-mcp
```

You can also use the supplied local checkout. To reproduce the tested product exactly, check out `4dd6cc29d5681e7aa8273051f7d4bc9b149981d7`; later commits add documentation/evidence only. Detailed check scopes and internal provenance labels are in the [verification index](docs/verification/README.md) and linked public reports; internal reviewer commits are not checkout targets for this repository.

## Local MCP usage (M1 checkout)

Python 3.11+ and [uv](https://docs.astral.sh/uv/). The explicitly selected local hash backend above needs no API key and makes no model calls. Dependency installation can use the network; existing configurations and optional model backends may enable downloads or remote providers.

```bash
uv run strata-memory-mcp
```

Run from this checkout. The distribution name is `strata-memory-mcp`; an unpinned registry or Git installation does not reproduce this milestone.

That starts the MCP server on stdio. Data lives in `STRATA_PALACE` (default `~/.strata/palace`). A new palace defaults to the local embedder. A `config.json` that already names a provider is left alone. Host snippets do not set `STRATA_EMBEDDING_PROVIDER`, because an environment value overrides the saved palace.

Print a snippet for your host and merge it into the existing config. Do not replace the rest of the file.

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

Example for the M1 checkout (edit the absolute paths; generated setup snippets may use a different launcher):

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

- M1 is an offline integration milestone, not production approval. S3 only prepares/aborts control reservations; it cannot APPLY business writes. RS1 W-A/B/C was validated with synthetic data and MockTransport, not live inference.
- The 13 tools above describe the local stdio server, not the remote Gateway. The tested Gateway memory surface is remember/recall/get; its final real-agent tool-schema and poisoning acceptance remain incomplete.
- Project access and tenant isolation have scoped technical evidence; this is not a blanket enterprise-security certification. Input checks and CBT-related rules are not clinical validation or psychological-safety guarantees. Source labels remain caller assertions unless explicitly verified.
- The recorded PC30 v2 baseline remains 14/30 correct, below the 27/30 target. A corrected single-case diagnostic does not update that aggregate; no full quality pass is claimed.
- Formal capacity results from the separate Mac mini run are pending. Real local-model acceptance, real-host acceptance and human sign-off remain incomplete.
- Local hash retrieval matches shared words, not semantic equivalence. Optional models and remote providers require their own configuration and validation. M1 completion does not establish their quality.
- All subsequent module development is paused pending the user's next instruction. No release tag or PyPI release was created for M1.

## Develop

```bash
cd /absolute/path/to/this/checkout
uv sync --extra dev
uv run pytest -v
uv run python scripts/recall_benchmark.py
```

Packaging check: `uv build` and `uvx twine check dist/*`. Publishing is a maintainer action through PyPI Trusted Publishing (see DEVELOPMENT.md, "Releasing"). This repo does not contain a PyPI token.

Architecture: [docs/architecture.md](docs/architecture.md) · Tools: [docs/tools.md](docs/tools.md) · Security: [SECURITY.md](SECURITY.md) · 中文: [README.zh-CN.md](README.zh-CN.md)

## License

MIT — see [LICENSE](LICENSE)
