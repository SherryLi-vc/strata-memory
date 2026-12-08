"""Private control-only reservations. These operation IDs can never be applied."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from uuid import uuid4

from . import contracts as c
from . import trust_stage as stage
from .lifecycle import ControlStorageError
from .store import ControlStore

RESERVATION_MIGRATION = "E00-CONTROL-0004-S3P1"
RESERVATION_TABLES = frozenset({"control_reservations", "control_reservation_audit"})
KINDS = ("reserve_canonical", "reserve_delete", "reserve_graph")
CAPABILITY = "control_prepare_only"
RESERVATION_DDL = (
    """CREATE TABLE control_reservations (
    operation_id TEXT PRIMARY KEY NOT NULL CHECK(length(operation_id)=36),
    authority_id TEXT NOT NULL REFERENCES control_authority(authority_id),
    activation_id TEXT NOT NULL CHECK(length(activation_id)=36),
    activation_generation INTEGER NOT NULL CHECK(typeof(activation_generation)='integer'
    AND activation_generation BETWEEN 1 AND 9223372036854775807),
    binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
    canonical_instance_id TEXT NOT NULL CHECK(length(canonical_instance_id)=36),
    admin_id TEXT NOT NULL CHECK(length(admin_id) BETWEEN 1 AND 128),
    bootstrap_sha256 TEXT NOT NULL CHECK(length(bootstrap_sha256)=64 AND bootstrap_sha256 NOT GLOB '*[^0-9a-f]*'),
    kind TEXT NOT NULL CHECK(kind IN ('reserve_canonical','reserve_delete','reserve_graph')),
    request_key_digest TEXT NOT NULL CHECK(length(request_key_digest)=64 AND request_key_digest NOT GLOB '*[^0-9a-f]*'),
    request_digest TEXT NOT NULL CHECK(length(request_digest)=64 AND request_digest NOT GLOB '*[^0-9a-f]*'),
    payload_digest TEXT NOT NULL CHECK(length(payload_digest)=64 AND payload_digest NOT GLOB '*[^0-9a-f]*'),
    base_json BLOB NOT NULL CHECK(typeof(base_json)='blob' AND length(base_json)<=8192),
    reserved_json BLOB NOT NULL CHECK(typeof(reserved_json)='blob' AND length(reserved_json)<=8192),
    status TEXT NOT NULL CHECK(status IN ('reserved','aborted')),
    execution_capability TEXT NOT NULL CHECK(execution_capability='control_prepare_only'),
    created_at TEXT NOT NULL, aborted_at TEXT,
    CHECK((status='reserved' AND aborted_at IS NULL)
    OR (status='aborted' AND aborted_at IS NOT NULL AND aborted_at>=created_at)),
    UNIQUE(authority_id,activation_id,binding_id,admin_id,kind,request_key_digest))""",
    """CREATE TABLE control_reservation_audit (
    event_id TEXT PRIMARY KEY NOT NULL CHECK(length(event_id)=36),
    operation_id TEXT NOT NULL REFERENCES control_reservations(operation_id),
    event TEXT NOT NULL CHECK(event IN ('reserved','aborted')),
    admin_id TEXT NOT NULL CHECK(length(admin_id) BETWEEN 1 AND 128),created_at TEXT NOT NULL,
    UNIQUE(operation_id,event))""",
)


@dataclass(frozen=True, slots=True)
class ReservationBase:
    authority_id: str
    activation_id: str
    activation_generation: int
    canonical_instance_id: str
    policy_revision: int
    canonical_epoch: int
    deletion_epoch: int
    graph_epoch: int
    trust_revision: int

    def __post_init__(self):
        for name in ("authority_id", "activation_id", "canonical_instance_id"):
            value = getattr(self, name)
            if type(value) is not str or len(value) != 36:
                raise ValueError("Invalid UUID")
            c._uuid(value)
        for name in (
            "activation_generation",
            "policy_revision",
            "canonical_epoch",
            "deletion_epoch",
            "graph_epoch",
            "trust_revision",
        ):
            c.revision(getattr(self, name))


@dataclass(frozen=True, slots=True)
class ReservationFailure:
    reason: str
    status: str = "unavailable"


@dataclass(frozen=True, slots=True)
class MigrationResult:
    status: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ReservationStatus:
    operation_id: str
    binding_id: str
    kind: str
    base: ReservationBase
    reserved: ReservationBase
    status: str
    execution_capability: str = CAPABILITY
    business_applied: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Reserved(ReservationStatus):
    status: str = "reserved"


@dataclass(frozen=True, slots=True, kw_only=True)
class Aborted(ReservationStatus):
    status: str = "aborted"


class _Failure(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class ReservationInitializationError(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


_ERRORS = (
    _Failure,
    stage._Failure,
    ControlStorageError,
    OSError,
    sqlite3.Error,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


def _failure(exc):
    if isinstance(exc, _Failure):
        return ReservationFailure(exc.reason)
    failure = stage._safe_failure(exc)
    return ReservationFailure(
        failure.reason
        if failure.reason
        in ("ADMIN_UNAVAILABLE", "STATE_CHANGED", "CONTROL_BUSY", "CAPABILITY_UNAVAILABLE", "LIMIT_EXCEEDED")
        else "CONTROL_STORAGE_UNAVAILABLE"
    )


def _base(value):
    if type(value) is not ReservationBase:
        raise ValueError("Invalid base")
    return ReservationBase(**{f.name: getattr(value, f.name) for f in fields(ReservationBase)})


def _current(authority, binding):
    return ReservationBase(
        **{
            f.name: authority[f.name]
            if f.name in ("authority_id", "activation_id", "activation_generation")
            else binding[f.name]
            for f in fields(ReservationBase)
        }
    )


def _next(base, kind):
    changed = {"canonical_epoch": base.canonical_epoch + 1}
    if kind == "reserve_delete":
        changed["deletion_epoch"] = base.deletion_epoch + 1
    if kind in ("reserve_delete", "reserve_graph"):
        changed["graph_epoch"] = base.graph_epoch + 1
    try:
        return replace(base, **changed)
    except ValueError:
        raise _Failure("STATE_CHANGED") from None


def _request(binding_id, kind, payload_digest, expected):
    return stage._sha(
        stage._canonical(
            dict(
                schema="strata.control-reservation-request/1",
                binding_id=binding_id,
                kind=kind,
                payload_digest=payload_digest,
                expected=asdict(expected),
            )
        )
    )


def _inputs(binding_id, operation_id=None, expected=None, kind=None, payload_digest=None, request_key=None):
    try:
        if type(binding_id) is not str or len(binding_id) > 128:
            raise ValueError()
        c.identifier(binding_id)
        if operation_id is not None:
            if type(operation_id) is not str or len(operation_id) != 36:
                raise ValueError()
            c._uuid(operation_id)
        rebuilt = None if expected is None else _base(expected)
        if kind is not None:
            if type(kind) is not str or kind not in KINDS:
                raise ValueError()
            c._digest(payload_digest)
            if type(request_key) is not str or len(request_key) > 128:
                raise ValueError()
            c.identifier(request_key)
        values = [binding_id, operation_id, kind, payload_digest, request_key]
        if rebuilt is not None:
            values.extend(getattr(rebuilt, f.name) for f in fields(ReservationBase))
        # All strings already have small bounded validation, before JSON encoding.
        if sum(len(v.encode("utf-8")) if type(v) is str else 8 for v in values if v is not None) > 16384:
            raise _Failure("LIMIT_EXCEEDED")
        return rebuilt
    except (ValueError, TypeError, AttributeError, UnicodeError):
        raise _Failure("INVALID_INPUT") from None


def _capability(conn):
    stage._schema(conn, require_stage=True)
    if (
        conn.execute("SELECT 1 FROM control_migrations WHERE migration_id=?", (RESERVATION_MIGRATION,)).fetchone()
        is None
    ):
        raise _Failure("CAPABILITY_UNAVAILABLE")


class ReservationService:
    def __new__(cls):
        raise TypeError("Protected bootstrap factory required")

    @classmethod
    def open_experiment(cls, *, bootstrap_path: str):
        try:
            admin = stage.TrustStageService.open_experiment(bootstrap_path=bootstrap_path)
            result = object.__new__(cls)
            result._administrator = admin
            result._store = admin._store
            return result
        except stage.TrustStageInitializationError as exc:
            raise ReservationInitializationError(exc.reason) from None

    def _checkpoint(self, point):
        # Private owned-process fault-test hook; never supplied in a request.
        pass

    def _identity(self, conn, binding_id):
        admin = self._administrator
        fixture = admin._fixtures.get(binding_id)
        row = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
        control = conn.execute("SELECT * FROM control_bindings WHERE binding_id=?", (binding_id,)).fetchone()
        authority = conn.execute("SELECT * FROM control_authority WHERE singleton=1").fetchone()
        if (
            fixture is None
            or row is None
            or control is None
            or authority is None
            or authority["authority_id"] != fixture.authority_id
            or control["canonical_instance_id"] != fixture.canonical_instance_id
            or control["canonical_real_path"] != fixture.test_database_path
            or str(Path(row["palace"]) / "truth" / "strata.db") != fixture.test_database_path
            or control["state"] != "active"
        ):
            raise _Failure("STATE_CHANGED")
        c.ScopeKey(
            **{name: row[name] for name in ("tenant_id", "user_id", "binding_id", "project_id", "memory_space_id")},
            module_id=None,
        )
        _current(authority, control)
        return authority, control

    def _finish(self, budget, point):
        self._checkpoint(point)
        self._administrator._check_admin()
        budget.check(force=True)

    def migrate_reservations(self):
        try:
            budget = stage._Budget()
            self._administrator._check_admin()
            with self._store._administrative() as conn:
                conn.execute("BEGIN IMMEDIATE")
                self._store._check_active(conn)
                stage._schema(conn, require_stage=True)
                for binding_id in self._administrator._fixtures:
                    self._identity(conn, binding_id)
                if conn.execute("SELECT 1 FROM control_bindings WHERE pending_operation_id IS NOT NULL").fetchone():
                    raise _Failure("OPERATION_PENDING")
                exists = (
                    conn.execute(
                        "SELECT 1 FROM control_migrations WHERE migration_id=?", (RESERVATION_MIGRATION,)
                    ).fetchone()
                    is not None
                )
                if not exists:
                    for sql in RESERVATION_DDL:
                        conn.execute(sql)
                    conn.execute(
                        "INSERT INTO control_migrations VALUES(?,1,?)", (RESERVATION_MIGRATION, ControlStore._now())
                    )
                self._finish(budget, "migration_before_commit")
                conn.commit()
            return MigrationResult("already_present" if exists else "migrated")
        except _ERRORS as exc:
            return _failure(exc)

    def _load(self, conn, binding_id, operation_id, budget):
        lengths = conn.execute(
            "SELECT length(base_json),length(reserved_json) FROM control_reservations "
            "WHERE operation_id=? AND binding_id=?",
            (operation_id, binding_id),
        ).fetchone()
        if lengths is None:
            raise _Failure("STATE_CHANGED")
        if any(type(n) is not int or not 0 < n <= 8192 for n in lengths):
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE")
        row = conn.execute("SELECT * FROM control_reservations WHERE operation_id=?", (operation_id,)).fetchone()
        if row["execution_capability"] != CAPABILITY:
            raise _Failure("CAPABILITY_UNAVAILABLE")
        try:
            parsed = []
            for key in ("base_json", "reserved_json"):
                raw = row[key]
                obj = stage._parse(raw, 8192, budget)
                if type(obj) is not dict or set(obj) != {f.name for f in fields(ReservationBase)}:
                    raise ValueError()
                base = ReservationBase(**obj)
                if stage._canonical(asdict(base)) != raw:
                    raise ValueError()
                parsed.append(base)
            base, reserved = parsed
            for key in ("operation_id", "authority_id", "activation_id", "canonical_instance_id"):
                c._uuid(row[key])
            for key in ("bootstrap_sha256", "request_key_digest", "request_digest", "payload_digest"):
                c._digest(row[key])
            c.identifier(row["binding_id"])
            c.identifier(row["admin_id"])
            c.revision(row["activation_generation"])
            created = stage._utc(row["created_at"])
            if row["status"] not in ("reserved", "aborted") or row["kind"] not in KINDS:
                raise ValueError()
            if row["status"] == "reserved":
                if row["aborted_at"] is not None:
                    raise ValueError()
            elif stage._utc(row["aborted_at"]) < created:
                raise ValueError()
            if reserved != _next(base, row["kind"]) or row["request_digest"] != _request(
                binding_id, row["kind"], row["payload_digest"], base
            ):
                raise ValueError()
            for key in ("authority_id", "activation_id", "activation_generation", "canonical_instance_id"):
                if row[key] != getattr(base, key) or row[key] != getattr(reserved, key):
                    raise ValueError()
        except (ValueError, TypeError, stage._Failure, _Failure):
            raise _Failure("CONTROL_STORAGE_UNAVAILABLE") from None
        authority, control = self._identity(conn, binding_id)
        if (
            row["admin_id"] != self._administrator._admin
            or row["bootstrap_sha256"] != self._administrator._bootstrap_sha
        ):
            raise _Failure("ADMIN_UNAVAILABLE")
        current = _current(authority, control)
        if any(
            getattr(current, key) != getattr(base, key)
            for key in ("authority_id", "activation_id", "activation_generation", "canonical_instance_id")
        ):
            raise _Failure("STATE_CHANGED")
        if row["status"] == "reserved" and (control["pending_operation_id"] != operation_id or current != reserved):
            raise _Failure("STATE_CHANGED")
        result_type = Reserved if row["status"] == "reserved" else Aborted
        return result_type(
            operation_id=operation_id, binding_id=binding_id, kind=row["kind"], base=base, reserved=reserved
        )

    def prepare(self, *, binding_id: str, kind: str, payload_digest: str, expected: ReservationBase, request_key: str):
        try:
            if kind is None:
                raise _Failure("INVALID_INPUT")
            expected = _inputs(
                binding_id, expected=expected, kind=kind, payload_digest=payload_digest, request_key=request_key
            )
            if expected is None:
                raise _Failure("INVALID_INPUT")
            budget = stage._Budget()
            self._administrator._check_admin()
            with self._store.locked() as conn:
                _capability(conn)
                authority, control = self._identity(conn, binding_id)
                current = _current(authority, control)
                digest = _request(binding_id, kind, payload_digest, expected)
                key = stage._sha(request_key.encode("utf-8"))
                previous = conn.execute(
                    "SELECT operation_id,request_digest FROM control_reservations "
                    "WHERE authority_id=? AND activation_id=? AND binding_id=? "
                    "AND admin_id=? AND kind=? AND request_key_digest=?",
                    (current.authority_id, current.activation_id, binding_id, self._administrator._admin, kind, key),
                ).fetchone()
                if previous:
                    if previous["request_digest"] != digest:
                        raise _Failure("KEY_CONFLICT")
                    result = self._load(conn, binding_id, previous["operation_id"], budget)
                else:
                    if control["pending_operation_id"] is not None:
                        raise _Failure("OPERATION_PENDING")
                    if current != expected:
                        raise _Failure("STATE_CHANGED")
                    if conn.execute("SELECT count(*) FROM control_reservations").fetchone()[0] >= 1000:
                        raise _Failure("LIMIT_EXCEEDED")
                    reserved = _next(current, kind)
                    operation_id = str(uuid4())
                    now = ControlStore._now()
                    conn.execute(
                        "INSERT INTO control_reservations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            operation_id,
                            current.authority_id,
                            current.activation_id,
                            current.activation_generation,
                            binding_id,
                            current.canonical_instance_id,
                            self._administrator._admin,
                            self._administrator._bootstrap_sha,
                            kind,
                            key,
                            digest,
                            payload_digest,
                            stage._canonical(asdict(current)),
                            stage._canonical(asdict(reserved)),
                            "reserved",
                            CAPABILITY,
                            now,
                            None,
                        ),
                    )
                    conn.execute(
                        "UPDATE control_bindings SET canonical_epoch=?,deletion_epoch=?,graph_epoch=?,"
                        "pending_operation_id=?,changed_at=? WHERE binding_id=?",
                        (
                            reserved.canonical_epoch,
                            reserved.deletion_epoch,
                            reserved.graph_epoch,
                            operation_id,
                            now,
                            binding_id,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO control_reservation_audit VALUES(?,?,?,?,?)",
                        (str(uuid4()), operation_id, "reserved", self._administrator._admin, now),
                    )
                    result = Reserved(
                        operation_id=operation_id, binding_id=binding_id, kind=kind, base=current, reserved=reserved
                    )
                self._finish(budget, "prepare_before_commit")
            self._checkpoint("prepare_after_commit")
            return result
        except _ERRORS as exc:
            return _failure(exc)

    def inspect(self, *, binding_id: str, operation_id: str):
        try:
            if operation_id is None:
                raise _Failure("INVALID_INPUT")
            _inputs(binding_id, operation_id=operation_id)
            budget = stage._Budget()
            self._administrator._check_admin()
            with self._store.locked(readonly=True) as conn:
                _capability(conn)
                result = self._load(conn, binding_id, operation_id, budget)
                self._finish(budget, "inspect_before_return")
            return ReservationStatus(
                operation_id=result.operation_id,
                binding_id=result.binding_id,
                kind=result.kind,
                base=result.base,
                reserved=result.reserved,
                status=result.status,
            )
        except _ERRORS as exc:
            return _failure(exc)

    def abort_unapplied(self, *, binding_id: str, operation_id: str, expected_reserved: ReservationBase):
        try:
            if operation_id is None:
                raise _Failure("INVALID_INPUT")
            expected = _inputs(binding_id, operation_id=operation_id, expected=expected_reserved)
            if expected is None:
                raise _Failure("INVALID_INPUT")
            budget = stage._Budget()
            self._administrator._check_admin()
            with self._store.locked() as conn:
                _capability(conn)
                result = self._load(conn, binding_id, operation_id, budget)
                if expected != result.reserved:
                    raise _Failure("STATE_CHANGED")
                if result.status == "reserved":
                    now = ControlStore._now()
                    conn.execute(
                        "UPDATE control_reservations SET status='aborted',aborted_at=? WHERE operation_id=?",
                        (now, operation_id),
                    )
                    conn.execute(
                        "UPDATE control_bindings SET pending_operation_id=NULL,changed_at=? "
                        "WHERE binding_id=? AND pending_operation_id=?",
                        (now, binding_id, operation_id),
                    )
                    conn.execute(
                        "INSERT INTO control_reservation_audit VALUES(?,?,?,?,?)",
                        (str(uuid4()), operation_id, "aborted", self._administrator._admin, now),
                    )
                self._finish(budget, "abort_before_commit")
            self._checkpoint("abort_after_commit")
            return Aborted(
                operation_id=result.operation_id,
                binding_id=binding_id,
                kind=result.kind,
                base=result.base,
                reserved=result.reserved,
            )
        except _ERRORS as exc:
            return _failure(exc)
