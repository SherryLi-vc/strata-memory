"""Schema upgrades and atomic fact/ledger/deletion boundaries."""

import asyncio
import sqlite3

import pytest

from strata_memory.storage.truth_store import MEMORIES_DDL, TruthStore


def insert(store):
    return store.insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        memory_type="factual_truth",
        fact_claim="The gateway uses amber deployment configuration.",
        content_hash="amber",
        confidence=0.9,
    )


def legacy_db(path, version=3):
    with sqlite3.connect(path) as conn:
        conn.executescript(MEMORIES_DDL)
        conn.execute("INSERT INTO schema_meta VALUES ('version',?)", (str(version),))
        conn.execute("""INSERT INTO memories(id,user_id,memory_type,fact_claim,content_hash,created_at,updated_at)
                        VALUES ('old','u','factual_truth','Original amber fact','old','2026','2026')""")
        conn.execute("INSERT INTO memories_fts(rowid,id,fact_claim) SELECT rowid,id,fact_claim FROM memories")


def test_schema3_migrates_preserving_rows_and_fts(tmp_path):
    path = tmp_path / "old.db"
    legacy_db(path)
    for _ in range(2):
        store = TruthStore(path)
        assert store.get_by_id("old")["fact_claim"] == "Original amber fact"
        assert store.fts_search("amber", user_id="u")[0]["id"] == "old"
        with store._conn() as conn:
            assert conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "5"
            for table in ("project_identity", "idempotency_ledger", "memory_tombstones"):
                assert conn.execute("SELECT name FROM sqlite_master WHERE name=?", (table,)).fetchone()


def test_future_schema_is_not_downgraded(tmp_path):
    path = tmp_path / "future.db"
    legacy_db(path, version=999)
    with pytest.raises(ValueError):
        TruthStore(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "999"


def test_migration_failure_rolls_back_ddl(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    legacy_db(path)

    def fail(self, conn):
        conn.execute("CREATE TABLE migration_probe(value TEXT)")
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(TruthStore, "_migrate_schema", fail)
    with pytest.raises(RuntimeError):
        TruthStore(path)
    with sqlite3.connect(path) as conn:
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name='migration_probe'").fetchone()
        assert conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "3"


def test_outer_transaction_rolls_back_rows_fts_and_audit(tmp_path):
    store = TruthStore(tmp_path / "truth.db")
    with pytest.raises(RuntimeError):
        with store.transaction():
            row = insert(store)
            store.audit("test", target=row["id"], after="private synthetic body")
            raise RuntimeError("injected ledger failure")
    with store._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0
    assert store.fts_search("amber", tenant_id="t", user_id="u") == []
    assert insert(store)["id"]


@pytest.mark.parametrize("method", ["ids", "filter", "sql"])
def test_every_delete_marks_tombstone_and_all_ledger_keys(tmp_path, method):
    store = TruthStore(tmp_path / "truth.db")
    row = insert(store)
    with store._conn() as conn:
        for key in ("first", "second"):
            conn.execute(
                """INSERT INTO idempotency_ledger
                (binding_id,operation,key_digest,payload_digest,memory_id,state,response_json,created_at)
                VALUES ('b','remember',?,'digest',?,'committed','{}','2026')""",
                (key, row["id"]),
            )
    if method == "ids":
        store.delete_ids([row["id"]], tenant_id="t", user_id="u")
    elif method == "filter":
        store.delete_memories(tenant_id="t", user_id="u", memory_id=row["id"])
    else:
        with store._conn() as conn:
            conn.execute("DELETE FROM memories WHERE id=?", (row["id"],))
    with store._conn() as conn:
        tombstone = dict(conn.execute("SELECT * FROM memory_tombstones").fetchone())
        assert tombstone["memory_id"] == row["id"]
        assert tombstone["tenant_id"] == "t"
        assert row["fact_claim"] not in str(tombstone)
        assert [r[0] for r in conn.execute("SELECT state FROM idempotency_ledger")] == ["deleted", "deleted"]
    assert store.fts_search("amber", tenant_id="t", user_id="u") == []


@pytest.mark.asyncio
async def test_child_task_cannot_borrow_parent_transaction(tmp_path):
    store = TruthStore(tmp_path / "truth.db")

    async def child():
        return insert(store)

    with store.transaction():
        with pytest.raises(RuntimeError):
            await asyncio.create_task(child())
    assert store.fts_search("amber", tenant_id="t", user_id="u") == []


def test_nested_transaction_is_rejected(tmp_path):
    store = TruthStore(tmp_path / "truth.db")
    with store.transaction():
        with pytest.raises(RuntimeError):
            with store.transaction():
                pass
