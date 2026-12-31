import json

import pytest

from strata_memory.client import local_rest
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


ACK_FIELDS = {
    "status": "ok",
    "memory_id": "mem-1",
    "memory_type": "factual_truth",
    "layer": "fact",
    "indexed": False,
    "deduplicated": False,
    "superseded": False,
}
ACK_KEYS = set(ACK_FIELDS) | {"schema_version", "request_id"}


class _DictSubclass(dict):
    pass


class _FakeService:
    def __init__(self, raw):
        self.raw = raw
        self.calls = []

    async def remember(self, token, args):
        self.calls.append((token, args))
        return self.raw


def _mutate(field, value):
    data = dict(ACK_FIELDS)
    if value is ...:
        del data[field]
    else:
        data[field] = value
    return data


@pytest.mark.parametrize(
    "label,raw",
    [
        ("extra_request_id", {**ACK_FIELDS, "request_id": "stale-marker"}),
        ("extra_schema_version", {**ACK_FIELDS, "schema_version": "1.0"}),
        ("extra_fact_claim", {**ACK_FIELDS, "fact_claim": "secret-marker"}),
        ("extra_error", {**ACK_FIELDS, "error": {"code": "private-marker"}}),
        *[(f"missing_{field}", _mutate(field, ...)) for field in ACK_FIELDS],
        *[(f"empty_{field}", _mutate(field, "")) for field in ("memory_id", "memory_type", "layer")],
        ("memory_id_none", _mutate("memory_id", None)),
        ("memory_id_number", _mutate("memory_id", 7)),
        ("memory_id_bool", _mutate("memory_id", True)),
        ("memory_id_subclass", _mutate("memory_id", _DictSubclass())),
        ("memory_type_list", _mutate("memory_type", ["factual_truth"])),
        ("layer_number", _mutate("layer", 1)),
        ("status_error", _mutate("status", "error")),
        ("status_true", _mutate("status", True)),
        ("status_none", _mutate("status", None)),
        *[
            (f"{field}_{value!r}", _mutate(field, value))
            for field in ("indexed", "deduplicated", "superseded")
            for value in (0, 1, None, "true", [])
        ],
        ("empty_dict", {}),
        ("none", None),
        ("list", [ACK_FIELDS]),
        ("text", "ok"),
        ("dict_subclass", _DictSubclass(ACK_FIELDS)),
    ],
)
async def test_ack_forged_or_replayed_success_fails_closed(monkeypatch, label, raw):
    from strata_memory.remote.facade import ERRORS, MemoryFacade

    service = _FakeService(raw)
    facade = MemoryFacade(service)
    first = await facade.call("token", "strata_remember", payload(), request_id="rid-explicit")
    second = await facade.call("token", "strata_remember", payload())
    for response in (first, second):
        assert response.isError
        data = response.structuredContent
        assert json.loads(response.content[0].text) == data
        assert data["error"] == {
            "code": "TEMPORARY_UNAVAILABLE",
            "message": ERRORS["TEMPORARY_UNAVAILABLE"],
            "retry_safe": True,
        }
        assert set(data) == {"schema_version", "request_id", "status", "error"} and data["status"] == "error"
        assert "mem-1" not in str(response) and "marker" not in str(response)
        assert "factual_truth" not in str(response) and '"layer"' not in str(response)
    assert first.structuredContent["request_id"] == "rid-explicit"
    fresh = second.structuredContent["request_id"]
    assert fresh and fresh != "rid-explicit"
    assert len(service.calls) == 2


async def test_ack_exact_shape_passes_through_detached(monkeypatch):
    from strata_memory.remote.facade import MemoryFacade

    raw = dict(ACK_FIELDS, indexed=True, deduplicated=True, superseded=True)
    service = _FakeService(raw)
    response = await MemoryFacade(service).call("token", "strata_remember", payload(), request_id="rid-1")
    assert not response.isError
    data = response.structuredContent
    assert data == {"schema_version": "1.0", "request_id": "rid-1", **raw}
    assert json.loads(response.content[0].text) == data
    assert data is not service.raw and data is not raw
    raw["memory_id"] = "mutated-marker"
    service.raw["layer"] = "mutated-marker"
    assert data["memory_id"] == "mem-1" and data["layer"] == "fact"
    assert len(service.calls) == 1


async def test_ack_real_service_conflict_and_delete_remain_usable(env):
    from strata_memory.remote.facade import ERRORS, MemoryFacade

    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    first = await facade.call(tokens["a"], "strata_remember", payload(), request_id="rid-first")
    assert not first.isError
    data = first.structuredContent
    assert set(data) == ACK_KEYS
    assert data["request_id"] == "rid-first"
    assert all(type(data[key]) is str and data[key] for key in ("memory_id", "memory_type", "layer"))
    assert all(type(data[key]) is bool for key in ("indexed", "deduplicated", "superseded"))
    assert json.loads(first.content[0].text) == data
    replay = await facade.call(tokens["a"], "strata_remember", payload())
    assert not replay.isError
    assert replay.structuredContent["memory_id"] == data["memory_id"]
    assert replay.structuredContent["request_id"] != data["request_id"]
    assert set(replay.structuredContent) == ACK_KEYS

    conflict = await facade.call(
        tokens["a"], "strata_remember", payload(fact_claim="Different claim."), request_id="rid-c"
    )
    assert conflict.isError
    assert conflict.structuredContent["error"] == {
        "code": "IDEMPOTENCY_CONFLICT",
        "message": ERRORS["IDEMPOTENCY_CONFLICT"],
        "retry_safe": False,
    }
    assert conflict.structuredContent["request_id"] == "rid-c"
    assert data["memory_id"] not in str(conflict)

    assert service.forget(tokens["a"], {"memory_id": data["memory_id"]})["deleted_count"] == 1
    deleted = await facade.call(tokens["a"], "strata_remember", payload(), request_id="rid-d")
    assert deleted.isError
    assert deleted.structuredContent["error"] == {
        "code": "MEMORY_DELETED",
        "message": ERRORS["MEMORY_DELETED"],
        "retry_safe": False,
    }
    assert deleted.structuredContent["request_id"] == "rid-d"
    assert data["memory_id"] not in str(deleted)


