"""Independent dev records: exercise the real recall/SQLite/serialization path."""

import asyncio
import json
from datetime import datetime, timezone
from itertools import permutations
from pathlib import Path

import pytest

from strata_memory.config import Config, ensure_palace, truth_db_path
from strata_memory.pipeline import recall, scoring_signals
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def env(tmp_path, monkeypatch):
    ensure_palace(tmp_path)
    cfg = Config(palace_path=str(tmp_path))
    store = TruthStore(truth_db_path(tmp_path))
    monkeypatch.setattr("strata_memory.storage.truth_store._utcnow", lambda: "2030-01-01T00:00:00Z")
    original = scoring_signals.multi_signal_score
    monkeypatch.setattr(
        recall, "multi_signal_score", lambda *a, **kw: original(*a, **kw, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    )
    return cfg, store


def add(store, text, usage=0, user="dev", status="active", session=""):
    row = store.insert_memory(
        tenant_id="",
        user_id=user,
        session_id=session,
        memory_type="factual",
        fact_claim=text,
        content_hash=text + user,
        confidence=0.95,
        force_no_ttl=True,
        status=status,
        layer="L0",
    )
    with store._conn() as conn:
        conn.execute(
            "UPDATE memories SET usage_count=?, created_at=?, last_accessed=? WHERE id=?",
            (usage, "2029-01-01T00:00:00Z", "2029-01-01T00:00:00Z", row["id"]),
        )
    return row["id"]


def run(env, **kw):
    cfg, store = env
    return asyncio.run(
        recall.recall_context(
            config=cfg,
            store=store,
            embed_provider=None,
            chroma=None,
            user_id="dev",
            query="orchid irrigation schedule",
            **kw,
        )
    )


@pytest.mark.parametrize("depth", ["shallow", "deep"])
def test_real_relevance_priority_serialization_and_touch(env, depth):
    cfg, store = env
    high = add(store, "orchid irrigation schedule weekly")
    low = add(store, "orchid pottery display colors", 31)
    hidden = add(store, "orchid irrigation schedule weekly secret", user="other")
    deleted = add(store, "orchid irrigation schedule weekly deleted", status="deleted")
    with store._conn() as conn:
        conn.execute("UPDATE memories SET last_accessed='2030-01-01T00:00:00Z' WHERE id=?", (low,))
    from strata_memory.server import _json

    for iteration in range(3):
        result = run(env, context_depth=depth, limit=2)
        result = json.loads(_json(result)[0].text)
        json.dumps(result, allow_nan=False)
        assert [h["id"] for h in result["hits"]] == [high, low]
        a, b = result["hits"]
        assert a["score"] > b["score"]
        if iteration == 0:
            assert a["score_breakdown"]["secondary_score"] < b["score_breakdown"]["secondary_score"]
        for card in result["hits"]:
            detail = card["score_breakdown"]
            assert detail["ranking_policy"] == "relevance_first_v1"
            assert card["score"] == detail["final"] == detail["relevance"]
            assert "secondary_score" in detail
        if depth == "deep":
            assert result["fusion"]["rerank"] == "relevance_first_v1"
    assert store.get_by_id(high)["usage_count"] == 3
    assert store.get_by_id(low)["usage_count"] == 34
    assert store.get_by_id(hidden)["usage_count"] == 0
    assert store.get_by_id(deleted)["usage_count"] == 0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize("source", ["relevance", "lexical", "secondary"])
def test_nonfinite_excluded_without_touch(env, monkeypatch, bad, source):
    _, store = env
    mid = add(store, "orchid irrigation schedule")
    if source == "relevance":
        monkeypatch.setattr(recall, "_hybrid_relevance", lambda *a: bad)
    elif source == "lexical":
        monkeypatch.setattr(recall, "lexical_scores", lambda *a: {mid: bad})
    else:
        monkeypatch.setattr(recall, "multi_signal_score", lambda *a, **kw: (bad, {}))
    result = run(env)
    assert not result["hits"]
    assert {"id": mid, "reason": "nonfinite_score"} in result["filtered"]
    assert store.get_by_id(mid)["usage_count"] == 0
    json.dumps(result, allow_nan=False)


def test_unrounded_relevance_and_session_secondary(env, monkeypatch):
    _, store = env
    a = add(store, "orchid irrigation schedule", session="same")
    b = add(store, "orchid irrigation schedule", 31)
    monkeypatch.setattr(recall, "lexical_scores", lambda *args: {a: 0.8000002, b: 0.8000001})
    monkeypatch.setattr(recall, "squash_lexical", lambda x: x)
    result = run(env, session_id="same")
    assert [c["id"] for c in result["hits"]] == [a, b]
    assert result["hits"][0]["score"] == result["hits"][1]["score"]
    card = result["hits"][0]
    # touch changed the stored row: use the original fixture values to compare legacy score.
    row = store.get_by_id(a)
    row.update(usage_count=0, last_accessed="2029-01-01T00:00:00Z")
    old, _ = scoring_signals.multi_signal_score(
        row, rrf_score=0.8000002, relevance=0.8000002, now=datetime(2030, 1, 1, tzinfo=timezone.utc)
    )
    assert card["score_breakdown"]["secondary_score"] == round(old * 1.15, 4)


def test_independent_vectors():
    cases = json.loads(Path("docs/设计/E10/ranking-r2/dev-vectors.json").read_text())["cases"]
    import math

    for case in cases:
        for candidates in permutations(case["candidates"]):
            keys = []
            for c in candidates:
                if c["relevance"] < 0.05:
                    continue
                secondary = (
                    c["recency"]
                    * c["relevance"]
                    * c["importance"]
                    * (1 + 0.3 * min(1, math.log2(1 + c["usage_count"]) / 5))
                    * c["freshness"]
                    * c["session_boost"]
                )
                keys.append((scoring_signals._recall_rank_key(c["relevance"], secondary, c["id"]), c["id"]))
            assert [mid for _, mid in sorted(keys)] == case["expected_order"]


def test_exact_ties_limit_waterline_and_detail_touch(env):
    cfg, store = env
    a = add(store, "orchid irrigation schedule", 0)
    b = add(store, "orchid irrigation schedule", 31)
    result = run(env, limit=1)
    assert [c["id"] for c in result["hits"]] == [b]
    assert store.get_by_id(a)["usage_count"] == 0
    assert store.get_by_id(b)["usage_count"] == 32
    # Equal secondary must fall back to the stable ID, regardless of insertion order.
    with store._conn() as conn:
        conn.execute("UPDATE memories SET usage_count=31, last_accessed='2029-01-01T00:00:00Z'")
    assert [c["id"] for c in run(env)["hits"]] == sorted([a, b])
    before = {mid: store.get_by_id(mid)["usage_count"] for mid in [a, b]}
    cfg.l0_token_budget = 1
    assert run(env, context_depth="shallow")["hits"] == []
    assert {mid: store.get_by_id(mid)["usage_count"] for mid in [a, b]} == before
    recall.expand_memory_detail(store=store, memory_id=a, user_id="dev", config=cfg)
    assert store.get_by_id(a)["usage_count"] == before[a] + 1


@pytest.mark.parametrize("weight", [2.0, float("nan"), float("inf"), -float("inf")])
def test_actual_fusion_config_finite_boundary(env, monkeypatch, weight):
    cfg, store = env
    add(store, "orchid irrigation schedule")
    cfg.fusion.lexical_weight = weight
    cfg.fusion.vector_weight = 0.5
    hybrid = recall._hybrid_relevance
    # Inject only vector input at the boundary; keep actual config fusion arithmetic.
    monkeypatch.setattr(recall, "_hybrid_relevance", lambda lex, vec, config: hybrid(lex, 0.8, config))
    if weight != 2.0:
        from strata_memory.governance import ToolError

        with pytest.raises(ToolError) as exc:
            run(env)
        assert exc.value.code == "NONFINITE_RANKING_CONFIG"
        return
    result = run(env)
    json.dumps(result, allow_nan=False)
    if weight == 2.0:
        card = result["hits"][0]
        assert card["score"] > 1
        assert card["score"] == card["score_breakdown"]["final"] == card["score_breakdown"]["relevance"]
    else:
        assert not result["hits"]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_key_rejects_invalid_inputs(bad):
    with pytest.raises(ValueError):
        scoring_signals._recall_rank_key(bad, 1.0, "a")
    with pytest.raises(ValueError):
        scoring_signals._recall_rank_key(1.0, bad, "a")


@pytest.mark.parametrize("distance", [float("nan"), float("inf"), -float("inf")])
def test_invalid_vector_distance_cannot_be_clamped_into_valid_card(env, distance):
    cfg, store = env
    mid = add(store, "orchid irrigation schedule")

    class Embed:
        async def embed(self, query):
            return [1.0, 0.0]

    class Vectors:
        def count(self):
            return 0

        def query(self, **kwargs):
            return [{"id": mid, "distance": distance}]

    result = asyncio.run(
        recall.recall_context(
            config=cfg,
            store=store,
            embed_provider=Embed(),
            chroma=Vectors(),
            user_id="dev",
            query="orchid irrigation schedule",
        )
    )
    assert result["hits"] == []
    assert store.get_by_id(mid)["usage_count"] == 0
    assert {"id": mid, "reason": "nonfinite_score"} in result["filtered"]
    json.dumps(result, allow_nan=False)
