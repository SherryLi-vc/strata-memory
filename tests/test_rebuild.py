"""Integration coverage for rebuilding an unstamped, pre-upgrade SQLite chroma index."""

from __future__ import annotations

import asyncio
from pathlib import Path

from strata_memory.config import Config, ensure_palace, save_config, truth_db_path
from strata_memory.embedder_stamp import identity_dict, read_stamp, write_stamp
from strata_memory.ops.rebuild import strata_rebuild_index
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore


class _HashEmbed:
    backend = "hashing"

    async def embed(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3, 0.4]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3, 0.4] for _ in texts]


class _FailingEmbed(_HashEmbed):
    async def embed(self, text: str) -> list[float]:
        raise RuntimeError("embedding unavailable")

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embedding unavailable")


def _legacy_index(tmp_path: Path):
    palace = tmp_path / "palace"
    ensure_palace(palace)
    cfg = Config(
        palace_path=str(palace),
        mode="personal",
        version="2.2.1",
        embedding={"provider": "local", "model": "hashing", "dimension": 4, "mode": "local"},
        cbt={"enabled": False, "mode": "off", "cooling_hours": 48, "detect_distortions": False},
    )
    save_config(cfg)
    store = TruthStore(truth_db_path(palace))
    row = store.insert_memory(
        tenant_id="",
        user_id="user_a",
        session_id="",
        memory_type="factual_truth",
        fact_claim="Legacy memory created before embedder stamps were introduced.",
        content_hash="legacy-memory",
        confidence=0.95,
    )
    chroma = SqliteVectorStore(palace / "l2_vector")
    chroma.add(
        documents=[row["fact_claim"]],
        metadatas=[{"memory_id": row["id"]}],
        ids=[row["id"]],
        embeddings=[[0.1, 0.2, 0.3, 0.4]],
    )
    # This is the main-era state: durable rows and vectors exist, no stamp.
    assert read_stamp(chroma.persist_dir) is None
    return cfg, store, chroma


def test_rebuild_upgrades_legacy_unstamped_index_and_stamps_only_after_success(tmp_path: Path):
    cfg, store, chroma = _legacy_index(tmp_path)

    result = asyncio.run(
        strata_rebuild_index(
            config=cfg,
            store=store,
            embed_provider=_HashEmbed(),
            chroma=chroma,
            confirm=True,
        )
    )

    assert result["status"] == "ok"
    assert result["indexed"] == 1
    assert result["failed"] == 0
    assert chroma.count() == 1
    assert read_stamp(chroma.persist_dir) == identity_dict(
        provider="local", model="hashing", dimension=4, backend="hashing"
    )


def test_failed_rebuild_returns_error_and_does_not_write_stamp(tmp_path: Path):
    cfg, store, chroma = _legacy_index(tmp_path)
    write_stamp(
        chroma.persist_dir,
        identity_dict(provider="local", model="old-model", dimension=4, backend="hashing"),
    )

    result = asyncio.run(
        strata_rebuild_index(
            config=cfg,
            store=store,
            embed_provider=_FailingEmbed(),
            chroma=chroma,
            confirm=True,
        )
    )

    assert result["status"] == "error"
    assert result["error_code"] == "REBUILD_INCOMPLETE"
    assert result["failed"] == 1
    assert read_stamp(chroma.persist_dir) is None


def _multi_tenant_index(tmp_path: Path):
    """Three tenants ('' , t1, t2), all indexed and stamped by a full rebuild."""
    palace = tmp_path / "palace"
    ensure_palace(palace)
    cfg = Config(
        palace_path=str(palace),
        mode="personal",
        version="2.2.1",
        embedding={"provider": "local", "model": "hashing", "dimension": 4, "mode": "local"},
        cbt={"enabled": False, "mode": "off", "cooling_hours": 48, "detect_distortions": False},
    )
    save_config(cfg)
    store = TruthStore(truth_db_path(palace))
    sizes = {"": 3, "t1": 2, "t2": 4}
    for tenant, n in sizes.items():
        for i in range(n):
            store.insert_memory(
                tenant_id=tenant,
                user_id="user_a",
                session_id="",
                memory_type="factual_truth",
                fact_claim=f"Tenant {tenant or 'default'} fact number {i} about the falcon project.",
                content_hash=f"h-{tenant}-{i}",
                confidence=0.9,
            )
    chroma = SqliteVectorStore(palace / "l2_vector")
    return cfg, store, chroma, sizes


