"""Offline Han recall, isolation, and honest candidate-pool limits."""

import pytest

from strata_memory.config import Config, ensure_palace, truth_db_path
from strata_memory.pipeline.commit import commit_memory
from strata_memory.pipeline.lexical import fts_or_query, tokenize
from strata_memory.pipeline.recall import recall_context
from strata_memory.storage.truth_store import TruthStore


def test_english_tokens_unchanged():
    assert tokenize("What does the API gateway use on port 8017?") == ["api", "gateway", "use", "port", "8017"]


def test_han_tokens_and_boundaries():
    assert tokenize("中文") == ["中", "文", "中文"]
    assert tokenize("中，文") == ["中", "文"]
    assert tokenize("中API文") == ["中", "api", "文"]
    assert tokenize("深深") == ["深", "深", "深深"]


def test_fts_keeps_whole_han_runs_and_quotes_safe_terms():
    assert fts_or_query('深色主题 API " OR *') == '"深色主题" OR "api"'
    assert fts_or_query("中文 中文 字体", limit=1) == '"中文"'
    assert fts_or_query("深") == '"深"'
    assert fts_or_query("the !") == ""


@pytest.fixture
def env(tmp_path):
    ensure_palace(tmp_path)
    return Config(palace_path=str(tmp_path)), TruthStore(truth_db_path(tmp_path))


async def commit(cfg, store, claim, **kwargs):
    args = dict(
        config=cfg,
        store=store,
        embed_provider=None,
        chroma=None,
        tenant_id="tenant-a",
        user_id="user-a",
        memory_type="user_preference",
        fact_claim=claim,
        confidence_score=0.95,
        supersede=False,
    )
    args.update(kwargs)
    result = await commit_memory(**args)
    assert result["status"] == "ok"
    return result["memory_id"]


async def recall(cfg, store, query, **kwargs):
    return await recall_context(
        config=cfg,
        store=store,
        embed_provider=None,
        chroma=None,
        tenant_id="tenant-a",
        user_id="user-a",
        query=query,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_chinese_commit_recall_is_ranked_scoped_and_valid(env):
    cfg, store = env
    claim = "用户喜欢深色主题并使用等宽字体。"
    target = await commit(cfg, store, claim)
    distractor = await commit(cfg, store, "用户喜欢浅色字体并使用白色背景。")
    await commit(cfg, store, claim, tenant_id="tenant-b")
    await commit(cfg, store, claim, user_id="user-b")
    archived = await commit(cfg, store, "此用户在旧设备上喜欢深色主题。")
    store.archive(archived)
    expired = await commit(cfg, store, "此用户在临时设备上喜欢深色主题。")
    with store._conn() as conn:
        conn.execute("UPDATE memories SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (expired,))
    for depth in ("shallow", "deep"):
        result = await recall(cfg, store, "深色主题", context_depth=depth)
        assert result["hits"][0]["id"] == target
        assert {hit["id"] for hit in result["hits"]} <= {target, distractor}
        assert result["hits"][0]["score_breakdown"]["relevance"] > 0
    result = await recall(cfg, store, "深")
    assert result["hits"][0]["id"] == target


@pytest.mark.asyncio
async def test_partial_han_match_outside_candidate_pool_reports_limit(env):
    cfg, store = env
    for i in range(301):
        store.insert_memory(
            tenant_id="tenant-a",
            user_id="user-a",
            session_id="",
            memory_type="factual_truth",
            fact_claim=f"catalog entry {i}",
            content_hash=str(i),
            confidence=0.9,
            importance=1.0,
        )
    store.insert_memory(
        tenant_id="tenant-a",
        user_id="user-a",
        session_id="",
        memory_type="factual_truth",
        fact_claim="用户喜欢深色主题并使用等宽字体",
        content_hash="han",
        confidence=0.9,
        importance=0.1,
    )
    result = await recall(cfg, store, "深色主题")
    assert result["hit_count"] == 0
    assert result["truncated"] is True
    assert result["truncation"]["scan_limit_reached"] is True
    assert result["truncation"]["scan_limit"] == 300
