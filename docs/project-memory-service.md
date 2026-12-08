# Local project memory service

This Python API provides project identity, operation permissions and durable retry handling. It is not an HTTP endpoint, a new MCP tool, or a production multi-tenant server. The existing 13 stdio tools remain trusted-local interfaces; do not expose them to a network as a substitute for this authorization layer.

## Identity and trust

`ProjectAccessRegistry` is an administrator-only API. Keep its SQLite file and all palace directories under appropriate OS access controls. Possession of administrator APIs or local file access is outside the Agent credential boundary. No local library can isolate hostile processes running as the same OS user.

A binding fixes `binding_id`, `tenant_id`, `user_id`, `project_id`, `memory_space_id` and one canonical palace path. One project uses an independent database and derived-data directory. Multiple Agents can share it through credentials on the same binding; issuing or rotating a credential does not create another memory store. The service cannot infer a separate verified Agent identity from a shared credential.

Registration only adopts an empty, unbound database. It rejects an occupied unbound palace, a palace belonging to another identity, or a second binding for the same identity tuple. Existing binding configuration is immutable through `register`; change permissions and expiry with `set_policy`, not by silently remapping identity. Registration across the control and memory databases is not a distributed transaction: a failure may leave a palace claim without a registry row. Repeating the same identity registration repairs that case; a different identity cannot take it over.

## Administrator API

```python
registry = ProjectAccessRegistry(control_db_path)
registry.register(
    binding_id="project-demo", project_id="demo", memory_space_id="main",
    tenant_id="company-demo", user_id="project-service", palace=project_palace,
    allowed_ops=["remember", "recall", "get", "forget"], expires_at=expiry_epoch,
)
reader_token = registry.issue_credential(
    "project-demo", allowed_ops=["recall", "get"], expires_at=expiry_epoch,
)
writer_token = registry.issue_credential(
    "project-demo", expires_at=expiry_epoch,
)
```

Imports: `ProjectAccessRegistry` from `strata_memory.governance.project_access`; `ProjectMemoryService` from `strata_memory.application.project_memory`. Expiries are finite future UTC epoch seconds. Tokens are generated at issuance and returned once; only SHA256 hashes are stored. Deliver tokens through a secret channel, never logs, URLs, memory facts or Git.

Actual permissions are the intersection of current binding permissions and credential permissions. Omitted credential permissions never include `forget`, even if the binding allows it. An administrator must explicitly issue a deletion credential with `allowed_ops=["forget"]` if required. `set_policy(binding_id, allowed_ops=..., expires_at=...)` changes the binding ceiling. `revoke(token)` disables a credential. `rotate(token, expires_at=...)` atomically disables the old credential and issues one with the same or narrower permissions. Expired credentials cannot rotate themselves; administrators can issue a new one.

Every service invocation rechecks credential and binding expiry/revocation/permissions. Revocation does not cancel an already-authorized in-flight request. Shared bindings do not grant broad access to other projects, and caller-supplied scope fields are rejected.

## Service operations

```python
service = ProjectMemoryService(registry)
result = await service.remember(writer_token, {
    "idempotency_key": "demo-operation-001",
    "memory_type": "factual_truth",
    "fact_claim": "The demo gateway listens on port 8017.",
    "confidence_score": 0.95,
})
cards = await service.recall(reader_token, {"query": "gateway port", "limit": 5})
detail = service.get(reader_token, {"memory_id": result["memory_id"]})
```

- `remember`: required key (1–128), existing memory type, claim (1–4000), finite confidence (0–1). Optional existing six source-pointer fields and `supersedes_id`. Procedure and decision records still require a complete source pointer. Explicit superseding requires that pointer and an eligible same-scope target. Unpointed near-duplicate automatic superseding is disabled; core exact dedup remains. The returned type is the stored record's actual type when core dedup reuses a record.
- `recall`: query (1–2000), integer limit (1–20, default 5), current records only.
- `get`: memory ID (1–128). Missing or inaccessible IDs return `NOT_FOUND_OR_FORBIDDEN`.
- `forget`: separate explicitly permitted management operation; memory ID only, default core chain deletion. This is not an Agent-facing MCP tool. Repeating an ID with a known same-scope tombstone returns `already_deleted=true`, `deleted_count=0`, `cleanup_complete=false`: it confirms the prior authoritative deletion and does not retry derived-data cleanup.

Unknown fields are rejected, including tenant/user/project/Agent IDs, palace, free provenance, `reason`, `source`, `include_history`, or `verify_source`. New facade fields need explicit future implementation; they are not silently ignored. Callers cannot choose an identity or permission boundary through payloads.

The service reuses core quality, pointer, secret and recall rules. It rejects detected secrets in facts and source metadata; this is pattern detection, not a guarantee of finding every secret. It does not download models or call embedding providers: `indexed=false`, and recall is lexical. Source pointers are caller-supplied references, not approval or verified evidence. Project reads do not probe local Git paths and return `source_verification=not_checked`; trusted-local core/stdio calls retain their existing default source checks.

## Retry and deletion semantics

A schema-4 ledger is keyed by binding, operation and a hash of the idempotency key. A canonical payload digest identifies the request. Fact, FTS, audit and ledger changes commit in one SQLite transaction. Same key/same payload returns the original metadata response; different payload is `IDEMPOTENCY_CONFLICT`. A lost response can safely be retried after restarting the service. Live authorization is checked before replay.

The ledger stores only digests and a limited metadata response, never claim text, summary, raw key, provenance or request body. Existing core exact dedup may cause several keys to point to one fact. Deleting that fact atomically marks every related ledger entry deleted and records a body-free tombstone; old requests return `MEMORY_DELETED`. Intentional recreation needs an explicit new key and passes normal governance. A successful supersede retry does not revalidate the old target: deletion of the prior target after success does not invalidate replay of the completed operation.

Deletion triggers cover existing local delete APIs and SQL DELETE as well as project-service forget. Historical requests that predate this ledger cannot retroactively receive replay protection. Ledger and tombstones are retained indefinitely by default; no pruning API exists in this module. They remain controlled metadata, not proof of physical erasure. Projection cleanup remains subject to its ownership and partial-failure rules in `docs/tools.md`.

## Migration and recovery limits

Opening a schema-3 database with the new binary transactionally creates the schema-4 metadata tables and deletion trigger, preserving existing memories, source pointers and FTS. An unknown future schema is refused. Failed migration rolls back. New bindings still cannot silently adopt existing unbound facts.

Use consistent backups before deploying an upgrade. Do not point an older binary at a schema-4 database: downgrade compatibility is not guaranteed. Preserve the access registry, palace database and projection registry together with appropriate permissions. Replacing a database with an older backup also replaces its newer ledger/tombstones and can revive deleted records. The [offline recovery tool](backup-recovery.md) now merges current deletion records and deleted keys into a new disabled instance with no inherited credentials. It requires the current source database and stopped writers; source-loss recovery, backup retention and safe downgrade remain separate work. Physical rollback outside this protocol is not protected.

`TruthStore.transaction()` is an internal core composition mechanism: no nested transactions, no sharing its connection across tasks/threads, and no network, vector-provider or projection-file operations while inside it. The project service performs only the existing no-provider core write in this transaction.

HTTP transport, TLS, request-size/rate limits, SDK lifecycle, verified external identity, structured decision reason/source and real Paperclip integration remain subsequent modules. This API alone must not be advertised as production remote authentication or complete multi-tenant isolation.
