"""Forget must preserve exact tenant, principal, and session identities."""

from __future__ import annotations

from pathlib import Path

import pytest

import strata_memory.pipeline.forget as forget_pipeline
from strata_memory.governance import ToolError
from strata_memory.pipeline.forget import forget_memories
from strata_memory.storage.truth_store import TruthStore


def _insert(
    store: TruthStore,
    key: str,
    *,
    tenant_id: str = "tenant",
    user_id: str = " alice ",
    session_id: str = "session",
) -> dict:
    return store.insert_memory(
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        memory_type="factual_truth",
        fact_claim=f"Unique exact-scope fixture {key}.",
        content_hash=f"exact-scope-{key}",
        confidence=0.9,
    )


def _assert_call_scopes(calls: list[dict], *, user_id: str, tenant_id: str, session_id: str) -> None:
    assert calls
    for call in calls:
        assert call["user_id"] == user_id
        assert call["tenant_id"] == tenant_id
        if "session_id" in call:
            assert call["session_id"] == session_id


def _forget_audit(store: TruthStore) -> list[dict]:
    with store._conn() as conn:
        rows = conn.execute(
            "SELECT tenant_id, user_id, session_id, target FROM audit_log WHERE action='forget_memory' ORDER BY id"
        ).fetchall()
    return [dict(row) for row in rows]


def test_padded_principal_scope_survives_preview_and_every_confirm_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    store = TruthStore(tmp_path / "truth.db")
    plain = _insert(store, "plain", user_id="alice")
    padded = _insert(store, "padded")
    other_tenant = _insert(store, "other-tenant", tenant_id="other")

    count_calls = []
    find_calls = []
    chain_calls = []
    delete_calls = []
    cleanup_calls = []
    audit_calls = []

    original_count = store.count_memories_for_forget
    original_find = store.find_memories_for_forget
    original_chain = store.supersede_chain
    original_delete = store.delete_ids
    original_cleanup = forget_pipeline.cleanup_projections
    original_audit = store.audit

    def count(**kwargs):
        count_calls.append(kwargs)
        return original_count(**kwargs)

    def find(**kwargs):
        find_calls.append(kwargs)
        return original_find(**kwargs)

    def chain(memory_id, **kwargs):
        chain_calls.append({"memory_id": memory_id, **kwargs})
        return original_chain(memory_id, **kwargs)

    def delete(ids, **kwargs):
        delete_calls.append({"ids": ids, **kwargs})
        return original_delete(ids, **kwargs)

    def cleanup(actual_store, **kwargs):
        assert actual_store is store
        cleanup_calls.append(kwargs)
        return original_cleanup(actual_store, **kwargs)

    def audit(action, **kwargs):
        if action == "forget_memory":
            audit_calls.append(kwargs)
        return original_audit(action, **kwargs)

    monkeypatch.setattr(store, "count_memories_for_forget", count)
    monkeypatch.setattr(store, "find_memories_for_forget", find)
    monkeypatch.setattr(store, "supersede_chain", chain)
    monkeypatch.setattr(store, "delete_ids", delete)
    monkeypatch.setattr(forget_pipeline, "cleanup_projections", cleanup)
    monkeypatch.setattr(store, "audit", audit)

    preview = forget_memories(
        store=store,
        tenant_id="tenant",
        user_id=" alice ",
        match_all=True,
        confirm=False,
    )

    assert preview["error_code"] == "CONFIRMATION_REQUIRED"
    assert preview["matched_ids"] == [padded["id"]]
    assert preview["total"] == 1
    assert store.get_by_id(padded["id"]) is not None
    assert not chain_calls
    assert not delete_calls
    assert not cleanup_calls
    assert not audit_calls

    confirmed = forget_memories(
        store=store,
        tenant_id="tenant",
        user_id=" alice ",
        match_all=True,
        confirm=True,
    )

    assert confirmed["status"] == "ok"
    assert confirmed["deleted_ids"] == [padded["id"]]
    assert confirmed["user_id"] == " alice "
    assert confirmed["tenant_id"] == "tenant"
    assert store.get_by_id(padded["id"]) is None
    assert store.get_by_id(plain["id"]) is not None
    assert store.get_by_id(other_tenant["id"]) is not None

    expected = {"user_id": " alice ", "tenant_id": "tenant", "session_id": ""}
    _assert_call_scopes(count_calls, **expected)
    _assert_call_scopes(find_calls, **expected)
    _assert_call_scopes(chain_calls, **expected)
    _assert_call_scopes(delete_calls, **expected)
    assert len(count_calls) == 3  # preview, confirmation total, and remaining count
    assert len(find_calls) == 2
    assert [call["memory_id"] for call in chain_calls] == [padded["id"]]
    assert [call["ids"] for call in delete_calls] == [[padded["id"]]]
    assert cleanup_calls == [{"tenant_id": "tenant", "user_id": " alice "}]
    assert len(audit_calls) == 1
    assert audit_calls[0]["tenant_id"] == "tenant"
    assert audit_calls[0]["user_id"] == " alice "
    assert audit_calls[0]["session_id"] == ""
    assert _forget_audit(store) == [
        {
            "tenant_id": "tenant",
            "user_id": " alice ",
            "session_id": "",
            "target": padded["id"],
        }
    ]


