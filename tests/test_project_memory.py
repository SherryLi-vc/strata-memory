"""Project service integration, authorization, durable retries and concurrent writes."""

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from strata_memory.governance import ToolError
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def env(tmp_path):
    from strata_memory.application.project_memory import ProjectMemoryService

    registry = ProjectAccessRegistry(tmp_path / "access.db")
    tokens = {}
    for name in ("a", "b"):
        registry.register(
            binding_id=name,
            project_id=name,
            memory_space_id="shared",
            tenant_id="t",
            user_id="u",
            palace=tmp_path / name,
            allowed_ops=["remember", "recall", "get", "forget"],
            expires_at=time.time() + 3600,
        )
        tokens[name] = registry.issue_credential(
            name, allowed_ops=["remember", "recall", "get", "forget"], expires_at=time.time() + 3600
        )
    return ProjectMemoryService(registry), registry, tokens, tmp_path


def payload(key="request-one", **kwargs):
    data = dict(
        idempotency_key=key,
        memory_type="factual_truth",
        fact_claim="The API gateway uses amber deployment configuration on port 8017.",
        confidence_score=0.95,
    )
    data.update(kwargs)
    return data


def store(env, name="a"):
    return TruthStore(env[3] / name / "truth/strata.db")


@pytest.mark.asyncio
async def test_agents_share_project_memory_but_other_project_cannot(env):
    service, registry, tokens, _ = env
    result = await service.remember(tokens["a"], payload())
    reader = registry.issue_credential("a", allowed_ops=["recall", "get"], expires_at=time.time() + 3600)
    recalled = await service.recall(reader, {"query": "amber port 8017"})
    assert recalled["hits"][0]["id"] == result["memory_id"]
    assert "amber" in service.get(reader, {"memory_id": result["memory_id"]})["detail"]
    assert (await service.recall(tokens["b"], {"query": "amber port 8017"}))["hit_count"] == 0
    for action in ("get", "forget"):
        for mid in (result["memory_id"], "missing"):
            with pytest.raises(ToolError) as exc:
                getattr(service, action)(tokens["b"], {"memory_id": mid})
            assert exc.value.code == "NOT_FOUND_OR_FORBIDDEN"
    with pytest.raises(ToolError) as exc:
        await service.remember(reader, payload("other"))
    assert exc.value.code == "FORBIDDEN"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        dict(tenant_id="other"),
        dict(project_id="other"),
        dict(agent_id="agent"),
        dict(confidence_score=True),
        dict(confidence_score=float("nan")),
        dict(confidence_score=2),
        dict(fact_claim="x" * 4001),
        dict(idempotency_key=""),
    ],
)
async def test_invalid_payloads_do_not_write(env, change):
    service, _, tokens, _ = env
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload(**change))
    assert exc.value.code == "INVALID_ARGUMENT"
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_idempotent_replay_conflict_and_lost_response(env):
    from strata_memory.application.project_memory import ProjectMemoryService

    service, registry, tokens, _ = env
    first = await service.remember(tokens["a"], payload())
    # The committed response is deliberately discarded by the client, then a fresh service retries.
    restarted = ProjectMemoryService(registry)
    assert await restarted.remember(tokens["a"], payload()) == first
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload(fact_claim="The gateway uses blue deployment configuration."))
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        row = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())
        assert payload()["fact_claim"] not in str(row)
        assert payload()["idempotency_key"] not in str(row)
        assert "summary" not in json.loads(row["response_json"])


@pytest.mark.asyncio
async def test_ledger_failure_rolls_back_core_and_index(env, monkeypatch):
    from strata_memory.storage import project_state

    service, _, tokens, _ = env
    original = project_state.record_request

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected failure after ledger insert")

    monkeypatch.setattr(project_state, "record_request", fail)
    with pytest.raises(RuntimeError):
        await service.remember(tokens["a"], payload())
    with store(env)._conn() as conn:
        for table in ("memories", "audit_log", "idempotency_ledger"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert store(env).fts_search("amber", tenant_id="t", user_id="u") == []


@pytest.mark.asyncio
async def test_deleted_requests_cannot_resurrect_but_new_operation_can(env):
    service, _, tokens, _ = env
    first = await service.remember(tokens["a"], payload())
    second_key = await service.remember(tokens["a"], payload("second"))
    assert second_key["memory_id"] == first["memory_id"]
    assert service.forget(tokens["a"], {"memory_id": first["memory_id"]})["deleted_count"] == 1
    assert service.forget(tokens["a"], {"memory_id": first["memory_id"]})["already_deleted"]
    for key in ("request-one", "second"):
        with pytest.raises(ToolError) as exc:
            await service.remember(tokens["a"], payload(key))
        assert exc.value.code == "MEMORY_DELETED"
    new = await service.remember(tokens["a"], payload("explicit-new"))
    assert new["memory_id"] != first["memory_id"]


def test_twenty_concurrent_retries_create_one_fact_and_one_ledger(env):
    service, _, tokens, _ = env
    barrier = Barrier(20)

    def write(_):
        barrier.wait(timeout=20)
        return asyncio.run(service.remember(tokens["a"], payload()))

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(write, range(20)))
    assert all(result == results[0] for result in results)
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_scope_and_revocation_are_rechecked_even_on_replay(env):
    service, registry, tokens, _ = env
    await service.remember(tokens["a"], payload())
    registry.revoke(tokens["a"])
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload())
    assert exc.value.code == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_explicit_supersede_requires_pointer_and_hides_other_projects(env):
    service, _, tokens, _ = env
    old = await service.remember(tokens["b"], payload())
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload(supersedes_id=old["memory_id"]))
    assert exc.value.code == "INVALID_ARGUMENT"
    pointer = dict(source_repo="https://example.com/project", source_path="docs/design.md", source_rev="a" * 40)
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload(supersedes_id=old["memory_id"], **pointer))
    assert exc.value.code == "NOT_FOUND_OR_FORBIDDEN"


