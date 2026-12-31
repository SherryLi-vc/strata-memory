import time

import httpx
import pytest

from strata_memory.embedding.e5 import SYMMETRIC, LocalProjectEncoder
from strata_memory.remote.server import RemoteSettings, create_app
from tests.test_project_memory import env as env
from tests.test_project_memory import payload
from tests.test_remote_faults import headers, message


def local_app(env, monkeypatch, score):
    encoder = object.__new__(LocalProjectEncoder)
    encoder.model = SYMMETRIC
    monkeypatch.setattr(encoder, "scores", score)
    return create_app(env[1], RemoteSettings(allowed_hosts=("testserver",)), local_semantic=encoder)


async def read(app, token, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
        return await client.post(
            "http://testserver/mcp",
            headers=headers(token),
            json=message("strata_recall", dict(query="网关", limit=1, **kwargs)),
        )


async def test_local_profile(env, monkeypatch):
    service, registry, tokens, _ = env
    reader = registry.issue_credential("a", allowed_ops=["recall"], expires_at=time.time() + 600)
    mid = (await service.remember(tokens["a"], payload()))["memory_id"]
    calls = []

    def score(query, passages):
        calls.append(query)
        assert len(passages) == 1 and passages[0][0] == mid
        return ((mid, 0.97),)

    app = local_app(env, monkeypatch, score)
    async with app.lifespan():
        invalid = await read(app, reader, local_semantic=True)
        assert invalid.json()["result"]["isError"]
        foreign = await read(app, tokens["b"])
        assert mid not in foreign.text and not calls
        r = await read(app, reader)
        data = r.json()["result"]["structuredContent"]
        assert data["retrieval_mode"] == "hybrid_local_e5"
        assert not data["indexed"] and not data["vector_unavailable"]
        assert data["semantic"]["model"] == SYMMETRIC and data["semantic"]["sent_requests"] == 0
        assert data["memories"][0]["memory_id"] == mid
        assert calls == ["网关"]


@pytest.mark.parametrize("action", ["busy", "changed", "error"])
async def test_local_degradation(env, monkeypatch, action):
    service, _, tokens, _ = env
    token = tokens["a"]
    mid = (await service.remember(token, payload()))["memory_id"]

    def score(query, passages):
        if action == "busy":
            return None
        if action == "error":
            raise RuntimeError("internal XYZ")
        service.forget(token, dict(memory_id=mid))
        return ((mid, 0.99),)

    app = local_app(env, monkeypatch, score)
    async with app.lifespan():
        r = await read(app, token)
        data = r.json()["result"]["structuredContent"]
        assert data["retrieval_mode"] == "lexical_bm25" and data["vector_unavailable"]
        assert (
            data["semantic"]["reason"]
            == dict(busy="LOCAL_BUSY", changed="SNAPSHOT_CHANGED", error="LOCAL_UNAVAILABLE")[action]
        )
        assert "internal XYZ" not in r.text
        if action == "changed":
            assert mid not in r.text


@pytest.mark.parametrize("race", ["hidden", "revoke"])
async def test_local_final_delivery(env, monkeypatch, race):
    service, reg, tokens, _ = env
    token = tokens["a"]
    mid = (await service.remember(token, payload()))["memory_id"]
    other = (
        await service.remember(
            token, payload("other-request", fact_claim="Invoices are persisted in the accounting storage system.")
        )
    )["memory_id"]
    app = local_app(env, monkeypatch, lambda q, p: ((mid, 0.98), (other, 0.01)))
    original = app.manager.handle_request
    seen = []

    async def intercept(scope, receive, send):
        async def mutate(event):
            if event["type"] == "http.response.body" and mid.encode() in event["body"]:
                assert other.encode() not in event["body"]
                seen.append(True)
                if race == "hidden":
                    service.forget(token, dict(memory_id=other))
                else:
                    reg.revoke(token)
            await send(event)

        await original(scope, receive, mutate)

    app.manager.handle_request = intercept
    async with app.lifespan():
        r = await read(app, token)
    assert seen == [True]
    assert r.status_code == (503 if race == "hidden" else 401)
    assert mid not in r.text and other not in r.text and "amber" not in r.text


async def test_private_audit(env, monkeypatch):
    from strata_memory.pipeline import recall as pipeline

    service, _, tokens, _ = env
    token = tokens["a"]
    ids = [
        (
            await service.remember(
                token, payload(f"example-key-{i}", fact_claim=f"Approval key number {i} maps to branch group {i}.")
            )
        )["memory_id"]
        for i in range(6)
    ]
    app = local_app(env, monkeypatch, lambda q, p: tuple((mid, 0.94 - i / 100) for i, mid in enumerate(ids)))
    req = dict(query="审批流程", limit=1)
    audit = {}
    out = await app.service.recall(token, req, _audit=audit)
    assert out["hits"][0]["id"] == ids[0]
    assert audit["returned"] == [ids[0]] and "审批流程" not in str(audit)
    assert [audit["rows"][mid]["vector_rank"] for mid in ids] == list(range(1, 7))
    assert audit["rows"][ids[-1]]["vector"] == "below_vector_limit"
    assert audit["rows"][ids[-1]]["reason"] == "below_relevance"
    assert "vector_rank" not in str(out)
    with pytest.raises(ValueError):
        await app.service.recall(token, req, _audit=audit)
    with pytest.raises(ValueError):
        await service.recall(token, req, _audit={})
    monkeypatch.setattr(pipeline, "fts_or_query", lambda q: '"broken')
    audit = {}
    await app.service.recall(token, req, _audit=audit)
    assert audit["fts"] == "unavailable"
    async with app.lifespan():
        r = await read(app, token, _audit={})
        assert r.json()["result"]["isError"] and ids[0] not in r.text


async def test_withhold_audit_on_late_revocation(env, monkeypatch):
    from contextlib import contextmanager

    service, reg, tokens, _ = env
    token = tokens["a"]
    mid = (await service.remember(token, payload()))["memory_id"]
    app = local_app(env, monkeypatch, lambda q, p: ((mid, 0.95),))
    guard = reg.delivery_guard
    calls = []

    @contextmanager
    def denied(*args, **kwargs):
        with guard(*args, **kwargs) as v:
            yield v
            calls.append(True)
            if len(calls) == 2:
                raise PermissionError

    monkeypatch.setattr(reg, "delivery_guard", denied)
    audit = {}
    with pytest.raises(PermissionError):
        await app.service.recall(token, dict(query="amber"), _audit=audit)
    assert audit == {}


async def test_unreturned_fts_only_change(env, monkeypatch):
    from strata_memory.storage.truth_store import TruthStore

    service, _, tokens, _ = env
    token = tokens["a"]
    mid = (await service.remember(token, payload(fact_claim="网关 manages API gateway deploys.")))["memory_id"]
    other = (
        await service.remember(
            token, payload("other-request", fact_claim="Accounting ledger contains another reference to 网关.")
        )
    )["memory_id"]
    # Simulate the 300-row vector boundary without altering FTS or the real read transaction.
    original_list = TruthStore.list_active

    def limited(self, **kwargs):
        return [r for r in original_list(self, **kwargs) if r["id"] != other]

    monkeypatch.setattr(TruthStore, "list_active", limited)
    app = local_app(env, monkeypatch, lambda q, p: ((mid, 0.99),))
    original = app.manager.handle_request
    seen = []

    async def intercept(scope, receive, send):
        async def mutate(event):
            if event["type"] == "http.response.body" and mid.encode() in event["body"]:
                assert other.encode() not in event["body"]
                seen.append(True)
                service.forget(token, dict(memory_id=other))
            await send(event)

        await original(scope, receive, mutate)

    app.manager.handle_request = intercept
    async with app.lifespan():
        r = await read(app, token)
    assert seen == [True], r.text
    assert r.status_code == 503 and mid not in r.text


async def test_fts_winner_does_not_invalidate_own_scan(env, monkeypatch):
    from strata_memory.storage.truth_store import TruthStore
    from tests.test_project_memory import store

    service, _, tokens, _ = env
    token = tokens["a"]
    mid = (await service.remember(token, payload(fact_claim="网关 manages API gateway deploys.")))["memory_id"]
    other = (
        await service.remember(
            token, payload("other-request", fact_claim="Invoices are persisted in the accounting storage system.")
        )
    )["memory_id"]
    original_list = TruthStore.list_active

    def limited(self, **kwargs):
        rows = original_list(self, **kwargs)
        key = mid if self.get_by_id(mid)["usage_count"] else other
        return [row for row in rows if row["id"] == key]

    monkeypatch.setattr(TruthStore, "list_active", limited)
    app = local_app(env, monkeypatch, lambda q, p: ((other, 0.0),))
    async with app.lifespan():
        r = await read(app, token)
    assert r.status_code == 200 and mid in r.text
    assert store(env).get_by_id(mid)["usage_count"] == 1
