# Strata Memory 2.0 — Tool Reference

All tool descriptions follow **作用 + 触发 + 禁忌**. Errors return:

```json
{
  "status": "error",
  "error_code": "FUZZY_TIME",
  "message": "...",
  "how_to_fix": "Replace relative time with ISO date...",
  "retry_safe": true
}
```

---

## strata_init

Initialize palace, SQLite SoT, config.

```json
{ "mode": "personal", "api_key": "optional-if-STRATA_API_KEY-set" }
```

Embedding provider, model, base URL, and dimension come from the environment when the tool arguments are omitted:

- `STRATA_EMBEDDING_PROVIDER` — `local` (default, no API key), `siliconflow`, `openai`, or `openai_compatible`
- `STRATA_EMBEDDING_BASE_URL` — OpenAI-compatible embeddings root. SiliconFlow default `https://api.siliconflow.cn/v1`
- `STRATA_EMBEDDING_MODEL` — SiliconFlow default `BAAI/bge-m3`; local default `sentence-transformers/all-MiniLM-L6-v2`
- `STRATA_EMBEDDING_DIMENSION` — default `384` (bge-m3 is truncated to this). OpenAI `text-embedding-3-small` defaults to `1536` when that provider is selected
- `STRATA_EMBEDDING_API_KEY` or `STRATA_API_KEY` — required for non-loopback HTTP providers

`local` runs in-process (`uv sync --extra local`) and does not send text to an embedding API. Every other provider sends memory text and recall queries to the configured endpoint. A loopback `STRATA_EMBEDDING_BASE_URL` does not require a key.

Company:

```json
{ "mode": "company", "tenant_id": "factory_001" }
```

---

## commit_memory

```json
{
  "user_id": "user_001",
  "memory_type": "user_preference",
  "fact_claim": "User prefers dark mode in VS Code with Monokai Pro theme.",
  "confidence_score": 0.92,
  "session_id": "sess_1",
  "is_scratch": false,
  "context_tags": ["ide", "theme"]
}
```

Success:

```json
{
  "status": "ok",
  "memory_id": "a1b2c3d4e5f60718",
  "layer": "L0",
  "deduplicated": false,
  "indexed": true
}
```

Secrets: with the default `on_secret: "redact"` a detected secret is replaced by `[redacted:<kind>]` before the row is stored or embedded, and the response carries `secrets_redacted` (kind → count; empty when nothing was masked). With `on_secret: "reject"` (config or `STRATA_ON_SECRET`) the write fails with `SECRET_DETECTED`.

### Implementation conventions (this tree's code; not already-decided sentences from the approved specs)

These four items turn the approved implementation note's `source_rev` format check, card short form, and "an implementation may define a read-only local mapping" into testable behavior. The implementation note does not hard-code "store as lowercase" or "short form is the first 7 characters". Do not treat this block as language that was already decided in the approved requirements, design, or interface notes.

1. A full 40-character hexadecimal `source_rev` is stored lowercase. A `tag:` form is not case-normalized that way.
2. Card short form (`source_rev_short`): the first 7 characters of a 40-character hex commit; a `tag:` form is left as written. The short form must not replace the full `source_repo` / `source_rev` in `expand_memory_detail`.
3. For local, read-only expiry checks, a `tag:` prefix is stripped before looking up the object; this does not fetch over the network.
4. This tree's actual resolver is: `source_repo` resolves to an already-present local work tree if the path itself is a local repo, or if the current working directory's path or remotes match it. If it does not resolve, draw no expiry conclusion and do not treat that as expired. This is an implementation convention, not a complete mapping already decided in the approved specs. Step 1 of section 6 of the approved implementation note still leaves room for a preconfigured read-only local mapping.


Document pointers (optional parameters unless noted): `source_repo`, `source_path`, `source_rev`, `source_anchor`, `source_kind`, `source_logic_key`, `confirm_supersede` (boolean, default `false`), `supersedes_id`. Do not send an unpartitioned free `provenance` object as a way to write pointers (`PROVENANCE_OBJECT_NOT_ALLOWED`). Do not treat `journal_id` or `extractor` as required MCP parameters.

A complete pointer means `source_repo`, `source_path`, and `source_rev` are all non-empty and `source_rev` passes the format check (40-character hexadecimal commit, or a `tag:` prefix). `source_anchor`, `source_kind`, and `source_logic_key` are optional and do not count toward completeness. `source_kind` is not a required enum. Per the implementation conventions above, a 40-character hex `source_rev` is stored lowercase.