def _tenant_vectors(chroma: SqliteVectorStore, tenant: str) -> int:
    return chroma.count_where({"tenant_id": tenant})


def test_tenant_scoped_rebuild_keeps_other_tenants_vectors(tmp_path: Path):
    cfg, store, chroma, sizes = _multi_tenant_index(tmp_path)
    full = asyncio.run(
        strata_rebuild_index(config=cfg, store=store, embed_provider=_HashEmbed(), chroma=chroma, confirm=True)
    )
    assert full["status"] == "ok"
    assert chroma.count() == sum(sizes.values())

    scoped = asyncio.run(
        strata_rebuild_index(
            config=cfg, store=store, embed_provider=_HashEmbed(), chroma=chroma, confirm=True, tenant_id="t1"
        )
    )

    assert scoped["status"] == "ok", scoped
    assert scoped["scope"] == "tenant"
    assert scoped["indexed"] == sizes["t1"]
    assert chroma.count() == sum(sizes.values())
    assert _tenant_vectors(chroma, "") == sizes[""]
    assert _tenant_vectors(chroma, "t1") == sizes["t1"]
    assert _tenant_vectors(chroma, "t2") == sizes["t2"]
    assert read_stamp(chroma.persist_dir) is not None


def test_tenant_scoped_rebuild_drops_stale_vectors_of_that_tenant_only(tmp_path: Path):
    cfg, store, chroma, sizes = _multi_tenant_index(tmp_path)
    asyncio.run(strata_rebuild_index(config=cfg, store=store, embed_provider=_HashEmbed(), chroma=chroma, confirm=True))
    # An orphan vector for t1 (row no longer in SoT) and one for t2.
    for tenant in ("t1", "t2"):
        chroma.add(
            documents=["orphan"],
            metadatas=[{"memory_id": f"orphan-{tenant}", "tenant_id": tenant, "user_id": "user_a"}],
            ids=[f"orphan-{tenant}"],
            embeddings=[[0.1, 0.2, 0.3, 0.4]],
        )

    scoped = asyncio.run(
        strata_rebuild_index(
            config=cfg, store=store, embed_provider=_HashEmbed(), chroma=chroma, confirm=True, tenant_id="t1"
        )
    )

    assert scoped["status"] == "ok", scoped
    assert _tenant_vectors(chroma, "t1") == sizes["t1"]
    assert _tenant_vectors(chroma, "t2") == sizes["t2"] + 1  # t2 untouched, orphan included


def test_tenant_scoped_rebuild_on_unstamped_index_escalates_to_full(tmp_path: Path):
    """Without a matching stamp the other tenants' vectors are unusable; rebuild them too instead of dropping them."""
    cfg, store, chroma, sizes = _multi_tenant_index(tmp_path)
    # Legacy (unstamped) vectors for t2 only.
    for row in store.iter_for_index(tenant_id="t2"):
        chroma.add(
            documents=[row["fact_claim"]],
            metadatas=[{"memory_id": row["id"], "tenant_id": "t2", "user_id": "user_a"}],
            ids=[row["id"]],
            embeddings=[[0.4, 0.3, 0.2, 0.1]],
        )
    assert read_stamp(chroma.persist_dir) is None

    result = asyncio.run(
        strata_rebuild_index(
            config=cfg, store=store, embed_provider=_HashEmbed(), chroma=chroma, confirm=True, tenant_id="t1"
        )
    )

    assert result["status"] == "ok", result
    assert result["scope"] == "all"
    assert result["escalated_from_tenant"] == "t1"
    assert chroma.count() == sum(sizes.values())
    assert _tenant_vectors(chroma, "t2") == sizes["t2"]
    assert read_stamp(chroma.persist_dir) is not None


def test_doctor_is_not_healthy_after_a_fully_failed_rebuild(tmp_path: Path):
    from strata_memory.ops.doctor import strata_doctor

    cfg, store, chroma = _legacy_index(tmp_path)
    result = asyncio.run(
        strata_rebuild_index(config=cfg, store=store, embed_provider=_FailingEmbed(), chroma=chroma, confirm=True)
    )
    assert result["status"] == "error"

    report = strata_doctor(config=cfg, store=store, chroma=chroma)

    assert report["healthy"] is False
    assert report["status"] == "degraded"
    codes = {issue["code"] for issue in report["issues"]}
    assert "INDEX_INCOMPLETE" in codes


