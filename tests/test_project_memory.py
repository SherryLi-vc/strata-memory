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


def test_local_requires_verified_exclusive_backend(env, tmp_path):
    from strata_memory.application.local_semantic import LocalProjectEncoder
    from strata_memory.application.project_memory import ProjectMemoryService

    (tmp_path / "tokenizer.json").write_text("{}")
    with pytest.raises(ValueError, match="INVALID_LOCAL_ASSET"):
        LocalProjectEncoder(tmp_path)
    with pytest.raises(ValueError, match="INVALID_LOCAL_ENCODER"):
        ProjectMemoryService(env[1], local_semantic=object())
    with pytest.raises(ValueError, match="INVALID_LOCAL_ENCODER"):
        ProjectMemoryService(env[1], local_semantic=object.__new__(LocalProjectEncoder), remote_semantic=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["normal", "forget", "revoke", "busy", "error", "foreign", "partial", "nan"])
async def test_local_delivery(env, action):
    from strata_memory.application.local_semantic import LocalProjectEncoder
    from strata_memory.application.project_memory import ProjectMemoryService

    writer, registry, tokens, _ = env
    reader = registry.issue_credential("a", allowed_ops=["recall"], expires_at=time.time() + 3600)
    mid = (await writer.remember(tokens["a"], payload()))["memory_id"]
    other = (await writer.remember(tokens["b"], payload()))["memory_id"]
    encoder = object.__new__(LocalProjectEncoder)
    seen = []

    def score(query, passages):
        seen.extend(passages)
        if action == "revoke":
            registry.revoke(reader)
        if action == "forget":
            writer.forget(tokens["a"], {"memory_id": mid})
        if action == "busy":
            return None
        if action == "error":
            raise RuntimeError("private model error")
        if action == "partial":
            return ()
        return ((other if action == "foreign" else mid, float("nan") if action == "nan" else 0.9),)

    encoder.scores = score
    service = ProjectMemoryService(registry, local_semantic=encoder)
    call = service.recall(reader, {"query": "网关端口"})
    if action == "revoke":
        with pytest.raises(ToolError):
            await call
        return
    result = await call
    assert seen == [(mid, payload()["fact_claim"])]
    assert result["semantic"]["sent_requests"] == 0
    assert "private model error" not in json.dumps(result)
    if action == "normal":
        assert result["hits"][0]["id"] == mid
        assert result["semantic"]["state"] == "used"
    else:
        reason = {"forget": "SNAPSHOT_CHANGED", "busy": "LOCAL_BUSY"}.get(action, "LOCAL_UNAVAILABLE")
        assert result["semantic"]["reason"] == reason
        assert not result["hits"]


