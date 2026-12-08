"""Trusted local, offline backup and disabled isolated restore.

Maintenance confirmation is an operator promise, not an online write fence.
Current authoritative deletion state is mandatory; source-loss recovery is unsupported.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path

from ..governance.project_access import ProjectAccessRegistry
from ..storage.project_state import IDENTITY_FIELDS
from ..storage.truth_store import TruthStore

SCHEMA = 5
FORMAT = 1
MANIFEST_KEYS = {"format_version", "schema_version", "identity", "created_at", "truth_sha256"}


class RecoveryError(Exception):
    """Stable administrator-facing code; never include database values or paths."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _safe(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except RecoveryError:
            raise
        except Exception:
            raise RecoveryError("RECOVERY_FAILED") from None

    return wrapped


def _check(condition, code="INVALID_RECOVERY_INPUT"):
    if not condition:
        raise RecoveryError(code)


def _path(value, *, existing=True, directory=False):
    path = Path(os.path.abspath(value))
    for part in (*reversed(path.parents), path):
        _check(not part.is_symlink(), "SYMLINK_REJECTED")
    if existing:
        _check(path.is_dir() if directory else path.is_file(), "INPUT_MISSING_OR_INVALID")
    return path


def _identity(binding):
    return {key: binding[key] for key in IDENTITY_FIELDS}


def _integrity(conn):
    _check([row[0] for row in conn.execute("PRAGMA quick_check")] == ["ok"], "SQLITE_INTEGRITY_FAILED")
    _check(not conn.execute("PRAGMA foreign_key_check").fetchall(), "SQLITE_INTEGRITY_FAILED")


@contextmanager
def _readonly(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        yield conn


def _binding(registry_path, binding_id):
    path = _path(registry_path)
    with _readonly(path) as conn:
        _integrity(conn)
        row = conn.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
    _check(row is not None, "BINDING_NOT_FOUND")
    binding = dict(row)
    _check(all(isinstance(binding[key], str) for key in (*IDENTITY_FIELDS, "palace")))
    _check(all(binding[key] for key in IDENTITY_FIELDS if key != "tenant_id"))
    _check(
        isinstance(binding["expires_at"], (int, float))
        and math.isfinite(binding["expires_at"])
        and binding["expires_at"] > time.time(),
        "BINDING_EXPIRED",
    )
    ops = json.loads(binding["allowed_ops"])
    _check(isinstance(ops, list) and all(op in {"remember", "recall", "get", "forget"} for op in ops))
    palace = _path(binding["palace"], directory=True)
    _check(str(palace) == binding["palace"], "BINDING_PATH_INVALID")
    return binding


def _source(binding):
    return _path(Path(binding["palace"]) / "truth" / "strata.db")


def _snapshot(path):
    result = sqlite3.connect(":memory:")
    result.row_factory = sqlite3.Row
    result.execute("PRAGMA foreign_keys=ON")
    try:
        with _readonly(path) as source:
            source.backup(result)
        return result
    except BaseException:
        result.close()
        raise


def _validate(conn, binding):
    _integrity(conn)
    version = conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone()
    _check(version is not None and version[0] == str(SCHEMA), "UNSUPPORTED_SCHEMA")
    rows = conn.execute("SELECT * FROM project_identity").fetchall()
    _check(
        len(rows) == 1 and rows[0]["singleton"] == 1 and all(rows[0][key] == binding[key] for key in IDENTITY_FIELDS),
        "IDENTITY_MISMATCH",
    )
    scope = (binding["tenant_id"], binding["user_id"])
    _check(
        not conn.execute("SELECT 1 FROM memories WHERE tenant_id!=? OR user_id!=? LIMIT 1", scope).fetchone(),
        "SCOPE_MISMATCH",
    )
    _check(
        not conn.execute(
            "SELECT 1 FROM memory_tombstones WHERE binding_id!=? OR tenant_id!=? OR user_id!=? LIMIT 1",
            (binding["binding_id"], *scope),
        ).fetchone(),
        "SCOPE_MISMATCH",
    )
    _check(
        not conn.execute(
            "SELECT 1 FROM idempotency_ledger WHERE binding_id!=? OR operation!='remember' LIMIT 1",
            (binding["binding_id"],),
        ).fetchone(),
        "SCOPE_MISMATCH",
    )
    _check(
        not conn.execute("SELECT 1 FROM memory_tombstones t JOIN memories m ON m.id=t.memory_id LIMIT 1").fetchone(),
        "DELETION_STATE_INVALID",
    )
    _check(
        not conn.execute(
            "SELECT 1 FROM idempotency_ledger l LEFT JOIN memory_tombstones t ON t.memory_id=l.memory_id "
            "WHERE l.state='deleted' AND t.memory_id IS NULL LIMIT 1"
        ).fetchone(),
        "DELETION_STATE_INVALID",
    )
    _check(
        not conn.execute(
            "SELECT 1 FROM idempotency_ledger l LEFT JOIN memories m ON m.id=l.memory_id "
            "WHERE l.state='committed' AND m.id IS NULL LIMIT 1"
        ).fetchone(),
        "LEDGER_STATE_INVALID",
    )
    for row in conn.execute("SELECT key_digest,payload_digest FROM idempotency_ledger"):
        _check(all(isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v) for v in row), "LEDGER_STATE_INVALID")
    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    _check({"memories_ai", "memories_ad", "memories_au", "memories_deletion_record"} <= triggers, "SCHEMA_INCOMPLETE")
    # Validate the external-content FTS against the authoritative rows, on this
    # private snapshot/target only, never by writing to the current source.
    conn.execute("INSERT INTO memories_fts(memories_fts,rank) VALUES ('integrity-check',1)")
    conn.commit()