def test_doctor_flags_partially_missing_vectors(tmp_path: Path):
    from strata_memory.ops.doctor import strata_doctor

    cfg, store, chroma, sizes = _multi_tenant_index(tmp_path)
    asyncio.run(strata_rebuild_index(config=cfg, store=store, embed_provider=_HashEmbed(), chroma=chroma, confirm=True))
    assert strata_doctor(config=cfg, store=store, chroma=chroma)["healthy"] is True

    victim = store.iter_for_index(tenant_id="t2")[0]["id"]
    chroma.delete_by_ids([victim])
    report = strata_doctor(config=cfg, store=store, chroma=chroma)

    assert report["healthy"] is False
    assert "INDEX_INCOMPLETE" in {issue["code"] for issue in report["issues"]}


def test_doctor_status_is_degraded_when_only_warnings(tmp_path: Path):
    """L1: healthy=false must never come with status=ok."""
    from strata_memory.ops.doctor import strata_doctor

    cfg, store, chroma, _sizes = _multi_tenant_index(tmp_path)
    asyncio.run(strata_rebuild_index(config=cfg, store=store, embed_provider=_HashEmbed(), chroma=chroma, confirm=True))
    clean = strata_doctor(config=cfg, store=store, chroma=chroma)
    assert (clean["status"], clean["healthy"], clean["severity"]) == ("ok", True, "none")

    chroma.delete_by_ids([store.iter_for_index(tenant_id="t2")[0]["id"]])
    report = strata_doctor(config=cfg, store=store, chroma=chroma)

    assert {i["severity"] for i in report["issues"]} == {"warn"}
    assert report["healthy"] is False
    assert report["status"] == "degraded"
    assert report["severity"] == "warn"


def test_doctor_severity_is_error_when_any_error(tmp_path: Path):
    from strata_memory.ops.doctor import strata_doctor

    cfg, store, chroma = _legacy_index(tmp_path)
    asyncio.run(
        strata_rebuild_index(config=cfg, store=store, embed_provider=_FailingEmbed(), chroma=chroma, confirm=True)
    )
    report = strata_doctor(config=cfg, store=store, chroma=chroma)
    assert (report["status"], report["severity"]) == ("degraded", "error")


def _offline_personal(tmp_path: Path, claims=("The falcon project uses an offline memory index.",)):
    palace = tmp_path / "offline_palace"
    ensure_palace(palace)
    cfg = Config(
        palace_path=str(palace.absolute()),
        mode="personal",
        tenant_id="",
        storage_backend="sqlite",
        version="2.2.1",
        # offline_index must ignore these external settings in its isolated copy.
        embedding={"provider": "openai", "model": "not-used", "base_url": "https://invalid.example", "dimension": 7},
        cbt={"enabled": False, "mode": "off", "cooling_hours": 48, "detect_distortions": False},
    )
    store = TruthStore(truth_db_path(palace))
    rows = []
    for number, claim in enumerate(claims):
        rows.append(
            store.insert_memory(
                tenant_id="",
                user_id="owner",
                session_id="",
                memory_type="episodic_event",
                layer="L2",
                fact_claim=claim,
                content_hash=f"offline-{number}",
                confidence=0.9,
                force_no_ttl=True,
            )
        )
    return cfg, store, SqliteVectorStore(palace / "l2_vector"), rows


def test_offline_hash_rebuild_query_touch_and_data_drift(tmp_path: Path):
    import json

    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, rows = _offline_personal(tmp_path)
    original_embedding = cfg.embedding.model_copy(deep=True)

    assert asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    ) == ("rebuilt", None)
    receipt_path = chroma.persist_dir / "offline_freshness.json"
    receipt_raw = receipt_path.read_text(encoding="utf-8")
    assert set(json.loads(receipt_raw)) == {"version", "digest"}
    assert rows[0]["id"] not in receipt_raw and "owner" not in receipt_raw and "falcon" not in receipt_raw

    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", query="falcon offline")
    )
    assert code == "hash"
    assert payload["query"] == "falcon offline"
    assert payload["hits"] and all(hit["layer"] == "L2" for hit in payload["hits"])
    assert cfg.embedding == original_embedding
    # The preceding recall touched usage_count, last_accessed and updated_at.
    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash")) == (
        "ready",
        None,
    )

    with store._conn() as conn:
        conn.execute("UPDATE memories SET fact_claim=? WHERE id=?", ("changed source", rows[0]["id"]))
    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash")) == (
        "rebuild_required",
        None,
    )
    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", query="changed source")
    )
    assert code == "fallback_index"
    assert payload["query"] == "changed source" and payload["hits"]


