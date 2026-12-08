import hashlib
import sqlite3
import time

import pytest
from test_s1_migration import make_store

from strata_memory.control.store import ControlStorageError


def test_acl_changes_real_tables_and_atomic_versions(tmp_path):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    token = store.issue_credential("b", expires_at=time.time() + 600, allowed_ops=["get"])
    new = store.rotate(token, expires_at=time.time() + 500)
    with store.locked(readonly=True) as c:
        old = c.execute(
            "SELECT * FROM control_principals WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),)
        ).fetchone()
        assert old["state"] == "revoked" and old["principal_revision"] == 2
        assert (
            c.execute(
                "SELECT revoked FROM credentials WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),)
            ).fetchone()[0]
            == 1
        )
    store.revoke(new)
    store.set_policy("b", allowed_ops=["get"], expires_at=time.time() + 300)
    with store.locked(readonly=True) as c:
        assert c.execute("SELECT policy_revision FROM control_bindings").fetchone()[0] == 2
    with pytest.raises(ControlStorageError):
        store.issue_credential("b", expires_at=time.time() + 200, allowed_ops=["remember"])


def test_overflow_rolls_back_acl_and_enters_maintenance(tmp_path):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    with store.locked() as c:
        c.execute("UPDATE control_bindings SET policy_revision=?", (2**63 - 1,))
    with pytest.raises(ControlStorageError):
        store.set_policy("b", allowed_ops=["get"], expires_at=time.time() + 200)
    with sqlite3.connect(store.db_path) as c:
        assert "remember" in c.execute("SELECT allowed_ops FROM bindings").fetchone()[0]
        assert c.execute("SELECT state FROM control_authority").fetchone()[0] == "maintenance"


def test_purpose_change_and_transaction_rollback(tmp_path):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    store.set_purpose(allowed_operations=["get"], state="disabled")
    with store.locked(readonly=True) as c:
        row = c.execute("SELECT * FROM control_purposes").fetchone()
        assert row["purpose_revision"] == 2 and row["state"] == "disabled"
    with pytest.raises(RuntimeError):
        with store.locked() as c:
            c.execute("UPDATE control_bindings SET policy_revision=9")
            raise RuntimeError()
    with store.locked(readonly=True) as c:
        assert c.execute("SELECT policy_revision FROM control_bindings").fetchone()[0] == 1


def test_empty_binding_policy_revokes_all_operations(tmp_path):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    store.set_policy("b", allowed_ops=[], expires_at=time.time() + 100)
    with store.locked(readonly=True) as c:
        assert c.execute("SELECT allowed_ops FROM bindings").fetchone()[0] == "[]"
    with pytest.raises(ControlStorageError):
        store.set_purpose(allowed_operations=[])
