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