def test_offline_hash_reopen_and_expiry_invalidate_receipt(tmp_path: Path):
    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, rows = _offline_personal(tmp_path)
    asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    )
    chroma.close()

    reopened_store = TruthStore(truth_db_path(Path(cfg.palace_path)))
    reopened_chroma = SqliteVectorStore(Path(cfg.palace_path) / "l2_vector")
    assert asyncio.run(
        offline_index(config=cfg, store=reopened_store, chroma=reopened_chroma, user_id="owner", mode="hash")
    ) == ("ready", None)
    with reopened_store._conn() as conn:
        conn.execute("UPDATE memories SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (rows[0]["id"],))
    assert asyncio.run(
        offline_index(config=cfg, store=reopened_store, chroma=reopened_chroma, user_id="owner", mode="hash")
    ) == ("rebuild_required", None)


def test_offline_rebuild_rejects_foreign_owner_before_reset(tmp_path: Path):
    import pytest

    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, _rows = _offline_personal(tmp_path)
    store.insert_memory(
        tenant_id="",
        user_id="other",
        session_id="",
        memory_type="episodic_event",
        layer="L2",
        fact_claim="Another owner's private synthetic row.",
        content_hash="other-owner",
        confidence=0.9,
        force_no_ttl=True,
    )
    with pytest.raises(ValueError, match="^OFFLINE_UNAVAILABLE$"):
        asyncio.run(
            offline_index(
                config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True
            )
        )
    assert chroma.count() == 0 and read_stamp(chroma.persist_dir) is None
    assert not (chroma.persist_dir / "offline_freshness.json").exists()


def test_offline_bad_stamp_and_malformed_receipt_use_lexical_only(tmp_path: Path):
    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, _rows = _offline_personal(tmp_path)
    asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    )
    write_stamp(
        chroma.persist_dir,
        identity_dict(provider="local", model="hashing", dimension=384, backend="e5_onnx_v3"),
    )
    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash")) == (
        "rebuild_required",
        None,
    )
    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", query="falcon")
    )
    assert code == "fallback_index" and payload["hits"]

    asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    )
    (chroma.persist_dir / "offline_freshness.json").write_text('{"version": 1, "digest": "x", "extra": true}')
    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash")) == (
        "rebuild_required",
        None,
    )


def test_offline_e5_missing_assets_and_hash_override_preserve_hash_index(tmp_path: Path, monkeypatch):
    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, _rows = _offline_personal(tmp_path)
    asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    )
    old_stamp = read_stamp(chroma.persist_dir)
    old_receipt = (chroma.persist_dir / "offline_freshness.json").read_bytes()

    monkeypatch.setenv("STRATA_E5_DIR", str(tmp_path / "missing-model"))
    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND", raising=False)
    assert asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="e5", rebuild=True, confirm=True)
    ) == ("assets_unavailable", None)
    assert chroma.count() == 1 and read_stamp(chroma.persist_dir) == old_stamp
    assert (chroma.persist_dir / "offline_freshness.json").read_bytes() == old_receipt

    monkeypatch.setenv("STRATA_LOCAL_EMBED_BACKEND", "hash")
    assert asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="e5", rebuild=True, confirm=True)
    ) == ("assets_unavailable", None)
    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND")
    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash")) == (
        "ready",
        None,
    )