async def test_join22_replay(env):
    from strata_memory.application.project_memory import ProjectMemoryService
    from strata_memory.governance import ToolError
    from strata_memory.remote.facade import ERRORS, MemoryFacade
    from strata_memory.storage.truth_store import TruthStore

    service, registry, tokens, tmp_path = env
    _facade = MemoryFacade(service)

    def rows():
        with TruthStore(tmp_path / "a" / "truth/strata.db")._conn() as conn:
            return {
                "counts": {
                    table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    for table in ("memories", "audit_log", "idempotency_ledger", "memory_tombstones")
                },
                "ledger": [dict(r) for r in conn.execute("SELECT * FROM idempotency_ledger ORDER BY rowid")],
                "audit": [r[0] for r in conn.execute("SELECT action FROM audit_log ORDER BY id")],
            }

    def assert_conflict(response, code, request_id, memory_id):
        assert response.isError
        assert response.structuredContent["error"] == {
            "code": code,
            "message": ERRORS[code],
            "retry_safe": False,
        }
        assert response.structuredContent["request_id"] == request_id
        assert json.loads(response.content[0].text) == response.structuredContent
        assert memory_id not in str(response)

    # Omitted annotations written directly to the service; the acknowledgement is lost.
    forward = payload("join22-forward")
    first = await service.remember(tokens["a"], forward)
    before = rows()

    # A recreated service receives the identical payload through the facade, which normalizes annotations.
    restarted = MemoryFacade(ProjectMemoryService(registry))
    replay = await restarted.call(tokens["a"], "strata_remember", payload("join22-forward"), request_id="rid-join22-f")
    assert not replay.isError
    assert before["counts"] == {"memories": 1, "audit_log": 1, "idempotency_ledger": 1, "memory_tombstones": 0}
    data = replay.structuredContent
    assert set(data) == ACK_KEYS
    assert {key: data[key] for key in ACK_FIELDS} == first
    assert data["request_id"] == "rid-join22-f"
    assert json.loads(replay.content[0].text) == data
    assert data["memory_type"] == "factual_truth"
    assert all(type(data[key]) is str and data[key] for key in ("memory_id", "memory_type", "layer"))
    assert all(type(data[key]) is bool for key in ("indexed", "deduplicated", "superseded"))
    assert data["indexed"] is False and data["deduplicated"] is False and data["superseded"] is False
    assert data["memory_id"] == first["memory_id"]
    again = await restarted.call(tokens["a"], "strata_remember", payload("join22-forward"))
    assert not again.isError
    assert again.structuredContent["memory_id"] == first["memory_id"]
    fresh = again.structuredContent["request_id"]
    assert type(fresh) is str and fresh and fresh != data["request_id"]
    assert rows() == before  # compatible replay writes no fact, audit, index or ledger row

    got = await restarted.call(tokens["a"], "strata_get", {"memory_id": first["memory_id"]})
    assert not got.isError
    assert got.structuredContent["fact_claim"] == forward["fact_claim"]
    assert got.structuredContent["reason"] is None
    recalled = await restarted.call(tokens["a"], "strata_recall", {"query": "amber 8017"})
    assert [m["memory_id"] for m in recalled.structuredContent["memories"]] == [first["memory_id"]]

    # Reverse order: the bare payload (annotations omitted) is written through the facade and its
    # acknowledgement is lost; a recreated service then receives the identical payload directly.
    reverse = payload("join22-reverse", fact_claim="The API gateway uses blue deployment configuration on port 8018.")
    reverse_first = await restarted.call(tokens["a"], "strata_remember", reverse, request_id="rid-join22-r")
    assert not reverse_first.isError
    second = reverse_first.structuredContent
    assert set(second) == ACK_KEYS
    assert second["request_id"] == "rid-join22-r"
    assert json.loads(reverse_first.content[0].text) == second
    second_id = second["memory_id"]
    assert second_id != first["memory_id"]
    written = rows()
    assert written["counts"] == {"memories": 2, "audit_log": 4, "idempotency_ledger": 2, "memory_tombstones": 0}
    direct = await ProjectMemoryService(registry).remember(tokens["a"], reverse)
    assert direct == {key: second[key] for key in ACK_FIELDS}
    assert set(direct) == set(ACK_FIELDS)
    assert direct["status"] == "ok"
    # The direct retry returns the stored acknowledgement only; the facade still issues a fresh envelope.
    envelope = await restarted.call(tokens["a"], "strata_remember", reverse)
    assert not envelope.isError
    assert set(envelope.structuredContent) == ACK_KEYS
    assert {key: envelope.structuredContent[key] for key in ACK_FIELDS} == direct
    assert json.loads(envelope.content[0].text) == envelope.structuredContent
    assert type(envelope.structuredContent["request_id"]) is str and envelope.structuredContent["request_id"]
    assert envelope.structuredContent["request_id"] != "rid-join22-r"
    after = rows()
    assert after == written  # neither retry wrote a fact, audit, index or ledger row
    assert after["ledger"][0] == before["ledger"][0]
    assert [row["state"] for row in after["ledger"]] == ["committed", "committed"]
    # One commit per operation; the only other audit rows are the two reads above.
    assert after["audit"] == ["commit_memory", "expand_memory_detail", "recall_context", "commit_memory"]

    # Changed content under the same operation key still conflicts, whichever representation was stored.
    changed = await restarted.call(
        tokens["a"],
        "strata_remember",
        payload("join22-forward", fact_claim="The API gateway uses green deployment configuration on port 8020."),
        request_id="rid-join22-c1",
    )
    assert_conflict(changed, "IDEMPOTENCY_CONFLICT", "rid-join22-c1", first["memory_id"])
    changed_reverse = await restarted.call(
        tokens["a"],
        "strata_remember",
        payload("join22-reverse", fact_claim="The API gateway uses green deployment configuration on port 8020."),
        request_id="rid-join22-c2",
    )
    assert_conflict(changed_reverse, "IDEMPOTENCY_CONFLICT", "rid-join22-c2", second_id)
    substantive = await restarted.call(
        tokens["a"], "strata_remember", payload("join22-forward", reason="Operator note."), request_id="rid-join22-c3"
    )
    assert_conflict(substantive, "IDEMPOTENCY_CONFLICT", "rid-join22-c3", first["memory_id"])
    assert rows() == after

    # Deleting the memory leaves a tombstone; the compatible retry cannot resurrect it.
    assert service.forget(tokens["a"], {"memory_id": second_id})["deleted_count"] == 1
    deleted = rows()
    assert deleted["counts"]["memories"] == 1 and deleted["counts"]["memory_tombstones"] == 1
    assert len(deleted["ledger"]) == 2
    assert [row["state"] for row in deleted["ledger"]] == ["committed", "deleted"]
    assert deleted["ledger"][1]["response_json"] == "{}"
    resurrect = await restarted.call(tokens["a"], "strata_remember", reverse, request_id="rid-join22-d")
    assert_conflict(resurrect, "MEMORY_DELETED", "rid-join22-d", second_id)
    with pytest.raises(ToolError) as direct_deleted:
        await ProjectMemoryService(registry).remember(tokens["a"], reverse)
    assert direct_deleted.value.code == "MEMORY_DELETED"
    missing = await restarted.call(tokens["a"], "strata_get", {"memory_id": second_id})
    assert missing.isError
    assert missing.structuredContent["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"
    survivor = await restarted.call(tokens["a"], "strata_remember", payload("join22-forward"))
    assert not survivor.isError and survivor.structuredContent["memory_id"] == first["memory_id"]
    final = rows()
    assert final["ledger"] == deleted["ledger"]
    assert (final["counts"]["memories"], final["counts"]["idempotency_ledger"]) == (1, 2)
    assert final["counts"]["memory_tombstones"] == 1
    assert final["audit"].count("commit_memory") == 2  # no replay or retry ever committed
    assert final["audit"][len(after["audit"]) :] == ["forget_memory"]


# UX-REST-39 (SOLO): the opt-in loopback REST client against httpx.MockTransport only.
_REST_TOKEN = "rest-synthetic-token"
REST_ACK = {
    "schema_version": "1.0",
    "request_id": "rid-rest-1",
    "status": "ok",
    "memory_id": "mem-rest",
    "memory_type": "factual_truth",
    "layer": "fact",
    "indexed": False,
    "deduplicated": False,
    "superseded": False,
}
REST_GET = dict(REST_ACK, status="active")
REST_RECALL = {
    "schema_version": "1.0",
    "request_id": "rid-rest-2",
    "status": "ok",
    "memories": [],
}


_REST_REAL_CLIENT = None


async def _rest_mock(monkeypatch, handler):
    """Route local_rest through a synthetic transport and record every request."""
    import inspect

    import httpx

    import strata_memory.client as client_module

    global _REST_REAL_CLIENT
    if _REST_REAL_CLIENT is None:  # captured before the first patch, reused by later calls
        _REST_REAL_CLIENT = httpx.AsyncClient
    seen = {"requests": [], "options": None}
    real = _REST_REAL_CLIENT

    async def recorded(request):
        seen["requests"].append(request)
        result = handler(request)
        return await result if inspect.isawaitable(result) else result

    def factory(**options):
        seen["options"] = options
        return real(transport=httpx.MockTransport(recorded), **options)

    monkeypatch.setattr(client_module.httpx, "AsyncClient", factory)
    return seen


def _rest_json_response(data, status=200, headers=None):
    import httpx

    return httpx.Response(
        status, headers={"content-type": "application/json", **(headers or {})}, content=json.dumps(data).encode()
    )


async def _rest_ok(operation):
    if operation == "ready":
        return _rest_raw(b'{"status":"ready","retrieval_mode":"lexical_bm25"}')
    if operation == "recall":
        return _rest_json_response(REST_RECALL)
    return _rest_json_response(REST_GET if operation == "get" else REST_ACK)


async def _rest_expect(monkeypatch, handler, code, *args, **kwargs):
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, handler)
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest(*args, **kwargs)
    assert caught.value.code == code
    # No cause is ever attached; any implicit context is suppressed.
    assert caught.value.__cause__ is None and (caught.value.__suppress_context__ or caught.value.__context__ is None)
    return seen


@pytest.mark.parametrize("operation", ["ready", "remember", "recall", "get"])
async def test_ux_rest39_loopback_request_shape_and_success(monkeypatch, operation):
    seen = await _rest_mock(monkeypatch, lambda request: _rest_ok(operation))
    arguments = None if operation == "ready" else {"memory_id": "mem-rest", "q": "amber é"}
    data = await local_rest("http://127.0.0.1:8123", _REST_TOKEN, operation, arguments, timeout=4)
    assert seen["options"]["trust_env"] is False and seen["options"]["follow_redirects"] is False
    assert seen["options"]["timeout"] == 4
    assert len(seen["requests"]) == 1
    request = seen["requests"][0]
    assert str(request.url) == (
        "http://127.0.0.1:8123/readyz" if operation == "ready" else f"http://127.0.0.1:8123/v1/{operation}"
    )
    assert request.method == ("GET" if operation == "ready" else "POST")
    assert request.headers["authorization"] == "Bearer " + _REST_TOKEN
    assert request.headers["accept-encoding"] == "identity"
    assert request.headers["accept"] == "application/json"
    if operation == "ready":
        assert request.content == b"" and "content-type" not in request.headers
        assert data == {"status": "ready", "retrieval_mode": "lexical_bm25"}
    else:
        assert request.headers["content-type"] == "application/json"
        assert json.loads(request.content) == arguments
        assert data == {"remember": REST_ACK, "recall": REST_RECALL, "get": REST_GET}[operation]


@pytest.mark.parametrize("mode", ["lexical_bm25", "local_e5_v1"])
async def test_ux_rest39_ready_modes_and_archived_get(monkeypatch, mode):
    async def handler(request):
        if request.url.path == "/readyz":
            return _rest_raw(json.dumps({"status": "ready", "retrieval_mode": mode}).encode())
        return _rest_json_response(dict(REST_ACK, status="archived"))

    seen = await _rest_mock(monkeypatch, handler)
    assert await local_rest("http://127.0.0.1:1", _REST_TOKEN, "ready") == {"status": "ready", "retrieval_mode": mode}
    assert (await local_rest("http://127.0.0.1:65535", _REST_TOKEN, "get", {"memory_id": "mem-rest"}))[
        "status"
    ] == "archived"
    assert [str(r.url) for r in seen["requests"]] == ["http://127.0.0.1:1/readyz", "http://127.0.0.1:65535/v1/get"]


@pytest.mark.parametrize(
    "status,code", [(429, "RATE_LIMITED"), (401, "UNAUTHENTICATED"), (403, "FORBIDDEN"), (503, "TEMPORARY_UNAVAILABLE")]
)
async def test_ux_rest39_safe_status_codes_single_attempt(monkeypatch, status, code):
    import httpx

    async def handler(request):
        return httpx.Response(status, content=b"private-body-marker " + _REST_TOKEN.encode())

    seen = await _rest_mock(monkeypatch, handler)
    with pytest.raises(Exception) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "remember", {"a": 1})
    assert type(caught.value).__name__ == "StrataRemoteError" and caught.value.code == code
    assert "private-body-marker" not in str(caught.value) and _REST_TOKEN not in str(caught.value)
    assert len(seen["requests"]) == 1  # 429 never retries a write


async def test_ux_rest39_redirect_is_not_followed_and_no_credential_echo(monkeypatch):
    import httpx

    async def handler(request):
        return httpx.Response(307, headers={"location": "http://127.0.0.1:9/v1/remember"}, content=b"private-marker")

    seen = await _rest_mock(monkeypatch, handler)
    with pytest.raises(Exception) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "remember", {"a": 1})
    assert caught.value.code == "INVALID_RESPONSE" and "private-marker" not in str(caught.value)
    assert _REST_TOKEN not in str(caught.value)
    assert [str(r.url) for r in seen["requests"]] == ["http://127.0.0.1:8123/v1/remember"]


async def test_ux_rest39_timeout_and_transport_io_errors(monkeypatch):
    import asyncio

    import httpx

    async def slow(request):
        await asyncio.sleep(0.3)
        return await _rest_ok("get")

    seen = await _rest_mock(monkeypatch, slow)
    with pytest.raises(Exception) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "m"}, timeout=0.02)
    assert caught.value.code == "TRANSPORT_ERROR" and caught.value.__cause__ is None
    assert len(seen["requests"]) == 1

    async def broken(request):
        raise httpx.ConnectError("private-path-marker")

    seen = await _rest_mock(monkeypatch, broken)
    with pytest.raises(Exception) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "ready")
    assert caught.value.code == "TRANSPORT_ERROR" and "private-path-marker" not in str(caught.value)
    assert len(seen["requests"]) == 1