def _destination(value, protected):
    destination = _path(value, existing=False)
    _check(not destination.exists(), "DESTINATION_EXISTS")
    _path(destination.parent, directory=True)
    for path in protected:
        _check(
            destination != path and destination not in path.parents and path not in destination.parents,
            "PATHS_INTERSECT",
        )
    return destination


@contextmanager
def _owned_directory(path):
    # Never remove a directory unless this invocation won its exclusive creation.
    path.mkdir(mode=0o700)
    try:
        yield
    except BaseException:
        shutil.rmtree(path)
        raise


def _write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        os.chmod(path, 0o600)
        json.dump(value, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")


def _copy_snapshot(source, path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as target:
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _same_binding(registry, binding):
    _check(_binding(registry, binding["binding_id"]) == binding, "BINDING_CHANGED")


@_safe
def create_backup(
    *, registry_path: Path, binding_id: str, destination: Path, maintenance_confirmed: bool = False
) -> dict:
    _check(maintenance_confirmed is True, "MAINTENANCE_REQUIRED")
    registry = _path(registry_path)
    binding = _binding(registry, binding_id)
    source = _source(binding)
    destination = _destination(destination, [Path(binding["palace"]), registry])
    with closing(_snapshot(source)) as snapshot:
        _validate(snapshot, binding)
        count = snapshot.execute("SELECT count(*) FROM memories").fetchone()[0]
        with _owned_directory(destination):
            truth = destination / "truth.db"
            _copy_snapshot(snapshot, truth)
            manifest = dict(
                format_version=FORMAT,
                schema_version=SCHEMA,
                identity=_identity(binding),
                created_at=datetime.now(timezone.utc).isoformat(),
                truth_sha256=_sha(truth),
            )
            _same_binding(registry, binding)
            _write_json(destination / "manifest.json", manifest)
    return dict(status="backup_created", schema_version=SCHEMA, memories=count)


def _manifest(backup_dir, binding):
    path = _path(backup_dir / "manifest.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    _check(isinstance(manifest, dict) and set(manifest) == MANIFEST_KEYS, "MANIFEST_INVALID")
    _check(
        type(manifest["format_version"]) is int
        and manifest["format_version"] == FORMAT
        and type(manifest["schema_version"]) is int
        and manifest["schema_version"] == SCHEMA,
        "MANIFEST_INVALID",
    )
    _check(manifest["identity"] == _identity(binding), "IDENTITY_MISMATCH")
    stamp = datetime.fromisoformat(manifest["created_at"])
    _check(stamp.utcoffset() is not None and stamp.utcoffset().total_seconds() == 0, "MANIFEST_INVALID")
    truth = _path(backup_dir / "truth.db")
    _check(manifest["truth_sha256"] == _sha(truth), "BACKUP_HASH_MISMATCH")
    # Packages are finalized single-file snapshots, never an arbitrary hot DB.
    _check(
        not any((backup_dir / ("truth.db" + suffix)).exists() for suffix in ("-wal", "-shm", "-journal")),
        "BACKUP_NOT_FINALIZED",
    )
    return truth


def _merge(store, latest, binding):
    tombstones = [dict(r) for r in latest.execute("SELECT * FROM memory_tombstones")]
    keys = [dict(r) for r in latest.execute("SELECT * FROM idempotency_ledger WHERE state='deleted'")]
    with store.transaction():
        with store._conn() as target:
            for row in tombstones:
                target.execute(
                    "DELETE FROM memories WHERE id=? AND tenant_id=? AND user_id=?",
                    (row["memory_id"], binding["tenant_id"], binding["user_id"]),
                )
                target.execute(
                    "INSERT OR IGNORE INTO memory_tombstones VALUES (?,?,?,?,?)",
                    tuple(row[k] for k in ("memory_id", "binding_id", "tenant_id", "user_id", "deleted_at")),
                )
            for row in keys:
                identity = (row["binding_id"], row["operation"], row["key_digest"])
                prior = target.execute(
                    "SELECT payload_digest,memory_id FROM idempotency_ledger "
                    "WHERE binding_id=? AND operation=? AND key_digest=?",
                    identity,
                ).fetchone()
                _check(
                    not prior
                    or (prior["payload_digest"] == row["payload_digest"] and prior["memory_id"] == row["memory_id"]),
                    "LEDGER_CONFLICT",
                )
                if prior:
                    target.execute(
                        "UPDATE idempotency_ledger SET state='deleted',response_json='{}' "
                        "WHERE binding_id=? AND operation=? AND key_digest=?",
                        identity,
                    )
                else:
                    target.execute(
                        "INSERT INTO idempotency_ledger VALUES (?,?,?,?,?,'deleted','{}',?)",
                        (*identity, row["payload_digest"], row["memory_id"], row["created_at"]),
                    )
            target.execute(
                "UPDATE idempotency_ledger SET state='deleted',response_json='{}' "
                "WHERE memory_id IN (SELECT memory_id FROM memory_tombstones)"
            )
            for field in ("supersedes_id", "superseded_by"):
                target.execute(
                    f"UPDATE memories SET {field}=NULL WHERE {field} IN (SELECT memory_id FROM memory_tombstones)"
                )
            deleted = [r[0] for r in target.execute("SELECT memory_id FROM memory_tombstones")]
            store.redact_audit_for_targets(deleted)
            _integrity(target)
    return len(tombstones), len(keys)


@_safe
def restore_backup(
    *, registry_path: Path, binding_id: str, backup_dir: Path, destination: Path, maintenance_confirmed: bool = False
) -> dict:
    _check(maintenance_confirmed is True, "MAINTENANCE_REQUIRED")
    registry = _path(registry_path)
    binding = _binding(registry, binding_id)
    source = _source(binding)
    backup_dir = _path(backup_dir, directory=True)
    backup_truth = _manifest(backup_dir, binding)
    destination = _destination(destination, [Path(binding["palace"]), backup_dir, registry])
    with ExitStack() as stack:
        old = stack.enter_context(closing(_snapshot(backup_truth)))
        latest = stack.enter_context(closing(_snapshot(source)))
        _validate(old, binding)
        _validate(latest, binding)
        backup_count = old.execute("SELECT count(*) FROM memories").fetchone()[0]
        with _owned_directory(destination):
            palace = destination / "palace"
            truth = palace / "truth" / "strata.db"
            _copy_snapshot(old, truth)
            target = TruthStore(truth)
            tombstones, keys = _merge(target, latest, binding)
            with target._conn() as conn:
                _validate(conn, binding)
                restored = conn.execute("SELECT count(*) FROM memories").fetchone()[0]
                all_deleted = conn.execute("SELECT count(*) FROM memory_tombstones").fetchone()[0]
                all_keys = conn.execute("SELECT count(*) FROM idempotency_ledger WHERE state='deleted'").fetchone()[0]
            access = destination / "access.db"
            access.touch(mode=0o600, exist_ok=False)
            control = ProjectAccessRegistry(access)
            control.register(**_identity(binding), palace=palace, allowed_ops=[], expires_at=binding["expires_at"])
            with control._conn() as conn:
                _check(conn.execute("SELECT count(*) FROM credentials").fetchone()[0] == 0)
                rows = conn.execute("SELECT allowed_ops FROM bindings").fetchall()
                _check(len(rows) == 1 and json.loads(rows[0][0]) == [])
            _same_binding(registry, binding)
            report = dict(
                status="restored_disabled",
                schema_version=SCHEMA,
                backup_memories=backup_count,
                restored_memories=restored,
                current_tombstones=tombstones,
                current_deleted_keys=keys,
                merged_tombstones=all_deleted,
                merged_deleted_keys=all_keys,
                credentials=0,
                allowed_operations=0,
                maintenance_confirmation_required=True,
            )
            for path in destination.rglob("*"):
                path.chmod(0o700 if path.is_dir() else 0o600)
            _write_json(destination / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("backup", "restore"))
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("--binding", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--maintenance-confirmed", action="store_true")
    args = parser.parse_args()
    params = dict(
        registry_path=args.registry,
        binding_id=args.binding,
        destination=args.destination,
        maintenance_confirmed=args.maintenance_confirmed,
    )
    if args.operation == "restore":
        if args.backup_dir is None:
            parser.error("restore requires --backup-dir")
        params["backup_dir"] = args.backup_dir
    try:
        result = (create_backup if args.operation == "backup" else restore_backup)(**params)
    except RecoveryError as exc:
        print(json.dumps({"status": "error", "code": exc.code}))
        raise SystemExit(1) from None
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