@pytest.mark.parametrize("selected_session", ["a", " a ", " "])
def test_each_nonempty_session_is_an_exact_literal(tmp_path: Path, selected_session: str):
    store = TruthStore(tmp_path / "truth.db")
    rows = {
        session: _insert(
            store,
            f"session-{index}",
            user_id="alice",
            session_id=session,
        )
        for index, session in enumerate(("a", " a ", " ", ""))
    }
    other_tenant = _insert(
        store,
        "session-other-tenant",
        tenant_id="other",
        user_id="alice",
        session_id=selected_session,
    )
    target = rows[selected_session]

    preview = forget_memories(
        store=store,
        tenant_id="tenant",
        user_id="alice",
        session_id=selected_session,
        include_chain=False,
    )
    assert preview["error_code"] == "CONFIRMATION_REQUIRED"
    assert preview["matched_ids"] == [target["id"]]
    assert preview["total"] == 1
    assert store.get_by_id(target["id"]) is not None

    confirmed = forget_memories(
        store=store,
        tenant_id="tenant",
        user_id="alice",
        session_id=selected_session,
        include_chain=False,
        confirm=True,
    )
    assert confirmed["deleted_ids"] == [target["id"]]
    assert store.get_by_id(target["id"]) is None
    for session, row in rows.items():
        if session != selected_session:
            assert store.get_by_id(row["id"]) is not None
    assert store.get_by_id(other_tenant["id"]) is not None
    assert _forget_audit(store)[0]["session_id"] == selected_session


def test_empty_default_session_means_no_session_filter(tmp_path: Path):
    store = TruthStore(tmp_path / "truth.db")
    rows = [
        _insert(store, f"unfiltered-{index}", user_id="alice", session_id=session)
        for index, session in enumerate(("", " ", "a", " a "))
    ]
    padded_principal = _insert(store, "unfiltered-other-user", session_id="")

    with pytest.raises(ToolError) as error:
        forget_memories(store=store, tenant_id="tenant", user_id="alice", session_id="")
    assert error.value.code == "MISSING_FILTER"

    preview = forget_memories(
        store=store,
        tenant_id="tenant",
        user_id="alice",
        session_id="",
        match_all=True,
        include_chain=False,
    )
    assert set(preview["matched_ids"]) == {row["id"] for row in rows}

    confirmed = forget_memories(
        store=store,
        tenant_id="tenant",
        user_id="alice",
        session_id="",
        match_all=True,
        include_chain=False,
        confirm=True,
    )
    assert set(confirmed["deleted_ids"]) == {row["id"] for row in rows}
    assert all(store.get_by_id(row["id"]) is None for row in rows)
    assert store.get_by_id(padded_principal["id"]) is not None


def test_id_ownership_and_deletion_use_the_exact_principal(tmp_path: Path):
    store = TruthStore(tmp_path / "truth.db")
    padded = _insert(store, "id-padded")
    plain = _insert(store, "id-plain", user_id="alice")
    other_tenant = _insert(store, "id-other-tenant", tenant_id="other")

    denied = (
        ("alice", "tenant", padded["id"]),
        (" alice ", "tenant", plain["id"]),
        (" alice ", "other", padded["id"]),
    )
    for user_id, tenant_id, memory_id in denied:
        with pytest.raises(ToolError) as error:
            forget_memories(
                store=store,
                tenant_id=tenant_id,
                user_id=user_id,
                memory_id=memory_id,
                confirm=True,
            )
        assert error.value.code == "SCOPE_VIOLATION"
        assert store.get_by_id(memory_id) is not None

    confirmed = forget_memories(
        store=store,
        tenant_id="tenant",
        user_id=" alice ",
        memory_id=padded["id"],
        confirm=True,
    )
    assert confirmed["deleted_ids"] == [padded["id"]]
    assert confirmed["user_id"] == " alice "
    assert store.get_by_id(padded["id"]) is None
    assert store.get_by_id(plain["id"]) is not None
    assert store.get_by_id(other_tenant["id"]) is not None
    assert _forget_audit(store)[0]["user_id"] == " alice "


@pytest.mark.parametrize("blank_user", ["", " ", "\t\n"])
def test_blank_only_principal_is_still_rejected(tmp_path: Path, blank_user: str):
    store = TruthStore(tmp_path / "truth.db")
    row = _insert(store, "blank-user", user_id="alice")

    with pytest.raises(ToolError) as error:
        forget_memories(
            store=store,
            tenant_id="tenant",
            user_id=blank_user,
            match_all=True,
            confirm=True,
        )
    assert error.value.code == "MISSING_USER_ID"
    assert store.get_by_id(row["id"]) is not None
    assert _forget_audit(store) == []