@pytest.mark.parametrize(
    "origin",
    [
        "https://127.0.0.1:8000",
        "http://localhost:8000",
        "http://[::1]:8000",
        "http://127.0.0.1:8000/mcp",
        "http://127.0.0.1:8000/",
        "http://127.0.0.1:8000?x=1",
        "http://127.0.0.1:8000#x",
        "http://user:pw@127.0.0.1:8000",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:080",
        "http://127.0.0.1:80000",
        "http://127.0.0.1:80 ",
        " http://127.0.0.1:80",
        "HTTP://127.0.0.1:80",
        "http://127.0.0.1:80/v1/remember",
        "http://127.000.0.1:80",
        "http://127.0.0.2:80",
        "",
        None,
        8000,
    ],
)
async def test_ux_rest39_unsafe_origin_rejected_before_any_socket(monkeypatch, origin):
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_ok("ready"))
    for operation in ("ready", "get"):
        with pytest.raises(ValueError) as caught:
            await local_rest(origin, _REST_TOKEN, operation, None if operation == "ready" else {"memory_id": "m"})
        assert isinstance(caught.value, StrataRemoteError) and caught.value.code == "INVALID_ARGUMENT"
    assert seen["requests"] == []


@pytest.mark.parametrize(
    "label,token,operation,arguments,timeout",
    [
        ("token_empty", "", "ready", None, 10),
        ("token_space", "ab cd", "ready", None, 10),
        ("token_nonascii", "abé", "ready", None, 10),
        ("token_long", "a" * 257, "ready", None, 10),
        ("token_none", None, "ready", None, 10),
        ("timeout_zero", _REST_TOKEN, "ready", None, 0),
        ("timeout_negative", _REST_TOKEN, "ready", None, -1),
        ("timeout_nan", _REST_TOKEN, "ready", None, float("nan")),
        ("timeout_inf", _REST_TOKEN, "ready", None, float("inf")),
        ("timeout_bool", _REST_TOKEN, "ready", None, True),
        ("timeout_str", _REST_TOKEN, "ready", None, "10"),
        ("operation_unknown", _REST_TOKEN, "forget", {}, 10),
        ("operation_path", _REST_TOKEN, "v1/remember", {}, 10),
        ("operation_case", _REST_TOKEN, "Remember", {}, 10),
        ("operation_none", _REST_TOKEN, None, {}, 10),
        ("operation_empty", _REST_TOKEN, "", {}, 10),
        ("ready_with_arguments", _REST_TOKEN, "ready", {}, 10),
        ("remember_without_arguments", _REST_TOKEN, "remember", None, 10),
        ("remember_list_arguments", _REST_TOKEN, "remember", [], 10),
        ("remember_str_arguments", _REST_TOKEN, "remember", "{}", 10),
        ("recall_unserializable", _REST_TOKEN, "recall", {"query": object()}, 10),
        ("recall_nonfinite", _REST_TOKEN, "recall", {"query": "x", "limit": float("nan")}, 10),
    ],
)
async def test_ux_rest39_bad_request_arguments_rejected_before_any_socket(
    monkeypatch, label, token, operation, arguments, timeout
):
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_ok("ready"))
    with pytest.raises(ValueError) as caught:
        await local_rest("http://127.0.0.1:8123", token, operation, arguments, timeout=timeout)
    assert isinstance(caught.value, StrataRemoteError) and caught.value.code == "INVALID_ARGUMENT"
    assert seen["requests"] == []


def _rest_raw(body, headers=None, status=200):
    import httpx

    base = {} if headers == "none" else {"content-type": "application/json", **(headers or {})}
    return httpx.Response(status, headers=base, content=body)


def _rest_gzip(data):
    import gzip

    return _rest_raw(gzip.compress(json.dumps(data).encode()), {"content-encoding": "gzip"})


@pytest.mark.parametrize(
    "label,response",
    [
        ("not_json", _rest_raw(b"<html>private-marker</html>")),
        ("empty", _rest_raw(b"")),
        ("trailing_garbage", _rest_raw(json.dumps(REST_ACK).encode() + b"{}")),
        ("bom", _rest_raw(b"\xef\xbb\xbf" + json.dumps(REST_ACK).encode())),
        ("invalid_utf8", _rest_raw(b'{"schema_version":"1.0","\xff":"x"}')),
        (
            "duplicate_key",
            _rest_raw(
                b'{"schema_version":"1.0","schema_version":"1.0","request_id":"r","status":"ok","memory_id":"m"}'
            ),
        ),
        ("nan", _rest_raw(b'{"schema_version":"1.0","request_id":"r","status":"ok","memory_id":NaN}')),
        ("infinity", _rest_raw(b'{"schema_version":"1.0","request_id":"r","status":"ok","memory_id":Infinity}')),
        ("overflow", _rest_raw(b'{"schema_version":"1.0","request_id":"r","status":"ok","memory_id":"m","x":1e999}')),
        ("top_level_list", _rest_raw(b"[1]")),
        ("top_level_text", _rest_raw(b'"ok"')),
        ("top_level_none", _rest_raw(b"null")),
        (
            "missing_schema_version",
            _rest_raw(json.dumps({k: v for k, v in REST_ACK.items() if k != "schema_version"}).encode()),
        ),
        ("schema_version_number", _rest_raw(json.dumps(dict(REST_ACK, schema_version=1.0)).encode())),
        ("schema_version_future", _rest_raw(json.dumps(dict(REST_ACK, schema_version="1.1")).encode())),
        (
            "missing_request_id",
            _rest_raw(json.dumps({k: v for k, v in REST_ACK.items() if k != "request_id"}).encode()),
        ),
        ("empty_request_id", _rest_raw(json.dumps(dict(REST_ACK, request_id="")).encode())),
        ("int_request_id", _rest_raw(json.dumps(dict(REST_ACK, request_id=7)).encode())),
        ("missing_status", _rest_raw(json.dumps({k: v for k, v in REST_ACK.items() if k != "status"}).encode())),
        ("status_bool", _rest_raw(json.dumps(dict(REST_ACK, status=True)).encode())),
        ("status_archived_for_remember", _rest_raw(json.dumps(dict(REST_ACK, status="archived")).encode())),
        ("status_pending", _rest_raw(json.dumps(dict(REST_ACK, status="pending")).encode())),
        ("extra_error_field", _rest_raw(json.dumps(dict(REST_ACK, error=None)).encode())),
        ("missing_memory_id", _rest_raw(json.dumps({k: v for k, v in REST_ACK.items() if k != "memory_id"}).encode())),
        ("empty_memory_id", _rest_raw(json.dumps(dict(REST_ACK, memory_id="")).encode())),
        ("int_memory_id", _rest_raw(json.dumps(dict(REST_ACK, memory_id=1)).encode())),
        ("bool_memory_id", _rest_raw(json.dumps(dict(REST_ACK, memory_id=True)).encode())),
        ("recall_memories_dict", _rest_raw(json.dumps(dict(REST_RECALL, memories={})).encode())),
        (
            "recall_missing_memories",
            _rest_raw(json.dumps({k: v for k, v in REST_RECALL.items() if k != "memories"}).encode()),
        ),
        ("status_archived_for_recall", _rest_raw(json.dumps(dict(REST_RECALL, status="archived")).encode())),
        (
            "unknown_error_code",
            _rest_raw(
                json.dumps(
                    {"schema_version": "1.0", "request_id": "r", "status": "error", "error": {"code": "private-marker"}}
                ).encode()
            ),
        ),
        (
            "error_without_dict",
            _rest_raw(
                json.dumps(
                    {"schema_version": "1.0", "request_id": "r", "status": "error", "error": "private-marker"}
                ).encode()
            ),
        ),
        (
            "error_int_code",
            _rest_raw(
                json.dumps(
                    {"schema_version": "1.0", "request_id": "r", "status": "error", "error": {"code": 7}}
                ).encode()
            ),
        ),
        (
            "error_missing",
            _rest_raw(json.dumps({"schema_version": "1.0", "request_id": "r", "status": "error"}).encode()),
        ),
        ("content_type_text", _rest_raw(json.dumps(REST_ACK).encode(), {"content-type": "text/plain"})),
        (
            "content_type_problem",
            _rest_raw(json.dumps(REST_ACK).encode(), {"content-type": "application/problem+json"}),
        ),
        ("content_type_missing", _rest_raw(json.dumps(REST_ACK).encode(), "none")),
        (
            "content_type_charset_utf16",
            _rest_raw(json.dumps(REST_ACK).encode(), {"content-type": "application/json; charset=utf-16"}),
        ),
        (
            "content_type_unknown_parameter",
            _rest_raw(json.dumps(REST_ACK).encode(), {"content-type": "application/json; q=1"}),
        ),
        ("content_encoding_gzip", _rest_gzip(REST_ACK)),
        (
            "content_length_oversized",
            _rest_raw(json.dumps(REST_ACK).encode(), {"content-length": str(1024 * 1024 + 1)}),
        ),
        ("content_length_invalid", _rest_raw(json.dumps(REST_ACK).encode(), {"content-length": "x"})),
        ("status_201", _rest_raw(json.dumps(REST_ACK).encode(), status=201)),
        ("status_204", _rest_raw(b"", status=204)),
        ("status_404", _rest_raw(b"{}", status=404)),
        ("status_405", _rest_raw(b"{}", status=405)),
        ("status_413", _rest_raw(b"{}", status=413)),
        ("status_415", _rest_raw(b"{}", status=415)),
        ("status_500", _rest_raw(b"private-marker", status=500)),
    ],
)
async def test_ux_rest39_malformed_reply_is_constant_invalid_response(monkeypatch, label, response):
    from strata_memory.client import StrataRemoteError

    async def handler(request):
        return response

    seen = await _rest_mock(monkeypatch, handler)
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest(
            "http://127.0.0.1:8123", _REST_TOKEN, "recall" if "recall" in label else "remember", {"query": "x"}
        )
    assert caught.value.code == "INVALID_RESPONSE"
    assert str(caught.value) == str(StrataRemoteError("INVALID_RESPONSE")) and caught.value.__cause__ is None
    assert "private-marker" not in str(caught.value) and len(seen["requests"]) == 1