def test_project_semantic_only_suppresses_weak_lexical_noise():
    from strata_memory.pipeline.lexical import lexical_scores

    docs = [("noise", "恢复时 should"), ("match", "如何翻页")]
    query = "翻页时 should retry"
    assert lexical_scores(query, docs)["noise"] > 0
    scores = lexical_scores(query, docs, strong_terms_only=True)
    assert scores["noise"] == 0 < scores["match"]
    assert lexical_scores("时", docs, strong_terms_only=True)["noise"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("normalized_first", [False, True])
async def test_absent_annotation_digests_replay_bidirectionally_without_ledger_conversion(env, normalized_first):
    from strata_memory.application.project_memory import ProjectMemoryService, _remember_args

    service, registry, tokens, _ = env
    bare = payload("lost-ack")
    normalized = payload("lost-ack", reason=None, source=None, context_tags=[])
    first_request, replay_request = (normalized, bare) if normalized_first else (bare, normalized)
    assert _remember_args(bare)[1] != _remember_args(normalized)[1]
    first = await service.remember(tokens["a"], first_request)
    with store(env)._conn() as conn:
        before = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())
        before_counts = {
            table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("memories", "audit_log", "idempotency_ledger")
        }
    before_fts = store(env).fts_search("amber", tenant_id="t", user_id="u")

    restarted = ProjectMemoryService(registry)
    assert await restarted.remember(tokens["a"], replay_request) == first

    with store(env)._conn() as conn:
        after = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())
        after_counts = {
            table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("memories", "audit_log", "idempotency_ledger")
        }
    assert after == before
    assert after["payload_digest"] == _remember_args(first_request)[1]
    assert after_counts == before_counts == {"memories": 1, "audit_log": 1, "idempotency_ledger": 1}
    assert store(env).fts_search("amber", tenant_id="t", user_id="u") == before_fts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "annotation",
    [
        {"reason": "A substantive operator reason."},
        {"source": {"kind": "manual", "ref": "docs/runbook.md"}},
        {"context_tags": ["gateway"]},
    ],
)
async def test_absent_annotation_replay_never_accepts_substantive_metadata(env, annotation):
    from strata_memory.application.project_memory import _remember_args

    service, _, tokens, _ = env
    first_request = payload("lost-ack")
    first = await service.remember(tokens["a"], first_request)
    with store(env)._conn() as conn:
        before = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())

    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("lost-ack", **annotation))
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"
    with store(env)._conn() as conn:
        assert dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone()) == before
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 1
    assert before["payload_digest"] == _remember_args(first_request)[1]
    assert service.get(tokens["a"], {"memory_id": first["memory_id"]})["reason"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"fact_claim": "The API gateway uses blue deployment configuration on port 8018."},
        {"confidence_score": 0.5},
        {"source_path": "docs/changed.md"},
    ],
)
async def test_absent_annotation_replay_still_detects_changed_canonical_fields(env, change):
    service, _, tokens, _ = env
    first = await service.remember(tokens["a"], payload("lost-ack", reason=None, source=None, context_tags=[]))
    with store(env)._conn() as conn:
        before = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())

    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("lost-ack", **change))
    assert exc.value.code == "IDEMPOTENCY_CONFLICT"
    with store(env)._conn() as conn:
        assert dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone()) == before
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 1
    assert service.get(tokens["a"], {"memory_id": first["memory_id"]})["fact_claim"] == payload()["fact_claim"]


@pytest.mark.asyncio
async def test_compatible_replay_after_deletion_preserves_tombstone_and_deleted_ledger(env):
    service, _, tokens, _ = env
    first = await service.remember(tokens["a"], payload("lost-ack"))
    assert service.forget(tokens["a"], {"memory_id": first["memory_id"]})["deleted_count"] == 1
    with store(env)._conn() as conn:
        before_ledger = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())
        before_tombstone = dict(conn.execute("SELECT * FROM memory_tombstones").fetchone())

    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("lost-ack", reason=None, source=None, context_tags=[]))
    assert exc.value.code == "MEMORY_DELETED"
    with store(env)._conn() as conn:
        assert dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone()) == before_ledger
        assert dict(conn.execute("SELECT * FROM memory_tombstones").fetchone()) == before_tombstone
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0
    assert before_ledger["state"] == "deleted"
    assert before_ledger["response_json"] == "{}"


@pytest.mark.asyncio
async def test_absent_annotation_replay_remains_scoped_to_binding(env):
    from strata_memory.application.project_memory import _remember_args

    service, _, tokens, _ = env
    bare = payload("shared-operation")
    normalized = payload("shared-operation", reason=None, source=None, context_tags=[])
    first_a = await service.remember(tokens["a"], bare)
    first_b = await service.remember(tokens["b"], normalized)
    assert first_a["memory_id"] != first_b["memory_id"]
    with store(env, "a")._conn() as conn:
        before_a = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())
    with store(env, "b")._conn() as conn:
        before_b = dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone())
    assert before_a["payload_digest"] == _remember_args(bare)[1]
    assert before_b["payload_digest"] == _remember_args(normalized)[1]

    assert await service.remember(tokens["a"], normalized) == first_a
    assert await service.remember(tokens["b"], bare) == first_b
    for name, before in (("a", before_a), ("b", before_b)):
        with store(env, name)._conn() as conn:
            assert dict(conn.execute("SELECT * FROM idempotency_ledger").fetchone()) == before
            assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_compatible_supersede_replay_does_not_revalidate_deleted_target(env):
    service, _, tokens, _ = env
    pointer = dict(source_repo="https://example.com/project", source_path="docs/design.md", source_rev="a" * 40)
    old = await service.remember(tokens["a"], payload("target", **pointer))
    replacement = payload(
        "replacement",
        fact_claim="The gateway now uses blue deployment configuration on port 8018.",
        supersedes_id=old["memory_id"],
        reason=None,
        source=None,
        context_tags=[],
        **dict(pointer, source_rev="b" * 40),
    )
    replaced = await service.remember(tokens["a"], replacement)
    assert replaced["superseded"]
    with store(env)._conn() as conn:
        before = dict(
            conn.execute("SELECT * FROM idempotency_ledger WHERE memory_id=?", (replaced["memory_id"],)).fetchone()
        )
    store(env).delete_ids([old["memory_id"]], tenant_id="t", user_id="u")
    replay = dict(replacement)
    for field in ("reason", "source", "context_tags"):
        replay.pop(field)

    assert await service.remember(tokens["a"], replay) == replaced
    with store(env)._conn() as conn:
        after = dict(
            conn.execute("SELECT * FROM idempotency_ledger WHERE memory_id=?", (replaced["memory_id"],)).fetchone()
        )
    assert after == before


