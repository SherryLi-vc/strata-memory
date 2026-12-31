import json
import math
from itertools import permutations

import pytest

from strata_memory.algorithms.fusion_audit import audit_selection
from tests.test_recall_ranking_r2 import add, run
from tests.test_recall_ranking_r2 import env as env


def test_too_many():
    rows = tuple((str(i), 1.0, 0.0, 0) for i in range(501))
    assert len(audit_selection(rows[:500], 1, 0)) == 500
    with pytest.raises(ValueError):
        audit_selection(rows, 1, 0)


@pytest.mark.parametrize(
    "row",
    [
        ("a", False, 0.0, 1),
        ("a", math.nan, 1.0, 1),
        ("a", 0.0, math.inf, 1),
        ("a", 0.0, 0.0, False),
        ("a b", 0.0, 0.0, 1),
    ],
)
def test_bad_rows(row):
    with pytest.raises(ValueError):
        audit_selection((row,), 2, 10)


def test_unrounded_and_stable():
    for rows in permutations([("b", 0.12, 1.0, 2), ("d", 0.120001, 0.0, 5), ("a", 0.12, 1.0, 1), ("c", 0.12, 2.0, 1)]):
        assert audit_selection(rows, 3, 2) == (
            ("d", 1, "token_waterline"),
            ("c", 2, "returned"),
            ("a", 3, "returned"),
            ("b", 4, "below_top_k"),
        )


def test_full_audit(env):
    cfg, store = env
    private = add(store, "orchid irrigation schedule confidential", user="another")
    # Without distractors, ubiquitous query terms can fall below the BM25 floor.
    matching = {add(store, f"orchid irrigation schedule example{i}") for i in range(10)}
    ids = matching | {add(store, f"quartz example{i}") for i in range(32)}
    report = {}
    output = run(env, limit=2, _audit=report)
    assert len(output["filtered"]) == 30 and len(report["rows"]) == 42
    assert private not in str(report) and "orchid" not in json.dumps(report)
    assert set(report["rows"]) == ids
    assert "_audit" not in output and report["vector"] == "unavailable"
    assert report["fts"] == "measured"
    assert [row["id"] for row in output["hits"]] == report["returned"]
    assert len(report["returned"]) == 2
    for mid, info in report["rows"].items():
        if mid not in matching:
            assert info["reason"] == "below_relevance" and info["lexical"] == "miss"
            continue
        kept = mid in report["returned"]
        assert info["reason"] == ("returned" if kept else "below_top_k")
        assert info["lexical"] == "hit" and info["vector"] == "unavailable"
        assert store.get_by_id(mid)["usage_count"] == int(kept)
    with pytest.raises(ValueError):
        run(env, _audit=report)


def test_audit_mismatch_before_touch(env, monkeypatch):
    cfg, store = env
    mid = add(store, "orchid irrigation schedule")
    monkeypatch.setattr("strata_memory.pipeline.recall._recall_rank_key", lambda a, b, c: (-a, -b, "bogus"))
    with pytest.raises(ValueError):
        run(env, _audit={})
    assert not store.get_by_id(mid)["usage_count"]


def test_missing_channel(env, monkeypatch):
    cfg, store = env

    def unavailable(*a, **k):
        raise RuntimeError("secret")

    monkeypatch.setattr(store, "fts_search", unavailable)
    mid = add(store, "orchid irrigation schedule")
    other = add(store, "unrelated")
    report = {}
    output = run(env, _audit=report)
    assert report["rows"][other]["reason"] == "below_relevance"
    assert report["rows"][mid]["fts"] == "unavailable" and "secret" not in str(report)
    assert len(output["hits"]) == 1


def test_real_fts_failure_not_empty(env, monkeypatch):
    _, store = env
    mid = add(store, "orchid irrigation schedule")
    # Exercise an actual SQLite MATCH error without corrupting the write triggers.
    monkeypatch.setattr("strata_memory.pipeline.recall.fts_or_query", lambda query: '"unfinished')
    report = {}
    result = run(env, _audit=report)
    assert result["hits"][0]["id"] == mid
    assert report["fts"] == "unavailable" and report["rows"][mid]["fts"] == "unavailable"


def test_replay_waterline(env):
    cfg, store = env
    cfg.l0_token_budget = 1
    cfg.l2_token_budget = 1
    mid = add(store, "orchid irrigation schedule")
    report = {}
    result = run(env, _audit=report)
    assert not result["hits"] and report["rows"][mid]["reason"] == "token_waterline"
    assert report["used"] == 0 and report["budget"] == 2
