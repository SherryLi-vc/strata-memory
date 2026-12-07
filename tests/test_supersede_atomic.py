"""A replacement either archives its scoped active target or leaves no new row."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from strata_memory.config import Config
from strata_memory.governance import ToolError
from strata_memory.pipeline.commit import commit_memory
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def store(tmp_path):
    return TruthStore(tmp_path / "truth.db")


def insert(store, claim="Original gateway deployment configuration", **kwargs):
    args = dict(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="",
        memory_type="factual_truth",
        fact_claim=claim,
        content_hash=claim,
        confidence=0.9,
    )
    args.update(kwargs)
    return store.insert_memory(**args)


def assert_no_rejected_row(store):
    with store._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories WHERE fact_claim LIKE 'rejected%'").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM memories_fts WHERE memories_fts MATCH 'rejected'").fetchone()[0] == 0


@pytest.mark.parametrize("condition", ["missing", "archived", "ended", "tenant", "user", "type"])
def test_supersede_rejects_ineligible_target(store, condition):
    old = insert(store)
    target = old["id"]
    kwargs = {}
    if condition == "missing":
        target = "not-present"
    elif condition == "archived":
        store.archive(target)
    elif condition == "ended":
        with store._conn() as conn:
            conn.execute("UPDATE memories SET valid_to='2026-01-01T00:00:00Z' WHERE id=?", (target,))
    elif condition == "tenant":
        kwargs["tenant_id"] = "tenant-b"
    elif condition == "user":
        kwargs["user_id"] = "user-b"
    else:
        kwargs["memory_type"] = "user_preference"
    before = store.get_by_id(old["id"])
    with pytest.raises(ValueError):
        insert(store, "rejected replacement configuration", supersedes_id=target, **kwargs)
    assert store.get_by_id(old["id"]) == before
    assert_no_rejected_row(store)


def test_scope_cannot_override_new_principal(store):
    old = insert(store)
    with pytest.raises(ValueError):
        insert(
            store,
            "rejected forged scope",
            tenant_id="tenant-b",
            supersedes_id=old["id"],
            supersede_scope={"tenant_id": "tenant-a", "user_id": "user-a"},
        )
    assert store.get_by_id(old["id"])["status"] == "active"
    assert_no_rejected_row(store)


def test_concurrent_replacements_have_one_winner_and_no_orphan(store):
    old = insert(store)
    # Distinct stores use independent connections; both already hold the same target ID.
    stores = [TruthStore(store.db_path), TruthStore(store.db_path)]
    barrier = Barrier(2)

    def replace(index):
        barrier.wait(timeout=5)
        try:
            return insert(stores[index], f"candidate replacement {index}", supersedes_id=old["id"])
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(replace, range(2)))
    winners = [row for row in outcomes if row]
    assert len(winners) == 1
    winner = winners[0]
    previous = store.get_by_id(old["id"])
    assert previous["status"] == "archived"
    assert previous["superseded_by"] == winner["id"]
    assert winner["supersedes_id"] == old["id"]
    with store._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM memories_fts WHERE memories_fts MATCH 'candidate'").fetchone()[0] == 1


def test_normal_and_non_archiving_insert_are_preserved(store):
    old = insert(store)
    link = insert(store, "Historical link only", supersedes_id=old["id"], apply_supersede_archive=False)
    assert store.get_by_id(old["id"])["status"] == "active"
    assert link["supersedes_id"] == old["id"]
    new = insert(
        store,
        "Active replacement",
        supersedes_id=old["id"],
        supersede_scope={"tenant_id": "tenant-a", "user_id": "user-a"},
    )
    assert store.get_by_id(old["id"])["superseded_by"] == new["id"]


@pytest.mark.asyncio
async def test_pipeline_stale_near_duplicate_rolls_back(store, monkeypatch, tmp_path):
    old = insert(store)
    cfg = Config(palace_path=str(tmp_path))
    # Reproduce a candidate selected before a competing transaction archived it.
    stale_candidate = dict(old, jaccard=0.8)
    store.archive(old["id"])
    monkeypatch.setattr(store, "find_near_duplicates", lambda *args, **kwargs: [stale_candidate])
    with pytest.raises(ToolError) as error:
        await commit_memory(
            config=cfg,
            store=store,
            embed_provider=None,
            chroma=None,
            user_id="user-a",
            tenant_id="tenant-a",
            memory_type="factual_truth",
            fact_claim="rejected updated gateway deployment configuration",
            confidence_score=0.9,
        )
    assert error.value.code == "SUPERSEDE_TARGET_INVALID"
    assert_no_rejected_row(store)
