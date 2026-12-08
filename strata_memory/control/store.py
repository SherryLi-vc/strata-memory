"""Explicit S1 experimental control registry. Never opens canonical SQLite."""

from __future__ import annotations

import hashlib
import json
import math
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import contracts
from .lifecycle import ActivationLifecycle, ControlStorageError, checked_path, file_lock, read_activation, require_local

OPS = frozenset({"remember", "recall", "get", "forget"})
REV = "INTEGER NOT NULL CHECK(typeof({0})='integer' AND {0} BETWEEN 1 AND 9223372036854775807)"
DDL = [
    (
        "CREATE TABLE control_authority(singleton INTEGER PRIMARY KEY CHECK(singleton=1),schem"
        "a_version INTEGER NOT NULL CHECK(schema_version=1),authority_id TEXT NOT NULL UNIQUE,"
        "activation_id TEXT, state TEXT NOT NULL CHECK(state IN ('initializing','active','main"
        "tenance','disabled')),activation_generation INTEGER,created_at TEXT NOT NULL,changed_"
        "at TEXT NOT NULL,control_db_path TEXT NOT NULL,activation_file_path TEXT NOT NULL,loc"
        "k_file_path TEXT NOT NULL,control_identity_digest TEXT NOT NULL,lock_device INTEGER N"
        "OT NULL,lock_inode INTEGER NOT NULL,CHECK((activation_id IS NULL AND activation_gener"
        "ation IS NULL AND state!='active') OR (activation_id IS NOT NULL AND typeof(activatio"
        "n_generation)='integer' AND activation_generation BETWEEN 1 AND 9223372036854775807))"
        ")"
    ),
    (
        "CREATE TABLE control_bindings(binding_id TEXT PRIMARY KEY REFERENCES bindings(binding"
        "_id),canonical_instance_id TEXT NOT NULL UNIQUE,canonical_real_path TEXT NOT NULL UNI"
        "QUE,state TEXT NOT NULL CHECK(state IN ('unconfigured','active','maintenance','disabl"
        "ed')),"
    )
    + ",".join(
        n + " " + REV.format(n)
        for n in ("policy_revision", "canonical_epoch", "deletion_epoch", "graph_epoch", "trust_revision")
    )
    + (
        ",pending_operation_id TEXT,trust_state TEXT NOT NULL CHECK(trust_state IN ("
        "'unconfigured','configured','active')),approval_config_revision INTEGER,reg"
        "istration_revision INTEGER,approval_revision INTEGER,conflict_revision INTE"
        "GER,release_id TEXT,release_manifest_digest TEXT,changed_at TEXT NOT NULL,\n"
        "    CHECK((trust_state='unconfigured' AND approval_config_revision IS NULL "
        "AND registration_revision IS NULL AND approval_revision IS NULL AND conflic"
        "t_revision IS NULL AND release_id IS NULL AND release_manifest_digest IS NU"
        "LL) OR (trust_state='configured' AND typeof(approval_config_revision)='inte"
        "ger' AND approval_config_revision BETWEEN 1 AND 9223372036854775807 AND reg"
        "istration_revision IS NULL AND approval_revision IS NULL AND conflict_revis"
        "ion IS NULL AND release_id IS NULL AND release_manifest_digest IS NULL) OR "
        "(trust_state='active' AND typeof(approval_config_revision)='integer' AND ap"
        "proval_config_revision BETWEEN 1 AND 9223372036854775807 AND typeof(registr"
        "ation_revision)='integer' AND registration_revision BETWEEN 1 AND 922337203"
        "6854775807 AND typeof(approval_revision)='integer' AND approval_revision BE"
        "TWEEN 1 AND 9223372036854775807 AND typeof(conflict_revision)='integer' AND"
        " conflict_revision BETWEEN 1 AND 9223372036854775807 AND release_id IS NOT "
        "NULL AND release_manifest_digest IS NOT NULL)))"
    ),
    (
        "CREATE TABLE control_principals(principal_id TEXT PRIMARY KEY,token_hash TEXT UNIQUE "
        "NOT NULL REFERENCES credentials(token_hash),binding_id TEXT NOT NULL REFERENCES bindi"
        "ngs(binding_id),principal_revision "
    )
    + REV.format("principal_revision")
    + (",state TEXT NOT NULL CHECK(state IN ('active','revoked')),created_at TEXT NOT NULL,changed_at TEXT NOT NULL)"),
    ("CREATE TABLE control_rule_set(rule_set_id TEXT PRIMARY KEY,rules_json TEXT NOT NULL,rules_digest TEXT NOT NULL)"),
    """CREATE TABLE control_purposes(purpose_id TEXT PRIMARY KEY,purpose_revision """
    + REV.format("purpose_revision")
    + (
        ",state TEXT NOT NULL CHECK(state IN ('active','disabled')),use_mode TEXT NOT NULL,all"
        "owed_operations TEXT NOT NULL,time_policy TEXT NOT NULL,rule_set_id TEXT NOT NULL REF"
        "ERENCES control_rule_set(rule_set_id),created_at TEXT NOT NULL,changed_at TEXT NOT NU"
        "LL)"
    ),
    (
        "CREATE TABLE activation_transition(transition_id TEXT PRIMARY KEY,authority_id TEXT N"
        "OT NULL REFERENCES control_authority(authority_id),old_activation_id TEXT,old_generat"
        "ion INTEGER,new_activation_id TEXT UNIQUE NOT NULL,new_generation "
    )
    + REV.format("new_generation")
    + (
        ",target_file_path TEXT NOT NULL,control_identity_digest TEXT NOT NULL,expected_file_d"
        "igest TEXT NOT NULL,phase TEXT NOT NULL CHECK(phase IN ('prepared','completed')),prep"
        "ared_at TEXT NOT NULL,completed_at TEXT,CHECK((phase='prepared' AND completed_at IS N"
        "ULL) OR (phase='completed' AND completed_at IS NOT NULL)),CHECK((old_activation_id IS"
        " NULL AND old_generation IS NULL) OR (old_activation_id IS NOT NULL AND typeof(old_ge"
        "neration)='integer' AND old_generation BETWEEN 1 AND 9223372036854775807)),CHECK(old_"
        "activation_id IS NULL OR old_activation_id!=new_activation_id))"
    ),
    "CREATE UNIQUE INDEX control_one_prepared ON activation_transition(authority_id) WHERE phase='prepared'",
    (
        "CREATE TABLE control_migrations(migration_id TEXT PRIMARY KEY,schema_version INTEGER "
        "NOT NULL,applied_at TEXT NOT NULL)"
    ),
]