@pytest.mark.asyncio
async def test_new_key_normalized_metadata_still_requires_dedup_review(env):
    service, _, tokens, _ = env
    await service.remember(tokens["a"], payload("first-key"))
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("second-key", reason=None, source=None, context_tags=[]))
    assert exc.value.code == "CONFLICT_REQUIRES_REVIEW"
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM idempotency_ledger").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_scope_recheck23_direct_reads_consume_one_unbound_permit(env, monkeypatch):
    from strata_memory.remote.delivery import ReadDelivery

    service, registry, tokens, _ = env
    original = ReadDelivery.release_local
    permits = []

    def checked(delivery, live_registry, token):
        permits.append(delivery)
        return original(delivery, live_registry, token)

    monkeypatch.setattr(ReadDelivery, "release_local", checked)
    empty = await service.recall(tokens["a"], {"query": "amber"})
    created = await service.remember(tokens["a"], payload())
    detail = service.get(tokens["a"], {"memory_id": created["memory_id"]})
    recalled = await service.recall(tokens["a"], {"query": "amber port 8017"})

    assert empty["hit_count"] == 0
    assert detail["memory_id"] == created["memory_id"]
    assert recalled["hit_count"] == 1
    assert len(permits) == 3
    assert all(permit.used and permit.projection is None and permit.candidates is None for permit in permits)
    for permit in permits:
        with pytest.raises(ValueError):
            original(permit, registry, tokens["a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "recall"])
@pytest.mark.parametrize("change", ["mutate", "policy", "revoke", "delete"])
async def test_scope_recheck23_direct_read_refuses_changes_before_release(env, monkeypatch, operation, change):
    from strata_memory.remote.delivery import ReadDelivery

    service, registry, tokens, _ = env
    created = await service.remember(tokens["a"], payload())
    reader = registry.issue_credential("a", allowed_ops=["get", "recall"], expires_at=time.time() + 3600)
    original = ReadDelivery.release_local
    permits = []

    def change_then_release(delivery, live_registry, token):
        permits.append(delivery)
        if change == "mutate":
            with store(env)._conn() as conn:
                conn.execute(
                    "UPDATE memories SET fact_claim='changed after capture' WHERE id=?", (created["memory_id"],)
                )
        elif change == "policy":
            permissions = ["remember", "get", "recall", "forget"]
            permissions.remove(operation)
            registry.set_policy("a", allowed_ops=permissions, expires_at=time.time() + 3600)
        elif change == "revoke":
            registry.revoke(reader)
        else:
            with registry._conn() as conn:
                conn.execute("DELETE FROM credentials")
        return original(delivery, live_registry, token)

    monkeypatch.setattr(ReadDelivery, "release_local", change_then_release)
    with pytest.raises(ToolError) as exc:
        if operation == "get":
            service.get(reader, {"memory_id": created["memory_id"]})
        else:
            await service.recall(reader, {"query": "amber port 8017"})
    assert exc.value.code == "NOT_FOUND_OR_FORBIDDEN"
    assert "changed after capture" not in str(exc.value.to_dict())
    assert len(permits) == 1 and permits[0].used
    with pytest.raises(ValueError):
        original(permits[0], registry, reader)


@pytest.mark.asyncio
async def test_scope_recheck23_module_pin_is_copied_and_restricts_every_operation(env):
    from strata_memory.algorithms.contracts import Scope
    from strata_memory.application.project_memory import ProjectMemoryService

    _, registry, tokens, _ = env
    scope = Scope(tenant_id="t", user_id="u", binding_id="a", project_id="a", memory_space_id="shared", module_id="a")
    service = ProjectMemoryService(registry, module_scope=scope)
    request = payload("module-replay")
    created = await service.remember(tokens["a"], request)
    object.__setattr__(scope, "project_id", "b")

    # The pin is detached from later mutation of the bootstrap DTO, including replay.
    assert await service.remember(tokens["a"], request) == created
    failures = []
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["b"], request)
    failures.append(exc.value.to_dict())
    with pytest.raises(ToolError) as exc:
        await service.recall(tokens["b"], {"query": "amber"})
    failures.append(exc.value.to_dict())
    with pytest.raises(ToolError) as exc:
        service.get(tokens["b"], {"memory_id": created["memory_id"]})
    failures.append(exc.value.to_dict())
    with pytest.raises(ToolError) as exc:
        service.forget(tokens["b"], {"memory_id": created["memory_id"]})
    failures.append(exc.value.to_dict())

    assert failures == [failures[0]] * 4
    assert failures[0]["error_code"] == "NOT_FOUND_OR_FORBIDDEN"
    assert service.get(tokens["a"], {"memory_id": created["memory_id"]})["memory_id"] == created["memory_id"]
    with store(env, "b")._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_scope_recheck23_module_scope_requires_exact_validated_dto_and_no_semantic(env):
    from strata_memory.algorithms.contracts import Scope
    from strata_memory.application.project_memory import ProjectMemoryService

    _, registry, tokens, _ = env
    fields = dict(tenant_id="t", user_id="u", binding_id="a", project_id="a", memory_space_id="shared")
    for candidate in (fields, Scope(**fields), Scope(**fields, module_id="b")):
        with pytest.raises(ValueError):
            ProjectMemoryService(registry, module_scope=candidate)
    scope = Scope(**fields, module_id="a")
    for backend in ("local_semantic", "remote_semantic"):
        with pytest.raises(ValueError, match="MODULE_SEMANTIC_UNSUPPORTED"):
            ProjectMemoryService(registry, module_scope=scope, **{backend: object()})

    service = ProjectMemoryService(registry, module_scope=scope)
    for arguments in (
        {"query": "amber", "module_scope": fields},
        {"query": "amber", "scope": fields},
        {"query": "amber", "module_id": "a"},
    ):
        with pytest.raises(ToolError) as exc:
            await service.recall(tokens["a"], arguments)
        assert exc.value.code == "INVALID_ARGUMENT"


def test_scope_recheck23_local_release_rejects_forged_bound_or_semantic_reads(env):
    from strata_memory.remote.delivery import ReadDelivery

    _, registry, tokens, _ = env
    binding = registry.authorize(tokens["a"], "get")
    with pytest.raises(ValueError):
        ReadDelivery("get", None).release_local(registry, tokens["a"])

    delivery = ReadDelivery("get", None)
    truth = store(env)
    with truth.transaction():
        delivery.capture(binding, truth, {"memory_id": None})
    delivery.projection = b"bound-http-projection"
    with pytest.raises(ValueError):
        delivery.release_local(registry, tokens["a"])
    delivery.projection = None
    delivery.candidates = ()
    with pytest.raises(ValueError):
        delivery.release_local(registry, tokens["a"])
    delivery.candidates = None
    delivery.signature = b"forged-snapshot"
    with pytest.raises(ValueError):
        delivery.release_local(registry, tokens["a"])
    assert delivery.used
    with pytest.raises(ValueError):
        delivery.release_local(registry, tokens["a"])
