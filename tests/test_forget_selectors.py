"""Forget deletion intent must be unambiguous before any target lookup."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from strata_memory.governance import ToolError
from strata_memory.ops.projection import dump_markdown_projection
from strata_memory.pipeline.forget import forget_memories
from strata_memory.storage.sqlite_vectors import SqliteVectorStore
from strata_memory.storage.truth_store import TruthStore

_EXPECTED_CONFLICT = {
    "status": "error",
    "error_code": "CONFLICTING_SELECTORS",
    "message": "Use exactly one deletion selector mode; blank supplied selectors are invalid.",
    "how_to_fix": (
        "Retry with a nonblank memory_id and no filters, or omit memory_id and pass "
        "memory_type, layer, session_id, query, or match_all=true."
    ),
    "retry_safe": False,
    "fields": {},
}

_MIXED_FILTERS = (
    {"memory_type": "factual_truth"},
    {"layer": "L0"},
    {"session_id": "session-private"},
    {"query": "Amber"},
    {"match_all": True},
    {"memory_type": " \t"},
    {"layer": "\n"},
    {"session_id": "  "},
    {"query": "\t\n"},
)


def _insert_chain(store: TruthStore, user_id: str = "alice") -> tuple[dict, dict]:
    older = store.insert_memory(
        tenant_id="",
        user_id=user_id,
        session_id="session-private",
        memory_type="factual_truth",
        fact_claim="Amber selector chain older private value.",
        content_hash=f"{user_id}-selector-old",
        confidence=0.9,
    )
    newer = store.insert_memory(
        tenant_id="",
        user_id=user_id,
        session_id="session-private",
        memory_type="factual_truth",
        fact_claim="Amber selector chain newer private value.",
        content_hash=f"{user_id}-selector-new",
        confidence=0.95,
        supersedes_id=older["id"],
    )
    return older, newer


def _projection_files(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _state_snapshot(store: TruthStore, chroma: SqliteVectorStore, projection_root: Path) -> dict:
    with store._conn() as conn:
        memories = [tuple(row) for row in conn.execute("SELECT * FROM memories ORDER BY id")]
        audit = [tuple(row) for row in conn.execute("SELECT * FROM audit_log ORDER BY id")]
        fts = [tuple(row) for row in conn.execute("SELECT * FROM memories_fts ORDER BY id")]
    with sqlite3.connect(chroma.db_path) as conn:
        vectors = [tuple(row) for row in conn.execute("SELECT * FROM vectors ORDER BY id")]
    registry = store.db_path.with_name(f"{store.db_path.name}.projection_registry.json")
    return {
        "memories": memories,
        "audit": audit,
        "fts": fts,
        "vectors": vectors,
        "projection": _projection_files(projection_root),
        "projection_registry": registry.read_bytes(),
    }


@pytest.fixture
def selector_state(tmp_path: Path):
    store = TruthStore(tmp_path / "truth" / "strata.db")
    chroma = SqliteVectorStore(tmp_path / "vectors")
    older, newer = _insert_chain(store)
    other_user = store.insert_memory(
        tenant_id="",
        user_id="bob",
        session_id="bob-session",
        memory_type="factual_truth",
        fact_claim="Bob owns this separate selector fixture.",
        content_hash="bob-selector",
        confidence=0.9,
    )
    store.audit(
        "commit_memory",
        user_id="alice",
        session_id="session-private",
        target=newer["id"],
        after=newer["fact_claim"],
        summary="selector fixture audit sentinel",
    )
    chroma.add(
        documents=[older["fact_claim"], newer["fact_claim"]],
        metadatas=[{"tenant_id": "", "user_id": "alice"}] * 2,
        ids=[older["id"], newer["id"]],
        embeddings=[[1.0, 0.0], [0.0, 1.0]],
    )
    projection_root = tmp_path / "published"
    dump_markdown_projection(store, projection_root, user_id="alice")

    snapshot = _state_snapshot(store, chroma, projection_root)
    assert len(snapshot["memories"]) == 3
    assert len(snapshot["fts"]) == 3
    assert len(snapshot["audit"]) == 1
    assert len(snapshot["vectors"]) == 2
    assert snapshot["projection"]
    assert snapshot["projection_registry"]

    yield store, chroma, projection_root, older, newer, other_user
    chroma.close()


def _forbid_target_lookup(monkeypatch: pytest.MonkeyPatch, store: TruthStore) -> None:
    def fail(*args, **kwargs):
        raise AssertionError("target selection or lookup occurred before selector validation")

    for method in (
        "get_by_id",
        "count_memories_for_forget",
        "find_memories_for_forget",
        "supersede_chain",
    ):
        monkeypatch.setattr(store, method, fail)


def _assert_conflict(error: pytest.ExceptionInfo, private_inputs: tuple[str, ...]) -> None:
    payload = error.value.to_dict()
    assert payload == _EXPECTED_CONFLICT
    serialized = str(payload)
    for value in private_inputs:
        if value.strip():
            assert value not in serialized


@pytest.mark.parametrize("include_chain", [False, True])
@pytest.mark.parametrize("confirm", [False, True])
def test_every_id_filter_combination_is_rejected_before_lookup(selector_state, monkeypatch, include_chain, confirm):
    store, chroma, projection_root, older, newer, _other_user = selector_state
    before = _state_snapshot(store, chroma, projection_root)
    _forbid_target_lookup(monkeypatch, store)

    for filters in _MIXED_FILTERS:
        with pytest.raises(ToolError) as error:
            forget_memories(
                store=store,
                chroma=chroma,
                user_id="alice",
                memory_id=newer["id"],
                confirm=confirm,
                include_chain=include_chain,
                **filters,
            )
        _assert_conflict(error, (older["id"], newer["id"], "session-private", "Amber"))

    assert _state_snapshot(store, chroma, projection_root) == before


@pytest.mark.parametrize(
    "filters",
    [
        {},
        {"query": "Amber"},
        {"match_all": True},
        {"session_id": " \t"},
    ],
)
def test_whitespace_only_id_fails_closed_even_with_confirmation(selector_state, monkeypatch, filters):
    store, chroma, projection_root, _older, _newer, _other_user = selector_state
    before = _state_snapshot(store, chroma, projection_root)
    _forbid_target_lookup(monkeypatch, store)

    with pytest.raises(ToolError) as error:
        forget_memories(
            store=store,
            chroma=chroma,
            user_id="alice",
            memory_id=" \t\n",
            confirm=True,
            **filters,
        )
    _assert_conflict(error, ("Amber", "session-private"))
    assert _state_snapshot(store, chroma, projection_root) == before


def test_nonexistent_and_other_user_ids_have_the_same_prelookup_error(selector_state, monkeypatch):
    store, chroma, projection_root, _older, _newer, other_user = selector_state
    before = _state_snapshot(store, chroma, projection_root)
    _forbid_target_lookup(monkeypatch, store)

    for memory_id in ("nonexistent-private-id", other_user["id"]):
        with pytest.raises(ToolError) as error:
            forget_memories(
                store=store,
                chroma=chroma,
                user_id="alice",
                memory_id=memory_id,
                session_id="wrong-session",
                query="wrong query",
                confirm=True,
            )
        _assert_conflict(error, (memory_id, "wrong-session", "wrong query"))

    assert _state_snapshot(store, chroma, projection_root) == before


def test_blank_filter_without_an_id_keeps_the_existing_missing_filter_error(selector_state):
    store, chroma, _projection_root, _older, _newer, _other_user = selector_state
    with pytest.raises(ToolError) as error:
        forget_memories(store=store, chroma=chroma, user_id="alice", query=" \t")
    assert error.value.code == "MISSING_FILTER"


def test_valid_id_only_deletion_is_unchanged(selector_state):
    store, chroma, projection_root, older, newer, other_user = selector_state
    result = forget_memories(
        store=store,
        chroma=chroma,
        user_id="alice",
        memory_id=newer["id"],
        include_chain=True,
    )

    assert result["status"] == "ok"
    assert set(result["deleted_ids"]) == {older["id"], newer["id"]}
    assert store.get_by_id(older["id"]) is None
    assert store.get_by_id(newer["id"]) is None
    assert store.get_by_id(other_user["id"]) is not None
    assert chroma.count() == 0
    assert not (projection_root / "projection/users/alice/factual_truth.md").exists()


def test_valid_filter_only_preview_and_confirmation_are_unchanged(selector_state):
    store, chroma, projection_root, older, newer, other_user = selector_state
    before = _state_snapshot(store, chroma, projection_root)
    preview = forget_memories(
        store=store,
        chroma=chroma,
        user_id="alice",
        session_id="session-private",
        confirm=False,
    )

    assert preview["error_code"] == "CONFIRMATION_REQUIRED"
    assert _state_snapshot(store, chroma, projection_root) == before

    deleted = forget_memories(
        store=store,
        chroma=chroma,
        user_id="alice",
        session_id="session-private",
        confirm=True,
        include_chain=True,
    )
    assert deleted["status"] == "ok"
    assert set(deleted["deleted_ids"]) == {older["id"], newer["id"]}
    assert store.get_by_id(other_user["id"]) is not None
    assert chroma.count() == 0