@pytest.mark.parametrize(
    "label,body",
    [
        ("missing_mode", b'{"status":"ready"}'),
        ("extra_field", b'{"status":"ready","retrieval_mode":"lexical_bm25","request_id":"r"}'),
        ("unknown_mode", b'{"status":"ready","retrieval_mode":"remote_e5"}'),
        ("mode_none", b'{"status":"ready","retrieval_mode":null}'),
        ("not_ready", b'{"status":"alive","retrieval_mode":"lexical_bm25"}'),
        ("list", b'[{"status":"ready","retrieval_mode":"lexical_bm25"}]'),
    ],
)
async def test_ux_rest39_ready_reply_is_exact(monkeypatch, label, body):
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_raw(body))
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "ready")
    assert caught.value.code == "INVALID_RESPONSE" and len(seen["requests"]) == 1


async def test_ux_rest39_charset_utf8_and_remember_error_reply_raise_known_code(monkeypatch):
    from strata_memory.client import StrataRemoteError

    async def handler(request):
        if request.url.path == "/readyz":
            return _rest_raw(
                b'{"status":"ready","retrieval_mode":"local_e5_v1"}',
                {"content-type": "application/json; charset=utf-8"},
            )
        return _rest_json_response(
            {
                "schema_version": "1.0",
                "request_id": "r",
                "status": "error",
                "error": {"code": "IDEMPOTENCY_CONFLICT", "message": "x", "retry_safe": False},
            }
        )

    seen = await _rest_mock(monkeypatch, handler)
    assert await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "ready") == {
        "status": "ready",
        "retrieval_mode": "local_e5_v1",
    }
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "remember", {"fact_claim": "x"})
    assert caught.value.code == "IDEMPOTENCY_CONFLICT" and len(seen["requests"]) == 2


async def test_ux_rest39_oversized_streamed_body_is_rejected(monkeypatch):
    import httpx

    chunks = []

    async def stream():
        for _ in range(20):
            yield b"x" * 65536
            chunks.append(1)

    async def handler(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, content=stream())

    await _rest_expect(
        monkeypatch, handler, "INVALID_RESPONSE", "http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "m"}
    )
    assert 16 <= len(chunks) < 20  # reading stops once the 1 MiB bound is exceeded


# Owner corrections (SOLO): exact origin via fullmatch, and no built-in error may leak
# from a huge integer timeout, a deeply nested request, or a malformed Content-Length.
@pytest.mark.parametrize(
    "origin",
    ["http://127.0.0.1:8765\n", "http://127.0.0.1:8765\r\n", "http://127.0.0.1:8765\r", "http://127.0.0.1:8765 "],
)
async def test_ux_rest39_owner_origin_with_trailing_newline_is_rejected(monkeypatch, origin):
    """re.match("$") accepted a final LF; the origin must now match exactly (fullmatch)."""
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_ok("ready"))
    for operation in ("ready", "remember"):
        with pytest.raises(ValueError) as caught:
            await local_rest(origin, _REST_TOKEN, operation, None if operation == "ready" else {"fact_claim": "x"})
        assert isinstance(caught.value, StrataRemoteError) and caught.value.code == "INVALID_ARGUMENT"
        assert caught.value.__cause__ is None
    assert seen["options"] is None and seen["requests"] == []  # rejected before any client construction


async def test_ux_rest39_owner_exact_origin_without_newline_still_works(monkeypatch):
    import strata_memory.client as client_module

    # Positive control: the same origin without the newline is accepted and used verbatim.
    assert client_module._REST_ORIGIN.fullmatch("http://127.0.0.1:8765") is not None
    assert client_module._REST_ORIGIN.match("http://127.0.0.1:8765\n") is not None  # the old match() hole
    seen = await _rest_mock(monkeypatch, lambda request: _rest_ok("ready"))
    assert await local_rest("http://127.0.0.1:8765", _REST_TOKEN, "ready") == {
        "status": "ready",
        "retrieval_mode": "lexical_bm25",
    }
    assert [str(r.url) for r in seen["requests"]] == ["http://127.0.0.1:8765/readyz"]


@pytest.mark.parametrize(
    "label,timeout", [("huge_int", 10**400), ("huge_int_float_rounding", 2**1024), ("huge_neg_int", -(10**400))]
)
async def test_ux_rest39_owner_huge_integer_timeout_is_invalid_argument(monkeypatch, label, timeout):
    """math.isfinite raised OverflowError for ints beyond float range instead of the contract error."""
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_ok("ready"))
    with pytest.raises(ValueError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "ready", None, timeout=timeout)
    assert isinstance(caught.value, StrataRemoteError) and caught.value.code == "INVALID_ARGUMENT"
    assert caught.value.__cause__ is None and type(caught.value) is not OverflowError
    assert seen["options"] is None and seen["requests"] == []


async def test_ux_rest39_owner_deeply_nested_request_is_invalid_argument(monkeypatch):
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_ok("ready"))
    nested = {"fact_claim": "x"}
    for _ in range(5000):
        nested = {"nested": nested}
    for arguments in (nested, {"a": [nested]}, {"a": {1: nested}}):
        with pytest.raises(ValueError) as caught:
            await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "remember", arguments)
        assert isinstance(caught.value, StrataRemoteError) and caught.value.code == "INVALID_ARGUMENT"
        assert caught.value.__cause__ is None and type(caught.value) is not RecursionError
    assert seen["options"] is None and seen["requests"] == []


@pytest.mark.parametrize(
    "label,length",
    [
        ("superscript_digit", "²"),  # str.isdigit() is True but int() raises ValueError
        ("arabic_indic_digit", "٣"),
        ("fullwidth_digit", "１"),
        ("overflow_digits", "9" * 5000),  # int() raises ValueError beyond the 4300 digit limit
        ("leading_zero_padded", "0001048576"),
        ("negative", "-1"),
        ("plus", "+5"),
        ("exponent", "1e6"),
        ("float", "12.0"),
        ("space", " 12"),
        ("empty", ""),
        ("just_above_bound", str(1024 * 1024 + 1)),
        ("far_above_bound", "99999999999999999999"),
    ],
)
async def test_ux_rest39_owner_malformed_or_oversized_content_length_is_constant_invalid_response(
    monkeypatch, label, length
):
    import httpx

    from strata_memory.client import StrataRemoteError

    def reply(value):
        # Raw header bytes, as a socket would deliver them; httpx.Response(headers={str}) cannot
        # even represent the non-ASCII digit cases, so they are injected at the transport level.
        return httpx.Response(
            200,
            headers=[(b"content-type", b"application/json"), (b"content-length", value.encode("utf-8"))],
            content=json.dumps(REST_ACK).encode(),
        )

    async def handler(request):
        return reply(length)

    seen = await _rest_mock(monkeypatch, handler)
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "remember", {"fact_claim": "x"})
    assert type(caught.value) is StrataRemoteError and caught.value.code == "INVALID_RESPONSE"
    assert str(caught.value) == str(StrataRemoteError("INVALID_RESPONSE")) and caught.value.__cause__ is None
    assert len(seen["requests"]) == 1
    # Positive control: a valid Content-Length for the same body still succeeds.
    seen_ok = await _rest_mock(monkeypatch, lambda request: reply(str(len(json.dumps(REST_ACK).encode()))))
    assert (await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "remember", {"fact_claim": "x"})) == REST_ACK
    assert len(seen_ok["requests"]) == 1


# JOIN-39: the opt-in REST client (UX-REST-39) against the opt-in REST server (REST-SERVICE-39).
# Real RemoteApp with its lifespan and the real registry/ledger; the only patch is the
# httpx.AsyncClient factory, which injects an ASGI transport (client 127.0.0.1:41111) and
# preserves every option the client chose. No socket is opened anywhere.


