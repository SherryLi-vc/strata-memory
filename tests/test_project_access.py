"""Persistent authorization is a server-side binding, never caller-supplied scope."""

import sqlite3
import time

import pytest

from strata_memory.governance import ToolError


def registry(tmp_path):
    from strata_memory.governance.project_access import ProjectAccessRegistry

    return ProjectAccessRegistry(tmp_path / "access.db")


def register(access, tmp_path, **kwargs):
    args = dict(
        binding_id="b",
        project_id="p",
        memory_space_id="m",
        tenant_id="t",
        user_id="u",
        palace=tmp_path / "palace",
        expires_at=time.time() + 3600,
        allowed_ops=["remember", "recall", "get", "forget"],
    )
    args.update(kwargs)
    return access.register(**args)


def test_credentials_are_hashed_and_permissions_are_intersected(tmp_path):
    access = registry(tmp_path)
    register(access, tmp_path)
    ordinary = access.issue_credential("b", expires_at=time.time() + 3600)
    admin = access.issue_credential("b", expires_at=time.time() + 3600, allowed_ops=["get", "forget"])
    assert len(ordinary) >= 40
    assert access.authorize(ordinary, "remember")["project_id"] == "p"
    assert access.authorize(admin, "forget")["memory_space_id"] == "m"
    with pytest.raises(ToolError) as exc:
        access.authorize(ordinary, "forget")
    assert exc.value.code == "FORBIDDEN"
    with sqlite3.connect(access.path) as conn:
        text = "\n".join(conn.iterdump())
    assert ordinary not in text and admin not in text
    access.set_policy("b", allowed_ops=["get"], expires_at=time.time() + 3600)
    with pytest.raises(ToolError):
        access.authorize(ordinary, "remember")
    assert access.authorize(admin, "get")


def test_rotation_revocation_expiry_and_restart(tmp_path, monkeypatch):
    access = registry(tmp_path)
    register(access, tmp_path)
    token = access.issue_credential("b", expires_at=time.time() + 100, allowed_ops=["get"])
    rotated = access.rotate(token, expires_at=time.time() + 200)
    restarted = registry(tmp_path)
    with pytest.raises(ToolError) as exc:
        restarted.authorize(token, "get")
    assert exc.value.code == "UNAUTHENTICATED"
    assert restarted.authorize(rotated, "get")
    with pytest.raises(ToolError) as exc:
        restarted.authorize(rotated, "remember")
    assert exc.value.code == "FORBIDDEN"
    restarted.revoke(rotated)
    with pytest.raises(ToolError):
        restarted.authorize(rotated, "get")
    expiring = restarted.issue_credential("b", expires_at=time.time() + 10)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 20)
    with pytest.raises(ToolError) as exc:
        restarted.authorize(expiring, "get")
    assert exc.value.code == "UNAUTHENTICATED"


@pytest.mark.parametrize("token", ["", "unknown", None, 42])
def test_invalid_credentials_are_uniform(tmp_path, token):
    access = registry(tmp_path)
    with pytest.raises(ToolError) as exc:
        access.authorize(token, "get")
    assert exc.value.code == "UNAUTHENTICATED"
    assert exc.value.message == "A valid active credential is required."


def test_binding_is_immutable_and_cannot_share_or_adopt_palace(tmp_path):
    from strata_memory.storage.truth_store import TruthStore

    access = registry(tmp_path)
    binding = register(access, tmp_path)
    register(access, tmp_path, expires_at=binding["expires_at"])
    with pytest.raises(ValueError):
        register(access, tmp_path, project_id="changed")
    with pytest.raises(ValueError):
        register(access, tmp_path, binding_id="other", project_id="other")
    with pytest.raises(ValueError):
        register(access, tmp_path, binding_id="other", palace=tmp_path / "copy")
    legacy = tmp_path / "legacy"
    store = TruthStore(legacy / "truth/strata.db")
    store.insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        memory_type="factual_truth",
        fact_claim="Legacy private memory",
        content_hash="legacy",
        confidence=0.9,
    )
    with pytest.raises(ValueError):
        register(access, tmp_path, binding_id="legacy", project_id="legacy", palace=legacy)


