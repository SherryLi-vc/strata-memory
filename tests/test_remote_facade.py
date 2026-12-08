import json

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
            "hits": [dict(id=str(i), summary="x" * 900, memory_type="factual_truth", score=0.8) for i in range(20)],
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
