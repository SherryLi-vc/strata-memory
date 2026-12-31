"""INDEX-REBUILD: a SoT row changed or deleted after embedding is never published or stamped.

The real ``storage.index_guard`` is used when present. Until that module lands, the
tests install a stub with the same contract (``current_rows`` / ``SourceChanged``)
that performs a realistic SQLite recheck, so rebuild behaviour is exercised against
two independent stores sharing one disposable palace.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import threading
import types
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from strata_memory.config import Config, ensure_palace, save_config, truth_db_path
from strata_memory.embedder_stamp import read_stamp, write_stamp
from strata_memory.ops.rebuild import strata_rebuild_index
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore

GUARD_FIELDS = (
    "id",
    "tenant_id",
    "user_id",
    "content_hash",
    "fact_claim",
    "created_at",
    "memory_type",
    "session_id",
    "room",
    "layer",
    "provenance",
    "status",
    "valid_to",
    "expires_at",
    "is_negative_schema",
    "is_scratch",
)


def _install_guard(monkeypatch):
    """Return the guard module; stub it into sys.modules only when it is missing."""
    name = "strata_memory.storage.index_guard"
    try:
        return __import__(name, fromlist=["current_rows", "SourceChanged"])
    except ImportError:
        pass

    class SourceChanged(ValueError):
        def __str__(self):
            return "INDEX_SOURCE_CHANGED"

    @contextmanager
    def current_rows(store, rows, *, visible):
        with store._conn() as conn:
            if conn.in_transaction:
                raise SourceChanged()
            conn.execute("BEGIN IMMEDIATE")
            for snapshot in rows:
                found = conn.execute("SELECT * FROM memories WHERE id=?", (snapshot["id"],)).fetchone()
                fresh = dict(found) if found else None
                if fresh is None or any(fresh.get(key) != snapshot.get(key) for key in GUARD_FIELDS):
                    raise SourceChanged()
                if (
                    fresh["status"] != "active"
                    or fresh["valid_to"] is not None
                    or fresh["is_negative_schema"]
                    or fresh["is_scratch"]
                ):
                    raise SourceChanged()
                if fresh["expires_at"] is not None and datetime.fromisoformat(fresh["expires_at"]) <= datetime.now(
                    timezone.utc
                ):
                    raise SourceChanged()
                if visible(conn, fresh) is not True:
                    raise SourceChanged()
            yield

    module = types.ModuleType(name)
    module.SourceChanged = SourceChanged
    module.current_rows = current_rows
    monkeypatch.setitem(sys.modules, name, module)
    return module


class _Embed:
    backend = "hashing"
    dimension = 4

    def __init__(self):
        self.embed_calls: list[str] = []
        self.batch_calls = 0
        self.batch_hook = None
        self.embed_hook = None

    async def embed(self, text: str) -> list[float]:
        self.embed_calls.append(text)
        if self.embed_hook:
            self.embed_hook(text)
        return [0.1, 0.2, 0.3, 0.4]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        self.batch_calls += 1
        if self.batch_hook:
            self.batch_hook(texts)
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]


class _CountingVectors(SqliteVectorStore):
    def __init__(self, persist_dir: Path):
        super().__init__(persist_dir)
        self.add_sizes: list[int] = []
        self.count_hook = None

    def add(self, documents, metadatas, ids, embeddings):  # type: ignore[override]
        self.add_sizes.append(len(ids))
        return super().add(documents, metadatas, ids, embeddings)

    def count(self) -> int:
        if self.count_hook:
            self.count_hook()
        return super().count()

    def ids(self) -> set[str]:
        return {row[0] for row in self._db.execute("SELECT id FROM vectors")}


def _config(palace: Path) -> Config:
    ensure_palace(palace)
    cfg = Config(
        palace_path=str(palace),
        mode="personal",
        version="2.2.1",
        embedding={"provider": "local", "model": "hashing", "dimension": 4, "mode": "local"},
        cbt={"enabled": False, "mode": "off", "cooling_hours": 48, "detect_distortions": False},
    )
    save_config(cfg)
    return cfg


def _palace(tmp_path: Path, n: int):
    palace = tmp_path / "palace"
    cfg = _config(palace)
    store = TruthStore(truth_db_path(palace))
    rows = [
        store.insert_memory(
            tenant_id="",
            user_id="user_a",
            session_id="",
            memory_type="factual_truth",
            fact_claim=f"Rebuild fact number {i:04d} about gateway port {8000 + i}.",
            content_hash=f"rebuild-{i}",
            confidence=0.9,
        )
        for i in range(n)
    ]
    # A second, independent store on the same file plays the concurrent writer.
    other = TruthStore(truth_db_path(palace))
    return cfg, store, other, _CountingVectors(palace / "l2_vector"), rows


def _run(cfg, store, chroma, embed, **kwargs):
    return asyncio.run(
        asyncio.wait_for(
            strata_rebuild_index(config=cfg, store=store, embed_provider=embed, chroma=chroma, confirm=True, **kwargs),
            timeout=30,
        )
    )


def _audit_summaries(store: TruthStore) -> list[str]:
    with store._conn() as conn:
        return [row[0] for row in conn.execute("SELECT summary FROM audit_log WHERE action='strata_rebuild_index'")]


def test_healthy_batch_is_published_once_and_stamped(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    cfg, store, _other, chroma, rows = _palace(tmp_path, 5)
    embed = _Embed()

    out = _run(cfg, store, chroma, embed)

    assert out["status"] == "ok", out
    assert (out["indexed"], out["failed"], out["stale"], out["vector_count"]) == (5, 0, 0, 5)
    assert embed.batch_calls == 1 and embed.embed_calls == []
    assert chroma.add_sizes == [5], "healthy rows must keep the single batched write"
    assert chroma.ids() == {row["id"] for row in rows}
    assert read_stamp(chroma.persist_dir) is not None
    assert _audit_summaries(store) == ["rebuilt scope=all ok=5 failed=0 stale=0 source_rows=5"]


def test_delete_during_batch_never_republishes_or_reports_ok(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    cfg, store, other, chroma, rows = _palace(tmp_path, 4)
    victim = rows[1]
    embed = _Embed()
    embed.batch_hook = lambda _texts: other.delete_ids([victim["id"]], user_id="user_a", tenant_id="")

    out = _run(cfg, store, chroma, embed)

    assert out["status"] == "error" and out["error_code"] == "REBUILD_INCOMPLETE"
    assert (out["indexed"], out["failed"], out["stale"]) == (3, 0, 1)
    assert chroma.count() == 3 and victim["id"] not in chroma.ids()
    assert read_stamp(chroma.persist_dir) is None, "a changed source must never be stamped"
    assert embed.embed_calls == [], "already embedded rows must be reused, never re-embedded"
    assert chroma.add_sizes == [1, 1, 1], "healthy rows are published individually with the computed embeddings"
    assert victim["fact_claim"] not in str(out)
    assert all(victim["fact_claim"] not in summary for summary in _audit_summaries(store))


def test_delete_during_single_row_fallback_skips_stale_rows(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    cfg, store, other, chroma, rows = _palace(tmp_path, 2)
    first, second = rows

    def fail_batch(_texts):
        raise RuntimeError("batch embedding unavailable")

    def delete_on_resend(_text):
        # The claim was resent, then deleted before publication; the sibling goes too.
        other.delete_ids([first["id"], second["id"]], user_id="user_a", tenant_id="")

    embed = _Embed()
    embed.batch_hook = fail_batch
    embed.embed_hook = delete_on_resend

    out = _run(cfg, store, chroma, embed)

    assert out["status"] == "error" and out["error_code"] == "REBUILD_INCOMPLETE"
    assert (out["indexed"], out["failed"], out["stale"]) == (0, 0, 2)
    assert chroma.count() == 0 and read_stamp(chroma.persist_dir) is None
    assert len(embed.embed_calls) == 1, "a deleted claim must be rechecked before being resent"
    assert chroma.add_sizes == []
    assert out["errors_sample"] == []


def test_changed_content_is_not_published_with_the_old_embedding(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    cfg, store, other, chroma, rows = _palace(tmp_path, 3)
    changed = rows[2]
    replacement = "Replaced claim that must not be indexed from the old snapshot."

    def rewrite(_texts):
        with other._conn() as conn:
            conn.execute("UPDATE memories SET fact_claim=? WHERE id=?", (replacement, changed["id"]))

    embed = _Embed()
    embed.batch_hook = rewrite

    out = _run(cfg, store, chroma, embed)

    assert out["status"] == "error" and out["stale"] == 1 and out["indexed"] == 2
    assert changed["id"] not in chroma.ids()
    assert replacement not in str(out) and replacement not in str(_audit_summaries(store))
    assert read_stamp(chroma.persist_dir) is None


def test_insert_during_rebuild_refuses_stamp_but_keeps_healthy_rows(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    cfg, store, other, chroma, rows = _palace(tmp_path, 3)
    newcomer_claim = "Inserted while the rebuild was embedding."

    def insert(_texts):
        other.insert_memory(
            tenant_id="",
            user_id="user_a",
            session_id="",
            memory_type="factual_truth",
            fact_claim=newcomer_claim,
            content_hash="late-insert",
            confidence=0.9,
        )

    embed = _Embed()
    embed.batch_hook = insert

    out = _run(cfg, store, chroma, embed)

    # Only the final gate sees this change: every original row was still healthy.
    assert out["status"] == "error" and out["error_code"] == "REBUILD_INCOMPLETE"
    assert (out["indexed"], out["failed"], out["stale"], out["vector_count"]) == (3, 0, 0, 3)
    assert chroma.ids() == {row["id"] for row in rows}
    assert read_stamp(chroma.persist_dir) is None


def test_tenant_rebuild_only_guards_its_own_tenant(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    palace = tmp_path / "palace"
    cfg = _config(palace)
    store = TruthStore(truth_db_path(palace))
    other = TruthStore(truth_db_path(palace))
    chroma = _CountingVectors(palace / "l2_vector")

    def add(tenant, tag, count):
        return [
            store.insert_memory(
                tenant_id=tenant,
                user_id="user_a",
                session_id="",
                memory_type="factual_truth",
                fact_claim=f"Tenant {tag} fact {i}.",
                content_hash=f"{tag}-{i}",
                confidence=0.9,
            )
            for i in range(count)
        ]

    t1 = add("t1", "one", 2)
    t2 = add("t2", "two", 2)
    # A stamped index so the tenant request stays tenant scoped.
    assert _run(cfg, store, chroma, _Embed())["status"] == "ok"
    before_t2 = chroma.count_where({"tenant_id": "t2"})

    def churn(_texts):
        other.delete_ids([t1[0]["id"]], user_id="user_a", tenant_id="t1")
        other.insert_memory(
            tenant_id="t2",
            user_id="user_a",
            session_id="",
            memory_type="factual_truth",
            fact_claim="Tenant two late fact.",
            content_hash="two-late",
            confidence=0.9,
        )

    embed = _Embed()
    embed.batch_hook = churn
    out = _run(cfg, store, chroma, embed, tenant_id="t1")

    assert out["status"] == "error" and out["scope"] == "tenant"
    assert (out["indexed"], out["stale"]) == (1, 1)
    assert t1[0]["id"] not in chroma.ids() and t1[1]["id"] in chroma.ids()
    assert chroma.count_where({"tenant_id": "t2"}) == before_t2, "other tenants' vectors are untouched"
    assert all(row["id"] in chroma.ids() for row in t2)


def test_final_gate_holds_the_write_lock_and_releases_it(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    cfg, store, _other, chroma, rows = _palace(tmp_path, 2)
    attempts: list[str] = []

    def blocked_writer():
        conn = sqlite3.connect(str(store.db_path), timeout=0.2)
        try:
            conn.execute("BEGIN IMMEDIATE")
            attempts.append("acquired")
        except sqlite3.OperationalError as e:
            attempts.append(str(e))
        finally:
            conn.close()

    def hook():
        # Runs inside the gate, after iter_for_index and before the count check.
        writer = threading.Thread(target=blocked_writer)
        writer.start()
        writer.join(timeout=5)

    chroma.count_hook = hook
    out = _run(cfg, store, chroma, _Embed())

    assert out["status"] == "ok", out
    assert attempts == ["database is locked"], "a concurrent writer must wait for the gate"
    chroma.count_hook = None
    with store._conn() as conn:
        conn.execute("UPDATE memories SET usage_count=usage_count+1 WHERE id=?", (rows[0]["id"],))
    assert read_stamp(chroma.persist_dir) is not None


def test_stamp_is_written_inside_the_final_transaction(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    # Healthy empty rebuild: nothing to embed, so only the final gate runs.
    cfg, store, _other, chroma, _rows = _palace(tmp_path, 0)
    attempts: list[str] = []
    stamps: list[int] = []

    def probe():
        # A second, independent connection tries to take the SoT write lock at the
        # very moment the stamp is written. It must be refused.
        conn = sqlite3.connect(str(store.db_path), timeout=0)
        try:
            conn.execute("BEGIN IMMEDIATE")
            attempts.append("acquired")
            conn.rollback()
        except sqlite3.OperationalError as e:
            attempts.append(str(e))
        finally:
            conn.close()

    def stamping(persist_dir, ident):
        stamps.append(1)
        probe()
        write_stamp(persist_dir, ident)

    monkeypatch.setattr("strata_memory.ops.rebuild.write_stamp", stamping)

    out = _run(cfg, store, chroma, _Embed())

    assert out["status"] == "ok", out
    assert (out["indexed"], out["vector_count"]) == (0, 0)
    assert attempts == ["database is locked"], "the SoT write lock must be held while the stamp is written"
    assert stamps == [1], "exactly one stamp write per rebuild"
    assert read_stamp(chroma.persist_dir) is not None
    assert _audit_summaries(store) == ["rebuilt scope=all ok=0 failed=0 stale=0 source_rows=0"]
    # The gate is released afterwards: an ordinary writer proceeds at once.
    conn = sqlite3.connect(str(store.db_path), timeout=0)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
    finally:
        conn.close()


def test_failed_stamp_write_returns_incomplete_without_stamping(tmp_path, monkeypatch):
    _install_guard(monkeypatch)
    cfg, store, _other, chroma, rows = _palace(tmp_path, 2)

    def failing_stamp(persist_dir, ident):
        raise OSError("stamp target unwritable")

    monkeypatch.setattr("strata_memory.ops.rebuild.write_stamp", failing_stamp)

    out = _run(cfg, store, chroma, _Embed())

    assert out["status"] == "error" and out["error_code"] == "REBUILD_INCOMPLETE"
    assert (out["indexed"], out["failed"], out["stale"], out["vector_count"]) == (2, 0, 0, 2)
    assert chroma.ids() == {row["id"] for row in rows}, "healthy vectors are kept for the retry"
    assert read_stamp(chroma.persist_dir) is None, "a failed stamp must not leave a stamp behind"
    assert "unwritable" not in str(out)
    # The gate's connection is released: an ordinary write proceeds without waiting.
    with store._conn() as conn:
        conn.execute("UPDATE memories SET usage_count=usage_count+1 WHERE id=?", (rows[0]["id"],))
