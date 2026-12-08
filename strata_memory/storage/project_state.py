"""Project identity and replay metadata. No request or memory bodies in the ledger."""

from __future__ import annotations

import json
import sqlite3

IDENTITY_FIELDS = ("binding_id", "project_id", "memory_space_id", "tenant_id", "user_id")


def install_schema(conn: sqlite3.Connection) -> None:
    statements = (
        """CREATE TABLE IF NOT EXISTS memory_annotations (
            memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
            reason TEXT, source_json TEXT)""",
        """CREATE TABLE IF NOT EXISTS project_identity (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1),
            binding_id TEXT NOT NULL, project_id TEXT NOT NULL,
            memory_space_id TEXT NOT NULL, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS idempotency_ledger (
            binding_id TEXT NOT NULL, operation TEXT NOT NULL, key_digest TEXT NOT NULL,
            payload_digest TEXT NOT NULL, memory_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('committed','deleted')),
            response_json TEXT NOT NULL, created_at TEXT NOT NULL,
            PRIMARY KEY(binding_id,operation,key_digest))""",
        """CREATE INDEX IF NOT EXISTS idx_ledger_memory ON idempotency_ledger(memory_id)""",
        """CREATE TABLE IF NOT EXISTS memory_tombstones (
            memory_id TEXT PRIMARY KEY, binding_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, deleted_at TEXT NOT NULL)""",
        """CREATE TRIGGER IF NOT EXISTS memories_deletion_record AFTER DELETE ON memories BEGIN
            INSERT OR IGNORE INTO memory_tombstones(memory_id,binding_id,tenant_id,user_id,deleted_at)
            VALUES(old.id,COALESCE((SELECT binding_id FROM project_identity WHERE singleton=1),''),
                   old.tenant_id,old.user_id,strftime('%Y-%m-%dT%H:%M:%SZ','now'));
            UPDATE idempotency_ledger SET state='deleted',response_json='{}' WHERE memory_id=old.id;
        END""",
    )
    for statement in statements:
        conn.execute(statement)


def bind_identity(store, binding: dict) -> None:
    identity = {key: binding[key] for key in IDENTITY_FIELDS}
    with store.transaction():
        with store._conn() as conn:
            existing = conn.execute("SELECT * FROM project_identity WHERE singleton=1").fetchone()
            if existing:
                if {key: existing[key] for key in IDENTITY_FIELDS} != identity:
                    raise ValueError("Palace is bound to another identity")
                return
            if conn.execute("SELECT 1 FROM memories LIMIT 1").fetchone():
                raise ValueError("Cannot adopt a populated unbound palace")
            conn.execute("INSERT INTO project_identity VALUES (1,?,?,?,?,?)", tuple(identity.values()))


def verify_identity(store, binding: dict) -> None:
    with store._conn() as conn:
        row = conn.execute("SELECT * FROM project_identity WHERE singleton=1").fetchone()
    if not row or any(row[key] != binding[key] for key in IDENTITY_FIELDS):
        raise ValueError("Project identity mismatch")


def lookup_request(store, binding_id: str, key_digest: str):
    with store._conn() as conn:
        row = conn.execute(
            """SELECT * FROM idempotency_ledger
            WHERE binding_id=? AND operation='remember' AND key_digest=?""",
            (binding_id, key_digest),
        ).fetchone()
    return dict(row) if row else None


def record_request(store, binding_id: str, key_digest: str, payload_digest: str, result: dict) -> None:
    # Caller owns the transaction that also performed the core write.
    with store._conn() as conn:
        conn.execute(
            """INSERT INTO idempotency_ledger
            (binding_id,operation,key_digest,payload_digest,memory_id,state,response_json,created_at)
            VALUES (?,'remember',?,?,?,'committed',?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))""",
            (binding_id, key_digest, payload_digest, result["memory_id"], json.dumps(result, sort_keys=True)),
        )


def tombstone(store, memory_id: str, binding: dict):
    with store._conn() as conn:
        row = conn.execute(
            """SELECT * FROM memory_tombstones
            WHERE memory_id=? AND binding_id=? AND tenant_id=? AND user_id=?""",
            (memory_id, binding["binding_id"], binding["tenant_id"], binding["user_id"]),
        ).fetchone()
    return dict(row) if row else None


def annotations(store, memory_id):
    with store._conn() as conn:
        row = conn.execute(
            "SELECT reason,source_json FROM memory_annotations WHERE memory_id=?", (memory_id,)
        ).fetchone()
    return (
        {"reason": row["reason"], "source": json.loads(row["source_json"]) if row["source_json"] else None}
        if row
        else None
    )


def record_annotations(store, memory_id, metadata):
    with store._conn() as conn:
        conn.execute(
            "INSERT INTO memory_annotations VALUES (?,?,?)",
            (memory_id, metadata["reason"], json.dumps(metadata["source"], sort_keys=True)),
        )
