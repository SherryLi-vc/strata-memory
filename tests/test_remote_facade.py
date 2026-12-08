import json

import pytest

from tests.test_project_memory import env as env
from tests.test_project_memory import payload


async def test_facade_roundtrip_and_strict_errors(env):
    from strata_memory.remote.facade import MemoryFacade

    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    first = await facade.call(tokens["a"], "strata_remember", payload())
    assert not first.isError
    data = first.structuredContent
    assert data["schema_version"] == "1.0"
    assert json.loads(first.content[0].text) == data
    second = await facade.call(tokens["a"], "strata_remember", payload())
    assert second.structuredContent["memory_id"] == data["memory_id"]
    assert second.structuredContent["request_id"] != data["request_id"]
    got = await facade.call(tokens["a"], "strata_get", {"memory_id": data["memory_id"]})
    assert got.structuredContent["source_verification"] == "not_checked"
    recalled = await facade.call(tokens["a"], "strata_recall", {"query": "amber"})
    assert recalled.structuredContent["memories"][0]["memory_id"] == data["memory_id"]
    assert json.loads(recalled.content[0].text) == recalled.structuredContent
    card = recalled.structuredContent["memories"][0]
    assert set(card["score_breakdown"]) == {"ranking_policy", "secondary_score"}
    assert card["score_breakdown"]["ranking_policy"] == "relevance_first_v1"
    assert isinstance(card["score_breakdown"]["secondary_score"], (int, float))
    assert recalled.structuredContent["retrieval_mode"] == "lexical_bm25"
    assert "query" not in recalled.structuredContent
    for name, args, code in [
        ("strata_forget", {}, "INVALID_ARGUMENT"),
        ("strata_remember", payload(project_id="private-marker"), "INVALID_ARGUMENT"),
        ("strata_remember", payload(memory_type="decision_record"), "INVALID_ARGUMENT"),
        ("strata_remember", payload("procedure", memory_type="procedure_rule"), "QUALITY_REJECTED"),
        ("strata_recall", {"query": "amber", "include_history": True}, "UNSUPPORTED_CAPABILITY"),
        ("strata_get", {"memory_id": "private-marker"}, "NOT_FOUND_OR_FORBIDDEN"),
    ]:
        result = await facade.call(tokens["a"], name, args)
        assert result.isError
        assert result.structuredContent["error"]["code"] == code
        assert "private-marker" not in str(result)


async def test_facade_budget_and_no_raw_exception(env, monkeypatch):
    from strata_memory.remote.facade import MemoryFacade

    service, _, tokens, _ = env
    facade = MemoryFacade(service)

    async def recall(*args):
        return {
            "hits": [
                dict(
                    id=str(i),
                    summary="x" * 900,
                    memory_type="factual_truth",
                    score=0.8,
                    score_breakdown={"ranking_policy": "relevance_first_v1", "secondary_score": 0.4},
                )
                for i in range(20)
            ],
            "truncated": False,
            "truncation": {},
        }

    monkeypatch.setattr(service, "recall", recall)
    result = (await facade.call(tokens["a"], "strata_recall", {"query": "x"})).structuredContent
    assert len(json.dumps(result["memories"], ensure_ascii=False)) <= 6000
    assert result["truncation"]["facade_budget_dropped"] > 0

    def fail(*args):
        raise RuntimeError("private-path-and-secret")

    monkeypatch.setattr(service, "get", fail)
    result = await facade.call(tokens["a"], "strata_get", {"memory_id": "x"})
    assert result.isError and "private-path-and-secret" not in str(result)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("ranking_policy", None),
        ("ranking_policy", "legacy"),
        ("ranking_policy", True),
        *[
            (field, value)
            for field in ("score", "secondary_score")
            for value in (None, True, False, "0.5", float("nan"), float("inf"), -float("inf"))
        ],
    ],
)
async def test_r2_remote_invalid_metadata_fails_closed(env, monkeypatch, field, bad):
    from strata_memory.remote.facade import MemoryFacade

    service, _, tokens, _ = env
    hit = dict(
        id="hidden-id",
        summary="private-marker",
        memory_type="factual_truth",
        score=0.8,
        score_breakdown={"ranking_policy": "relevance_first_v1", "secondary_score": 0.4},
    )
    target = hit if field == "score" else hit["score_breakdown"]
    if bad is None:
        del target[field]
    else:
        target[field] = bad

    async def recall(*args):
        return {"hits": [hit]}

    monkeypatch.setattr(service, "recall", recall)
    response = await MemoryFacade(service).call(tokens["a"], "strata_recall", {"query": "x"})
    assert response.isError
    assert response.structuredContent["error"]["code"] == "TEMPORARY_UNAVAILABLE"
    assert json.loads(response.content[0].text) == response.structuredContent
    assert "private-marker" not in str(response) and "hidden-id" not in str(response)
    json.dumps(response.structuredContent, allow_nan=False)


