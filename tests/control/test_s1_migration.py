import hashlib
import json
import sqlite3
import time
from uuid import uuid4

import pytest

from strata_memory.control.store import ControlStorageError, ControlStore


def make_store(tmp_path):
    from strata_memory.control.contracts import SyntheticInstanceFixture

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    palace = root / "palace"
    (palace / "truth").mkdir(parents=True)
    target = palace / "truth" / "strata.db"
    target.write_bytes(b"synthetic fixture, never opened as sqlite")
    db = root / "registry.db"
    with sqlite3.connect(db) as c:
        c.execute(
            (
                "CREATE TABLE bindings(binding_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, memory_s"
                "pace_id TEXT NOT NULL, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, palace TEXT NO"
                "T NULL UNIQUE, allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, UNIQUE(tenant_id,"
                "user_id,project_id,memory_space_id))"
            )
        )
        c.execute(
            (
                "CREATE TABLE credentials(token_hash TEXT PRIMARY KEY, binding_id TEXT NOT NULL REFERE"
                "NCES bindings(binding_id), allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, revok"
                "ed INTEGER NOT NULL DEFAULT 0)"
            )
        )
        ops = json.dumps(["forget", "get", "recall", "remember"])
        c.execute(
            "INSERT INTO bindings VALUES(?,?,?,?,?,?,?,?)",
            ("b", "p", "m", "", "u", str(palace), ops, time.time() + 3600),
        )
        c.execute(
            "INSERT INTO credentials VALUES(?,?,?,?,0)",
            (hashlib.sha256(b"original-token").hexdigest(), "b", ops, time.time() + 3600),
        )
    fixture = SyntheticInstanceFixture(str(uuid4()), "b", str(uuid4()), str(target))
    return ControlStore(db, root / "activation.json", root / "activation.lock"), (fixture,)


def test_constructor_and_failed_read_do_not_initialize(tmp_path):
    store = ControlStore(tmp_path / "absent.db", tmp_path / "activation", tmp_path / "lock")
    assert not list(tmp_path.iterdir())
    with pytest.raises(ControlStorageError):
        with store.locked(readonly=True):
            pass
    assert not list(tmp_path.iterdir())


def test_explicit_migration_real_acl_and_no_canonical_write(tmp_path):
    store, fixtures = make_store(tmp_path)
    target = tmp_path / "private/palace/truth/strata.db"
    before = target.stat(), target.read_bytes()
    authority = store.migrate_experiment(fixtures)
    assert authority["state"] == "active"
    assert authority["activation_generation"] == 1
    with store.locked(readonly=True) as c:
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert c.execute("SELECT count(*) FROM control_principals").fetchone()[0] == 1
        assert c.execute("SELECT trust_state FROM control_bindings").fetchone()[0] == "unconfigured"
        assert c.execute("SELECT state FROM control_purposes").fetchone()[0] == "active"
    assert (target.stat(), target.read_bytes()) == before
    with pytest.raises(ControlStorageError):
        store.migrate_experiment(fixtures)


def test_unknown_legacy_schema_rejected_without_control_tables(tmp_path):
    store, fixtures = make_store(tmp_path)
    with sqlite3.connect(store.db_path) as c:
        c.execute("CREATE TABLE unexpected(x)")
    with pytest.raises(ControlStorageError):
        store.migrate_experiment(fixtures)
    with sqlite3.connect(store.db_path) as c:
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='control_authority'").fetchone()


def test_same_columns_missing_required_constraints_rejected(tmp_path):
    store, fixtures = make_store(tmp_path)
    with sqlite3.connect(store.db_path) as c:
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("ALTER TABLE credentials RENAME TO old_credentials")
        c.execute(
            "CREATE TABLE credentials(token_hash TEXT,binding_id TEXT,allowed_ops TEXT,expires_at REAL,revoked INTEGER)"
        )
        c.execute("INSERT INTO credentials SELECT * FROM old_credentials")
        c.execute("DROP TABLE old_credentials")
    with pytest.raises(ControlStorageError):
        store.migrate_experiment(fixtures)


@pytest.mark.parametrize(
    ("table", "old", "new"),
    [
        ("credentials", " REFERENCES bindings(binding_id)", ""),
        ("credentials", "binding_id TEXT NOT NULL", "binding_id TEXT"),
        ("credentials", "DEFAULT 0", "DEFAULT 1"),
        ("credentials", "expires_at REAL NOT NULL", "expires_at TEXT NOT NULL"),
        ("bindings", ", UNIQUE(tenant_id,user_id,project_id,memory_space_id)", ""),
        ("bindings", "palace TEXT NOT NULL UNIQUE", "palace TEXT NOT NULL"),
    ],
)
def test_legacy_constraint_drift_rejected_before_migration(tmp_path, table, old, new):
    store, fixtures = make_store(tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
        assert old in sql
        rows = conn.execute("SELECT * FROM " + table).fetchall()
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DROP TABLE " + table)
        conn.execute(sql.replace(old, new))
        placeholders = ",".join("?" for _ in rows[0])
        conn.executemany("INSERT INTO " + table + " VALUES (" + placeholders + ")", rows)
    before = store.db_path.read_bytes()
    with pytest.raises(ControlStorageError):
        store.migrate_experiment(fixtures)
    assert store.db_path.read_bytes() == before
    assert not store.lock_path.exists()