New writes of `decision_record` and `procedure_rule` require a complete pointer; missing any of the three is rejected with `how_to_fix` (for example `INCOMPLETE_SOURCE_POINTER`, `INVALID_SOURCE_REV`). Other types do not require a pointer; if any of the three is set, all three must be present. The write path does not fail because a Git object is missing locally or remotely, and does not access remote repositories by default.

Example with a complete pointer:

```json
{
  "user_id": "user_001",
  "memory_type": "decision_record",
  "fact_claim": "On 2026-08-10 the team adopted SQLite as the memory source of truth.",
  "confidence_score": 0.95,
  "source_repo": "https://example.com/strata-memory",
  "source_path": "docs/design/decision.md",
  "source_rev": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "source_logic_key": "sot",
  "confirm_supersede": false
}
```

Writes with a complete pointer do not use automatic Jaccard near-duplicate supersede, even when `supersede` defaults to true. They may only: (a) pass a validated `supersedes_id`, or (b) set `confirm_supersede=true` with a non-empty `source_logic_key` that uniquely matches the same `tenant_id`, `user_id`, `memory_type`, `source_repo`, and `source_path` among `active` rows. Matching on repo and path alone is not enough. Zero or several matches are rejected. If both (a) `supersedes_id` and (b) are supplied, (a) wins: validate that id first; if a non-empty `source_logic_key` on the old row disagrees with the new write, reject. Writes without a complete pointer must not take path (b), and must not use `confirm_supersede` to trigger Jaccard.

If the claim-text hash and all three pointer fields are identical to an existing active row, treat it as a duplicate submit and do not write a second row. If the hash matches but any of the three pointer fields differs (including only `source_rev` moving forward), the write must take (a) or a confirmed (b); otherwise it is rejected (`POINTER_VERSION_REQUIRES_SUPERSEDE`) and must not silently drop the new revision.

A `decision_record` with a complete pointer is stored with `ttl_days`, `ttl_seconds`, and `expires_at` empty / non-expiring. A `decision_record` without a pointer keeps the 365-day default. `procedure_rule` and other no-pointer TTL rules are unchanged.

Common errors: `SECRET_DETECTED` (only with `on_secret: "reject"`), `FUZZY_TIME`, `SPECULATION_AS_TRUTH`, `CLAIM_TOO_SHORT`, `LOW_CONFIDENCE` (→ scratch), `INCOMPLETE_SOURCE_POINTER`, `INVALID_SOURCE_REV`, `PROVENANCE_OBJECT_NOT_ALLOWED`, `POINTER_VERSION_REQUIRES_SUPERSEDE`, `SUPERSEDE_TARGET_INVALID`, `SUPERSEDE_LOGIC_NOT_FOUND`, `SUPERSEDE_LOGIC_AMBIGUOUS`, `CONFIRM_SUPERSEDE_REQUIRES_LOGIC_KEY`, `CONFIRM_SUPERSEDE_REQUIRES_POINTER`.

---

## promote_session

```json
{ "user_id": "user_001", "session_id": "sess_1" }
```

Default: does not clear document pointers.

---

## recall_context

```json
{
  "user_id": "user_001",
  "query": "coding IDE preferences",
  "context_depth": "deep",
  "limit": 8,
  "include_l0": true
}
```

`limit` caps the merged list. L0 is ranked with the other tiers. `include_l0: false` omits L0.

Ranking policy `relevance_first_v1` sorts unrounded relevance descending, then the old composite score (including session boost) for exact ties, then ID ascending. Both shallow and deep cards carry the policy in `score_breakdown`. `score`, `score_breakdown.relevance` and `score_breakdown.final` now display relevance rounded to four decimals; `secondary_score` displays the legacy composite. This changes the meaning of `score`; do not mix it with older composite scores or reconstruct tie order from rounded display values. Usage and recency only break relevance ties. Returned cards and detail access still touch usage/last-access time.

Nonfinite fusion weights raise `NONFINITE_RANKING_CONFIG` before retrieval/touch. A candidate with nonfinite lexical, relevance or secondary score is excluded with `nonfinite_score`; it is not assigned zero. Finite fusion weights are not renormalized and can yield relevance above 1. The local MCP JSON serializer and project service preserve the breakdown. Under approved R2-REMOTE-01, the separate remote `strata_recall` facade exposes only `ranking_policy` and `secondary_score` in its closed breakdown projection; see [remote output contract](remote-memory-service.md). It rejects unknown or invalid score metadata and counts the projection within its existing 6000-character card budget.

