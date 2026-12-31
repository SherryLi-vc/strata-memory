"""Trusted administrator configuration and per-request project authorization.

This is a local library, not an HTTP authentication server. Protect its database
and project directories with OS permissions; agents never receive registry APIs.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from ..config import truth_db_path
from ..storage import project_state
from ..storage.truth_store import TruthStore
from .errors import ToolError

OPS = frozenset({"remember", "recall", "get", "forget"})
DEFAULT_OPS = frozenset({"remember", "recall", "get"})


def _expiry(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= time.time()
    ):
        raise ValueError("Expiry must be a finite future UTC epoch")
    return float(value)


def _ops(values):
    if not isinstance(values, (list, tuple, set, frozenset)) or not all(isinstance(v, str) for v in values):
        raise ValueError("Operations must be a collection of known names")
    if not set(values) <= OPS:
        raise ValueError("Unknown operation")
    return sorted(set(values))


def _stored_policy(allowed_ops, expires_at):
    """Validate persisted policy without accepting JSON objects or SQLite coercions."""
    if not isinstance(allowed_ops, str):
        raise ValueError("Invalid stored policy")
    try:
        values = json.loads(allowed_ops)
    except (ValueError, RecursionError):
        # Raise outside the handler so decoder details are not retained as exception context.
        values = None
    if (
        not isinstance(values, list)
        or any(type(value) is not str or value not in OPS for value in values)
        or len(values) != len(set(values))
    ):
        raise ValueError("Invalid stored policy")
    _expiry(expires_at)
    return set(values)


def _identity(value, *, empty=False):
    if (
        not isinstance(value, str)
        or len(value) > 128
        or value != value.strip()
        or "\x00" in value
        or (not value and not empty)
    ):
        raise ValueError("Invalid identity field")
    return value


def _unauthenticated():
    return ToolError(
        "UNAUTHENTICATED",
        "A valid active credential is required.",
        fix="Obtain an active project credential from the administrator.",
        retry_safe=False,
    )


class ProjectAccessRegistry:
    def __init__(self, path: Path):
        from .remote_recall import PermitAuthority

        self._remote_permits = PermitAuthority()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS bindings (
                binding_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, memory_space_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, palace TEXT NOT NULL UNIQUE,
                allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL,
                UNIQUE(tenant_id,user_id,project_id,memory_space_id))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS credentials (
                token_hash TEXT PRIMARY KEY, binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
                allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""")

    @classmethod
    def open_existing(cls, path: Path):
        """Open an existing legacy registry without creating directories/schema.

        Experimental controlled registries must use the explicit control service;
        even a partial control marker must not silently downgrade to legacy.
        """
        path = Path(path)
        if not path.is_file() or path.is_symlink():
            raise ValueError("Existing registry required")
        from .remote_recall import PermitAuthority

        registry = cls.__new__(cls)
        registry._remote_permits = PermitAuthority()
        registry.path = path.resolve(strict=True)
        registry._must_exist = True
        with registry._conn() as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"bindings", "credentials"} <= tables:
                raise ValueError("Existing registry schema required")
        return registry

    @contextmanager
    def _conn(self):
        if getattr(self, "_must_exist", False):
            conn = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=30)
        else:
            conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name IN "
                "('control_authority','control_bindings','control_principals','control_rule_set',"
                "'control_purposes','activation_transition','control_migrations',"
                "'trust_stage_candidates','trust_stage_audit',"
                "'trust_config_objects','trust_config_publications','trust_config_heads',"
                "'trust_config_operations','trust_config_audit',"
                "'control_reservations','control_reservation_audit')"
            ).fetchone():
                raise ValueError("Controlled registry requires the experimental control service")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def register(
        self,
        *,
        binding_id,
        project_id,
        memory_space_id,
        tenant_id,
        user_id,
        palace,
        expires_at,
        allowed_ops=DEFAULT_OPS,
    ):
        binding = {
            key: _identity(value, empty=(key == "tenant_id"))
            for key, value in (
                ("binding_id", binding_id),
                ("project_id", project_id),
                ("memory_space_id", memory_space_id),
                ("tenant_id", tenant_id),
                ("user_id", user_id),
            )
        }
        binding.update(
            palace=str(Path(palace).resolve()), expires_at=_expiry(expires_at), allowed_ops=_ops(allowed_ops)
        )
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
            if old:
                old = dict(old)
                old["allowed_ops"] = json.loads(old["allowed_ops"])
                if old != binding:
                    raise ValueError("Binding is immutable; use set_policy for policy changes")
                project_state.verify_identity(TruthStore(truth_db_path(Path(binding["palace"]))), binding)
                return old
            collision = conn.execute(
                """SELECT 1 FROM bindings WHERE palace=? OR
                (tenant_id=? AND user_id=? AND project_id=? AND memory_space_id=?)""",
                (binding["palace"], tenant_id, user_id, project_id, memory_space_id),
            ).fetchone()
            if collision:
                raise ValueError("Palace or project memory identity is already registered")
            project_state.bind_identity(TruthStore(truth_db_path(Path(binding["palace"]))), binding)
            conn.execute(
                "INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?)",
                (
                    binding_id,
                    project_id,
                    memory_space_id,
                    tenant_id,
                    user_id,
                    binding["palace"],
                    json.dumps(binding["allowed_ops"]),
                    binding["expires_at"],
                ),
            )
        return binding

    def set_policy(self, binding_id, *, allowed_ops, expires_at):
        permissions, expiry = _ops(allowed_ops), _expiry(expires_at)
        with self._conn() as conn:
            if (
                conn.execute(
                    "UPDATE bindings SET allowed_ops=?,expires_at=? WHERE binding_id=?",
                    (json.dumps(permissions), expiry, binding_id),
                ).rowcount
                != 1
            ):
                raise ValueError("Unknown binding")

    @staticmethod
    def _issue(conn, binding_id, expires_at, allowed_ops):
        row = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
        if not row:
            raise ValueError("Binding must be active")
        current = _stored_policy(row["allowed_ops"], row["expires_at"])
        requested = (DEFAULT_OPS & current) if allowed_ops is None else set(_ops(allowed_ops))
        if not requested <= current:
            raise ValueError("Credential permissions exceed binding policy")
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO credentials(token_hash,binding_id,allowed_ops,expires_at) VALUES (?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), binding_id, json.dumps(sorted(requested)), expires_at),
        )
        return token

    def issue_credential(self, binding_id, *, expires_at, allowed_ops=None):
        expiry = _expiry(expires_at)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return self._issue(conn, binding_id, expiry, allowed_ops)

    @staticmethod
    def _credential(conn, token):
        if not isinstance(token, str) or not token or len(token) > 256:
            raise _unauthenticated()
        digest = hashlib.sha256(token.encode()).hexdigest()
        row = conn.execute(
            """SELECT c.token_hash,c.revoked,c.expires_at AS credential_expiry,
                c.allowed_ops AS credential_ops,b.* FROM credentials c
                JOIN bindings b ON b.binding_id=c.binding_id WHERE c.token_hash=?""",
            (digest,),
        ).fetchone()
        if not row or not hmac.compare_digest(row["token_hash"], digest) or row["revoked"]:
            raise _unauthenticated()
        try:
            _stored_policy(row["credential_ops"], row["credential_expiry"])
            _stored_policy(row["allowed_ops"], row["expires_at"])
        except (TypeError, ValueError):
            raise _unauthenticated() from None
        return row

    def authenticate(self, token):
        """Validate an active identity without inventing a tool permission for handshakes."""
        with self._conn() as conn:
            row = self._credential(conn, token)
            effective = set(json.loads(row["allowed_ops"])) & set(json.loads(row["credential_ops"]))
            return {
                **{key: row[key] for key in (*project_state.IDENTITY_FIELDS, "palace", "expires_at")},
                "allowed_ops": sorted(effective),
            }

    def authorize(self, token, operation):
        binding = self.authenticate(token)
        if operation not in binding["allowed_ops"]:
            raise ToolError(
                "FORBIDDEN",
                "Operation is not permitted for this credential.",
                fix="Request the required project permission from the administrator.",
                retry_safe=False,
            )
        return binding

    def _recall_binding(self, conn, token, store):
        row = self._credential(conn, token)
        if "recall" not in set(json.loads(row["allowed_ops"])) & set(json.loads(row["credential_ops"])):
            raise ToolError(
                "FORBIDDEN",
                "Recall permission required.",
                fix="Request recall permission from the administrator.",
                retry_safe=False,
            )
        binding = dict(row)
        if store.db_path != truth_db_path(Path(binding["palace"])):
            raise ToolError(
                "PROJECT_BINDING_INVALID",
                "Project storage identity mismatch.",
                fix="Repair the project binding before recall.",
                retry_safe=False,
            )
        try:
            project_state.verify_identity(store, binding)
        except ValueError:
            raise ToolError(
                "PROJECT_BINDING_INVALID",
                "Project storage identity mismatch.",
                fix="Repair the project binding before recall.",
                retry_safe=False,
            ) from None
        return binding

    def dispatch_guard(
        self, token, store, snapshot, grant_id, *, request_id, batch_index, request_bytes, input_count, lock_deadline
    ):
        """Commit authorizes one attempt, not zero network after later revocation.

        A later socket may occur after a revocation in the post-commit gap.
        This library does not itself send; only the offline controller consumes.
        """
        from .remote_recall import (
            DispatchDecision,
            RS1Error,
            _commit,
            check_cancelled,
            current_grant,
            offline_registry_transaction,
            prepare_dispatch,
            snapshot_valid,
        )

        check_cancelled()
        commit_started = False
        try:
            with offline_registry_transaction(self.path, lock_deadline=lock_deadline) as conn:
                conn.row_factory = sqlite3.Row
                with store.transaction(lock_deadline=lock_deadline):
                    binding = self._recall_binding(conn, token, store)
                    current_grant(conn, grant_id, binding, snapshot)
                    fields, failure = prepare_dispatch(
                        conn,
                        store,
                        snapshot,
                        grant_id,
                        request_id=request_id,
                        batch_index=batch_index,
                        request_bytes=request_bytes,
                        input_count=input_count,
                        now_ms=time.time_ns() // 1000000,
                    )
                    self._recall_binding(conn, token, store)
                    current_grant(conn, grant_id, binding, snapshot)
                    check_cancelled()
                    if failure is None and not snapshot_valid(store, snapshot):
                        raise RS1Error("SNAPSHOT_CHANGED")
                    # Keep the truth write lock through the authorization point.
                    # Outer registry context sees no transaction and never commits twice.
                    conn.execute(f"PRAGMA busy_timeout={store._remaining_ms(lock_deadline)}")
                    commit_started = True
                    _commit(conn)
                    if conn.in_transaction:
                        raise RS1Error("RS1_COMMIT_UNKNOWN")
        except Exception as exc:
            if commit_started or (type(exc) is RS1Error and str(exc) == "RS1_COMMIT_UNKNOWN"):
                return DispatchDecision(failure="COMMIT_UNKNOWN")
            raise
        if failure is not None:
            return DispatchDecision(failure=failure)
        return DispatchDecision(permit=self._remote_permits.issue(fields))

    def consume_dispatch_permit(self, permit, *, request_bytes):
        return self._remote_permits.consume(permit, request_bytes=request_bytes)

    @contextmanager
    def delivery_guard(self, token, store, snapshot, grant_id, *, lock_deadline):
        from .remote_recall import (
            DeliveryView,
            RS1Error,
            check_cancelled,
            current_grant,
            offline_registry_transaction,
            scope_of,
            snapshot_valid,
        )

        check_cancelled()
        with offline_registry_transaction(self.path, lock_deadline=lock_deadline) as conn:
            conn.row_factory = sqlite3.Row
            with store.transaction(lock_deadline=lock_deadline):
                binding = self._recall_binding(conn, token, store)
                valid, reason = False, None
                if snapshot is not None:
                    try:
                        current_grant(conn, grant_id, binding, snapshot)
                        valid = snapshot_valid(store, snapshot)
                        reason = None if valid else "SNAPSHOT_CHANGED"
                    except RS1Error:
                        reason = "EGRESS_DENIED"
                yield DeliveryView(scope_of(binding), valid, reason)
                self._recall_binding(conn, token, store)
                if valid:
                    current_grant(conn, grant_id, binding, snapshot)
                check_cancelled()

    def revoke(self, token):
        if not isinstance(token, str):
            raise ValueError("Invalid credential")
        with self._conn() as conn:
            conn.execute(
                "UPDATE credentials SET revoked=1 WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),)
            )

    def rotate(self, token, *, expires_at):
        expiry = _expiry(expires_at)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._credential(conn, token)
            # A narrowed binding can only reduce permissions during rotation.
            permissions = set(json.loads(row["credential_ops"])) & set(json.loads(row["allowed_ops"]))
            replacement = self._issue(conn, row["binding_id"], expiry, permissions)
            conn.execute("UPDATE credentials SET revoked=1 WHERE token_hash=?", (row["token_hash"],))
            return replacement