async def test_join39_local(env, monkeypatch):
    import httpx

    import strata_memory.client as client_module
    from strata_memory.client import StrataRemoteError
    from strata_memory.remote.server import RemoteSettings, create_app

    registry, tokens = env[1], env[2]  # existing authenticated identity and ledger; never reconstructed
    # Old control: on a tree without the opt-in setting the app is still built, and the
    # decisive write assertion below then fails instead of an unknown-keyword error.
    settings = (
        RemoteSettings(local_rest=True) if "local_rest" in RemoteSettings.__dataclass_fields__ else RemoteSettings()
    )
    assert "127.0.0.1:8765" in settings.allowed_hosts  # the default Host allow-list admits the origin
    app = create_app(registry, settings)
    origin = "http://127.0.0.1:8765"
    real_client = httpx.AsyncClient
    seen = {"options": [], "responses": []}

    class RecordingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            # The ASGI body is a stream; consume it once here so the recorded reply can be
            # inspected afterwards (the client reuses the cached content, nothing is altered).
            await response.aread()
            seen["responses"].append((request, response))
            return response

    def factory(*args, **kwargs):
        # Only the transport is injected; trust_env=False, follow_redirects=False, headers and
        # timeout arrive exactly as the client set them (asserted below).
        assert not args and "transport" not in kwargs
        seen["options"].append(kwargs)
        return real_client(*args, transport=RecordingTransport(app=app, client=("127.0.0.1", 41111)), **kwargs)

    monkeypatch.setattr(client_module.httpx, "AsyncClient", factory)

    async def call(token, operation, arguments=None):
        try:
            return await local_rest(origin, token, operation, arguments, timeout=5)
        except StrataRemoteError as error:
            # Constant error dict: the code only, no message body, token or private field.
            assert str(error) == str(StrataRemoteError(error.code)) and error.__cause__ is None
            return {"status": "error", "code": error.code}

    async with app.lifespan():
        assert await call(tokens["a"], "ready") == {"status": "ready", "retrieval_mode": "lexical_bm25"}

        body = payload("join39")
        first = await call(tokens["a"], "remember", body)
        assert first.get("status") == "ok"  # the decisive write: REST reached the facade and the ledger
        memory_id = first["memory_id"]
        assert first["schema_version"] == "1.0" and set(first) == ACK_KEYS
        assert all(
            type(first[key]) is str and first[key] for key in ("request_id", "memory_id", "memory_type", "layer")
        )
        assert all(type(first[key]) is bool for key in ("indexed", "deduplicated", "superseded"))

        # Same request again: the ledger yields the same memory under a fresh request id.
        retry = await call(tokens["a"], "remember", body)
        assert retry.get("status") == "ok" and retry["memory_id"] == memory_id
        assert retry["request_id"] != first["request_id"] and set(retry) == ACK_KEYS

        recalled = await call(tokens["a"], "recall", {"query": "amber"})
        assert recalled.get("status") == "ok" and [m["memory_id"] for m in recalled["memories"]] == [memory_id]
        assert recalled["retrieval_mode"] == "lexical_bm25" and "query" not in recalled
        got = await call(tokens["a"], "get", {"memory_id": memory_id})
        assert got.get("status") == "active" and got["memory_id"] == memory_id
        assert "amber" in got["fact_claim"] and got["source_verification"] == "not_checked"

        # Distinct tenant/project: the other binding sees nothing of project a.
        assert await call(tokens["b"], "get", {"memory_id": memory_id}) == {
            "status": "error",
            "code": "NOT_FOUND_OR_FORBIDDEN",
        }
        isolated = await call(tokens["b"], "recall", {"query": "amber"})
        assert isolated.get("status") == "ok" and isolated["memories"] == []

        # Revoke, then every operation fails with one constant safe error; the raw HTTP
        # replies carry only the fixed code and request id, never the token or memory.
        registry.revoke(tokens["a"])
        for operation, arguments in (
            ("get", {"memory_id": memory_id}),
            ("recall", {"query": "amber"}),
            ("remember", body),
            ("ready", None),
        ):
            assert await call(tokens["a"], operation, arguments) == {"status": "error", "code": "UNAUTHENTICATED"}
        # The other project is unaffected by the revocation.
        assert (await call(tokens["b"], "recall", {"query": "amber"})).get("status") == "ok"

    # Every exchange used one client with the SDK's own options and exactly one request;
    # only the four revoked calls of binding a were refused (401), everything else is 200.
    calls = [
        ("a", "ready", 200),
        ("a", "remember", 200),
        ("a", "remember", 200),
        ("a", "recall", 200),
        ("a", "get", 200),
        ("b", "get", 200),  # constant facade error inside a 200 projection
        ("b", "recall", 200),
        ("a", "get", 401),
        ("a", "recall", 401),
        ("a", "remember", 401),
        ("a", "ready", 401),
        ("b", "recall", 200),
    ]
    assert len(seen["responses"]) == len(seen["options"]) == len(calls)
    for (binding, operation, status), options, (request, response) in zip(calls, seen["options"], seen["responses"]):
        assert options["trust_env"] is False and options["follow_redirects"] is False and options["timeout"] == 5
        assert str(request.url) == origin + ("/readyz" if operation == "ready" else "/v1/" + operation)
        assert request.method == ("GET" if operation == "ready" else "POST")
        assert request.headers["authorization"] == "Bearer " + tokens[binding]
        assert request.headers["accept-encoding"] == "identity"
        assert response.status_code == status
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"].startswith("application/json")
        # No reply ever echoes a credential; the revoked replies carry only code and request id.
        assert tokens["a"] not in response.text and tokens["b"] not in response.text
        if status == 401:
            body = response.json()
            assert set(body) == {"error", "request_id"} and body["error"] == "UNAUTHENTICATED"
            assert memory_id not in response.text and "amber" not in response.text


# UX-GET-41 (SOLO): a get never presents memory B as memory A. The exact requested plain id is
# bound to the success reply independently at each client boundary (StrataClient.get and the
# opt-in local_rest get). Replies are injected; nothing here touches a socket or new facade code.


async def test_ux_get41_client_get_returns_only_the_exact_requested_memory(monkeypatch):
    from strata_memory.client import StrataClient

    body = {
        "memory_id": "mem-41",
        "memory_type": "decision_record",
        "reason": "Operator note.",
        "source": None,
        "context_tags": ["gateway"],
        "created_at": "2026-12-30T00:00:00Z",
        "updated_at": "2026-12-30T00:00:00Z",
        "supersedes_id": None,
        "superseded_by": None,
        "fact_claim": "The gateway uses amber on port 8041.",
        "truncated": False,
        "source_verification": "not_checked",
        "source_trust": "unknown",
        "source_revision": None,
    }

    class Reply:
        def __init__(self, data, error=False):
            self.structuredContent, self.isError = data, error

    replies = [
        Reply({"schema_version": "1.0", "request_id": "rid-41-a", **body, "status": "active"}),
        Reply({"schema_version": "1.0", "request_id": "rid-41-b", **body, "status": "archived"}),
    ]
    sent = []

    async def request(method, name, args):
        sent.append((method, name, dict(args)))
        return replies.pop(0)

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    monkeypatch.setattr(client, "_request", request)
    # One valid active and one valid archived read of the same exact id both pass through untouched.
    for status, request_id in (("active", "rid-41-a"), ("archived", "rid-41-b")):
        data = await client.get("mem-41")
        assert data["memory_id"] == "mem-41" and data["status"] == status and data["request_id"] == request_id
        assert data["fact_claim"] == body["fact_claim"] and set(data) == {
            "schema_version",
            "request_id",
            "status",
            *body,
        }
    assert sent == [("call_tool", "strata_get", {"memory_id": "mem-41"})] * 2


async def test_ux_get41_client_get_preserves_server_errors_and_bounded_retry(monkeypatch):
    from strata_memory.client import StrataClient, StrataRemoteError

    class Reply:
        def __init__(self, data, error=False):
            self.structuredContent, self.isError = data, error

    def failure(code):
        return Reply(
            {
                "schema_version": "1.0",
                "request_id": "rid-e",
                "status": "error",
                "error": {"code": code, "message": "private-body-marker", "retry_safe": True},
            },
            error=True,
        )

    replies = [failure("STORE_BUSY"), failure("TEMPORARY_UNAVAILABLE")]
    replies.append(Reply({"schema_version": "1.0", "request_id": "rid-41", "memory_id": "mem-41", "status": "active"}))
    replies.append(failure("NOT_FOUND_OR_FORBIDDEN"))
    sent = []

    async def request(method, name, args):
        sent.append((method, name, dict(args)))
        return replies.pop(0)

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    monkeypatch.setattr(client, "_request", request)
    # Retryable server errors keep their meaning and the bounded retry, then the matching reply passes.
    assert await client.get("mem-41") == {
        "schema_version": "1.0",
        "request_id": "rid-41",
        "memory_id": "mem-41",
        "status": "active",
    }
    assert len(sent) == 3 and all(call == ("call_tool", "strata_get", {"memory_id": "mem-41"}) for call in sent)
    # A safe server error for the requested id is still raised with its own code, never INVALID_RESPONSE.
    with pytest.raises(StrataRemoteError) as caught:
        await client.get("mem-41")
    assert caught.value.code == "NOT_FOUND_OR_FORBIDDEN" and "private-body-marker" not in str(caught.value)
    assert len(sent) == 4


@pytest.mark.parametrize(
    "label,changes",
    [
        ("other_id", {"memory_id": "mem-other"}),
        ("stale_id", {"memory_id": "mem-40"}),
        ("case_variant", {"memory_id": "MEM-41"}),
        ("leading_space", {"memory_id": " mem-41"}),
        ("trailing_space", {"memory_id": "mem-41 "}),
        ("unicode_lookalike", {"memory_id": "mеm-41"}),  # Cyrillic е: equal to the eye, not to ==
        ("extended_id", {"memory_id": "mem-41-extra"}),
        ("missing_id", {"memory_id": ...}),
        ("empty_id", {"memory_id": ""}),
        ("int_id", {"memory_id": 41}),
        ("bool_id", {"memory_id": True}),
        ("none_id", {"memory_id": None}),
        ("status_ok", {"status": "ok"}),
        ("status_pending", {"status": "pending"}),
        ("status_error_word", {"status": "error"}),
        ("status_missing", {"status": ...}),
        ("status_none", {"status": None}),
        ("status_bool", {"status": True}),
        ("request_id_missing", {"request_id": ...}),
        ("request_id_empty", {"request_id": ""}),
        ("request_id_int", {"request_id": 7}),
        ("error_field", {"error": None}),
    ],
)
async def test_ux_get41_client_get_rejects_mismatched_or_malformed_success(monkeypatch, label, changes):
    from strata_memory.client import StrataClient, StrataRemoteError

    class Reply:
        def __init__(self, data):
            self.structuredContent, self.isError = data, False

    data = {
        "schema_version": "1.0",
        "request_id": "rid-41",
        "memory_id": "mem-41",
        "memory_type": "decision_record",
        "status": "active",
        "fact_claim": "private-body-marker",
    }
    for field, value in changes.items():
        if value is ...:
            del data[field]
        else:
            data[field] = value
    sent = []

    async def request(method, name, args):
        sent.append((method, name, dict(args)))
        return Reply(data)

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(StrataRemoteError) as caught:
        await client.get("mem-41")
    assert type(caught.value) is StrataRemoteError and caught.value.code == "INVALID_RESPONSE"
    assert str(caught.value) == str(StrataRemoteError("INVALID_RESPONSE")) and caught.value.__cause__ is None
    assert "mem-41" not in str(caught.value) and "private-body-marker" not in str(caught.value)
    assert sent == [("call_tool", "strata_get", {"memory_id": "mem-41"})]  # no retry on an invalid reply


async def test_ux_get41_client_get_requested_id_must_be_plain(monkeypatch):
    from strata_memory.client import StrataClient, StrataRemoteError

    class StrSubclass(str):
        pass

    class Reply:
        def __init__(self, data):
            self.structuredContent, self.isError = data, False

    sent = []

    async def request(method, name, args):
        sent.append((method, name, dict(args)))
        # A "success" that compares equal to whatever was asked for, by identity or by value.
        return Reply({"schema_version": "1.0", "request_id": "rid-41", "memory_id": "mem-41", "status": "active"})

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    monkeypatch.setattr(client, "_request", request)
    requested_values = [StrSubclass("mem-41"), None, "", 41, True, ["mem-41"]]
    for requested in requested_values:
        with pytest.raises(StrataRemoteError) as caught:
            await client.get(requested)
        assert caught.value.code == "INVALID_RESPONSE" and "mem-41" not in str(caught.value)
    # One request per call, each carrying the caller's own argument unchanged.
    assert [call[2]["memory_id"] for call in sent] == requested_values
    assert [type(call[2]["memory_id"]) for call in sent] == [StrSubclass, type(None), str, int, bool, list]