Response shape:

```json
{
  "status": "ok",
  "hits": [
    {
      "id": "a1b2c3d4e5f60718",
      "summary": "User prefers dark mode...",
      "memory_type": "user_preference",
      "layer": "L0",
      "score": 0.62,
      "score_breakdown": {
        "ranking_policy": "relevance_first_v1",
        "relevance": 0.62,
        "final": 0.62,
        "secondary_score": 0.31
      },
      "summary_truncated": false,
      "source_path": "docs/design/decision.md",
      "source_rev_short": "aaaaaaa",
      "pointer_missing": false
    }
  ],
  "token_estimate": 120,
  "truncated": false,
  "truncation": {
    "scan_limit": 300,
    "scan_limit_reached": false,
    "token_waterline_dropped": 0,
    "summaries_truncated": 0
  },
  "note": "Call expand_memory_detail for full text."
}
```

A summary that was cut short ends with ` …[truncated]` and has `summary_truncated: true`; `expand_memory_detail` returns the full text. `truncated` is true when any summary was cut, when the token budget dropped cards (`token_waterline_dropped`), or when the scan reached the newest `scan_limit` active rows, so older rows were not considered.

Cards must show the document pointer: `source_path`, `source_rev_short`, and `pointer_missing` (true when the row has no complete pointer). Per the implementation conventions under `commit_memory`, `source_rev_short` is the first 7 characters of a 40-character hex commit, and a `tag:` form is left as written. The short form on the card must not replace the full `source_repo` / `source_rev` from `expand_memory_detail`. When the check is local, read-only, and decidable, the card may also include `pointer_warning` with the exact text `指针可能过期`.

Detection is best-effort when assembling cards; on failure or timeout, draw no conclusion and do not block recall. The only warning wording is `指针可能过期`, and only when the check is local, read-only, and decidable. If it cannot be decided, draw no conclusion. Do not refuse recall or expand because the pointer may be stale. Do not access remote repositories by default on the write or recall path. Do not treat the memory as a substitute for that revision of the document. A warning is not a finding that the pointer "has expired". Do not rewrite the card's revision to the local tip. See also section 6 of [`设计/2026-11-13-记忆指针实现稿.md`](设计/2026-11-13-记忆指针实现稿.md):

1. Only if `source_repo` resolves to a local repository that already exists. If it does not resolve: no conclusion. The approved note allows an implementation to use a path that matches the current work tree, or a preconfigured read-only local mapping. This tree's actual resolver is the implementation convention above; the approved note still reserves that preconfigured-mapping option.
2. Read-only: does the local object database already have that `source_rev`? If the object is missing (including a shallow clone that did not fetch it): no conclusion, do not treat as expired, and do not fetch over the network to decide.
3. When the revision object is present locally, read-only check whether `source_path` is a file in that tree. If the path is missing or is not a file: warn `指针可能过期` (the document at that revision cannot be opened).
4. Explicitly not warning conditions: the local default-branch tip has moved on; the same path differs on tip; the worktree has uncommitted changes; the remote has not been fetched. Pointing at a historical revision is allowed and required to be displayed; do not mark a correctly pinned old revision as stale.

Misjudgment: if a warning was issued and it is later confirmed that `source_rev:source_path` can be opened locally (race or detection error), treat the case as "cannot judge" and do not keep the warning. A warning must not be escalated to a refusal, an automatic supersede, an automatic pointer rewrite, or a rewrite to tip. A missing Git environment must not cause recall to fail.

---

## expand_memory_detail

```json
{ "user_id": "user_001", "memory_id": "a1b2c3d4e5f60718" }
```

`SCOPE_VIOLATION` if user_id / tenant mismatch.

The response includes the parsed full `source_repo`, `source_path`, and `source_rev`, plus optional `source_anchor`, `source_kind`, and `source_logic_key` when present. If a short form is also returned, it must not be the only revision or repository field. Expiry detection uses the same rules as `recall_context` and does not refuse expand.

---

## strata_doctor

No params. Returns checks + issues + recommendation. `status` is `ok` only when there are no issues, otherwise `degraded`; `severity` is `none`, `warn` or `error`; `healthy` is true only with no issues.