@pytest.mark.asyncio
async def test_replay_precedes_superseded_target_existence_check(env):
    service, _, tokens, _ = env
    pointer = dict(source_repo="https://example.com/project", source_path="docs/design.md", source_rev="a" * 40)
    old = await service.remember(tokens["a"], payload(**pointer))
    request = payload(
        "replacement",
        fact_claim="The gateway now uses blue deployment configuration on port 8018.",
        supersedes_id=old["memory_id"],
        **dict(pointer, source_rev="b" * 40),
    )
    replaced = await service.remember(tokens["a"], request)
    assert replaced["superseded"]
    store(env).delete_ids([old["memory_id"]], tenant_id="t", user_id="u")
    assert await service.remember(tokens["a"], request) == replaced


@pytest.mark.asyncio
async def test_core_quality_and_secret_rules_are_not_bypassed(env):
    service, _, tokens, _ = env
    for request in (
        payload(memory_type="procedure_rule"),
        payload(fact_claim="The production API token is sk-" + "abcdef1234567890" * 3),
    ):
        with pytest.raises(ToolError):
            await service.remember(tokens["a"], request)
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_tampered_project_identity_fails_closed(env):
    service, _, tokens, _ = env
    with store(env)._conn() as conn:
        conn.execute("UPDATE project_identity SET project_id='other'")
    with pytest.raises(ToolError) as exc:
        await service.recall(tokens["a"], {"query": "amber"})
    assert exc.value.code == "PROJECT_BINDING_INVALID"


@pytest.mark.asyncio
async def test_project_reads_never_probe_caller_source_repository(env, monkeypatch):
    import strata_memory.pipeline.recall as recall_module

    service, _, tokens, _ = env
    calls = []

    def probe(**kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(recall_module, "detect_pointer_staleness", probe)
    pointer = dict(source_repo="/synthetic/private/repository", source_path="docs/private.md", source_rev="a" * 40)
    result = await service.remember(tokens["a"], payload(**pointer))
    recalled = await service.recall(tokens["a"], {"query": "amber"})
    expanded = service.get(tokens["a"], {"memory_id": result["memory_id"]})
    assert calls == []
    assert recalled["source_verification"] == "not_checked"
    assert expanded["source_verification"] == "not_checked"


@pytest.mark.asyncio
async def test_deduplicated_result_reports_actual_stored_type(env):
    service, _, tokens, _ = env
    original = await service.remember(tokens["a"], payload())
    request = payload("same-text-other-type", memory_type="user_preference")
    result = await service.remember(tokens["a"], request)
    assert result["memory_id"] == original["memory_id"]
    assert result["deduplicated"]
    assert result["memory_type"] == service.get(tokens["a"], {"memory_id": original["memory_id"]})["memory_type"]
    assert await service.remember(tokens["a"], request) == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("source_repo", "https://user:syntheticPassword123@example.test/repo"),
        ("source_rev", "sk-" + "abcdef1234567890" * 3),
    ],
)
async def test_source_metadata_secrets_are_rejected_without_echo_or_storage(env, field, value):
    service, _, tokens, _ = env
    pointer = dict(source_repo="https://example.com/repo", source_path="docs/design.md", source_rev="a" * 40)
    pointer[field] = value
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload(**pointer))
    assert exc.value.code == "SECRET_DETECTED"
    assert value not in str(exc.value.to_dict())
    with store(env)._conn() as conn:
        for table in ("memories", "audit_log", "idempotency_ledger"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