def test_project_claim_can_be_retried_after_control_write_failure(tmp_path, monkeypatch):
    from strata_memory.storage import project_state

    access = registry(tmp_path)
    original = project_state.bind_identity

    def fail_after_claim(store, binding):
        original(store, binding)
        raise RuntimeError("lost control registration")

    with monkeypatch.context() as patch:
        patch.setattr(project_state, "bind_identity", fail_after_claim)
        with pytest.raises(RuntimeError):
            register(access, tmp_path)
    assert register(access, tmp_path)["binding_id"] == "b"


def test_expired_binding_and_invalid_admin_policy_are_rejected(tmp_path, monkeypatch):
    access = registry(tmp_path)
    register(access, tmp_path, expires_at=time.time() + 10)
    token = access.issue_credential("b", expires_at=time.time() + 100)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 20)
    with pytest.raises(ToolError) as exc:
        access.authorize(token, "get")
    assert exc.value.code == "UNAUTHENTICATED"
    with pytest.raises(ValueError):
        access.set_policy("b", allowed_ops=["anything"], expires_at=now + 100)
    with pytest.raises(ValueError):
        access.issue_credential("b", expires_at=float("inf"))


@pytest.mark.parametrize("column", ["allowed_ops", "credential_ops"])
@pytest.mark.parametrize(
    "stored_ops",
    [
        '{"get": false, "recall": false}',
        "{not json",
        '["get", "get"]',
        '["get", "unknown"]',
        '["get", 1]',
        '"get"',
    ],
)
def test_malformed_stored_policies_fail_closed_on_both_sides(tmp_path, column, stored_ops):
    access = registry(tmp_path)
    register(access, tmp_path)
    token = access.issue_credential("b", expires_at=time.time() + 100, allowed_ops=["get"])
    table = "bindings" if column == "allowed_ops" else "credentials"
    with sqlite3.connect(access.path) as conn:
        conn.execute(f"UPDATE {table} SET allowed_ops=?", (stored_ops,))

    with pytest.raises(ToolError) as exc:
        access.authenticate(token)
    assert exc.value.code == "UNAUTHENTICATED"
    assert stored_ops not in str(exc.value)
    with pytest.raises(ToolError) as exc:
        access.rotate(token, expires_at=time.time() + 200)
    assert exc.value.code == "UNAUTHENTICATED"
    if column == "allowed_ops":
        with pytest.raises(ValueError) as exc:
            access.issue_credential("b", expires_at=time.time() + 200)
        assert stored_ops not in str(exc.value)

    with sqlite3.connect(access.path) as conn:
        state = conn.execute("SELECT COUNT(*), SUM(revoked) FROM credentials").fetchone()
    assert state == (1, 0)


@pytest.mark.parametrize("column", ["expires_at", "credential_expiry"])
@pytest.mark.parametrize("stored_expiry", [float("inf"), float("-inf"), "not-a-number", 1.0])
def test_invalid_stored_expiries_fail_closed_on_both_sides(tmp_path, column, stored_expiry):
    access = registry(tmp_path)
    register(access, tmp_path)
    token = access.issue_credential("b", expires_at=time.time() + 100, allowed_ops=["get"])
    table = "bindings" if column == "expires_at" else "credentials"
    with sqlite3.connect(access.path) as conn:
        conn.execute(f"UPDATE {table} SET expires_at=?", (stored_expiry,))

    with pytest.raises(ToolError) as exc:
        access.authenticate(token)
    assert exc.value.code == "UNAUTHENTICATED"
    with pytest.raises(ToolError) as exc:
        access.rotate(token, expires_at=time.time() + 200)
    assert exc.value.code == "UNAUTHENTICATED"
    if column == "expires_at":
        with pytest.raises(ValueError):
            access.issue_credential("b", expires_at=time.time() + 200)

    with sqlite3.connect(access.path) as conn:
        state = conn.execute("SELECT COUNT(*), SUM(revoked) FROM credentials").fetchone()
    assert state == (1, 0)


