# Strata Memory 2.0 — Architecture

## Design laws

1. **LLM decides; deterministic code executes.**
2. **SQLite is the only Source of Truth.**
3. **Vector DB and Markdown are companions / projections — rebuildable.**
4. **Tool descriptions are legal contracts** (作用 / 触发 / 禁忌).
5. **Progressive disclosure** — never dump full corpus into context.

## Storage stack

```
palace/
├── config.json                 # mode, budgets, embedding (no full api_key)
├── truth/
│   └── strata.db               # SoT: memories, audit_log, trajectory, FTS5
├── l2_vector/                  # SQLite vector companion (rebuildable)
├── projection/                 # read-only Markdown dump
├── audit_logs/                 # optional human Markdown audit
└── system/
```

### memories table (core fields)

| Field | Role |
|-------|------|
| id | Opaque memory id |
| tenant_id, user_id, session_id | 3-axis isolation |
| memory_type | factual_truth / user_preference / procedure_rule / episodic_event / decision_record (existing type; not a new sixth type) |
| fact_claim / summary / detail | claim + progressive fields |
| content_hash | dedup |
| layer | L0 / L1 / L2 / L3 / scratch |
| confidence, importance, emotional_salience | scoring inputs |
| ttl_seconds, expires_at | lifecycle |
| is_negative_schema, is_scratch | safety / buffer flags |
| provenance | JSON. Document-pointer keys `source_repo`, `source_path`, `source_rev`, and optional `source_anchor`, `source_kind`, `source_logic_key`, kept apart from write-context keys (`session_id`, `pipeline`, and possibly `supersede_of`, `near_jaccard`). `journal_id` / `extractor` are not current keys. |

`SCHEMA_VERSION` stays 3; this round does not add first-class pointer columns or raise a v4 schema.

### Implementation conventions (this tree's code; not already-decided sentences from the approved specs)

These four items turn the approved implementation note's `source_rev` format check, card short form, and "an implementation may define a read-only local mapping" into testable behavior. The implementation note does not hard-code "store as lowercase" or "short form is the first 7 characters". Do not treat this block as language that was already decided in the approved requirements, design, or interface notes.

1. A full 40-character hexadecimal `source_rev` is stored lowercase. A `tag:` form is not case-normalized that way.
2. Card short form (`source_rev_short`): the first 7 characters of a 40-character hex commit; a `tag:` form is left as written. The short form must not replace the full `source_repo` / `source_rev` in `expand_memory_detail`.
3. For local, read-only expiry checks, a `tag:` prefix is stripped before looking up the object; this does not fetch over the network.
4. This tree's actual resolver is: `source_repo` resolves to an already-present local work tree if the path itself is a local repo, or if the current working directory's path or remotes match it. If it does not resolve, draw no expiry conclusion and do not treat that as expired. This is an implementation convention, not a complete mapping already decided in the approved specs. Step 1 of section 6 of the approved implementation note still leaves room for a preconfigured read-only local mapping.

## Write path

```
commit_memory
  → QualityKernel.validate (type, length, secrets, fuzzy time, speculation)
  → deterministic pointer check (required by type, or all three fields if any is set; source_rev format; 40-hex stored lowercase per the convention above)
  → CBTMiddleware.assess (distortions + redaction)
  → exact-hash dedup (no-pointer rows keep the current-tree rule; a complete pointer must also compare the three pointer fields)
  → if a complete pointer is present, skip automatic Jaccard; only a validated supersedes_id or a confirmed source_logic_key
  → TruthStore.insert_memory (pointers written into provenance; a decision_record with a complete pointer does not expire)
  → embed + SQLite vector upsert (metadata may include pointer keys; failure does not roll back SoT; SoT provenance remains authoritative)
  → audit + trajectory
```

The write path does not access remote repositories by default and does not fail because a Git object is missing locally. An unvalidated external `supersedes_id` must not be sent down the current-tree archive path that updates by id and `status='active'` with no tenant/user check.

## Read path

```
recall_context
  → candidates: L0 (unless include_l0=false) + this session's scratch + other layers
  → lexical BM25 over that pool, optionally blended with vector similarity
  → raw relevance descending, legacy multi-signal tie-break, stable ID, then limit and token budget
  → return cards: id, summary, score, layer, type, plus pointer display (source_path, source_rev_short, pointer_missing; pointer_warning when decidable)

expand_memory_detail(id)
  → scope check (user_id + tenant_id)
  → full detail (cap 4000 chars) + CBT defusion if needed
  → parsed full pointer fields (source_repo / source_path / source_rev, and optional keys). A short form must not replace the full revision and repository id.
```

