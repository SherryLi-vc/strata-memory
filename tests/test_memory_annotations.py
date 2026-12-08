"""Structured reasons are atomic, private, and compatible with old replay keys."""

import hashlib
import json
import sqlite3

import pytest

from strata_memory.application.project_memory import _remember_args
from strata_memory.governance import ToolError
from strata_memory.storage.truth_store import TruthStore
from tests.test_project_memory import env as env
from tests.test_project_memory import payload, store

META = dict(
    reason="Deployment must avoid the legacy listener.",
    source={"kind": "issue_comment", "ref": "issue:42"},
    context_tags=["gateway"],
)


async def test_metadata_roundtrip_dedup_conflict_and_delete(env):
    service, _, tokens, _ = env
    request = payload(**META)
    first = await service.remember(tokens["a"], request)
    detail = service.get(tokens["a"], {"memory_id": first["memory_id"]})
    for key, value in META.items():
        assert detail[key] == value
    assert detail["status"] == "active"
    assert detail["updated_at"]
    assert await service.remember(tokens["a"], request) == first
    assert (await service.remember(tokens["a"], payload("second", **META)))["deduplicated"]
    before = store(env).get_by_id(first["memory_id"])
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("conflict", **dict(META, reason="Changed rationale.")))
    assert exc.value.code == "CONFLICT_REQUIRES_REVIEW"
    assert store(env).get_by_id(first["memory_id"]) == before
    service.forget(tokens["a"], {"memory_id": first["memory_id"]})
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memory_annotations").fetchone()[0] == 0
        assert META["reason"] not in str([tuple(r) for r in conn.execute("SELECT * FROM idempotency_ledger")])


async def test_metadata_failure_rolls_back_all(env, monkeypatch):
    from strata_memory.storage import project_state

    service, _, tokens, _ = env

    def fail(*args):
        raise RuntimeError("injected ledger failure")

    monkeypatch.setattr(project_state, "record_request", fail)
    with pytest.raises(RuntimeError):
        await service.remember(tokens["a"], payload(**META))
    with store(env)._conn() as conn:
        for table in ("memories", "memory_annotations", "audit_log", "idempotency_ledger"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


async def test_old_request_hash_compatible_and_missing_annotations_conflict(env):
    service, _, tokens, _ = env
    original = _remember_args(payload())
    args = dict(
        memory_type="factual_truth",
        fact_claim=payload()["fact_claim"],
        confidence_score=0.95,
        source_repo=None,
        source_path=None,
        source_rev=None,
        source_anchor=None,
        source_hash=None,
        source_doc_id=None,
        supersedes_id=None,
    )
    # Freeze the actual previous-version canonical keys rather than deriving new metadata defaults.
    from strata_memory.governance.source_pointer import ALL_POINTER_KEYS

    args = {
        k: v
        for k, v in args.items()
        if k in {"memory_type", "fact_claim", "confidence_score", "supersedes_id"} | set(ALL_POINTER_KEYS)
    }
    for field in ALL_POINTER_KEYS:
        args[field] = None
    assert (
        original[1]
        == hashlib.sha256(
            json.dumps(args, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
    )
    first = await service.remember(tokens["a"], payload())
    assert await service.remember(tokens["a"], payload()) == first
    with pytest.raises(ToolError) as exc:
        await service.remember(tokens["a"], payload("new-metadata", **META))
    assert exc.value.code == "CONFLICT_REQUIRES_REVIEW"


@pytest.mark.parametrize(
    "metadata",
    [
        dict(reason=""),
        dict(source={"kind": "unknown", "ref": "x"}),
        dict(context_tags=["x"] * 11),
        dict(reason="sk-" + "abcdef1234567890" * 3),
    ],
)
async def test_invalid_metadata_cannot_write(env, metadata):
    service, _, tokens, _ = env
    with pytest.raises(ToolError):
        await service.remember(tokens["a"], payload(**metadata))
    with store(env)._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0


def test_schema4_upgrade_preserves_old_fact(tmp_path):
    from tests.test_project_transactions import legacy_db

    path = tmp_path / "v4.db"
    legacy_db(path, version=4)
    upgraded = TruthStore(path)
    assert upgraded.get_by_id("old")["fact_claim"] == "Original amber fact"
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()[0] == "5"
        assert conn.execute("SELECT count(*) FROM memory_annotations").fetchone()[0] == 0