def test_valid_legacy_stored_policies_preserve_intersection_and_empty_permissions(tmp_path):
    access = registry(tmp_path)
    register(access, tmp_path)
    token = access.issue_credential("b", expires_at=time.time() + 100, allowed_ops=["get", "recall"])
    with sqlite3.connect(access.path) as conn:
        conn.execute('UPDATE bindings SET allowed_ops=\'["forget", "get", "recall", "remember"]\'')
        conn.execute('UPDATE credentials SET allowed_ops=\'["recall", "get"]\'')

    assert access.authenticate(token)["allowed_ops"] == ["get", "recall"]
    assert access.authorize(token, "recall")["project_id"] == "p"
    with pytest.raises(ToolError) as exc:
        access.authorize(token, "remember")
    assert exc.value.code == "FORBIDDEN"
    rotated = access.rotate(token, expires_at=time.time() + 200)
    assert access.authenticate(rotated)["allowed_ops"] == ["get", "recall"]

    with sqlite3.connect(access.path) as conn:
        conn.execute("UPDATE bindings SET allowed_ops='[]'")
    empty = access.issue_credential("b", expires_at=time.time() + 200, allowed_ops=[])
    assert access.authenticate(empty)["allowed_ops"] == []
    with pytest.raises(ToolError) as exc:
        access.authorize(empty, "get")
    assert exc.value.code == "FORBIDDEN"


@pytest.mark.parametrize("column", ["allowed_ops", "credential_ops"])
@pytest.mark.parametrize(
    "stored_ops",
    [
        pytest.param("[" * 2000 + "]" * 2000, id="deep-nesting"),
        pytest.param('["get", raw-policy-marker]', id="invalid-syntax"),
    ],
)
def test_stored_policy_decoder_failures_are_normalized_without_writes(tmp_path, column, stored_ops):
    access = registry(tmp_path)
    register(access, tmp_path)
    token = access.issue_credential("b", expires_at=time.time() + 100, allowed_ops=["get"])
    table = "bindings" if column == "allowed_ops" else "credentials"
    with sqlite3.connect(access.path) as conn:
        conn.execute(f"UPDATE {table} SET allowed_ops=?", (stored_ops,))
        before = conn.execute(
            "SELECT token_hash,allowed_ops,expires_at,revoked FROM credentials ORDER BY token_hash"
        ).fetchall()

    with pytest.raises(ToolError) as exc:
        access.authenticate(token)
    assert exc.value.code == "UNAUTHENTICATED"
    assert stored_ops not in str(exc.value)

    with pytest.raises(ToolError) as exc:
        access.rotate(token, expires_at=time.time() + 200)
    assert exc.value.code == "UNAUTHENTICATED"
    assert stored_ops not in str(exc.value)

    if column == "allowed_ops":
        with pytest.raises(ValueError) as exc:
            access.issue_credential("b", expires_at=time.time() + 200)
        assert type(exc.value) is ValueError
        assert str(exc.value) == "Invalid stored policy"
        assert stored_ops not in str(exc.value)
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None
        assert not hasattr(exc.value, "doc")

    with sqlite3.connect(access.path) as conn:
        after = conn.execute(
            "SELECT token_hash,allowed_ops,expires_at,revoked FROM credentials ORDER BY token_hash"
        ).fetchall()
    assert after == before


def test_stored_policy_json_whitespace_remains_valid(tmp_path):
    access = registry(tmp_path)
    register(access, tmp_path)
    token = access.issue_credential("b", expires_at=time.time() + 100, allowed_ops=["get", "recall"])
    with sqlite3.connect(access.path) as conn:
        conn.execute('UPDATE bindings SET allowed_ops=\' \n["forget", "get", "recall", "remember"]\t\'')
        conn.execute('UPDATE credentials SET allowed_ops=\'\n ["recall", "get"] \t\'')

    assert access.authenticate(token)["allowed_ops"] == ["get", "recall"]
    issued = access.issue_credential("b", expires_at=time.time() + 200, allowed_ops=["get"])
    assert access.authenticate(issued)["allowed_ops"] == ["get"]
    rotated = access.rotate(token, expires_at=time.time() + 200)
    assert access.authenticate(rotated)["allowed_ops"] == ["get", "recall"]
