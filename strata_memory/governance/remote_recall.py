"""RS1 offline synthetic grant administration. No network, secrets or auto-DDL.

Grant records are data, never production capabilities. Registry file write
access belongs to the trusted offline operator. Runtime guards are a separate
slice; registration alone cannot authorize a provider request.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

MIGRATION_ID = "rs1-offline-registry-001"
MAX_VERSION = 2147483647
MAX_MS = 253402300799999
DAY_MS = 86400000
SCOPE_KEYS = ("binding_id", "project_id", "memory_space_id", "tenant_id", "user_id", "resolved_palace")
LIMITS = {
    "max_requests": (1, 2),
    "max_documents": (0, 31),
    "max_text_codepoints": (1, 2000),
    "max_text_utf8_bytes": (1, 32768),
    "max_request_bytes": (1, 32768),
    "max_response_bytes": (1, 1048576),
}
BASE_DDL = (
    """CREATE TABLE bindings (
                binding_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, memory_space_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, palace TEXT NOT NULL UNIQUE,
                allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL,
                UNIQUE(tenant_id,user_id,project_id,memory_space_id))""",
    """CREATE TABLE credentials (
                token_hash TEXT PRIMARY KEY, binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
                allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)""",
)
RS1_DDL = (
    """CREATE TABLE remote_recall_grants (
 grant_id TEXT PRIMARY KEY NOT NULL,
 version INTEGER NOT NULL CHECK(version BETWEEN 1 AND 2147483647),
 binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
 project_id TEXT NOT NULL, memory_space_id TEXT NOT NULL,
 tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, resolved_palace TEXT NOT NULL,
 purpose TEXT NOT NULL CHECK(purpose='semantic_recall'),
 endpoint TEXT NOT NULL CHECK(endpoint='https://api.siliconflow.cn/v1/embeddings'),
 model TEXT NOT NULL CHECK(model='BAAI/bge-m3'),
 expires_at_ms INTEGER NOT NULL CHECK(expires_at_ms BETWEEN 1 AND 253402300799999),
 revoked INTEGER NOT NULL CHECK(revoked IN (0,1)),
 synthetic_only INTEGER NOT NULL CHECK(synthetic_only=1),
 manifest_json TEXT NOT NULL,
 synthetic_manifest_sha256 TEXT NOT NULL CHECK(length(synthetic_manifest_sha256)=64),
 max_requests INTEGER NOT NULL CHECK(max_requests BETWEEN 1 AND 2),
 max_documents INTEGER NOT NULL CHECK(max_documents BETWEEN 0 AND 31),
 max_text_codepoints INTEGER NOT NULL CHECK(max_text_codepoints BETWEEN 1 AND 2000),
 max_text_utf8_bytes INTEGER NOT NULL CHECK(max_text_utf8_bytes BETWEEN 1 AND 32768),
 max_request_bytes INTEGER NOT NULL CHECK(max_request_bytes BETWEEN 1 AND 32768),
 max_response_bytes INTEGER NOT NULL CHECK(max_response_bytes BETWEEN 1 AND 1048576),
 secret_ref TEXT NOT NULL,
 created_at_ms INTEGER NOT NULL CHECK(created_at_ms BETWEEN 1 AND 253402300799999),
 updated_at_ms INTEGER NOT NULL CHECK(updated_at_ms BETWEEN created_at_ms AND 253402300799999)
) STRICT;""",
    """CREATE TABLE remote_dispatch_attempts (
 request_id TEXT NOT NULL,
 batch_index INTEGER NOT NULL CHECK(batch_index IN (0,1)),
 grant_id TEXT NOT NULL REFERENCES remote_recall_grants(grant_id),
 grant_version INTEGER NOT NULL CHECK(grant_version BETWEEN 1 AND 2147483647),
 binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
 authorized_at_ms INTEGER NOT NULL CHECK(authorized_at_ms BETWEEN 1 AND 253402300799999),
 input_count INTEGER NOT NULL CHECK(input_count BETWEEN 1 AND 16),
 request_bytes INTEGER NOT NULL CHECK(request_bytes BETWEEN 1 AND 32768),
 request_sha256 TEXT NOT NULL CHECK(length(request_sha256)=64),
 state TEXT NOT NULL CHECK(state='authorized_attempt'),
 PRIMARY KEY(request_id,batch_index)
) STRICT;""",
)


class RS1Error(ValueError):
    """Safe fixed errors; no raw input, SQL details or credentials."""


@dataclass(frozen=True)
class OfflineGrantSpec:
    canonical_json: bytes


@dataclass(frozen=True)
class GrantRecord:
    grant_id: str
    version: int
    revoked: bool
    spec: OfflineGrantSpec


def _fail(code="RS1_SPEC_INVALID"):
    raise RS1Error(code)


def _plain(value, depth=1):
    if depth > 8:
        _fail()
    if type(value) is dict:
        # Check every key BEFORE membership, lookup, equality or sorting.
        if any(type(key) is not str for key in value):
            _fail()
        for item in value.values():
            _plain(item, depth + 1)
    elif type(value) is list:
        for item in value:
            _plain(item, depth + 1)
    elif type(value) not in (str, int, bool, type(None)):
        _fail()


def _keys(obj, keys):
    if type(obj) is not dict or set(obj) != set(keys):
        _fail()


def _integer(value, lo, hi):
    if type(value) is not int or not lo <= value <= hi:
        _fail()


def _identifier(value):
    if type(value) is not str or not 1 <= len(value) <= 128 or value != value.strip() or "\0" in value:
        _fail()


def _uuid(value):
    if type(value) is not str:
        _fail()
    try:
        parsed = UUID(value)
        if parsed.version != 4 or str(parsed) != value:
            _fail()
    except ValueError:
        _fail()


def _hash(value):
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        _fail()


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def validate_offline_mapping(data, *, now_ms: int) -> OfflineGrantSpec:
    try:
        _plain(data)
        _integer(now_ms, 1, MAX_MS)
        _keys(
            data,
            (
                "schema",
                "grant_id",
                "scope",
                "purpose",
                "endpoint",
                "model",
                "expires_at_ms",
                "synthetic_only",
                "manifest",
                "limits",
                "secret_ref",
            ),
        )
        if (
            data["schema"] != "strata.rs1.offline-grant/1"
            or data["purpose"] != "semantic_recall"
            or data["endpoint"] != "https://api.siliconflow.cn/v1/embeddings"
            or data["model"] != "BAAI/bge-m3"
            or data["synthetic_only"] is not True
        ):
            _fail()
        _uuid(data["grant_id"])
        scope = data["scope"]
        _keys(scope, SCOPE_KEYS)
        for key in SCOPE_KEYS[:-1]:
            _identifier(scope[key])
        palace = scope["resolved_palace"]
        if (
            type(palace) is not str
            or "\0" in palace
            or len(palace.encode()) > 4096
            or not Path(palace).is_absolute()
            or str(Path(palace)) != palace
            or ".." in Path(palace).parts
        ):
            _fail()
        expiry = data["expires_at_ms"]
        _integer(expiry, 1, MAX_MS)
        if not now_ms < expiry <= now_ms + DAY_MS:
            _fail()
        if type(data["secret_ref"]) is not str or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", data["secret_ref"]):
            _fail()
        _keys(data["limits"], LIMITS)
        for key, (lo, hi) in LIMITS.items():
            _integer(data["limits"][key], lo, hi)
        manifest = data["manifest"]
        _keys(manifest, ("schema", "scope", "purpose", "expires_at_ms", "query_sha256", "rows"))
        if (
            manifest["schema"] != "strata.rs1.synthetic-manifest/1"
            or manifest["scope"] != scope
            or manifest["purpose"] != data["purpose"]
            or type(manifest["expires_at_ms"]) is not int
            or manifest["expires_at_ms"] != expiry
        ):
            _fail()
        _hash(manifest["query_sha256"])
        rows = manifest["rows"]
        if type(rows) is not list or len(rows) > min(31, data["limits"]["max_documents"]):
            _fail()
        ids = []
        for row in rows:
            _keys(row, ("memory_id", "text_sha256", "row_sha256"))
            _identifier(row["memory_id"])
            _hash(row["text_sha256"])
            _hash(row["row_sha256"])
            ids.append(row["memory_id"])
        if ids != sorted(set(ids)):
            _fail()
        canonical = _canonical(data)
        if len(canonical) > 65536:
            _fail()
        return OfflineGrantSpec(canonical)
    except (UnicodeError, TypeError, OverflowError, RecursionError):
        _fail()


def _pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            _fail()
        obj[key] = value
    return obj


def parse_offline_spec(raw: bytes, *, now_ms: int) -> OfflineGrantSpec:
    if type(raw) is not bytes or len(raw) > 65536 or raw.startswith(b"\xef\xbb\xbf"):
        _fail()
    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=lambda _: _fail(),
            parse_float=lambda _: _fail(),
        )
        return validate_offline_mapping(data, now_ms=now_ms)
    except (ValueError, UnicodeError, RecursionError):
        _fail()


def _tokens(sql):
    # Preserve quoted literals exactly; whitespace/semicolon alone are ignored.
    return tuple(re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[A-Za-z_][A-Za-z_0-9]*|[0-9]+|[^\s;]", sql))


def _shape(conn, name):
    row = conn.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone()
    if row is None:
        return None
    indexes = []
    for idx in conn.execute(f'PRAGMA index_list("{name}")'):
        quoted_name = idx[1].replace('"', '""')
        indexes.append((tuple(idx), tuple(tuple(x) for x in conn.execute(f'PRAGMA index_xinfo("{quoted_name}")'))))
    return (
        _tokens(row[0]),
        tuple(tuple(x) for x in conn.execute(f'PRAGMA table_xinfo("{name}")')),
        tuple(tuple(x) for x in conn.execute(f'PRAGMA foreign_key_list("{name}")')),
        tuple(sorted(indexes)),
        tuple(tuple(x) for x in conn.execute("PRAGMA table_list") if x[1] == name),
        tuple(
            tuple(x)
            for x in conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=?", (name,))
        ),
    )


def _check_schema(conn, *, remote: bool):
    if sqlite3.sqlite_version_info < (3, 37) or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        _fail("RS1_SCHEMA_INVALID")
    reference = sqlite3.connect(":memory:")
    try:
        for ddl in BASE_DDL + RS1_DDL:
            reference.execute(ddl)
        names = ("bindings", "credentials") + (("remote_recall_grants", "remote_dispatch_attempts") if remote else ())
        for name in names:
            if _shape(conn, name) != _shape(reference, name):
                _fail("RS1_SCHEMA_INVALID")
    finally:
        reference.close()


def validate_rs1_schema(conn):
    try:
        _check_schema(conn, remote=True)
    except sqlite3.Error:
        _fail("RS1_SCHEMA_INVALID")


def migrate_rs1(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        _fail("RS1_TRANSACTION_REQUIRED")
    try:
        _check_schema(conn, remote=False)
        existing = conn.execute(
            "SELECT name FROM sqlite_schema WHERE name IN (?,?)", ("remote_recall_grants", "remote_dispatch_attempts")
        ).fetchall()
        if not existing:
            for ddl in RS1_DDL:
                conn.execute(ddl)
        validate_rs1_schema(conn)
    except sqlite3.Error:
        _fail("RS1_SCHEMA_INVALID")


@contextmanager
def offline_registry_transaction(path: Path, *, lock_deadline: float):
    conn = None
    try:
        remaining = lock_deadline - time.monotonic()
        if remaining <= 0:
            _fail("RECALL_BUSY")
        conn = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=rw", uri=True, timeout=remaining)
        conn.execute("PRAGMA foreign_keys=ON")
        remaining_ms = max(0, math.floor((lock_deadline - time.monotonic()) * 1000))
        if not remaining_ms:
            _fail("RECALL_BUSY")
        conn.execute(f"PRAGMA busy_timeout={remaining_ms}")
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        try:
            if conn.in_transaction:
                _commit(conn)
        except sqlite3.Error:
            raise RS1Error("RS1_COMMIT_UNKNOWN") from None
    except BaseException as exc:
        if conn is not None:
            conn.rollback()
        if isinstance(exc, sqlite3.Error):
            code = "RECALL_BUSY" if getattr(exc, "sqlite_errorcode", None) in (5, 6) else "RS1_STORAGE_ERROR"
            raise RS1Error(code) from None
        raise
    finally:
        if conn is not None:
            conn.close()


def _commit(conn):
    conn.commit()


@dataclass(frozen=True)
class SnapshotRow:
    memory_id: str
    fact_claim: str
    row_sha256: str


@dataclass(frozen=True)
class Snapshot:
    scope: tuple[str, ...]
    grant_id: str
    grant_version: int
    captured_at_ms: int
    query_sha256: str
    rows: tuple[SnapshotRow, ...]


@dataclass(frozen=True)
class DispatchPermit:
    permit_id: str
    request_id: str
    batch_index: int
    grant_id: str
    grant_version: int
    binding_id: str
    request_sha256: str
    authorized_at_ms: int


@dataclass(frozen=True)
class DispatchDecision:
    permit: DispatchPermit | None = None
    failure: str | None = None


@dataclass(frozen=True)
class DeliveryView:
    scope: tuple[str, ...]
    semantic_valid: bool
    fallback_reason: str | None


def _owner():
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return threading.get_ident(), task


def check_cancelled():
    task = _owner()[1]
    if task is not None and task.cancelling():
        raise asyncio.CancelledError


class PermitAuthority:
    """Process-local object identities, not serializable tokens or grant DTOs."""

    def __init__(self):
        self._pid = os.getpid()
        self._pending = {}
        self._lock = threading.Lock()

    def issue(self, fields):
        # A fork may inherit a locked mutex. Reject BEFORE touching that lock.
        if os.getpid() != self._pid:
            _fail("RS1_PROCESS_CHANGED")
        permit = DispatchPermit(str(uuid4()), *fields)
        with self._lock:
            self._pending[id(permit)] = (permit, _owner(), tuple(vars(permit).values()))
        return permit

    def consume(self, permit, *, request_bytes):
        if os.getpid() != self._pid:
            return False
        if type(permit) is not DispatchPermit:
            return False
        with self._lock:
            prior = self._pending.pop(id(permit), None)
            if prior is None or prior[0] is not permit or prior[1] != _owner() or type(request_bytes) is not bytes:
                return False
            actual = tuple(vars(permit).values())
            expected = prior[2]
            return (
                len(actual) == len(expected)
                and all(type(a) is type(b) for a, b in zip(actual, expected, strict=True))
                and actual == expected
                and hashlib.sha256(request_bytes).hexdigest() == expected[-2]
            )


ROW_FIELDS = (
    "id",
    "tenant_id",
    "user_id",
    "fact_claim",
    "summary",
    "status",
    "valid_from",
    "valid_to",
    "expires_at",
    "is_scratch",
    "session_id",
    "is_negative_schema",
    "layer",
)


def row_digest(row):
    if type(row) is not dict or any(type(k) is not str for k in row):
        _fail()
    data = {key: row.get(key) for key in ROW_FIELDS}
    if any(type(v) not in (str, int, float, bool, type(None)) for v in data.values()):
        _fail()
    try:
        return hashlib.sha256(_canonical(data)).hexdigest()
    except (ValueError, UnicodeError):
        _fail()


def scope_of(binding):
    return tuple(binding[k] for k in SCOPE_KEYS[:-1]) + (binding["palace"],)


def current_grant(conn, grant_id, binding, snapshot=None):
    if snapshot is not None and (
        type(snapshot) is not Snapshot
        or type(snapshot.scope) is not tuple
        or len(snapshot.scope) != 6
        or any(type(x) is not str for x in snapshot.scope)
        or type(snapshot.grant_id) is not str
        or type(snapshot.grant_version) is not int
    ):
        _fail("EGRESS_DENIED")
    now = time.time_ns() // 1000000
    record = read_remote_grant(conn, grant_id, now_ms=now)
    data = json.loads(record.spec.canonical_json)
    if (
        record.revoked
        or data["expires_at_ms"] <= now
        or tuple(data["scope"][k] for k in SCOPE_KEYS) != scope_of(binding)
    ):
        _fail("EGRESS_DENIED")
    if snapshot is not None and (
        snapshot.grant_id != grant_id or snapshot.grant_version != record.version or snapshot.scope != scope_of(binding)
    ):
        _fail("EGRESS_DENIED")
    return data


def snapshot_valid(store, snapshot):
    if type(snapshot) is not Snapshot or type(snapshot.rows) is not tuple or len(snapshot.rows) > 31:
        return False
    active = {
        row["id"]: row for row in store.list_active(tenant_id=snapshot.scope[3], user_id=snapshot.scope[4], limit=300)
    }
    ids = []
    for item in snapshot.rows:
        if (
            type(item) is not SnapshotRow
            or type(item.memory_id) is not str
            or type(item.fact_claim) is not str
            or type(item.row_sha256) is not str
        ):
            return False
        row = active.get(item.memory_id)
        if row is None or item.fact_claim != row["fact_claim"] or row_digest(row) != item.row_sha256:
            return False
        ids.append(item.memory_id)
    return ids == sorted(set(ids))


def prepare_dispatch(
    conn, store, snapshot, grant_id, *, request_id, batch_index, request_bytes: bytes, input_count: int, now_ms: int
):
    """Return pending fields/failure; caller may issue only AFTER known commit."""
    _uuid(request_id)
    _integer(batch_index, 0, 1)
    _integer(input_count, 1, 16)
    if type(request_bytes) is not bytes or len(request_bytes) > 32768 or type(snapshot) is not Snapshot:
        _fail()
    digest = hashlib.sha256(request_bytes).hexdigest()
    fields = (request_id, batch_index, grant_id, snapshot.grant_version, snapshot.scope[0], digest, now_ms)
    prior = conn.execute(
        "SELECT grant_id,grant_version,binding_id,input_count,request_bytes,request_sha256 "
        "FROM remote_dispatch_attempts WHERE request_id=? AND batch_index=?",
        (request_id, batch_index),
    ).fetchone()
    expected = (grant_id, snapshot.grant_version, snapshot.scope[0], input_count, len(request_bytes), digest)
    if prior is not None:
        return None, "DUPLICATE_ATTEMPT" if tuple(prior) == expected else "REQUEST_CHANGED"
    if not snapshot_valid(store, snapshot):
        _fail("SNAPSHOT_CHANGED")
    row = read_remote_grant(conn, grant_id, now_ms=now_ms)
    data = json.loads(row.spec.canonical_json)
    limits = data["limits"]
    if batch_index >= limits["max_requests"] or len(request_bytes) > limits["max_request_bytes"]:
        _fail("INPUT_LIMIT")
    try:
        wire = json.loads(request_bytes.decode(), object_pairs_hook=_pairs)
        _plain(wire)
        _keys(wire, ("model", "input", "encoding_format"))
        texts = wire["input"]
        if (
            wire["model"] != "BAAI/bge-m3"
            or wire["encoding_format"] != "float"
            or type(texts) is not list
            or len(texts) != input_count
            or any(type(x) is not str or not 1 <= len(x) <= limits["max_text_codepoints"] for x in texts)
        ):
            _fail("INPUT_LIMIT")
        documents = [item.fact_claim for item in snapshot.rows]
        from .secrets import contains_secret

        if any(contains_secret(text) for text in texts + documents):
            _fail("SECRET_DETECTED")
        if batch_index == 0:
            query = texts[0]
            if (
                hashlib.sha256(query.encode()).hexdigest() != snapshot.query_sha256
                or texts != ([query] + documents)[:16]
            ):
                _fail("EGRESS_DENIED")
            if sum(len(x.encode()) for x in [query] + documents) > limits["max_text_utf8_bytes"]:
                _fail("INPUT_LIMIT")
        else:
            previous = conn.execute(
                "SELECT grant_id,grant_version,binding_id FROM remote_dispatch_attempts "
                "WHERE request_id=? AND batch_index=0",
                (request_id,),
            ).fetchone()
            if previous is None or tuple(previous) != expected[:3] or texts != documents[15:31]:
                _fail("EGRESS_DENIED")
        manifest = data["manifest"]
        actual_rows = [
            dict(
                memory_id=item.memory_id,
                text_sha256=hashlib.sha256(item.fact_claim.encode()).hexdigest(),
                row_sha256=item.row_sha256,
            )
            for item in snapshot.rows
        ]
        if manifest["query_sha256"] != snapshot.query_sha256 or manifest["rows"] != actual_rows:
            _fail("EGRESS_DENIED")
        if len(documents) > limits["max_documents"]:
            _fail("INPUT_LIMIT")
    except (UnicodeError, ValueError, KeyError, RecursionError) as exc:
        if type(exc) is RS1Error:
            raise
        _fail("EGRESS_DENIED")
    conn.execute(
        "INSERT INTO remote_dispatch_attempts VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            request_id,
            batch_index,
            grant_id,
            snapshot.grant_version,
            snapshot.scope[0],
            now_ms,
            input_count,
            len(request_bytes),
            digest,
            "authorized_attempt",
        ),
    )
    return fields, None


def _require_transaction(conn):
    if not conn.in_transaction:
        _fail("RS1_TRANSACTION_REQUIRED")
    validate_rs1_schema(conn)


def _record(conn, grant_id):
    _uuid(grant_id)
    cursor = conn.execute("SELECT * FROM remote_recall_grants WHERE grant_id=?", (grant_id,))
    row = cursor.fetchone()
    return dict(zip((c[0] for c in cursor.description), row, strict=True)) if row is not None else None


def read_remote_grant(conn, grant_id: str, *, now_ms: int) -> GrantRecord:
    _require_transaction(conn)
    row = _record(conn, grant_id)
    if row is None:
        _fail("RS1_GRANT_MISSING")
    try:
        _integer(row["version"], 1, MAX_VERSION)
        _integer(row["revoked"], 0, 1)
        manifest = json.loads(row["manifest_json"], object_pairs_hook=_pairs)
        canonical = _canonical(manifest)
        if (
            canonical.decode() != row["manifest_json"]
            or hashlib.sha256(canonical).hexdigest() != row["synthetic_manifest_sha256"]
        ):
            _fail()
        data = dict(
            schema="strata.rs1.offline-grant/1",
            grant_id=row["grant_id"],
            scope={key: row[key] for key in SCOPE_KEYS},
            purpose=row["purpose"],
            endpoint=row["endpoint"],
            model=row["model"],
            expires_at_ms=row["expires_at_ms"],
            synthetic_only=row["synthetic_only"] == 1,
            manifest=manifest,
            limits={key: row[key] for key in LIMITS},
            secret_ref=row["secret_ref"],
        )
        # Validate stored values relative to their registration time, so revoked
        # and expired tombstones remain readable but never become dispatch grants.
        stored = validate_offline_mapping(data, now_ms=row["updated_at_ms"])
        _integer(now_ms, 1, MAX_MS)
        return GrantRecord(row["grant_id"], row["version"], bool(row["revoked"]), stored)
    except (ValueError, TypeError, KeyError):
        _fail("RS1_STORED_GRANT_INVALID")


def register_offline_grant(conn, spec: OfflineGrantSpec, *, expected_version: int | None, now_ms: int) -> GrantRecord:
    _require_transaction(conn)
    if type(spec) is not OfflineGrantSpec:
        _fail()
    checked = parse_offline_spec(spec.canonical_json, now_ms=now_ms)
    data = json.loads(checked.canonical_json)
    row = conn.execute(
        "SELECT project_id,memory_space_id,tenant_id,user_id,palace,expires_at FROM bindings WHERE binding_id=?",
        (data["scope"]["binding_id"],),
    ).fetchone()
    if (
        row is None
        or tuple(data["scope"][k] for k in SCOPE_KEYS[1:]) != tuple(row[:5])
        or not math.isfinite(row[5])
        or data["expires_at_ms"] > row[5] * 1000
    ):
        _fail("RS1_BINDING_INVALID")
    prior = _record(conn, data["grant_id"])
    if prior is not None:
        read_remote_grant(conn, data["grant_id"], now_ms=now_ms)
        if prior["revoked"]:
            _fail("RS1_GRANT_REVOKED")
    if (prior is None and expected_version is not None) or (
        prior is not None and (type(expected_version) is not int or expected_version != prior["version"])
    ):
        _fail("RS1_VERSION_CONFLICT")
    version = 1 if prior is None else prior["version"] + 1
    if version > MAX_VERSION:
        _fail("RS1_VERSION_CONFLICT")
    manifest = _canonical(data["manifest"])
    values = dict(
        grant_id=data["grant_id"],
        version=version,
        **data["scope"],
        purpose=data["purpose"],
        endpoint=data["endpoint"],
        model=data["model"],
        expires_at_ms=data["expires_at_ms"],
        revoked=0,
        synthetic_only=1,
        manifest_json=manifest.decode(),
        synthetic_manifest_sha256=hashlib.sha256(manifest).hexdigest(),
        **data["limits"],
        secret_ref=data["secret_ref"],
        created_at_ms=prior["created_at_ms"] if prior else now_ms,
        updated_at_ms=now_ms,
    )
    if prior is None:
        conn.execute(
            f"INSERT INTO remote_recall_grants ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
            tuple(values.values()),
        )
    else:
        conn.execute(
            f"UPDATE remote_recall_grants SET {','.join(k + '=?' for k in values)} WHERE grant_id=? AND version=?",
            (*values.values(), data["grant_id"], expected_version),
        )
    return GrantRecord(data["grant_id"], version, False, checked)


def revoke_offline_grant(conn, grant_id: str, *, expected_version: int, now_ms: int) -> GrantRecord:
    record = read_remote_grant(conn, grant_id, now_ms=now_ms)
    if type(expected_version) is not int or expected_version != record.version or expected_version >= MAX_VERSION:
        _fail("RS1_VERSION_CONFLICT")
    if record.revoked:
        _fail("RS1_GRANT_REVOKED")
    # Keep the grant validation timestamp: revocation may happen after expiry.
    conn.execute(
        "UPDATE remote_recall_grants SET version=version+1,revoked=1 WHERE grant_id=? AND version=?",
        (grant_id, expected_version),
    )
    return GrantRecord(grant_id, record.version + 1, True, record.spec)


def prune_offline_attempts(conn, *, now_ms: int) -> int:
    _require_transaction(conn)
    _integer(now_ms, 1, MAX_MS)
    cursor = conn.execute(
        """DELETE FROM remote_dispatch_attempts WHERE authorized_at_ms < ? AND grant_id IN
        (SELECT grant_id FROM remote_recall_grants WHERE revoked=1 OR expires_at_ms <= ?)""",
        (now_ms - 30 * DAY_MS, now_ms),
    )
    return cursor.rowcount