LEGACY_DDL = (
    "CREATE TABLE bindings (binding_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, "
    "memory_space_id TEXT NOT NULL, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, "
    "palace TEXT NOT NULL UNIQUE, allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, "
    "UNIQUE(tenant_id,user_id,project_id,memory_space_id))",
    "CREATE TABLE credentials (token_hash TEXT PRIMARY KEY, "
    "binding_id TEXT NOT NULL REFERENCES bindings(binding_id), "
    "allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, "
    "revoked INTEGER NOT NULL DEFAULT 0)",
)


def _legacy_schema_fingerprint(conn, table):
    """Migration-only structural comparison; index names are not identities."""
    columns = tuple(tuple(row) for row in conn.execute("SELECT * FROM pragma_table_xinfo(?)", (table,)))
    foreign_keys = tuple(
        sorted(tuple(row) for row in conn.execute("SELECT * FROM pragma_foreign_key_list(?)", (table,)))
    )
    unique_indexes = []
    for row in conn.execute("SELECT * FROM pragma_index_list(?)", (table,)):
        if row[2]:
            # Include origin, partial predicate flag, ordered columns, collation,
            # descending order and expression/hidden-column markers. Merely
            # having some UNIQUE index is insufficient for identity integrity.
            columns_in_index = tuple(
                tuple(item) for item in conn.execute("SELECT * FROM pragma_index_xinfo(?)", (row[1],))
            )
            unique_indexes.append((row[3], row[4], columns_in_index))
    return columns, foreign_keys, tuple(sorted(unique_indexes, key=repr))