async def test_ux_get41_client_get_ignores_service_mutation_of_the_request(monkeypatch):
    from strata_memory.client import StrataClient, StrataRemoteError

    class Reply:
        def __init__(self, data):
            self.structuredContent, self.isError = data, False

    sent = []

    async def rewritten(method, name, args):
        sent.append(dict(args))
        args["memory_id"] = "mem-other"  # the transport rewrites the caller's dict before the service sees it
        return Reply({"schema_version": "1.0", "request_id": "rid-41", "memory_id": "mem-other", "status": "active"})

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    monkeypatch.setattr(client, "_request", rewritten)
    with pytest.raises(StrataRemoteError) as caught:
        await client.get("mem-41")
    assert caught.value.code == "INVALID_RESPONSE" and "mem-other" not in str(caught.value)
    assert sent == [{"memory_id": "mem-41"}]

    async def rewritten_but_replied_original(method, name, args):
        sent.append(dict(args))
        args["memory_id"] = "mem-other"
        return Reply({"schema_version": "1.0", "request_id": "rid-41", "memory_id": "mem-41", "status": "archived"})

    monkeypatch.setattr(client, "_request", rewritten_but_replied_original)
    # The comparison target is the id captured before the await, not the mutated request.
    data = await client.get("mem-41")
    assert data["memory_id"] == "mem-41" and data["status"] == "archived"
    assert sent[-1] == {"memory_id": "mem-41"}


async def test_ux_get41_rest_get_returns_only_the_exact_requested_memory(monkeypatch):
    async def handler(request):
        arguments = json.loads(request.content)
        status = "archived" if arguments["memory_id"] == "mem-old" else "active"
        return _rest_json_response(dict(REST_GET, memory_id=arguments["memory_id"], status=status))

    seen = await _rest_mock(monkeypatch, handler)
    for memory_id, status in (("mem-rest", "active"), ("mem-old", "archived")):
        arguments = {"memory_id": memory_id}
        data = await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", arguments)
        assert data == dict(REST_GET, memory_id=memory_id, status=status)
        assert arguments == {"memory_id": memory_id}  # the caller's dict is never changed
    assert [json.loads(r.content) for r in seen["requests"]] == [{"memory_id": "mem-rest"}, {"memory_id": "mem-old"}]

    async def errors(request):
        if request.headers["authorization"].endswith("forbidden"):
            return _rest_json_response(
                {
                    "schema_version": "1.0",
                    "request_id": "r",
                    "status": "error",
                    "error": {"code": "NOT_FOUND_OR_FORBIDDEN"},
                }
            )
        return _rest_json_response(dict(REST_GET, memory_id="mem-other"), status=403)

    seen = await _rest_mock(monkeypatch, errors)
    from strata_memory.client import StrataRemoteError

    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN + "forbidden", "get", {"memory_id": "mem-other"})
    assert caught.value.code == "NOT_FOUND_OR_FORBIDDEN"
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "mem-other"})
    assert caught.value.code == "FORBIDDEN"
    assert len(seen["requests"]) == 2


@pytest.mark.parametrize(
    "label,reply",
    [
        ("other_id", dict(REST_GET, memory_id="mem-other")),
        ("stale_id", dict(REST_GET, memory_id="mem-old")),
        ("case_variant", dict(REST_GET, memory_id="MEM-REST")),
        ("leading_space", dict(REST_GET, memory_id=" mem-rest")),
        ("trailing_space", dict(REST_GET, memory_id="mem-rest ")),
        ("unicode_lookalike", dict(REST_GET, memory_id="mеm-rest")),  # Cyrillic е
        ("extended_id", dict(REST_GET, memory_id="mem-rest-2")),
        ("missing_id", {k: v for k, v in REST_GET.items() if k != "memory_id"}),
        ("status_ok", dict(REST_GET, status="ok")),
        ("status_pending", dict(REST_GET, status="pending")),
        ("status_missing", {k: v for k, v in REST_GET.items() if k != "status"}),
        ("request_id_missing", {k: v for k, v in REST_GET.items() if k != "request_id"}),
        ("request_id_empty", dict(REST_GET, request_id="")),
        ("error_field", dict(REST_GET, error=None)),
    ],
)
async def test_ux_get41_rest_get_rejects_mismatched_or_malformed_success(monkeypatch, label, reply):
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_json_response(dict(reply, fact_claim="private-marker")))
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "mem-rest"})
    assert type(caught.value) is StrataRemoteError and caught.value.code == "INVALID_RESPONSE"
    assert str(caught.value) == str(StrataRemoteError("INVALID_RESPONSE")) and caught.value.__cause__ is None
    assert "mem-rest" not in str(caught.value) and "private-marker" not in str(caught.value)
    assert len(seen["requests"]) == 1  # never a second request for an invalid reply


async def test_ux_get41_rest_get_requested_id_must_be_plain_and_bound_before_mutation(monkeypatch):
    from strata_memory.client import StrataRemoteError

    class StrSubclass(str):
        pass

    seen = await _rest_mock(
        monkeypatch, lambda request: _rest_json_response(dict(REST_GET, fact_claim="private-marker"))
    )
    for requested in (StrSubclass("mem-rest"), None, "", 7, True, ["mem-rest"]):
        with pytest.raises(StrataRemoteError) as caught:
            await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": requested})
        assert caught.value.code == "INVALID_RESPONSE" and "private-marker" not in str(caught.value)
    assert len(seen["requests"]) == 6

    # The server (or anything on the way) rewrites the caller's dict during the exchange and
    # answers with the rewritten id; the reply is still compared with the id captured before the await.
    arguments = {"memory_id": "mem-rest"}
    replies = []

    async def mutating(request):
        replies.append(json.loads(request.content))
        arguments["memory_id"] = "mem-other"
        return _rest_json_response(dict(REST_GET, memory_id="mem-other"))

    seen = await _rest_mock(monkeypatch, mutating)
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", arguments)
    assert caught.value.code == "INVALID_RESPONSE" and "mem-other" not in str(caught.value)
    assert replies == [{"memory_id": "mem-rest"}] and arguments == {"memory_id": "mem-other"}
    assert len(seen["requests"]) == 1


async def test_join41_binding(env, monkeypatch):
    from strata_memory.client import StrataClient, StrataRemoteError
    from strata_memory.remote.facade import ERRORS, MemoryFacade

    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    first_claim = "The API gateway uses amber deployment configuration on port 8041."
    second_claim = "The batch worker uses green deployment configuration on port 8042."
    acks = [
        await facade.call(tokens["a"], "strata_remember", payload("join41-first", fact_claim=first_claim)),
        await facade.call(tokens["a"], "strata_remember", payload("join41-second", fact_claim=second_claim)),
    ]
    assert all(not ack.isError for ack in acks)
    first_id, second_id = (ack.structuredContent["memory_id"] for ack in acks)
    assert first_id != second_id

    # Real chain: StrataClient.get -> _request -> MemoryFacade.call -> service.get.
    real_get = service.get
    captured = []
    client = StrataClient("http://127.0.0.1:8000/mcp", tokens["a"])

    async def request(method, name, args):
        response = await facade.call(tokens["a"], name, dict(args))
        captured.append(response)
        return response

    monkeypatch.setattr(client, "_request", request)
    data = await client.get(first_id)
    assert data["memory_id"] == first_id and data["status"] == "active" and data["fact_claim"] == first_claim
    assert captured[-1].isError is False

    # The service now answers a get for memory A with the real, well-formed memory B.
    second_detail = real_get(tokens["a"], {"memory_id": second_id})
    assert second_detail["memory_id"] == second_id and second_detail["status"] == "active"
    swapped = []

    def serve_second(token, arguments, **delivery):
        swapped.append(dict(arguments))
        return dict(second_detail)

    monkeypatch.setattr(service, "get", serve_second)
    code = None
    try:
        await client.get(first_id)
    except StrataRemoteError as error:
        code = error.code
        assert error.__cause__ is None and second_id not in str(error) and second_claim not in str(error)
    # Decisive: the facade itself must refuse to present B as A (an old facade returns isError False).
    assert captured[-1].isError is True
    assert captured[-1].structuredContent["error"] == {
        "code": "TEMPORARY_UNAVAILABLE",
        "message": ERRORS["TEMPORARY_UNAVAILABLE"],
        "retry_safe": True,
    }
    assert json.loads(captured[-1].content[0].text) == captured[-1].structuredContent
    assert set(captured[-1].structuredContent) == {"schema_version", "request_id", "status", "error"}
    for secret in (second_id, second_claim, first_id, "fact_claim"):
        assert secret not in str(captured[-1])
    assert code == "TEMPORARY_UNAVAILABLE"
    assert len(captured) == 2 and swapped == [{"memory_id": first_id}]  # one request, no retry


# UX-LEGACY-55 (SOLO): both get routes (StrataClient.get and the opt-in local_rest get) share one
# checker for the annotation metadata of a success reply, applied after the identity check. An
# older server omits every field; a present value is accepted only as the data contract states,
# otherwise the reply is a constant INVALID_RESPONSE without content or retry. Replies are
# injected; nothing here touches a socket or new facade code.

_LEGACY55_HEX40 = "0123456789abcdef" * 2 + "01234567"
_LEGACY55_HEX64 = "0123456789abcdef" * 4
assert len(_LEGACY55_HEX40) == 40 and len(_LEGACY55_HEX64) == 64
_LEGACY55_BODY = {
    "memory_id": "mem-55",
    "memory_type": "decision_record",
    "context_tags": ["gateway"],
    "created_at": "2026-12-30T00:00:00Z",
    "updated_at": "2026-12-30T00:00:00Z",
    "supersedes_id": None,
    "superseded_by": None,
    "fact_claim": "The gateway uses amber on port 8055.",
    "truncated": False,
}


def _legacy55_data(metadata):
    return {"schema_version": "1.0", "request_id": "rid-55", **_LEGACY55_BODY, "status": "active", **metadata}


def _legacy55_claimed(kind="issue_comment", ref="private-marker-ref", revision=None):
    return {
        "reason": None,
        "source": {"kind": kind, "ref": ref},
        "source_trust": "caller_asserted",
        "source_verification": "not_checked",
        "source_revision": revision,
    }


