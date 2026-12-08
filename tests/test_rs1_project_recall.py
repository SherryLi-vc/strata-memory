import asyncio
import gzip
import hashlib
import json
import time
from uuid import uuid4

import httpx
import pytest

from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.application.remote_semantic import OfflineRemoteRecallController
from strata_memory.config import truth_db_path
from strata_memory.governance import ToolError
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.governance.remote_recall import (
    migrate_rs1,
    offline_registry_transaction,
    parse_offline_spec,
    register_offline_grant,
    row_digest,
)
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def env(tmp_path):
    registry = ProjectAccessRegistry(tmp_path / "registry.db")
    binding = registry.register(
        binding_id="b",
        project_id="p",
        memory_space_id="m",
        tenant_id="t",
        user_id="u",
        palace=tmp_path / "palace",
        expires_at=time.time() + 3600,
    )
    token = registry.issue_credential("b", expires_at=time.time() + 3600)
    store = TruthStore(truth_db_path(tmp_path / "palace"))
    store.insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        memory_type="factual_truth",
        fact_claim="Synthetic amber specimen.",
        content_hash="x",
        confidence=0.9,
    )
    return registry, binding, token, store


def grant(env, query="amber"):
    registry, binding, _, store = env
    scope = {k: binding[k] for k in ("binding_id", "project_id", "memory_space_id", "tenant_id", "user_id")}
    scope["resolved_palace"] = binding["palace"]
    now = time.time_ns() // 1000000
    expiry = now + 60000
    rows = sorted(store.list_active(tenant_id="t", user_id="u", limit=300), key=lambda r: r["id"])
    manifest = dict(
        schema="strata.rs1.synthetic-manifest/1",
        scope=scope,
        purpose="semantic_recall",
        expires_at_ms=expiry,
        query_sha256=hashlib.sha256(query.encode()).hexdigest(),
        rows=[
            dict(
                memory_id=r["id"],
                text_sha256=hashlib.sha256(r["fact_claim"].encode()).hexdigest(),
                row_sha256=row_digest(r),
            )
            for r in rows
        ],
    )
    data = dict(
        schema="strata.rs1.offline-grant/1",
        grant_id=str(uuid4()),
        scope=scope,
        purpose="semantic_recall",
        endpoint="https://api.siliconflow.cn/v1/embeddings",
        model="BAAI/bge-m3",
        expires_at_ms=expiry,
        synthetic_only=True,
        manifest=manifest,
        secret_ref="fixture",
        limits=dict(
            max_requests=2,
            max_documents=31,
            max_text_codepoints=2000,
            max_text_utf8_bytes=32768,
            max_request_bytes=32768,
            max_response_bytes=1048576,
        ),
    )
    with offline_registry_transaction(registry.path, lock_deadline=time.monotonic() + 0.2) as conn:
        migrate_rs1(conn)
        register_offline_grant(
            conn, parse_offline_spec(json.dumps(data).encode(), now_ms=now), expected_version=None, now_ms=now
        )
    return data


def good(request):
    n = len(json.loads(request.content)["input"])
    return httpx.Response(
        200, json=dict(model="BAAI/bge-m3", data=[dict(index=i, embedding=[1.0] + [0.0] * 1023) for i in range(n)])
    )


def service(env, handler=good):
    controller = OfflineRemoteRecallController.open(
        env[0], transport=httpx.MockTransport(handler), secret_values={"fixture": "synthetic-fixture-only"}
    )
    return ProjectMemoryService(env[0], remote_semantic=controller)