Expiry detection is local, read-only, and only warns when decidable. If it cannot be decided, draw no conclusion. Do not refuse recall; do not access remotes by default; do not rewrite the card revision to the local tip; a detection failure must not fail recall. The only warning wording is `指针可能过期`. See also section 6 of [`设计/2026-11-13-记忆指针实现稿.md`](设计/2026-11-13-记忆指针实现稿.md):

1. Only if `source_repo` resolves to a local repository that already exists. If it does not resolve: no conclusion. The approved note allows a path that matches the current work tree, or a preconfigured read-only local mapping. This tree's actual resolver is the implementation convention above; the approved note still reserves that preconfigured-mapping option.
2. If the local object database does not already have that `source_rev` (including a shallow clone that did not fetch it): no conclusion, do not treat as expired, and do not fetch over the network to decide.
3. When that revision object is present locally, warn `指针可能过期` only if `source_path` is missing or is not a file in that tree.
4. The local default-branch tip moving on, the path differing on tip, a dirty worktree, or a remote not having been fetched are not warning conditions. Do not mark a correctly pinned historical revision as stale.

Misjudgment: if a warning was issued and `source_rev:source_path` can then be opened locally (race or detection error), treat the case as "cannot judge" and do not keep the warning. A warning must not become a refusal, an automatic supersede, an automatic pointer rewrite, or a rewrite to tip. A missing Git environment must not cause recall to fail. Short-form and local lookup follow the implementation conventions above (7-character hex short form; `tag:` left as written and stripped only when looking up the object).


## Hybrid RRF

```
score(d) = Σ 1 / (k + rank_i(d) + 1)   for each ranked list i
k = 60 (standard)
```

FTS5 `OR` queries still propose candidates. Under `relevance_first_v1`, cards sort by unrounded query relevance descending (squashed Okapi BM25 blended with vector similarity when available), then the legacy multi-signal product descending only for exact relevance ties, then stable ID ascending. The legacy product includes recency, importance, usage, freshness and the existing session boost. A missing vector branch leaves lexical ranking in place. The relevance floor, filters, limits, token budget and returned-card touch behavior remain unchanged.

Card `score` and `score_breakdown.final` now mean relevance rounded to four decimals; `secondary_score` retains the old composite value. Each shallow/deep breakdown carries `ranking_policy=relevance_first_v1`; deep `fusion.rerank` matches. Display rounding does not define ties. Finite non-normalized fusion weights are not renormalized, so relevance need not lie in [0,1]. Nonfinite lexical/relevance/secondary scores exclude that candidate with `nonfinite_score` before sorting or touch. This is an approved score compatibility change: clients must not compare old composite scores with new relevance scores. See [R2 design](设计/E10/ranking-r2/design.md), approved by E11 `c5d26103ea15f74e6239e1e0eb7a90095a534442`.

## CBT & cooling

- Pure Python regex middleware (not LLM conscience)
- Negative schema → force scratch + block L0
- Passive recall: defusion frame; active: hide negatives

## Lifecycle (digest job)

- TTL expired → `archive` (Inhibitory Control — no hard delete)
- Low score / long unaccessed → demote L3 or archive
- Exception: a `decision_record` with a complete pointer is not auto-archived for a low score or long time unaccessed, is not automatically demoted to L3, and must not have its pointer fields cleared. It remains until superseded or explicitly forgotten. Do not extend this exemption to a `decision_record` without a pointer, or to other types. `procedure_rule` TTL is unchanged.
- Run via `strata_digest` (prefer dry_run first) or cron

## Ops

| Tool | Purpose |
|------|---------|
| strata_doctor | SoT vs index health |
| strata_rebuild_index | wipe vectors, re-embed from SQLite |
| strata_stats | waterlines + trajectory |
| strata_project | Markdown views (`decision_record` grouping and pointer fields; read-only) |

Vector metadata may include pointer keys. A companion-index failure does not roll back SoT. Index rebuild fills metadata from SoT and must not overwrite SoT with stale vector metadata.

`export_memories` defaults to omitting archived rows; exported objects list pointer fields in addition to `provenance`. `forget_memory` still defaults to a hard delete with `include_chain=true` (not a new obligation in this round; do not read the architecture as "forget must keep the version chain").

## Dual mode

| | personal | company |
|--|----------|---------|
| CBT | on (passive) | off by default |
| tenant_id | optional | required at init |
| audit | SQLite always | SQLite + emphasis |

## Security red lines

- No plaintext API keys in config.json
- No cross-principal expand
- Destructive index rebuild requires `confirm=true`
- Secrets never enter SoT (Quality Kernel + redaction)