LEGACY55_VALID = [
    ("older_server_all_absent", {}),
    (
        "explicit_nulls",
        {
            "reason": None,
            "source": None,
            "source_trust": "unknown",
            "source_verification": "not_checked",
            "source_revision": None,
        },
    ),
    ("only_reason_null", {"reason": None}),
    ("only_source_null", {"source": None}),
    ("reason_text_whitespace_kept", {"reason": "  Operator note.\nsecond line  ", "source_trust": "unknown"}),
    ("reason_max_length", {"reason": "r" * 4000, "source_trust": "unknown"}),
    *[
        (f"source_kind_{kind}", _legacy55_claimed(kind))
        for kind in ("document", "issue_comment", "manual", "conversation", "other")
    ],
    ("source_ref_whitespace_kept", _legacy55_claimed(ref=" private-marker-ref ")),
    ("source_ref_max_length", _legacy55_claimed(ref="x" * 512)),
    ("reason_and_source", {**_legacy55_claimed(), "reason": "Operator note."}),
    ("revision_40", _legacy55_claimed(revision=_LEGACY55_HEX40)),
    ("revision_64", _legacy55_claimed(revision=_LEGACY55_HEX64)),
    (
        "revision_with_reason",
        {**_legacy55_claimed(kind="document", revision=_LEGACY55_HEX40), "reason": "Why: private-marker-reason"},
    ),
]

LEGACY55_CLAIMED_EXTRAS = ("caller_asserted", "unknown")
LEGACY55_INVALID = [
    ("reason_blank", {"reason": ""}),
    ("reason_whitespace", {"reason": " \t\n"}),
    ("reason_ideographic_space", {"reason": "　"}),
    ("reason_too_long", {"reason": "r" * 4001}),
    ("reason_int", {"reason": 7}),
    ("reason_bool", {"reason": True}),
    ("reason_float", {"reason": 1.5}),
    ("reason_list", {"reason": ["private-marker"]}),
    ("reason_dict", {"reason": {"text": "private-marker"}}),
    ("reason_lone_surrogate", {"reason": "bad \ud800 private-marker"}),
    ("source_text", {"source": "private-marker"}),
    ("source_true", {"source": True}),
    ("source_int", {"source": 0}),
    ("source_list", {"source": []}),
    ("source_empty_object", {"source": {}}),
    ("source_missing_ref", {"source": {"kind": "document"}}),
    ("source_missing_kind", {"source": {"ref": "private-marker"}}),
    ("source_unknown_field", {"source": {"kind": "document", "ref": "private-marker", "url": "private-marker"}}),
    ("source_kind_unknown", {"source": {"kind": "commit", "ref": "private-marker"}}),
    ("source_kind_case", {"source": {"kind": "Document", "ref": "private-marker"}}),
    ("source_kind_padded", {"source": {"kind": " document", "ref": "private-marker"}}),
    ("source_kind_empty", {"source": {"kind": "", "ref": "private-marker"}}),
    ("source_kind_int", {"source": {"kind": 1, "ref": "private-marker"}}),
    ("source_kind_none", {"source": {"kind": None, "ref": "private-marker"}}),
    ("source_kind_list", {"source": {"kind": ["document"], "ref": "private-marker"}}),
    ("source_ref_blank", {"source": {"kind": "document", "ref": " \n"}}),
    ("source_ref_int", {"source": {"kind": "document", "ref": 7}}),
    ("source_ref_none", {"source": {"kind": "document", "ref": None}}),
    ("source_ref_list", {"source": {"kind": "document", "ref": ["private-marker"]}}),
    ("source_ref_too_long", {"source": {"kind": "document", "ref": "x" * 513}}),
    ("source_ref_lone_surrogate", {"source": {"kind": "document", "ref": "bad \ud800"}}),
    ("trust_verified", {"source_trust": "verified"}),
    ("trust_case", {"source_trust": "Caller_Asserted"}),
    ("trust_padded", {"source_trust": "caller_asserted "}),
    ("trust_none", {"source_trust": None}),
    ("trust_true", {"source_trust": True}),
    ("trust_list", {"source_trust": ["caller_asserted"]}),
    ("verification_checked", {"source_verification": "checked"}),
    ("verification_case", {"source_verification": "Not_Checked"}),
    ("verification_none", {"source_verification": None}),
    ("verification_true", {"source_verification": True}),
    ("verification_list", {"source_verification": ["not_checked"]}),
    ("revision_short", {**_legacy55_claimed(), "source_revision": "3f79bb7"}),
    ("revision_39", {**_legacy55_claimed(), "source_revision": "a" * 39}),
    ("revision_41", {**_legacy55_claimed(), "source_revision": "a" * 41}),
    ("revision_63", {**_legacy55_claimed(), "source_revision": "a" * 63}),
    ("revision_65", {**_legacy55_claimed(), "source_revision": "a" * 65}),
    ("revision_uppercase", {**_legacy55_claimed(), "source_revision": "A" * 40}),
    ("revision_nonhex", {**_legacy55_claimed(), "source_revision": "g" * 40}),
    ("revision_trailing_space", {**_legacy55_claimed(), "source_revision": _LEGACY55_HEX40 + " "}),
    ("revision_leading_newline", {**_legacy55_claimed(), "source_revision": "\n" + _LEGACY55_HEX40}),
    ("revision_int", {**_legacy55_claimed(), "source_revision": 7}),
    ("revision_true", {**_legacy55_claimed(), "source_revision": True}),
    ("revision_list", {**_legacy55_claimed(), "source_revision": [_LEGACY55_HEX40]}),
    ("revision_without_trust", {"source_verification": "not_checked", "source_revision": _LEGACY55_HEX40}),
    (
        "revision_trust_unknown",
        {"source_trust": "unknown", "source_verification": "not_checked", "source_revision": _LEGACY55_HEX40},
    ),
    ("revision_without_verification", {"source_trust": "caller_asserted", "source_revision": _LEGACY55_HEX40}),
]
# Non-finite numbers cannot travel through the strict REST JSON parser; they are injected directly.
LEGACY55_CLIENT_ONLY_INVALID = [
    ("reason_nan", {"reason": float("nan")}),
    ("revision_infinite", {**_legacy55_claimed(), "source_revision": float("inf")}),
]


def _legacy55_client(monkeypatch, data):
    from strata_memory.client import StrataClient

    class Reply:
        def __init__(self, body, error=False):
            self.structuredContent, self.isError = body, error

    sent = []

    async def request(method, name, args):
        sent.append((method, name, dict(args)))
        return Reply(data)

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    monkeypatch.setattr(client, "_request", request)
    return client, sent


@pytest.mark.parametrize("label,metadata", LEGACY55_VALID)
async def test_ux_legacy55_client_get_accepts_absent_or_valid_metadata(monkeypatch, label, metadata):
    data = _legacy55_data(metadata)
    client, sent = _legacy55_client(monkeypatch, data)
    # The reply is returned as received: same object, no trimming, promotion or rewriting.
    assert await client.get("mem-55") is data
    assert sent == [("call_tool", "strata_get", {"memory_id": "mem-55"})]


@pytest.mark.parametrize("label,metadata", LEGACY55_VALID)
async def test_ux_legacy55_rest_get_accepts_absent_or_valid_metadata(monkeypatch, label, metadata):
    data = _legacy55_data(metadata)
    seen = await _rest_mock(monkeypatch, lambda request: _rest_json_response(data))
    assert await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "mem-55"}) == data
    assert len(seen["requests"]) == 1


@pytest.mark.parametrize("label,metadata", LEGACY55_INVALID + LEGACY55_CLIENT_ONLY_INVALID)
async def test_ux_legacy55_client_get_rejects_out_of_contract_metadata(monkeypatch, label, metadata):
    from strata_memory.client import StrataRemoteError

    client, sent = _legacy55_client(monkeypatch, _legacy55_data(metadata))
    with pytest.raises(StrataRemoteError) as caught:
        await client.get("mem-55")
    assert type(caught.value) is StrataRemoteError and caught.value.code == "INVALID_RESPONSE"
    assert str(caught.value) == str(StrataRemoteError("INVALID_RESPONSE")) and caught.value.__cause__ is None
    assert "private-marker" not in str(caught.value) and "mem-55" not in str(caught.value)
    # max_attempts is 3, yet an invalid success is never retried.
    assert sent == [("call_tool", "strata_get", {"memory_id": "mem-55"})]


@pytest.mark.parametrize("label,metadata", LEGACY55_INVALID)
async def test_ux_legacy55_rest_get_rejects_out_of_contract_metadata(monkeypatch, label, metadata):
    from strata_memory.client import StrataRemoteError

    seen = await _rest_mock(monkeypatch, lambda request: _rest_json_response(_legacy55_data(metadata)))
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "mem-55"})
    assert type(caught.value) is StrataRemoteError and caught.value.code == "INVALID_RESPONSE"
    assert str(caught.value) == str(StrataRemoteError("INVALID_RESPONSE")) and caught.value.__cause__ is None
    assert "private-marker" not in str(caught.value) and "mem-55" not in str(caught.value)
    assert len(seen["requests"]) == 1  # never a second request for an invalid reply


async def test_ux_legacy55_rest_get_duplicate_metadata_key_is_not_last_value(monkeypatch):
    """The baseline probe: a duplicate key silently used the last value; strict JSON rejects both."""
    from strata_memory.client import StrataRemoteError

    prefix = json.dumps(_legacy55_data({}))[:-1]  # the complete reply, minus only the final `}` after "active"
    assert prefix.endswith('"active"')
    for body in (
        prefix.encode() + b',"reason":"Operator note.","reason":""}',
        prefix.encode() + b',"source":null,"source":{"kind":"commit","ref":"private-marker"}}',
        prefix.encode() + b',"source_revision":"private-marker","source_revision":"' + _LEGACY55_HEX40.encode() + b'"}',
        prefix.encode() + b',"source_trust":"caller_asserted","source_trust":"verified"}',
    ):
        seen = await _rest_mock(monkeypatch, lambda request: _rest_raw(body))
        with pytest.raises(StrataRemoteError) as caught:
            await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "mem-55"})
        assert caught.value.code == "INVALID_RESPONSE" and caught.value.__cause__ is None
        assert "private-marker" not in str(caught.value) and len(seen["requests"]) == 1