@pytest.mark.asyncio
async def test_real_entry_final_wire_digest_and_one_touch(env):
    grant(env)
    captured = []

    def handler(request):
        captured.append(request.content)
        return good(request)

    result = await service(env, handler).recall(env[2], {"query": "amber"})
    assert result["semantic"] == dict(
        state="used", reason=None, provider="siliconflow", model="BAAI/bge-m3", dimension=1024, sent_requests=1
    )
    assert result["fusion"]["rerank"] == "relevance_first_v1"
    assert result["hits"][0]["score_breakdown"]["ranking_policy"] == "relevance_first_v1"
    with offline_registry_transaction(env[0].path, lock_deadline=time.monotonic() + 0.2) as conn:
        stored = conn.execute("SELECT request_sha256 FROM remote_dispatch_attempts").fetchone()[0]
    assert stored == hashlib.sha256(captured[0]).hexdigest()
    with env[3]._conn() as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE action='recall_context'").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_default_none_does_not_migrate(env):
    result = await ProjectMemoryService(env[0]).recall(env[2], {"query": "amber"})
    assert result["semantic"]["state"] == "disabled"
    with env[0]._conn() as conn:
        assert not conn.execute("SELECT name FROM sqlite_schema WHERE name='remote_recall_grants'").fetchone()


@pytest.mark.asyncio
async def test_wrong_query_zero_transport(env):
    grant(env)
    result = await service(env, lambda _: pytest.fail("must not send")).recall(env[2], {"query": "different"})
    assert result["semantic"]["reason"] == "EGRESS_DENIED" and result["semantic"]["sent_requests"] == 0


@pytest.mark.asyncio
async def test_provider_failure_one_lexical_fallback(env):
    grant(env)
    result = await service(env, lambda _: httpx.Response(401)).recall(env[2], {"query": "amber"})
    assert result["semantic"]["reason"] == "EMBEDDING_AUTH" and result["hit_count"] == 1
    with env[3]._conn() as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE action='recall_context'").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_cancel_transport_no_funnel(env):
    grant(env)
    entered = asyncio.Event()

    async def handler(_):
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(service(env, handler).recall(env[2], {"query": "amber"}))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with env[3]._conn() as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE action='recall_context'").fetchone()[0] == 0


def test_no_real_transport_or_collision_secret_keys(env):
    with pytest.raises(ValueError):
        OfflineRemoteRecallController.open(env[0], transport=None, secret_values={})

    class Key(str):
        def __hash__(self):
            return str.__hash__(self)

        def __eq__(self, other):
            raise AssertionError("callback")

    with pytest.raises(ValueError):
        OfflineRemoteRecallController.open(
            env[0], transport=httpx.MockTransport(good), secret_values={Key("fixture"): "synthetic-x"}
        )


@pytest.mark.asyncio
async def test_second_batch_failure_discards_all_vectors(env):
    for i in range(16):
        env[3].insert_memory(
            tenant_id="t",
            user_id="u",
            session_id="",
            memory_type="factual_truth",
            fact_claim=f"Synthetic amber object {i}",
            content_hash=f"x{i}",
            confidence=0.9,
        )
    grant(env)
    calls = []

    def handler(request):
        calls.append(request.content)
        return good(request) if len(calls) == 1 else httpx.Response(500)

    result = await service(env, handler).recall(env[2], {"query": "amber"})
    assert len(calls) == 2 and result["semantic"]["sent_requests"] == 2
    assert result["semantic"]["state"] == "fallback" and result["semantic"]["dimension"] is None
    assert result["fusion"]["vector_hits"] == 0
    with env[3]._conn() as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE action='recall_context'").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["revoke", "delete"])
async def test_mutation_during_fake_call_final_guard(env, operation):
    grant(env)

    def handler(request):
        if operation == "revoke":
            env[0].revoke(env[2])
        else:
            with env[3]._conn() as conn:
                conn.execute("DELETE FROM memories")
        return good(request)

    if operation == "revoke":
        with pytest.raises(ToolError):
            await service(env, handler).recall(env[2], {"query": "amber"})
        with env[3]._conn() as conn:
            assert conn.execute("SELECT count(*) FROM audit_log WHERE action='recall_context'").fetchone()[0] == 0
    else:
        result = await service(env, handler).recall(env[2], {"query": "amber"})
        assert result["semantic"]["reason"] == "SNAPSHOT_CHANGED" and result["hit_count"] == 0
        assert result["semantic"]["dimension"] == 1024