---

## strata_rebuild_index

```json
{ "confirm": true }
```

Without `confirm=true` → `CONFIRMATION_REQUIRED`.

---

## strata_stats

Optional `{ "user_id": "user_001" }`. Returns waterlines, alerts, trajectory.

---

## strata_project

Optional `{ "user_id": "user_001" }`. Reconciles read-only Markdown for the configured tenant under `palace/projection/**`, including decision records and source pointers. An empty tenant means only the empty tenant. Ordinary default-tenant user paths remain `users/<user>/`; named tenants use `tenants/<tenant>/users/<user>/`. Path components are encoded.

Each output root is bound to its source database path. The database-side `<db-name>.projection_registry.json` records managed roots/scopes and must be retained with the database. Rebuilding removes obsolete managed files, including users whose active memory set is now empty. Other users/tenants and unrelated files are preserved.

Legacy files without ownership markers, user notes at generated paths, symbolic links, or roots owned by another database are refused. Inspect conflicting legacy artifacts before moving/removing them; regenerating does not erase external copies. Moving the database requires explicit migration of projection ownership or a new output root. Interrupted, unrecognizable temporary files require inspection; they are not silently deleted.

---

## strata_digest

```json
{ "dry_run": true }
```

Set `dry_run: false` to apply demotions/archives.

Must not auto-archive or automatically demote to L3 a `decision_record` that has a complete pointer because of a low score or long time unaccessed, and must not clear pointer fields. A `decision_record` without a pointer still follows the existing digest rules.

---

## strata_hygiene

```json
{
  "dry_run": true,
  "archive_expired": true,
  "rebuild_fts": false
}
```

Default `dry_run=true`. Set `dry_run=false` to archive expired rows. Do not paste `secret_hits` text into public logs. Optional `user_id` limits the scan. Default: does not clear document pointers.

---

## forget_memory and export_memories

These tools appear in the Quick matrix. Pointer and version-chain rules:

- `export_memories` still defaults to `include_archived=false`. That must not be read as "export the full version chain by default". Each exported object lists parsed `source_repo`, `source_path`, `source_rev`, and optional `source_anchor`, `source_kind`, `source_logic_key` in addition to `provenance`, and still includes `provenance`.
- `forget_memory` defaults to a hard delete, and `include_chain=true` physically deletes along the supersede chain. For a pointed memory with `include_chain=true`, the memory-side version chain is removed; to delete only the current row, pass `include_chain=false`. The document itself remains the Git path and revision. Do not use forget as a substitute for a supersede version chain.

After an actual forget call, all registered Markdown snapshots for the affected tenant/user are invalidated; run `strata_project` to recreate snapshots of surviving memories. A filter preview does not invalidate files. `projection_cleanup` reports `ok`, `error`, or `not_registered`, plus `files_removed`. `cleanup_complete` covers the supplied vector index and registered projection cleanup only: it does not certify unregistered exports, copied files, backups, or external systems.

A cleanup failure returns `status: partial` while retaining the actual SQLite `deleted_ids` and `deleted_count`; authoritative deletion is not rolled back. Repair ownership/permissions and rebuild the affected projection/index. A confirmed `match_all` filter can retry projection invalidation even with zero matching rows, but it also deletes any remaining memories in that scope: use it only when that is intended. Repeating an already deleted ID still returns `MEMORY_NOT_FOUND`; this is not a deletion ledger or a new idempotency guarantee.

---

## Quick matrix

| Tool | Required | Side effects |
|------|----------|--------------|
| strata_init | — | Writes config + DB |
| commit_memory | user_id, memory_type, fact_claim, confidence_score | SoT + optional vector |
| promote_session | user_id, session_id | SoT + vector |
| recall_context | user_id, query | Read + usage_count++ |
| expand_memory_detail | user_id, memory_id | Read + usage_count++ |
| forget_memory | user_id, and id or filter | Deletes SQLite + vector ids; invalidates registered projections. Filter needs confirm=true |
| export_memories | user_id | Read JSON |
| strata_doctor | — | Read |
| strata_rebuild_index | confirm=true | Wipes vectors only |
| strata_stats | — | Read |
| strata_project | — | Writes projection/ |
| strata_digest | — | May archive/demote |
| strata_hygiene | — | May archive expired rows; may rebuild FTS |