def _ops(values, *, nonempty=False):
    if (
        type(values) not in (list, tuple)
        or (nonempty and not values)
        or any(type(v) is not str or v not in OPS for v in values)
        or len(set(values)) != len(values)
    ):
        raise ControlStorageError("INVALID_INPUT")
    return sorted(values)


def _expiry(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= datetime.now(timezone.utc).timestamp():
        raise ControlStorageError("INVALID_INPUT")
    return value


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class ControlStore(ActivationLifecycle):
    def __init__(self, db_path, activation_path, lock_path, *, lock_timeout=5.0):
        if type(lock_timeout) not in (float, int) or not 0 < lock_timeout <= 30:
            raise ControlStorageError("INVALID_INPUT")
        self.db_path, self.activation_path, self.lock_path = map(Path, (db_path, activation_path, lock_path))
        if len({self.db_path, self.activation_path, self.lock_path}) != 3:
            raise ControlStorageError("INVALID_INPUT")
        # Validate syntax/aliases without mkdir, opening SQLite, or lock creation.
        for path in (self.db_path, self.activation_path, self.lock_path):
            if not path.is_absolute() or path != path.resolve(strict=False):
                raise ControlStorageError("INSTANCE_MISMATCH")
        self.lock_timeout = lock_timeout

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    @contextmanager
    def _raw(self, *, readonly=False):
        checked_path(self.db_path)
        conn = sqlite3.connect(
            self.db_path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
            uri=True,
            timeout=self.lock_timeout,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=FULL")
            if readonly:
                conn.execute("PRAGMA query_only=ON")
            yield conn
        finally:
            conn.close()

    def _authority(self, conn):
        rows = conn.execute("SELECT * FROM control_authority").fetchall()
        if len(rows) != 1:
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        a = rows[0]
        lock_stat = self.lock_path.stat()
        expected = dict(
            schema_version=1,
            authority_id=a["authority_id"],
            control_db_path=str(self.db_path),
            activation_file_path=str(self.activation_path),
            lock_file_path=str(self.lock_path),
        )
        if (
            a["schema_version"] != 1
            or a["control_db_path"] != str(self.db_path)
            or a["activation_file_path"] != str(self.activation_path)
            or a["lock_file_path"] != str(self.lock_path)
            or a["control_identity_digest"] != contracts.digest("control_identity", expected)
            or (a["lock_device"], a["lock_inode"]) != (lock_stat.st_dev, lock_stat.st_ino)
        ):
            raise ControlStorageError("INSTANCE_MISMATCH")
        contracts._uuid(a["authority_id"])
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise ControlStorageError("CONTROL_STORAGE_UNAVAILABLE")
        return a

    def _check_active(self, conn):
        a = self._authority(conn)
        if a["state"] != "active" or a["activation_id"] is None or a["activation_generation"] is None:
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        data, _ = read_activation(self.activation_path)
        if (data["authority_id"], data["activation_id"], data["generation"], data["control_identity_digest"]) != (
            a["authority_id"],
            a["activation_id"],
            a["activation_generation"],
            a["control_identity_digest"],
        ):
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        if conn.execute("SELECT 1 FROM activation_transition WHERE phase='prepared'").fetchone():
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")

    @contextmanager
    def locked(self, readonly=False):
        try:
            self._check_filesystems()
            with file_lock(self.lock_path, exclusive=False, timeout=self.lock_timeout):
                with self._raw(readonly=readonly) as conn:
                    conn.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
                    try:
                        self._check_active(conn)
                        yield conn
                        conn.commit()
                    except BaseException:
                        conn.rollback()
                        raise
        except ControlStorageError:
            raise
        except sqlite3.OperationalError as exc:
            reason = "CONTROL_BUSY" if "locked" in str(exc).lower() else "CONTROL_STORAGE_UNAVAILABLE"
            raise ControlStorageError(reason) from None
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError):
            raise ControlStorageError() from None

    @contextmanager
    def _administrative(self):
        try:
            self._check_filesystems()
            with file_lock(self.lock_path, exclusive=True, timeout=self.lock_timeout):
                with self._raw() as conn:
                    try:
                        yield conn
                    except BaseException:
                        conn.rollback()
                        raise
        except ControlStorageError:
            raise
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError):
            raise ControlStorageError() from None

    def _check_filesystems(self):
        for parent in {p.parent for p in (self.db_path, self.activation_path, self.lock_path)}:
            require_local(parent)

    def _legacy(self, conn, fixtures):
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if (
            tables != {"bindings", "credentials"}
            or conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone()
        ):
            raise ControlStorageError("CAPABILITY_UNAVAILABLE")
        # Only the known legacy registry is migratable. Build its fingerprint
        # in memory, never by invoking a constructor on the caller's database.
        with sqlite3.connect(":memory:") as reference:
            for statement in LEGACY_DDL:
                reference.execute(statement)
            for table in ("bindings", "credentials"):
                if _legacy_schema_fingerprint(conn, table) != _legacy_schema_fingerprint(reference, table):
                    raise ControlStorageError("CAPABILITY_UNAVAILABLE")
        rows = conn.execute("SELECT * FROM bindings ORDER BY binding_id").fetchall()
        if [r["binding_id"] for r in rows] != [f.binding_id for f in fixtures]:
            raise ControlStorageError("INSTANCE_MISMATCH")
        for row, f in zip(rows, fixtures):
            if str(Path(row["palace"]) / "truth" / "strata.db") != f.test_database_path:
                raise ControlStorageError("INSTANCE_MISMATCH")
            for key in ("binding_id", "project_id", "memory_space_id", "user_id"):
                contracts.identifier(row[key])
            contracts.identifier(row["tenant_id"], empty=True)
            _ops(json.loads(row["allowed_ops"]))
            if type(row["expires_at"]) not in (int, float) or not math.isfinite(row["expires_at"]):
                raise ControlStorageError("INVALID_INPUT")
        for c in conn.execute("SELECT * FROM credentials"):
            contracts._digest(c["token_hash"])
            _ops(json.loads(c["allowed_ops"]))
            if (
                c["revoked"] not in (0, 1)
                or type(c["expires_at"]) not in (int, float)
                or not math.isfinite(c["expires_at"])
            ):
                raise ControlStorageError("INVALID_INPUT")
        if (
            conn.execute("PRAGMA foreign_key_check").fetchone()
            or conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        ):
            raise ControlStorageError("CONTROL_STORAGE_UNAVAILABLE")

    def migrate_experiment(self, fixtures, *, allowed_operations=("forget", "get", "recall", "remember")):
        if (
            type(fixtures) is not tuple
            or not 1 <= len(fixtures) <= 256
            or any(type(f) is not contracts.SyntheticInstanceFixture for f in fixtures)
        ):
            raise ControlStorageError("INVALID_INPUT")
        ops = _ops(allowed_operations, nonempty=True)
        if len({f.authority_id for f in fixtures}) != 1 or [f.binding_id for f in fixtures] != sorted(
            {f.binding_id for f in fixtures}
        ):
            raise ControlStorageError("INVALID_INPUT")
        if len({f.canonical_instance_id for f in fixtures}) != len(fixtures) or len(
            {f.test_database_path for f in fixtures}
        ) != len(fixtures):
            raise ControlStorageError("INVALID_INPUT")
        for f in fixtures:
            checked_path(Path(f.test_database_path))
        try:
            self._check_filesystems()
            checked_path(self.activation_path, exists=False)
            if self.activation_path.exists():
                raise ControlStorageError("ACTIVATION_UNAVAILABLE")
            with self._raw(readonly=True) as conn:
                self._legacy(conn, fixtures)
            with file_lock(self.lock_path, exclusive=True, timeout=self.lock_timeout, create=True) as lock_stat:
                with self._raw() as conn:
                    self._legacy(conn, fixtures)
                    if conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                        raise ControlStorageError("CONTROL_STORAGE_UNAVAILABLE")
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        for statement in DDL:
                            conn.execute(statement)
                        now = self._now()
                        identity = dict(
                            schema_version=1,
                            authority_id=fixtures[0].authority_id,
                            control_db_path=str(self.db_path),
                            activation_file_path=str(self.activation_path),
                            lock_file_path=str(self.lock_path),
                        )
                        conn.execute(
                            "INSERT INTO control_authority VALUES(1,1,?,NULL,'maintenance',NULL,?,?,?,?,?,?,?,?)",
                            (
                                identity["authority_id"],
                                now,
                                now,
                                str(self.db_path),
                                str(self.activation_path),
                                str(self.lock_path),
                                contracts.digest("control_identity", identity),
                                lock_stat.st_dev,
                                lock_stat.st_ino,
                            ),
                        )
                        for f in fixtures:
                            conn.execute(
                                (
                                    "INSERT INTO control_bindings VALUES(?,?,?,'active',1,1,1,1,1,NULL,"
                                    "'unconfigured',NULL"
                                    ",NULL,NULL,NULL,NULL,NULL,?)"
                                ),
                                (f.binding_id, f.canonical_instance_id, f.test_database_path, now),
                            )
                        for row in conn.execute("SELECT * FROM credentials").fetchall():
                            conn.execute(
                                "INSERT INTO control_principals VALUES(?,?,?,?,?,?,?)",
                                (
                                    str(uuid4()),
                                    row["token_hash"],
                                    row["binding_id"],
                                    1,
                                    "revoked" if row["revoked"] else "active",
                                    now,
                                    now,
                                ),
                            )
                        rules = _json(
                            asdict(
                                contracts.RuleVersions(contracts.CONTROL_RULE, contracts.ENCODING, contracts.PURPOSE)
                            )
                        )
                        conn.execute(
                            "INSERT INTO control_rule_set VALUES(?,?,?)",
                            (contracts.CONTROL_RULE, rules, hashlib.sha256(rules.encode()).hexdigest()),
                        )
                        conn.execute(
                            (
                                "INSERT INTO control_purposes VALUES(?,1,'active','control_only',?,'not_applicable_onl"
                                "y',?,?,?)"
                            ),
                            (contracts.PURPOSE, _json(ops), contracts.CONTROL_RULE, now, now),
                        )
                        conn.execute("INSERT INTO control_migrations VALUES(?,1,?)", ("E00-CONTROL-0001", now))
                        self._prepare(conn, self._authority(conn), 1)
                        self._checkpoint("before_prepare_commit")
                        conn.commit()
                        self._checkpoint("prepared")
                    except BaseException:
                        conn.rollback()
                        raise
                    return self._finish(conn, self._authority(conn))
        except ControlStorageError:
            raise
        except (OSError, sqlite3.DatabaseError, ValueError, TypeError):
            raise ControlStorageError() from None

    @staticmethod
    def _token_hash(token):
        if type(token) is not str or not 1 <= len(token) <= 256:
            raise ControlStorageError("INVALID_INPUT")
        return hashlib.sha256(token.encode()).hexdigest()

    def _bump(self, conn, table, column, key_column, key):
        row = conn.execute(f"SELECT {column} FROM {table} WHERE {key_column}=?", (key,)).fetchone()
        if row is None:
            raise ControlStorageError("VERSION_UNAVAILABLE")
        if type(row[0]) is not int or not 1 <= row[0] < contracts.MAX_REVISION:
            # Commit only the authority maintenance transition, not the failed ACL mutation.
            conn.rollback()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE control_authority SET state='maintenance',changed_at=?", (self._now(),))
            conn.commit()
            raise ControlStorageError("VERSION_UNAVAILABLE")
        conn.execute(f"UPDATE {table} SET {column}={column}+1,changed_at=? WHERE {key_column}=?", (self._now(), key))

    def _issue(self, conn, binding_id, expires_at, allowed_ops):
        row = conn.execute(
            (
                "SELECT b.* FROM bindings b JOIN control_bindings c USING(binding_id) WHERE binding_id"
                "=? AND c.state='active' AND c.pending_operation_id IS NULL"
            ),
            (binding_id,),
        ).fetchone()
        if row is None or row["expires_at"] <= datetime.now(timezone.utc).timestamp():
            raise ControlStorageError("AUTHZ_DENIED")
        permitted = _ops(json.loads(row["allowed_ops"]))
        ops = permitted if allowed_ops is None else _ops(allowed_ops)
        if not set(ops) <= set(permitted) or expires_at > row["expires_at"]:
            raise ControlStorageError("AUTHZ_DENIED")
        token = secrets.token_urlsafe(32)
        token_hash = self._token_hash(token)
        now = self._now()
        conn.execute("INSERT INTO credentials VALUES(?,?,?,?,0)", (token_hash, binding_id, _json(ops), expires_at))
        conn.execute(
            "INSERT INTO control_principals VALUES(?,?,?,1,'active',?,?)",
            (str(uuid4()), token_hash, binding_id, now, now),
        )
        return token

    def issue_credential(self, binding_id, *, expires_at, allowed_ops=None):
        contracts.identifier(binding_id)
        _expiry(expires_at)
        with self.locked() as conn:
            return self._issue(conn, binding_id, expires_at, allowed_ops)

    def _revoke(self, conn, token_hash):
        row = conn.execute("SELECT * FROM control_principals WHERE token_hash=?", (token_hash,)).fetchone()
        if row is None:
            raise ControlStorageError("AUTHZ_DENIED")
        if row["state"] == "revoked":
            return
        self._bump(conn, "control_principals", "principal_revision", "token_hash", token_hash)
        conn.execute("UPDATE control_principals SET state='revoked' WHERE token_hash=?", (token_hash,))
        conn.execute("UPDATE credentials SET revoked=1 WHERE token_hash=?", (token_hash,))

    def revoke(self, token):
        token_hash = self._token_hash(token)
        with self.locked() as conn:
            self._revoke(conn, token_hash)

    def rotate(self, token, *, expires_at):
        token_hash = self._token_hash(token)
        _expiry(expires_at)
        with self.locked() as conn:
            row = conn.execute("SELECT * FROM credentials WHERE token_hash=?", (token_hash,)).fetchone()
            if row is None or row["revoked"] or row["expires_at"] <= datetime.now(timezone.utc).timestamp():
                raise ControlStorageError("AUTHZ_DENIED")
            binding = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (row["binding_id"],)).fetchone()
            ops = sorted(set(json.loads(row["allowed_ops"])) & set(json.loads(binding["allowed_ops"])))
            new = self._issue(conn, row["binding_id"], expires_at, ops)
            self._revoke(conn, token_hash)
            return new

    def set_policy(self, binding_id, *, allowed_ops, expires_at):
        ops = _ops(allowed_ops)
        _expiry(expires_at)
        with self.locked() as conn:
            self._bump(conn, "control_bindings", "policy_revision", "binding_id", binding_id)
            conn.execute(
                "UPDATE bindings SET allowed_ops=?,expires_at=? WHERE binding_id=?",
                (_json(ops), expires_at, binding_id),
            )

    def set_purpose(self, *, allowed_operations, state="active"):
        ops = _ops(allowed_operations, nonempty=True)
        if state not in ("active", "disabled"):
            raise ControlStorageError("INVALID_INPUT")
        with self.locked() as conn:
            self._bump(conn, "control_purposes", "purpose_revision", "purpose_id", contracts.PURPOSE)
            conn.execute(
                "UPDATE control_purposes SET allowed_operations=?,state=? WHERE purpose_id=?",
                (_json(ops), state, contracts.PURPOSE),
            )