@pytest.mark.asyncio
async def test_actual_provider_wire_mutation_never_reaches_injected_transport(env, monkeypatch):
    from strata_memory.embedding.siliconflow_semantic import SiliconFlowSemanticProvider

    grant(env)
    original = SiliconFlowSemanticProvider.embed_batch_observed

    async def changed(self, texts):
        return await original(self, ["unexpected"] + texts[1:])

    monkeypatch.setattr(SiliconFlowSemanticProvider, "embed_batch_observed", changed)
    result = await service(env, lambda _: pytest.fail("unapproved bytes")).recall(env[2], {"query": "amber"})
    assert result["semantic"]["reason"] == "EMBEDDING_INVALID"


@pytest.mark.asyncio
async def test_r2_relevance_primary_retained(env, monkeypatch):
    from strata_memory.pipeline import recall

    first = env[3].list_active(tenant_id="t", user_id="u")[0]
    second = env[3].insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        memory_type="factual_truth",
        fact_claim="Synthetic amber second.",
        content_hash="y",
        confidence=0.9,
    )
    grant(env)
    monkeypatch.setattr(recall, "lexical_scores", lambda *a, **k: {first["id"]: 20.0, second["id"]: 1.0})
    original = recall.multi_signal_score

    def boosted(row, **kwargs):
        final, breakdown = original(row, **kwargs)
        return (final if row["id"] == first["id"] else final + 10000), breakdown

    monkeypatch.setattr(recall, "multi_signal_score", boosted)
    result = await service(env).recall(env[2], {"query": "amber"})
    assert result["hits"][0]["id"] == first["id"]
    assert result["hits"][0]["score"] > result["hits"][1]["score"]
    assert result["hits"][1]["score_breakdown"]["secondary_score"] > 10000


@pytest.mark.asyncio
async def test_scope_and_expired_rows_not_sent(env):
    for user, status in [("other", "active"), ("u", "superseded")]:
        env[3].insert_memory(
            tenant_id="t",
            user_id=user,
            session_id="",
            memory_type="factual_truth",
            fact_claim="EXCLUDED private sample",
            content_hash=user,
            confidence=0.9,
            status=status,
        )
    grant(env)
    calls = []

    def handler(request):
        calls.append(request.content)
        return good(request)

    result = await service(env, handler).recall(env[2], {"query": "amber"})
    assert result["semantic"]["state"] == "used"
    assert all(b"EXCLUDED" not in body for body in calls)


class Compressed(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        yield gzip.compress(b"x" * 100000)

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_lower_grant_decompressed_response_limit(env):
    grant(env)
    stream = Compressed()
    with offline_registry_transaction(env[0].path, lock_deadline=time.monotonic() + 0.2) as conn:
        conn.execute("UPDATE remote_recall_grants SET max_response_bytes=100")
    result = await service(
        env, lambda _: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=stream)
    ).recall(env[2], {"query": "amber"})
    assert result["semantic"]["reason"] == "EMBEDDING_INVALID" and stream.closed


@pytest.mark.asyncio
async def test_public_collision_key_and_surrogate_fail_safely(env):
    class Key(str):
        def __hash__(self):
            return str.__hash__(self)

        def __eq__(self, other):
            raise AssertionError("callback")

    for payload in ({Key("query"): "amber"}, {"query": "\ud800"}):
        with pytest.raises(ToolError) as error:
            await ProjectMemoryService(env[0]).recall(env[2], payload)
        assert error.value.code == "INVALID_ARGUMENT"


@pytest.mark.asyncio
async def test_all_batches_preflight_before_first_transport(env):
    for i in range(16):
        env[3].insert_memory(
            tenant_id="t",
            user_id="u",
            session_id="",
            memory_type="factual_truth",
            fact_claim=f"Synthetic item {i}",
            content_hash=f"z{i}",
            confidence=0.9,
        )
    grant(env)
    with offline_registry_transaction(env[0].path, lock_deadline=time.monotonic() + 0.2) as conn:
        conn.execute("UPDATE remote_recall_grants SET max_requests=1")
    calls = []

    def handler(request):
        calls.append(1)
        return good(request)

    result = await service(env, handler).recall(env[2], {"query": "amber"})
    assert calls == []
    assert result["semantic"]["reason"] == "INPUT_LIMIT" and result["semantic"]["sent_requests"] == 0
