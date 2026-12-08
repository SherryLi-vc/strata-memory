"""Experimental control-only snapshots; never a memory or delivery authority.

Construction belongs to the protected experiment launcher. No product endpoint
imports this service. Canonical files are stat'ed for fixture identity only.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import stat
import threading
import time
import weakref
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from . import contracts as c
from .store import ControlStorageError, ControlStore

_OPERATIONS = frozenset({"remember", "recall", "get", "forget"})
_PHASES = frozenset({"read", "expand", "commit", "return"})


class ControlInitializationError(Exception):
    def __init__(self, reason):
        self.reason = reason if reason in c.REASONS else "CONTROL_STORAGE_UNAVAILABLE"
        super().__init__(self.reason)


class _Failure(Exception):
    def __init__(self, reason):
        self.reason = reason


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def _utc():
    return datetime.now(timezone.utc)


def _clone(value, cls):
    if type(value) is not cls:
        raise ValueError("INVALID_INPUT")
    return cls(**{f.name: getattr(value, f.name) for f in fields(cls)})


def _string_size(value, *, max_chars, max_utf8=65536):
    """Count JSON UTF-8 bytes without encoding/copying any input text."""
    if type(value) is not str or len(value) > max_chars:
        raise ValueError("INVALID_INPUT")
    raw = 0
    escaped = 2  # JSON quotes
    for character in value:
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise ValueError("INVALID_INPUT")
        width = 1 if codepoint < 0x80 else 2 if codepoint < 0x800 else 3 if codepoint < 0x10000 else 4
        raw += width
        if raw > max_utf8:
            raise ValueError("INVALID_INPUT")
        if codepoint in (8, 9, 10, 12, 13, 34, 92):
            escaped += 2
        elif codepoint < 32:
            escaped += 6
        else:
            escaped += width
    return escaped


def _object_size(items):
    # All keys are fixed ASCII literals; values are counts, never input strings.
    return 2 + max(0, len(items) - 1) + sum(len(key) + 3 + size for key, size in items)


def _preflight(token, operation, scope, use):
    """Bound the complete fixed request before dataclass copies or JSON buffers."""
    if type(scope) is not c.ScopeKey or type(use) is not c.UseRequest:
        raise ValueError("INVALID_INPUT")
    scope_size = _object_size(
        tuple(
            (
                name,
                4
                if name == "module_id" and getattr(scope, name) is None
                else _string_size(getattr(scope, name), max_chars=128),
            )
            for name in ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id", "module_id")
        )
    )
    if type(use.timeout_ms) is not int or not 1 <= use.timeout_ms <= 30000:
        raise ValueError("INVALID_INPUT")
    use_size = _object_size(
        (
            ("use_mode", _string_size(use.use_mode, max_chars=128)),
            ("purpose_id", _string_size(use.purpose_id, max_chars=128)),
            ("question", _string_size(use.question, max_chars=8192, max_utf8=32768)),
            ("claim", 4 if use.claim is None else _string_size(use.claim, max_chars=8192, max_utf8=32768)),
            ("as_of", len('{"kind":"not_applicable"}')),
            ("known_at", len('{"kind":"not_applicable"}')),
            ("timeout_ms", len(str(use.timeout_ms))),
        )
    )
    total = _object_size(
        (
            ("credential_token", _string_size(token, max_chars=256)),
            ("operation", _string_size(operation, max_chars=128)),
            ("scope", scope_size),
            ("use", use_size),
        )
    )
    if total > 65536:
        raise ValueError("INVALID_INPUT")


def _file_identity(value):
    path = Path(value)
    if not path.is_absolute() or str(path.resolve(strict=True)) != value:
        raise _Failure("INSTANCE_MISMATCH")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022 or info.st_nlink != 1:
        raise _Failure("INSTANCE_MISMATCH")
    # Reject replaceable parents up to the first sticky system temp boundary.
    for parent in path.parents:
        entry = parent.lstat()
        if stat.S_ISLNK(entry.st_mode) or entry.st_mode & 0o022:
            if entry.st_mode & stat.S_ISVTX and entry.st_uid == 0:
                break
            raise _Failure("INSTANCE_MISMATCH")
        if entry.st_uid not in (0, os.getuid()):
            raise _Failure("INSTANCE_MISMATCH")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _ops(raw):
    value = json.loads(raw)
    if type(value) is not list or any(type(x) is not str or x not in _OPERATIONS for x in value):
        raise _Failure("VERSION_UNAVAILABLE")
    if len(value) != len(set(value)):
        raise _Failure("VERSION_UNAVAILABLE")
    return set(value)


def _expiry(value, now):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise _Failure("VERSION_UNAVAILABLE")
    if value <= now.timestamp():
        raise _Failure("AUTHZ_DENIED")
    return datetime.fromtimestamp(value, timezone.utc)


class ContextHandle:
    __slots__ = ("__weakref__",)

    def __new__(cls):
        raise TypeError("Service-owned handle")

    def __repr__(self):
        return "<ContextHandle>"

    def __copy__(self):
        raise TypeError("Service-owned handle")

    def __deepcopy__(self, memo):
        raise TypeError("Service-owned handle")

    def __reduce_ex__(self, protocol):
        raise TypeError("Service-owned handle")


@dataclass(frozen=True, slots=True)
class ContextOpened:
    context: ContextHandle
    snapshot: c.ControlSnapshot


@dataclass(slots=True)
class _Request:
    nonce: bytes
    service_nonce: bytes
    token_hash: str
    operation: str
    scope: c.ScopeKey
    use: c.UseContext
    baseline: c.VersionVector
    deadline: float
    thread_id: int
    task: object
    closed: bool = False


class ControlService:
    def __init__(self):
        raise TypeError("Use protected experiment construction")

    @classmethod
    def for_experiment(cls, *, deployment: c.ExperimentDeployment) -> ControlService:
        try:
            deployment = _clone(deployment, c.ExperimentDeployment)
            fixtures = tuple(_clone(f, c.SyntheticInstanceFixture) for f in deployment.fixtures)
            if not fixtures or len({f.authority_id for f in fixtures}) != 1:
                raise _Failure("INSTANCE_MISMATCH")
            if any(
                f.test_database_path
                in (deployment.control_db_path, deployment.activation_file_path, deployment.lock_file_path)
                for f in fixtures
            ):
                raise _Failure("INSTANCE_MISMATCH")
            identities = {f.binding_id: _file_identity(f.test_database_path) for f in fixtures}
            store = ControlStore(deployment.control_db_path, deployment.activation_file_path, deployment.lock_file_path)
            # Opening validates activation and does not migrate or initialize.
            with store.locked(readonly=True) as conn:
                authority = conn.execute("SELECT * FROM control_authority WHERE singleton=1").fetchone()
                if not authority or authority["authority_id"] != fixtures[0].authority_id:
                    raise _Failure("INSTANCE_MISMATCH")
            obj = object.__new__(cls)
            obj._process_id = os.getpid()
            obj._store = store
            obj._fixtures = {f.binding_id: f for f in fixtures}
            obj._identities = identities
            obj._requests = weakref.WeakKeyDictionary()
            obj._service_nonce = secrets.token_bytes(32)
            return obj
        except (_Failure, ControlStorageError) as exc:
            raise ControlInitializationError(exc.reason) from None
        except (ValueError, TypeError, AttributeError):
            raise ControlInitializationError("INVALID_INPUT") from None
        except (OSError, sqlite3.Error, KeyError, OverflowError):
            raise ControlInitializationError("CONTROL_STORAGE_UNAVAILABLE") from None

    def _read(self, *, token_hash, operation, scope, use):
        with self._store.locked(readonly=True) as conn:
            now = _utc()
            row = conn.execute(
                """SELECT c.token_hash,c.revoked,c.expires_at AS credential_expiry,
                c.allowed_ops AS credential_ops,b.* FROM credentials c JOIN bindings b
                ON b.binding_id=c.binding_id WHERE c.token_hash=?""",
                (token_hash,),
            ).fetchone()
            if not row or not hmac.compare_digest(row["token_hash"], token_hash) or row["revoked"] != 0:
                raise _Failure("AUTHZ_DENIED")
            credential_until = _expiry(row["credential_expiry"], now)
            binding_until = _expiry(row["expires_at"], now)
            if operation not in _ops(row["credential_ops"]) & _ops(row["allowed_ops"]):
                raise _Failure("AUTHZ_DENIED")
            actual_scope = c.ScopeKey(
                row["tenant_id"], row["user_id"], row["binding_id"], row["project_id"], row["memory_space_id"], None
            )
            if actual_scope != scope:
                raise _Failure("AUTHZ_DENIED")
            principal = conn.execute("SELECT * FROM control_principals WHERE token_hash=?", (token_hash,)).fetchone()
            binding = conn.execute("SELECT * FROM control_bindings WHERE binding_id=?", (scope.binding_id,)).fetchone()
            authority = conn.execute("SELECT * FROM control_authority WHERE singleton=1").fetchone()
            purpose = conn.execute("SELECT * FROM control_purposes WHERE purpose_id=?", (use.purpose_id,)).fetchone()
            if not principal or not binding or not authority or not purpose:
                raise _Failure("VERSION_UNAVAILABLE")
            if principal["state"] != "active" or principal["binding_id"] != scope.binding_id:
                raise _Failure("AUTHZ_DENIED")
            if binding["state"] != "active" or authority["state"] != "active":
                raise _Failure("ACTIVATION_UNAVAILABLE")
            if binding["pending_operation_id"] is not None:
                raise _Failure("OPERATION_PENDING")
            if (
                purpose["state"] != "active"
                or purpose["use_mode"] != "control_only"
                or purpose["time_policy"] != "not_applicable_only"
            ):
                raise _Failure("CAPABILITY_UNAVAILABLE")
            if operation not in _ops(purpose["allowed_operations"]):
                raise _Failure("AUTHZ_DENIED")
            fixture = self._fixtures.get(scope.binding_id)
            if not fixture or (
                fixture.authority_id != authority["authority_id"]
                or fixture.canonical_instance_id != binding["canonical_instance_id"]
                or fixture.test_database_path != binding["canonical_real_path"]
                or str(Path(row["palace"]) / "truth" / "strata.db") != fixture.test_database_path
                or _file_identity(fixture.test_database_path) != self._identities[scope.binding_id]
            ):
                raise _Failure("INSTANCE_MISMATCH")
            rules_row = conn.execute(
                "SELECT * FROM control_rule_set WHERE rule_set_id=?", (purpose["rule_set_id"],)
            ).fetchone()
            if not rules_row or type(rules_row["rules_json"]) is not str or len(rules_row["rules_json"]) > 8192:
                raise _Failure("VERSION_UNAVAILABLE")
            raw_rules = rules_row["rules_json"]
            rules_value = json.loads(raw_rules)
            if type(rules_value) is not dict or set(rules_value) != {f.name for f in fields(c.RuleVersions)}:
                raise _Failure("VERSION_UNAVAILABLE")
            canonical_rules = json.dumps(rules_value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if (
                canonical_rules != raw_rules
                or hashlib.sha256(raw_rules.encode()).hexdigest() != rules_row["rules_digest"]
            ):
                raise _Failure("VERSION_UNAVAILABLE")
            rules = c.RuleVersions(**rules_value)
            vector = c.VersionVector(
                schema_version=authority["schema_version"],
                authority_id=authority["authority_id"],
                activation_id=authority["activation_id"],
                activation_generation=authority["activation_generation"],
                purpose_revision=purpose["purpose_revision"],
                canonical_instance_id=binding["canonical_instance_id"],
                principal_id=principal["principal_id"],
                principal_revision=principal["principal_revision"],
                rules=rules,
                **{
                    name: binding[name]
                    for name in (
                        "policy_revision",
                        "canonical_epoch",
                        "deletion_epoch",
                        "graph_epoch",
                        "trust_revision",
                        "trust_state",
                        "approval_config_revision",
                        "registration_revision",
                        "approval_revision",
                        "conflict_revision",
                        "release_id",
                        "release_manifest_digest",
                    )
                },
            )
            current_use = c.UseContext(
                use.use_mode,
                use.purpose_id,
                purpose["purpose_revision"],
                use.question_digest,
                use.claim_digest,
                use.as_of,
                use.known_at,
            )
            return c.ControlSnapshot(1, actual_scope, vector, current_use, now, credential_until, binding_until)

    @staticmethod
    def _failure(exc):
        if isinstance(exc, (_Failure, ControlStorageError)):
            return c.ControlFailure(exc.reason if exc.reason in c.REASONS else "CONTROL_STORAGE_UNAVAILABLE")
        if isinstance(exc, (ValueError, TypeError, KeyError, IndexError)):
            return c.ControlFailure("VERSION_UNAVAILABLE")
        return c.ControlFailure("CONTROL_STORAGE_UNAVAILABLE")

    def begin_context(
        self,
        *,
        credential_token: str,
        operation: Literal["remember", "recall", "get", "forget"],
        requested_scope: c.ScopeKey,
        use: c.UseRequest,
    ) -> BeginResult:
        # Fork inherits Python object identity and thread IDs; process ownership
        # must be checked before any parsing, ACL read, or new handle issuance.
        if getattr(self, "_process_id", None) != os.getpid():
            return c.ControlFailure("INVALID_HANDLE")
        try:
            if type(credential_token) is not str or not 1 <= len(credential_token) <= 256:
                return c.ControlFailure("INVALID_INPUT")
            if type(operation) is not str or operation not in _OPERATIONS:
                return c.ControlFailure("INVALID_INPUT")
            _preflight(credential_token, operation, requested_scope, use)
            scope = _clone(requested_scope, c.ScopeKey)
            use = _clone(use, c.UseRequest)
            if (
                scope.module_id is not None
                or use.use_mode != "control_only"
                or use.purpose_id != c.PURPOSE
                or type(use.as_of) is not c.NotApplicable
                or type(use.known_at) is not c.NotApplicable
            ):
                return c.ControlFailure("CAPABILITY_UNAVAILABLE")
            token_hash = hashlib.sha256(credential_token.encode()).hexdigest()
            context_use = c.UseContext(
                use.use_mode,
                use.purpose_id,
                1,
                c.digest("question", use.question),
                None if use.claim is None else c.digest("claim", use.claim),
                use.as_of,
                use.known_at,
            )
            deadline = time.monotonic() + use.timeout_ms / 1000
        except (ValueError, TypeError, AttributeError):
            return c.ControlFailure("INVALID_INPUT")
        try:
            snapshot = self._read(token_hash=token_hash, operation=operation, scope=scope, use=context_use)
            task = _task()
            if task is not None and task.cancelling():
                return c.ControlFailure("CANCEL_OBSERVED")
            if time.monotonic() >= deadline:
                return c.ControlFailure("DEADLINE_EXCEEDED")
            handle = object.__new__(ContextHandle)
            self._requests[handle] = _Request(
                secrets.token_bytes(32),
                self._service_nonce,
                token_hash,
                operation,
                scope,
                snapshot.use,
                snapshot.versions,
                deadline,
                threading.get_ident(),
                task,
            )
            return ContextOpened(handle, snapshot)
        except (
            _Failure,
            ControlStorageError,
            sqlite3.Error,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            OverflowError,
        ) as exc:
            return self._failure(exc)

    def _owned(self, context, *, closing=False):
        if getattr(self, "_process_id", None) != os.getpid():
            raise _Failure("INVALID_HANDLE")
        if type(context) is not ContextHandle or context not in self._requests:
            raise _Failure("INVALID_HANDLE")
        request = self._requests[context]
        if (
            request.service_nonce != self._service_nonce
            or request.thread_id != threading.get_ident()
            or request.task is not _task()
        ):
            raise _Failure("INVALID_HANDLE")
        if closing:
            return request
        if request.closed:
            raise _Failure("CONTEXT_CLOSED")
        if time.monotonic() >= request.deadline:
            raise _Failure("DEADLINE_EXCEEDED")
        if request.task is not None and request.task.cancelling():
            raise _Failure("CANCEL_OBSERVED")
        return request

    def snapshot(self, *, context: ContextHandle) -> c.SnapshotResult:
        try:
            request = self._owned(context)
            snapshot = self._read(
                token_hash=request.token_hash, operation=request.operation, scope=request.scope, use=request.use
            )
            self._owned(context)
            if snapshot.versions != request.baseline:
                return c.ControlFailure("STATE_CHANGED")
            return snapshot
        except (
            _Failure,
            ControlStorageError,
            sqlite3.Error,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            OverflowError,
        ) as exc:
            return self._failure(exc)

    def revalidate(
        self,
        *,
        context: ContextHandle,
        expected: c.VersionVector,
        phase: Literal["read", "expand", "commit", "return"],
    ) -> c.RevalidationResult:
        try:
            request = self._owned(context)
            if type(phase) is not str or phase not in _PHASES or type(expected) is not c.VersionVector:
                return c.ControlFailure("INVALID_INPUT")
            snapshot = self._read(
                token_hash=request.token_hash, operation=request.operation, scope=request.scope, use=request.use
            )
            self._owned(context)
            if expected != request.baseline:
                return c.ControlFailure("INVALID_INPUT")
            if snapshot.versions != request.baseline:
                return c.StaleContext()
            return c.Revalidated(snapshot.checked_at)
        except (
            _Failure,
            ControlStorageError,
            sqlite3.Error,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            OverflowError,
        ) as exc:
            failure = self._failure(exc)
            return c.DeniedContext() if failure.reason == "AUTHZ_DENIED" else failure

    def close_context(self, *, context: ContextHandle) -> c.CloseResult:
        try:
            request = self._owned(context, closing=True)
            request.closed = True
            request.token_hash = ""
            return c.ContextClosed()
        except _Failure as exc:
            return c.ControlFailure(exc.reason)


BeginResult = ContextOpened | c.ControlFailure
