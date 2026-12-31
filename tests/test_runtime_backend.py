"""Exercise lazy backend changes against real SQLite stores, without model downloads."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from strata_memory.config import Config, ensure_palace, truth_db_path
from strata_memory.embedder_stamp import identity_for, read_stamp, write_stamp
from strata_memory.embedding.local import LocalEmbeddingProvider
from strata_memory.governance import ToolError
from strata_memory.ops.rebuild import strata_rebuild_index
from strata_memory.pipeline.recall import recall_context
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    def unavailable(**_):
        raise RuntimeError("private-load-error")

    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=unavailable))
    monkeypatch.delenv("STRATA_LOCAL_EMBED_BACKEND", raising=False)
    monkeypatch.setenv("STRATA_EMBEDDING_HASH_FALLBACK", "1")
    ensure_palace(tmp_path)
    cfg = Config(
        palace_path=str(tmp_path),
        mode="personal",
        version="2.2.1",
        embedding={"provider": "local", "model": "candidate", "dimension": 4, "mode": "local"},
    )
    provider = LocalEmbeddingProvider(model="candidate", dimension=4)
    db = TruthStore(truth_db_path(tmp_path))
    row = db.insert_memory(
        tenant_id="",
        user_id="alice",
        session_id="",
        memory_type="factual_truth",
        fact_claim="The gateway listens on port 8017.",
        content_hash="gw",
        confidence=0.95,
    )
    index = SqliteVectorStore(tmp_path / "l2_vector")
    index.add(
        documents=[row["fact_claim"]],
        ids=[row["id"]],
        embeddings=[[1.0, 0.0, 0.0, 0.0]],
        metadatas=[{"memory_id": row["id"], "user_id": "alice", "tenant_id": ""}],
    )
    write_stamp(index.persist_dir, identity_for(cfg.embedding, provider))
    return dict(config=cfg, store=db, embed_provider=provider, chroma=index)


def ask(env):
    return asyncio.run(recall_context(**env, user_id="alice", query="gateway port"))


def test_lazy_hash_fallback_never_queries_semantic_index(runtime, monkeypatch):
    index = runtime["chroma"]
    assert read_stamp(index.persist_dir)["backend"] == "fastembed"
    monkeypatch.setattr(index, "query", lambda **_: pytest.fail("mixed backends"))
    with pytest.raises(ToolError) as e:
        ask(runtime)
    assert e.value.code == "EMBEDDER_MISMATCH"


def test_hash_index_rebuild_stamps_actual_backend(runtime, caplog):
    out = asyncio.run(strata_rebuild_index(**runtime, confirm=True))
    assert out["status"] == "ok"
    assert read_stamp(runtime["chroma"].persist_dir)["backend"] == "hashing"
    out = ask(runtime)
    assert out["fusion"]["vector_hits"] == 1
    assert any("not semantic" in w.lower() for w in out["warnings"])
    assert "private-load-error" not in str(out) + caplog.text


def test_index_count_failure_is_not_empty(runtime, monkeypatch):
    def fail():
        raise OSError("private-db-error")

    index = runtime["chroma"]
    monkeypatch.setattr(index, "count", fail)
    monkeypatch.setattr(index, "query", lambda **_: pytest.fail("count unavailable"))
    out = ask(runtime)
    assert out["fusion"]["vector_skipped"] == "VECTOR_COUNT_UNAVAILABLE"
    assert out["fusion"]["fts_hits"]
    assert "private-db-error" not in str(out)


def test_explicit_hash_visible(runtime, monkeypatch):
    monkeypatch.setenv("STRATA_LOCAL_EMBED_BACKEND", "hash")
    write_stamp(runtime["chroma"].persist_dir, identity_for(runtime["config"].embedding, runtime["embed_provider"]))
    out = ask(runtime)
    assert any("not semantic" in w.lower() for w in out["warnings"])


def test_tenant_count_error_preserves_index(runtime, monkeypatch):
    idx = runtime["chroma"]
    before = read_stamp(idx.persist_dir)

    def unavailable():
        raise OSError("private error")

    monkeypatch.setattr(idx, "count", unavailable)
    monkeypatch.setattr(idx, "delete_where", lambda *_: pytest.fail("destructive write"))
    out = asyncio.run(strata_rebuild_index(**runtime, confirm=True, tenant_id="restricted"))
    assert out["error_code"] == "REBUILD_INCOMPLETE"
    assert read_stamp(idx.persist_dir) == before


def test_no_cross_backend_rebuild_on_batch_or_single_retry(runtime, monkeypatch):
    provider = runtime["embed_provider"]
    index = runtime["chroma"]

    async def drift(texts):
        provider.backend = "other"
        return [[0.0] * 4 for _ in texts]

    monkeypatch.setattr(provider, "embed_batch", drift)
    monkeypatch.setattr(index, "add", lambda **_: pytest.fail("mixed backend write"))
    out = asyncio.run(strata_rebuild_index(**runtime, confirm=True))
    assert out["error_code"] == "REBUILD_INCOMPLETE"
    assert read_stamp(index.persist_dir) is None


def test_failed_load_does_not_clear_index(runtime, monkeypatch):
    index = runtime["chroma"]
    before = read_stamp(index.persist_dir)
    monkeypatch.delenv("STRATA_EMBEDDING_HASH_FALLBACK")
    with pytest.raises(RuntimeError) as error:
        asyncio.run(strata_rebuild_index(**runtime, confirm=True))
    assert "private-load-error" not in str(error.value)
    assert index.count() == 1 and read_stamp(index.persist_dir) == before


@pytest.mark.parametrize(
    "pairs",
    [
        (("valid", 10**1000),),
        (("valid", True),),
        (("valid", float("nan")),),
        (("missing", 0.1),),
        (("valid", 0.2), ("valid", 0.3)),
        ((" ", 0.0),),
    ],
)
def test_service_scores_fail_closed(runtime, pairs):
    from strata_memory.pipeline.recall import _recall_from_authorized_rows

    with pytest.raises(ValueError, match="INVALID_INTERNAL_SEMANTIC_SCORES"):
        _recall_from_authorized_rows(
            config=runtime["config"],
            store=runtime["store"],
            tenant_id="",
            user_id="alice",
            query="gateway",
            limit=5,
            rows=[{"id": "valid"}, {"id": " "}],
            semantic_scores=pairs,
        )


def test_scratch_promotion_cannot_mix_existing_vectors(runtime):
    from strata_memory.pipeline.commit import promote_session

    runtime["store"].insert_memory(
        tenant_id="",
        user_id="alice",
        session_id="scratch",
        is_scratch=True,
        memory_type="factual_truth",
        fact_claim="The frontend listens on port 8019.",
        content_hash="scratch",
        confidence=0.95,
    )
    out = asyncio.run(promote_session(**runtime, user_id="alice", session_id="scratch"))
    assert out["count"] == 1 and out["indexed"] == 0
    assert runtime["chroma"].count() == 1


@pytest.mark.parametrize("bad", [[True, 0, 0, 0], [0.0], [float("inf"), 1, 0, 0], [1e60, 1, 0, 0]])
def test_invalid_rebuild_never_stamps(runtime, monkeypatch, bad):
    async def invalid(texts):
        return [bad for _ in texts]

    monkeypatch.setattr(runtime["embed_provider"], "embed_batch", invalid)
    out = asyncio.run(strata_rebuild_index(**runtime, confirm=True))
    assert out["error_code"] == "REBUILD_INCOMPLETE"
    assert runtime["chroma"].count() == 0
    assert read_stamp(runtime["chroma"].persist_dir) is None


def test_failed_vector_query_discards_partial_scores(runtime, monkeypatch):
    monkeypatch.setenv("STRATA_LOCAL_EMBED_BACKEND", "hash")
    write_stamp(runtime["chroma"].persist_dir, identity_for(runtime["config"].embedding, runtime["embed_provider"]))

    def broken(**kwargs):
        yield {"id": "missing", "distance": 0.01}
        raise RuntimeError("private query")

    monkeypatch.setattr(runtime["chroma"], "query", broken)
    out = ask(runtime)
    assert out["fusion"]["vector_hits"] == 0 and out["fusion"]["fts_hits"] > 0
    assert out["fusion"]["vector_skipped"] == "VECTOR_QUERY_UNAVAILABLE"
    assert "private query" not in str(out)


def test_restart_after_fallback_rebuild_accepts_same_runtime(runtime):
    assert asyncio.run(strata_rebuild_index(**runtime, confirm=True))["status"] == "ok"
    runtime["embed_provider"] = LocalEmbeddingProvider(model="candidate", dimension=4)
    out = ask(runtime)
    assert out["fusion"]["vector_hits"] == 1
    assert any("not semantic" in text.lower() for text in out["warnings"])


@pytest.mark.parametrize("change", ["model", "dimension", "no_opt_in"])
def test_restart_never_loads_for_ineligible_mismatch(runtime, monkeypatch, change):
    assert asyncio.run(strata_rebuild_index(**runtime, confirm=True))["status"] == "ok"
    cfg = runtime["config"].embedding
    if change == "model":
        cfg.model = "another"
    elif change == "dimension":
        cfg.dimension = 8
    else:
        monkeypatch.delenv("STRATA_EMBEDDING_HASH_FALLBACK")
    provider = LocalEmbeddingProvider(model=cfg.model, dimension=cfg.dimension)
    runtime["embed_provider"] = provider
    monkeypatch.setattr(provider, "_load", lambda: pytest.fail("unnecessary model load"))
    with pytest.raises(ToolError) as exc:
        ask(runtime)
    assert exc.value.code == "EMBEDDER_MISMATCH"


def test_restart_recovered_semantic_backend_cannot_read_hash_index(runtime, monkeypatch):
    assert asyncio.run(strata_rebuild_index(**runtime, confirm=True))["status"] == "ok"
    runtime["embed_provider"] = LocalEmbeddingProvider(model="candidate", dimension=4)
    monkeypatch.setitem(sys.modules, "fastembed", SimpleNamespace(TextEmbedding=lambda **_: object()))
    monkeypatch.setattr(runtime["chroma"], "query", lambda **_: pytest.fail("mixed backend"))
    with pytest.raises(ToolError) as exc:
        ask(runtime)
    assert exc.value.code == "EMBEDDER_MISMATCH"
    assert runtime["embed_provider"].backend == "fastembed"


def test_chinese_hash_fallback(runtime, monkeypatch):
    row = runtime["store"].insert_memory(
        tenant_id="",
        user_id="alice",
        session_id="",
        memory_type="factual_truth",
        fact_claim="恢复检查点",
        content_hash="checkpoint",
        confidence=0.95,
    )
    assert asyncio.run(strata_rebuild_index(**runtime, confirm=True))["status"] == "ok"
    mixed = asyncio.run(recall_context(**runtime, user_id="alice", query="gateway port 恢复检查点"))
    # Legacy rebuild adds English user/room metadata even for a Chinese claim.
    # The mixed query has a signal and must still use the stamped index.
    assert mixed["fusion"]["vector_hits"] == 2
    assert "vector_skipped" not in mixed["fusion"]
    assert row["id"] in [h["id"] for h in mixed["hits"]]
    monkeypatch.setattr(runtime["chroma"], "query", lambda **_: pytest.fail("hash has no signal"))
    chinese = asyncio.run(recall_context(**runtime, user_id="alice", query="恢复检查点"))
    assert chinese["fusion"]["vector_skipped"] == "HASH_NO_SIGNAL"
    assert chinese["fusion"]["vector_hits"] == 0
    assert any("lexical only" in w for w in chinese["warnings"])
    assert row["id"] in [h["id"] for h in chinese["hits"]]