async def test_ux_legacy55_non_get_replies_and_server_errors_are_unchanged(monkeypatch):
    from strata_memory.client import StrataClient, StrataRemoteError

    # remember and recall replies carry no annotation contract: the get-only checker never runs.
    recall = {
        "schema_version": "1.0",
        "request_id": "rid-55",
        "memories": [],
        "reason": "",
        "source": "text",
        "source_trust": "verified",
        "source_revision": "short",
    }
    remember = {
        "schema_version": "1.0",
        "request_id": "rid-55",
        "memory_id": "mem-55",
        "status": "ok",
        "reason": " ",
        "source_verification": "checked",
    }
    # A server error keeps its own code even if its envelope carries out-of-contract fields.
    failure = {
        "schema_version": "1.0",
        "request_id": "rid-55",
        "status": "error",
        "error": {"code": "NOT_FOUND_OR_FORBIDDEN", "retry_safe": False},
        "reason": "",
        "source_trust": "verified",
        "source_revision": "private-marker",
    }

    class Reply:
        def __init__(self, body, error=False):
            self.structuredContent, self.isError = body, error

    replies = [Reply(recall), Reply(remember), Reply(failure, error=True)]
    sent = []

    async def request(method, name, args):
        sent.append((method, name, dict(args)))
        return replies.pop(0)

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    monkeypatch.setattr(client, "_request", request)
    assert await client.recall("amber") is recall
    assert await client.remember(fact_claim="x") is remember
    with pytest.raises(StrataRemoteError) as caught:
        await client.get("mem-55")
    assert caught.value.code == "NOT_FOUND_OR_FORBIDDEN" and "private-marker" not in str(caught.value)
    assert [call[1] for call in sent] == ["strata_recall", "strata_remember", "strata_get"]

    rest_remember = dict(REST_ACK, reason="", source="text", source_trust="verified", source_revision="short")
    rest_recall = dict(REST_RECALL, source_verification="checked", reason=" ")
    rest_error = dict(failure, request_id="r")
    replies = [_rest_json_response(rest_remember), _rest_json_response(rest_recall), _rest_json_response(rest_error)]
    seen = await _rest_mock(monkeypatch, lambda request: replies.pop(0))
    assert await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "remember", {"fact_claim": "x"}) == rest_remember
    assert await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "recall", {"query": "x"}) == rest_recall
    with pytest.raises(StrataRemoteError) as caught:
        await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "mem-55"})
    assert caught.value.code == "NOT_FOUND_OR_FORBIDDEN" and "private-marker" not in str(caught.value)
    assert len(seen["requests"]) == 3


@pytest.mark.parametrize("annotated", [True, False])
async def test_ux_legacy55_facade_projection_passes_both_get_routes(monkeypatch, annotated):
    """The real facade's get envelope (annotated and legacy rows) satisfies the client checker."""
    from strata_memory.client import StrataClient
    from strata_memory.remote.facade import MemoryFacade

    raw = {
        "memory_id": "mem-55",
        "memory_type": "decision_record",
        "status": "active",
        "fact_claim": "The gateway uses amber on port 8055.",
        "created_at": "2026-12-30T00:00:00Z",
        "updated_at": "2026-12-30T00:00:00Z",
        "supersedes_id": None,
        "superseded_by": None,
        "context_tags": ["gateway"],
    }
    if annotated:
        raw.update(
            reason="Operator note.",
            source={"kind": "document", "ref": "docs/gateway.md"},
            source_repo="synthetic/repo",
            source_path="docs/gateway.md",
            source_rev=_LEGACY55_HEX40,
        )

    class Service:
        def get(self, token, args):
            return dict(raw, memory_id=args["memory_id"])

    facade = MemoryFacade(Service())
    response = await facade.call("synthetic-token", "strata_get", {"memory_id": "mem-55"})
    assert not response.isError
    projected = response.structuredContent
    assert json.loads(response.content[0].text) == projected
    assert projected["source_verification"] == "not_checked"
    if annotated:
        assert projected["source_trust"] == "caller_asserted" and projected["source_revision"] == _LEGACY55_HEX40
    else:
        assert projected["reason"] is None and projected["source"] is None
        assert projected["source_trust"] == "unknown" and projected["source_revision"] is None

    client = StrataClient("http://127.0.0.1:8000/mcp", "synthetic-token", max_attempts=3)
    sent = []

    async def request(method, name, args):
        sent.append((method, name, dict(args)))
        return await facade.call("synthetic-token", name, dict(args))

    monkeypatch.setattr(client, "_request", request)
    returned = await client.get("mem-55")
    assert sent == [("call_tool", "strata_get", {"memory_id": "mem-55"})]
    # The facade mints a fresh request_id per call; every other field is identical to the projection above.
    assert type(returned["request_id"]) is str and returned["request_id"] != projected["request_id"]
    assert {k: v for k, v in returned.items() if k != "request_id"} == {
        k: v for k, v in projected.items() if k != "request_id"
    }

    # The REST projection of the same envelope, as the REST server emits it, passes local_rest too.
    seen = await _rest_mock(monkeypatch, lambda request: _rest_json_response(json.loads(response.content[0].text)))
    assert await local_rest("http://127.0.0.1:8123", _REST_TOKEN, "get", {"memory_id": "mem-55"}) == projected
    assert len(seen["requests"]) == 1


class _Legacy55Alias(str):
    """A str subclass: hashes and compares like its text, yet is not a plain built-in key."""


LEGACY55_NONPLAIN_KEYS = [
    (
        "source_kind_key",
        {"source": {_Legacy55Alias("kind"): "manual", "ref": "private-marker"}, "source_trust": "caller_asserted"},
    ),
    (
        "source_ref_key",
        {"source": {"kind": "manual", _Legacy55Alias("ref"): "private-marker"}, "source_trust": "caller_asserted"},
    ),
    (
        "top_level_source_key",
        {_Legacy55Alias("source"): {"kind": "manual", "ref": "private-marker"}, "source_trust": "caller_asserted"},
    ),
    ("top_level_reason_key", {_Legacy55Alias("reason"): "private-marker"}),
]


@pytest.mark.parametrize("label,metadata", LEGACY55_NONPLAIN_KEYS)
async def test_ux_legacy55_client_get_rejects_str_subclass_keys(monkeypatch, label, metadata):
    """D55: a str subclass key hashes like its text, so plain-key types are checked before membership.
    The same shape with plain keys is valid, so only the key type is being rejected. Such keys cannot
    travel through JSON, so only the injected client transport is exercised; never retried."""
    from strata_memory.client import StrataRemoteError, _get_metadata_valid

    plain = {str(key): value for key, value in metadata.items()}
    if label.startswith("source_"):
        plain["source"] = {str(key): value for key, value in metadata["source"].items()}
    assert _get_metadata_valid(_legacy55_data(plain))

    data = _legacy55_data(metadata)
    assert not _get_metadata_valid(data)
    client, sent = _legacy55_client(monkeypatch, data)
    with pytest.raises(StrataRemoteError) as caught:
        await client.get("mem-55")
    assert type(caught.value) is StrataRemoteError and caught.value.code == "INVALID_RESPONSE"
    assert str(caught.value) == str(StrataRemoteError("INVALID_RESPONSE")) and caught.value.__cause__ is None
    assert "private-marker" not in str(caught.value) and "mem-55" not in str(caught.value)
    assert sent == [("call_tool", "strata_get", {"memory_id": "mem-55"})]  # max_attempts is 3, no retry


# JOIN-55: the real chain end to end (StrataClient -> MemoryFacade -> ProjectMemoryService ->
# project_state.annotations on the temporary project database). A legacy row whose persisted
# source JSON carries a duplicate "ref" key was silently projected by the old storage as the
# valid-looking last value, so a client presented a ref the operator never declared. The hardened
# storage raises the constant INVALID_ANNOTATION; the facade turns it into its generic
# TEMPORARY_UNAVAILABLE refusal without disclosure and the client surfaces that code after
# exactly one request per get. Nothing here touches a socket or real data.


async def test_join55_annotation(env, monkeypatch):
    from strata_memory.client import StrataClient, StrataRemoteError
    from strata_memory.remote.facade import ERRORS, MemoryFacade
    from tests.test_project_memory import store as project_store

    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    stored = await service.remember(
        tokens["a"], payload("join55", reason="synthetic", source={"kind": "manual", "ref": "original"})
    )
    memory_id = stored["memory_id"]

    # Real chain: StrataClient.get -> _request -> MemoryFacade.call -> service.get -> annotations().
    captured = []
    client = StrataClient("http://127.0.0.1:8000/mcp", tokens["a"])

    async def request(method, name, args):
        response = await facade.call(tokens["a"], name, dict(args))
        captured.append(response)
        return response

    monkeypatch.setattr(client, "_request", request)
    data = await client.get(memory_id)
    # The well-formed row is served exactly as declared, on every read.
    assert data["memory_id"] == memory_id and data["status"] == "active"
    assert data["reason"] == "synthetic" and data["source"] == {"kind": "manual", "ref": "original"}
    assert data["source_trust"] == "caller_asserted" and data["source_revision"] is None
    assert captured[-1].isError is False and len(captured) == 1

    # A legacy row with a duplicate key: old storage decoded it to {"kind": "manual", "ref": "new"}.
    with project_store(env)._conn() as conn:
        changed = conn.execute(
            "UPDATE memory_annotations SET source_json=? WHERE memory_id=?",
            ('{"kind":"manual","ref":"old","ref":"new"}', memory_id),
        ).rowcount
    assert changed == 1

    code = None
    try:
        await client.get(memory_id)
    except StrataRemoteError as error:
        code = error.code
        assert error.__cause__ is None
    # Decisive: the facade itself must refuse (old storage answered isError False with ref "new").
    assert captured[-1].isError is True
    assert captured[-1].structuredContent["error"] == {
        "code": "TEMPORARY_UNAVAILABLE",
        "message": ERRORS["TEMPORARY_UNAVAILABLE"],
        "retry_safe": True,
    }
    assert json.loads(captured[-1].content[0].text) == captured[-1].structuredContent
    assert set(captured[-1].structuredContent) == {"schema_version", "request_id", "status", "error"}
    # No malformed content, declared content, storage error text or memory identity is echoed.
    for private in (
        memory_id,
        "synthetic",
        "original",
        "old",
        "new",
        "manual",
        "reason",
        "source",
        "INVALID_ANNOTATION",
    ):
        assert private not in str(captured[-1])
    assert code == "TEMPORARY_UNAVAILABLE"
    assert len(captured) == 2  # one request per get; the refusal is never retried

    # The unrelated project stays denied exactly as before, with no annotation metadata either.
    denied = await facade.call(tokens["b"], "strata_get", {"memory_id": memory_id})
    assert denied.isError is True
    assert denied.structuredContent["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"
    assert set(denied.structuredContent) == {"schema_version", "request_id", "status", "error"}