def test_offline_lexical_bypasses_provider_and_enforces_query_boundary(tmp_path: Path, monkeypatch):
    import pytest

    from strata_memory.embedding.local import LocalEmbeddingProvider
    from strata_memory.pipeline.recall import offline_index

    async def forbidden_prepare(_self):
        raise AssertionError("lexical mode loaded an embedding provider")

    monkeypatch.setattr(LocalEmbeddingProvider, "prepare_backend", forbidden_prepare)
    cfg, store, chroma, _rows = _offline_personal(tmp_path)
    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="lexical")) == (
        "ready",
        None,
    )
    boundary = "falcon " + ("x" * 1993)
    assert len(boundary) == 2000
    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="lexical", query=boundary)
    )
    assert code == "lexical" and payload["query"] == boundary
    with pytest.raises(ValueError, match="^OFFLINE_UNAVAILABLE$"):
        asyncio.run(
            offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="lexical", query="x" * 2001)
        )
    with pytest.raises(ValueError, match="^OFFLINE_UNAVAILABLE$"):
        asyncio.run(
            offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="lexical", confirm=True)
        )


def test_offline_empty_index_is_fallback_vector_not_semantic(tmp_path: Path):
    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, _rows = _offline_personal(tmp_path, claims=())
    assert asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    ) == ("rebuilt", None)
    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", query="falcon")
    )
    assert code == "fallback_vector" and payload["hits"] == [] and payload["query"] == "falcon"


def test_offline_mocked_pinned_e5_uses_document_and_query_roles(tmp_path: Path, monkeypatch):
    from strata_memory.embedding import e5
    from strata_memory.embedding.local import LocalEmbeddingProvider
    from strata_memory.pipeline.recall import offline_index

    calls = {"documents": [], "queries": []}

    async def prepare(self):
        self._backend = self.backend = e5.PROFILES[e5.SYMMETRIC]

    async def embed_batch(self, texts):
        calls["documents"].extend(texts)
        return [[1.0] + [0.0] * 383 for _text in texts]

    async def embed_query(self, text):
        calls["queries"].append(text)
        return [1.0] + [0.0] * 383

    monkeypatch.setattr(LocalEmbeddingProvider, "prepare_backend", prepare)
    monkeypatch.setattr(LocalEmbeddingProvider, "embed_batch", embed_batch)
    monkeypatch.setattr(LocalEmbeddingProvider, "embed_query", embed_query)
    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND", raising=False)
    claim = "E5 synthetic L2 " + ("z" * 2100)
    cfg, store, chroma, _rows = _offline_personal(tmp_path, claims=(claim,))

    assert asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="e5", rebuild=True, confirm=True)
    ) == ("rebuilt", None)
    assert calls["documents"] == [claim[:2000]]
    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="e5", query="E5 synthetic")
    )
    assert code == "e5" and calls["queries"] == ["E5 synthetic"]
    assert payload["query"] == "E5 synthetic"


def test_offline_duplicate_receipt_keys_fail_closed_without_repair(tmp_path: Path):
    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, _rows = _offline_personal(tmp_path)
    assert asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    ) == ("rebuilt", None)
    receipt = chroma.persist_dir / "offline_freshness.json"
    original = receipt.read_text(encoding="utf-8")
    malformed = '{"version": 2, ' + original.lstrip()[1:]
    receipt.write_text(malformed, encoding="utf-8")

    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash")) == (
        "rebuild_required",
        None,
    )
    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", query="falcon")
    )
    assert code == "fallback_index"
    assert payload["query"] == "falcon" and payload["hits"]
    assert payload["fusion"]["vector_hits"] == 0
    assert receipt.read_text(encoding="utf-8") == malformed


def test_offline_duplicate_stamp_keys_fail_closed_without_repair(tmp_path: Path):
    from strata_memory.embedder_stamp import stamp_path
    from strata_memory.pipeline.recall import offline_index

    cfg, store, chroma, _rows = _offline_personal(tmp_path)
    assert asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", rebuild=True, confirm=True)
    ) == ("rebuilt", None)
    stamp = stamp_path(chroma.persist_dir)
    original = stamp.read_text(encoding="utf-8")
    malformed = '{"model": "other", ' + original.lstrip()[1:]
    stamp.write_text(malformed, encoding="utf-8")

    assert asyncio.run(offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash")) == (
        "rebuild_required",
        None,
    )
    code, payload = asyncio.run(
        offline_index(config=cfg, store=store, chroma=chroma, user_id="owner", mode="hash", query="falcon")
    )
    assert code == "fallback_index"
    assert payload["query"] == "falcon" and payload["hits"]
    assert payload["fusion"]["vector_hits"] == 0
    assert stamp.read_text(encoding="utf-8") == malformed