@pytest.mark.parametrize("extra", [0, 1])
async def test_r2_remote_exact_budget_and_whitelist(env, monkeypatch, extra):
    from strata_memory.remote.facade import MemoryFacade

    service, _, tokens, _ = env
    projected = dict(
        memory_id="a",
        summary="",
        memory_type="factual_truth",
        validity="current",
        score=0.8,
        score_breakdown={"ranking_policy": "relevance_first_v1", "secondary_score": 0.4},
        source_trust="unknown",
    )
    available = 6000 - len(json.dumps([projected], ensure_ascii=False))
    hit = dict(
        id="a",
        summary="x" * (available + extra),
        memory_type="factual_truth",
        score=0.8,
        score_breakdown={
            **projected["score_breakdown"],
            "why": "private-marker",
            "usage": 999,
            "relevance": 0.8,
            "final": 0.8,
            "recency": 1,
            "importance": 0.5,
        },
        source_path="private-marker",
        filtered=["hidden-id"],
    )

    async def recall(*args):
        return {"hits": [hit], "truncation": {}, "filtered": ["hidden-id"]}

    monkeypatch.setattr(service, "recall", recall)
    response = await MemoryFacade(service).call(tokens["a"], "strata_recall", {"query": "x"})
    data = response.structuredContent
    assert not response.isError
    assert json.loads(response.content[0].text) == data
    assert data["truncation"]["facade_budget_dropped"] == extra
    assert data["hit_count"] == 1 - extra
    assert data["truncated"] == bool(extra)
    assert "private-marker" not in str(response) and "hidden-id" not in str(response)
    if not extra:
        assert len(json.dumps(data["memories"], ensure_ascii=False)) == 6000
        assert set(data["memories"][0]) == set(projected)
        assert data["memories"][0]["score_breakdown"] == projected["score_breakdown"]


@pytest.mark.parametrize("breakdown", [None, [], {}, "private-marker"])
async def test_r2_remote_missing_breakdown(env, monkeypatch, breakdown):
    from strata_memory.remote.facade import MemoryFacade

    service, _, tokens, _ = env

    async def recall(*args):
        return {"hits": [dict(id="a", summary="x", memory_type="factual_truth", score=0.8, score_breakdown=breakdown)]}

    monkeypatch.setattr(service, "recall", recall)
    response = await MemoryFacade(service).call(tokens["a"], "strata_recall", {"query": "x"})
    assert response.isError
    assert response.structuredContent["error"]["code"] == "TEMPORARY_UNAVAILABLE"
    assert "private-marker" not in str(response)


async def test_r2_sdk_preserves_actual_facade_projection(env, monkeypatch):
    from strata_memory.client import StrataClient
    from strata_memory.remote.facade import MemoryFacade

    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    await facade.call(tokens["a"], "strata_remember", payload())
    response = await facade.call(tokens["a"], "strata_recall", {"query": "amber"})
    client = StrataClient("http://127.0.0.1:8000/mcp", tokens["a"])

    async def request(*args):
        return response

    monkeypatch.setattr(client, "_request", request)
    data = await client.recall("amber")
    assert data == response.structuredContent == json.loads(response.content[0].text)
    assert set(data["memories"][0]["score_breakdown"]) == {"ranking_policy", "secondary_score"}
