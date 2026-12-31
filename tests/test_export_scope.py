"""EXPORT-SCOPE: export_memories carries the exact tenant/user/session scope.

Storage identity is exact. ``'alice'`` and ``' alice '`` are two principals and
``'a'``, ``' a '`` and ``' '`` are three sessions. The export pipeline must not
strip or collapse any of them on read: the same literal scope flows to
``TruthStore.export_page``, to the audit row and to the returned payload.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from strata_memory.governance import ToolError
from strata_memory.pipeline.export_json import EXPORT_FORMAT, export_memories
from strata_memory.storage.truth_store import TruthStore

# JSON v1 shape is frozen: the top-level keys of the payload and the keys of
# every exported memory item must not change with this fix.
PAYLOAD_KEYS = {
    "status",
    "message",
    "format",
    "exported_at",
    "scope",
    "count",
    "total",
    "offset",
    "limit",
    "remaining",
    "next_offset",
    "memories",
}
MEMORY_KEYS = {
    "id",
    "tenant_id",
    "user_id",
    "session_id",
    "memory_type",
    "fact_claim",
    "summary",
    "detail",
    "layer",
    "status",
    "confidence",
    "importance",
    "is_scratch",
    "entity",
    "supersedes_id",
    "superseded_by",
    "authority",
    "context_tags",
    "provenance",
    "created_at",
    "updated_at",
    "valid_from",
    "valid_to",
    "source_repo",
    "source_path",
    "source_rev",
    "source_anchor",
    "source_kind",
    "source_logic_key",
}


@pytest.fixture
def store(tmp_path: Path) -> TruthStore:
    # A real, temporary, on-disk TruthStore; no config, network or providers.
    return TruthStore(tmp_path / "palace" / "truth" / "strata.db")


def _insert(store: TruthStore, tag: str, *, user_id: str, tenant_id: str = "", session_id: str = "") -> dict:
    # Unique content_hash and claim: every fixture is an independent row,
    # never a supersede chain, so scope tests count exactly what was written.
    return store.insert_memory(
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        memory_type="factual_truth",
        fact_claim=f"{tag} keeps the gateway port 8017 locally.",
        content_hash=f"export-scope-{tag}",
        confidence=0.9,
    )


def _export_audit(store: TruthStore) -> list[dict]:
    with store._conn() as conn:
        rows = conn.execute(
            "SELECT tenant_id, user_id, session_id, target, summary FROM audit_log WHERE action='export_memories'"
        ).fetchall()
    return [dict(row) for row in rows]


def _ids(payload: dict) -> set[str]:
    return {item["id"] for item in payload["memories"]}


# ── default export and frozen v1 shape ─────────────────────────────────────


def test_default_export_keeps_v1_shape_and_user_scope(store: TruthStore) -> None:
    mine = _insert(store, "mine", user_id="alice")
    _insert(store, "other", user_id="bob")

    exported = export_memories(store=store, user_id="alice")

    assert set(exported) == PAYLOAD_KEYS
    assert exported["status"] == "ok"
    assert exported["format"] == EXPORT_FORMAT
    assert exported["scope"] == {"tenant_id": "", "user_id": "alice", "session_id": "", "include_archived": False}
    assert exported["count"] == 1
    assert exported["total"] == 1
    assert exported["offset"] == 0
    assert exported["limit"] == 500
    assert exported["remaining"] == 0
    assert exported["next_offset"] is None
    assert exported["message"] == "Exported 1 of 1 memories."
    assert _ids(exported) == {mine["id"]}
    assert exported["memories"][0]["user_id"] == "alice"
    assert set(exported["memories"][0]) == MEMORY_KEYS
    assert exported["memories"][0]["is_scratch"] is False


def test_export_page_receives_the_exact_scope(store: TruthStore) -> None:
    _insert(store, "pad", user_id=" alice ", tenant_id="acme", session_id=" a ")
    original = store.export_page
    calls: list[dict] = []

    def spy(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    with patch.object(store, "export_page", side_effect=spy):
        export_memories(store=store, user_id=" alice ", tenant_id="acme", session_id=" a ", limit=10, offset=2)

    assert calls == [
        {
            "user_id": " alice ",
            "tenant_id": "acme",
            "session_id": " a ",
            "include_archived": False,
            "limit": 10,
            "offset": 2,
        }
    ]


# ── principal padding is a different principal ─────────────────────────────


def test_principal_padding_is_a_distinct_principal(store: TruthStore) -> None:
    plain = _insert(store, "plain", user_id="alice")
    padded = _insert(store, "padded", user_id=" alice ")
    trailing = _insert(store, "trailing", user_id="alice ")
    assert len({plain["id"], padded["id"], trailing["id"]}) == 3
    assert plain["user_id"] == "alice"
    assert padded["user_id"] == " alice "

    for user_id, expected in (("alice", plain), (" alice ", padded), ("alice ", trailing)):
        exported = export_memories(store=store, user_id=user_id)
        assert exported["scope"]["user_id"] == user_id
        assert exported["count"] == 1
        assert exported["total"] == 1
        assert _ids(exported) == {expected["id"]}
        assert exported["memories"][0]["user_id"] == user_id

    audit = _export_audit(store)
    assert [row["user_id"] for row in audit] == ["alice", " alice ", "alice "]
    assert [row["target"] for row in audit] == ["alice", " alice ", "alice "]


def test_padded_principal_with_padded_session_never_crosses(store: TruthStore) -> None:
    mine = _insert(store, "both-pad", user_id=" alice ", tenant_id="acme", session_id=" a ")
    _insert(store, "pad-user", user_id=" alice ", tenant_id="acme", session_id="a")
    _insert(store, "pad-session", user_id="alice", tenant_id="acme", session_id=" a ")

    exported = export_memories(store=store, user_id=" alice ", tenant_id="acme", session_id=" a ")

    assert _ids(exported) == {mine["id"]}
    assert exported["scope"] == {
        "tenant_id": "acme",
        "user_id": " alice ",
        "session_id": " a ",
        "include_archived": False,
    }


# ── session scope is an exact literal ──────────────────────────────────────


def test_session_scope_is_exact_literal(store: TruthStore) -> None:
    # Unique independent rows, not a chain: they differ only by session padding.
    plain = _insert(store, "s-plain", user_id="alice", session_id="a")
    padded = _insert(store, "s-padded", user_id="alice", session_id=" a ")
    blank = _insert(store, "s-blank", user_id="alice", session_id=" ")
    nosess = _insert(store, "s-none", user_id="alice", session_id="")
    assert len({plain["id"], padded["id"], blank["id"], nosess["id"]}) == 4

    exact = export_memories(store=store, user_id="alice", session_id="a")
    assert _ids(exact) == {plain["id"]}
    assert exact["scope"]["session_id"] == "a"

    padded_out = export_memories(store=store, user_id="alice", session_id=" a ")
    assert _ids(padded_out) == {padded["id"]}
    assert padded_out["memories"][0]["session_id"] == " a "
    assert padded_out["scope"]["session_id"] == " a "

    # A supplied whitespace-only session is one literal session, not "all".
    blank_out = export_memories(store=store, user_id="alice", session_id=" ")
    assert blank_out["count"] == 1
    assert _ids(blank_out) == {blank["id"]}
    assert blank_out["scope"]["session_id"] == " "

    # An explicit empty session keeps the default meaning: no session filter.
    every = export_memories(store=store, user_id="alice", session_id="")
    assert every["count"] == 4
    assert every["total"] == 4
    assert _ids(every) == {plain["id"], padded["id"], blank["id"], nosess["id"]}
    assert every["scope"]["session_id"] == ""

    audit = _export_audit(store)
    assert [row["session_id"] for row in audit] == ["a", " a ", " ", ""]


# ── tenant isolation is exact ──────────────────────────────────────────────


def test_tenant_isolation_is_exact_including_empty_tenant(store: TruthStore) -> None:
    personal = _insert(store, "t-personal", user_id="alice", tenant_id="")
    acme = _insert(store, "t-acme", user_id="alice", tenant_id="acme")
    padded = _insert(store, "t-padded", user_id="alice", tenant_id=" acme ")
    _insert(store, "t-other", user_id="bob", tenant_id="acme")

    default_out = export_memories(store=store, user_id="alice")
    assert _ids(default_out) == {personal["id"]}
    assert default_out["scope"]["tenant_id"] == ""

    acme_out = export_memories(store=store, user_id="alice", tenant_id="acme")
    assert _ids(acme_out) == {acme["id"]}
    assert acme_out["scope"]["tenant_id"] == "acme"

    padded_out = export_memories(store=store, user_id="alice", tenant_id=" acme ")
    assert _ids(padded_out) == {padded["id"]}
    assert padded_out["scope"]["tenant_id"] == " acme "

    other = export_memories(store=store, user_id="alice", tenant_id="elsewhere")
    assert other["count"] == 0
    assert other["total"] == 0
    assert other["memories"] == []
    assert other["scope"]["tenant_id"] == "elsewhere"

    audit = _export_audit(store)
    assert [row["tenant_id"] for row in audit] == ["", "acme", " acme ", "elsewhere"]


# ── archived switch ────────────────────────────────────────────────────────


def test_include_archived_switch_stays_inside_exact_scope(store: TruthStore) -> None:
    old = store.insert_memory(
        tenant_id="acme",
        user_id=" alice ",
        session_id=" a ",
        memory_type="factual_truth",
        fact_claim="Old claim keeps the gateway port 8017 locally.",
        content_hash="export-scope-old",
        confidence=0.9,
    )
    new = store.insert_memory(
        tenant_id="alice-tenant",
        user_id="alice",
        session_id="a",
        memory_type="factual_truth",
        fact_claim="New claim keeps the gateway port 8017 locally.",
        content_hash="export-scope-new",
        confidence=0.9,
    )
    # A real supersede chain inside one exact scope archives the predecessor.
    successor = store.insert_memory(
        tenant_id="acme",
        user_id=" alice ",
        session_id=" a ",
        memory_type="factual_truth",
        fact_claim="New claim keeps the gateway port 8020 locally.",
        content_hash="export-scope-successor",
        confidence=0.9,
        supersedes_id=old["id"],
    )
    assert store.get_by_id(old["id"])["status"] == "archived"
    assert successor["id"] != old["id"]
    assert new["id"] not in {old["id"], successor["id"]}

    active_only = export_memories(store=store, user_id=" alice ", tenant_id="acme", session_id=" a ")
    assert _ids(active_only) == {successor["id"]}
    assert active_only["scope"]["include_archived"] is False

    with_archived = export_memories(
        store=store,
        user_id=" alice ",
        tenant_id="acme",
        session_id=" a ",
        include_archived=True,
    )
    assert _ids(with_archived) == {old["id"], successor["id"]}
    assert with_archived["count"] == 2
    assert with_archived["total"] == 2
    assert with_archived["scope"]["include_archived"] is True

    # The switch broadens status only, never the tenant/user/session scope.
    other_session = export_memories(
        store=store, user_id=" alice ", tenant_id="acme", session_id="a", include_archived=True
    )
    assert other_session["count"] == 0
    other_user = export_memories(store=store, user_id="alice", tenant_id="acme", include_archived=True)
    assert other_user["count"] == 0
    other_tenant = export_memories(store=store, user_id="alice", tenant_id="alice-tenant", include_archived=True)
    assert _ids(other_tenant) == {new["id"]}


# ── pagination keeps the exact scope on every page ─────────────────────────


def test_pagination_keeps_exact_scope_on_every_page(store: TruthStore) -> None:
    padded_rows = [_insert(store, f"p{i}", user_id=" alice ", tenant_id="acme", session_id=" a ") for i in range(3)]
    plain_rows = [_insert(store, f"q{i}", user_id="alice", tenant_id="acme", session_id="a") for i in range(2)]
    padded_ids = {row["id"] for row in padded_rows}
    plain_ids = {row["id"] for row in plain_rows}

    first = export_memories(store=store, user_id=" alice ", tenant_id="acme", session_id=" a ", limit=2, offset=0)
    assert first["total"] == 3
    assert first["count"] == 2
    assert first["offset"] == 0
    assert first["limit"] == 2
    assert first["remaining"] == 1
    assert first["next_offset"] == 2
    assert _ids(first) <= padded_ids
    assert not (_ids(first) & plain_ids)
    assert first["scope"]["user_id"] == " alice "
    assert first["scope"]["session_id"] == " a "

    last = export_memories(
        store=store, user_id=" alice ", tenant_id="acme", session_id=" a ", limit=2, offset=first["next_offset"]
    )
    assert last["count"] == 1
    assert last["total"] == 3
    assert last["offset"] == 2
    assert last["remaining"] == 0
    assert last["next_offset"] is None
    assert _ids(last) <= padded_ids
    assert not (_ids(last) & _ids(first))
    assert _ids(first) | _ids(last) == padded_ids
    assert last["scope"] == first["scope"]

    # The unpadded neighbour sees only its own two rows across the same paging.
    plain = export_memories(store=store, user_id="alice", tenant_id="acme", session_id="a", limit=2, offset=0)
    assert _ids(plain) == plain_ids
    assert plain["remaining"] == 0
    assert plain["next_offset"] is None


# ── audit and payload report the same exact scope ──────────────────────────


def test_audit_and_payload_report_the_same_exact_scope(store: TruthStore) -> None:
    _insert(store, "aud", user_id=" alice ", tenant_id="acme", session_id=" a ")
    _insert(store, "aud-other", user_id="alice", tenant_id="acme", session_id="a")

    exported = export_memories(store=store, user_id=" alice ", tenant_id="acme", session_id=" a ")

    assert exported["count"] == 1
    audit = _export_audit(store)
    assert len(audit) == 1
    assert audit[0] == {
        "tenant_id": exported["scope"]["tenant_id"],
        "user_id": exported["scope"]["user_id"],
        "session_id": exported["scope"]["session_id"],
        "target": " alice ",
        "summary": "exported=1",
    }
    assert audit[0]["user_id"] == " alice "
    assert audit[0]["session_id"] == " a "
    assert audit[0]["tenant_id"] == "acme"


# ── blank user rejection is unchanged ──────────────────────────────────────


@pytest.mark.parametrize("user_id", ["", "   ", "\t\n", None])
def test_blank_user_id_is_rejected_before_any_read_or_audit(store: TruthStore, user_id) -> None:
    _insert(store, "kept", user_id="alice")
    _insert(store, "kept-pad", user_id=" alice ")
    _insert(store, "kept-blank", user_id=" ")

    with pytest.raises(ToolError) as rejected:
        export_memories(store=store, user_id=user_id)
    assert rejected.value.code == "MISSING_USER_ID"

    # Nothing was read under a collapsed scope and nothing was audited.
    assert _export_audit(store) == []
    assert store.count_for_export(user_id="alice") == 1
    assert store.count_for_export(user_id=" ") == 1
    with pytest.raises(ToolError):
        export_memories(store=store, user_id=" ", session_id=" a ")
