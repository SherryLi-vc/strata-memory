"""Local operator CLI checks. Never initialize, migrate or repair a source store."""

import os
import sqlite3
import stat
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from ..config import _default_palace_path, load_config, truth_db_path
from ..embedder_stamp import stamp_path
from ..storage.sqlite_vectors import SqliteVectorStore
from ..storage.truth_store import TruthStore


class _Truth(TruthStore):
    def __init__(self, path, db):
        self.db_path = path
        self._reader = db

    @contextmanager
    def _conn(self):
        yield self._reader


class _Vectors(SqliteVectorStore):
    def __init__(self, directory, db):
        self.persist_dir = directory
        self._db = db

    def count(self):
        return super().count() if self._db is not None else 0

    def existing_ids(self, ids, batch=500):
        return super().existing_ids(ids, batch) if self._db is not None else set()


def _signature(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _copy(path, target, signature):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as src:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino, st.st_size) != signature[:3]:
            raise ValueError
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as dst:
            left = st.st_size
            while left:
                chunk = src.read(min(1024 * 1024, left))
                if not chunk:
                    raise ValueError
                dst.write(chunk)
                left -= len(chunk)


def _reader(stack, path, before):
    wal = Path(str(path) + "-wal")
    journal = Path(str(path) + "-journal")
    if before[journal] or not before[path] or not before[path][2]:
        raise ValueError
    if before[wal] and before[wal][2]:
        # Immutable SQLite would miss WAL commits. Recover only a private copy,
        # with no shared-memory file or original database writable by SQLite.
        if before[path][2] + before[wal][2] > 1024**3:
            raise ValueError
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
        copy = scratch / "store.sqlite"
        _copy(path, copy, before[path])
        _copy(wal, scratch / "store.sqlite-wal", before[wal])
        if _signature(path) != before[path] or _signature(wal) != before[wal]:
            raise ValueError
        url = copy.as_uri() + "?mode=ro"
    else:
        url = path.as_uri() + "?mode=ro&immutable=1"
    db = stack.enter_context(closing(sqlite3.connect(url, uri=True, timeout=1)))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _failure(code):
    return dict(
        status="degraded",
        healthy=False,
        severity="error",
        checks=[],
        issues=[dict(severity="error", code=code)],
        summary={},
        recommendation="Check the local configuration and database files with writers stopped.",
    )


def inspect_local(action, *, expected=None, user_id="", archive_expired=True, rebuild_fts=False):
    try:
        return _inspect(action, expected, user_id, archive_expired, rebuild_fts)
    except Exception:
        return _failure("INSPECTION_UNAVAILABLE")


def _inspect(action, expected, user_id, archive_expired, rebuild_fts):
    root = _default_palace_path().resolve()
    if expected is not None and Path(expected.palace_path).resolve() != root:
        raise ValueError
    config = root / "config.json"
    truth = truth_db_path(root)
    vectors = root / "l2_vector" / "vectors.sqlite3"
    databases = [truth] if action in ("digest", "audit", "hygiene") else [truth, vectors]
    files = [config]
    if vectors in databases:
        files.append(stamp_path(vectors.parent))
    for db in databases:
        files.extend(Path(str(db) + suffix) for suffix in ("", "-wal", "-journal", "-shm"))

    def snapshot():
        if any(db.parent.is_symlink() for db in databases):
            raise ValueError
        return {path: _signature(path) for path in files}

    before = snapshot()
    if not before[config]:
        return _failure("NOT_INITIALIZED")
    if not before[truth]:
        return _failure("SOT_MISSING")
    cfg = load_config(str(root))
    if expected is not None and (cfg.tenant_id, cfg.mode) != (expected.tenant_id, expected.mode):
        raise ValueError
    with ExitStack() as stack:
        store = _Truth(truth, _reader(stack, truth, before))
        if action == "rules":
            from ..algorithms.memory_rules import COLUMNS, LIMIT, Record, check

            db = store._reader
            if (
                cfg.mode != "personal"
                or not user_id.strip()
                or db.execute(
                    "SELECT COUNT(*) FROM pragma_table_list WHERE schema='main' AND type='table' "
                    "AND name IN ('memories','project_identity','memory_tombstones')"
                ).fetchone()[0]
                != 3
                or db.execute("SELECT 1 FROM project_identity LIMIT 1").fetchone()
            ):
                raise ValueError
            columns = ",".join(COLUMNS)
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 * 1024 * 1024)
            cursor = db.execute(
                f"SELECT {columns} FROM memories WHERE tenant_id COLLATE BINARY=? AND user_id COLLATE BINARY=? LIMIT ?",
                (cfg.tenant_id, user_id, LIMIT + 1),
            )
            rows = []
            for row in cursor:
                if len(rows) >= LIMIT or any(x is not None and (type(x) is not str or len(x) > 256) for x in row):
                    raise ValueError
                rows.append(Record(*row))
            deleted = set()
            for (key,) in db.execute(
                "SELECT memory_id FROM memory_tombstones WHERE binding_id='' AND tenant_id COLLATE BINARY=? "
                "AND user_id COLLATE BINARY=? LIMIT ?",
                (cfg.tenant_id, user_id, LIMIT + 1),
            ):
                if type(key) is not str or not 0 < len(key) <= 256 or key in deleted or len(deleted) >= LIMIT:
                    raise ValueError
                deleted.add(key)
            hits = None
            if before[vectors]:
                vector_db = _reader(stack, vectors, before)
                if not vector_db.execute(
                    "SELECT 1 FROM pragma_table_list WHERE schema='main' AND name='vectors' AND type='table'"
                ).fetchone():
                    raise ValueError
                hits = frozenset(_Vectors(vectors.parent, vector_db).existing_ids(sorted(deleted)))
            elif any(before[Path(str(vectors) + s)] for s in ("-wal", "-journal", "-shm")):
                raise ValueError
            report = check((cfg.tenant_id, user_id), tuple(rows), deletions=frozenset(deleted), vector_hits=hits)
            report["deletion_checks"] = ["canonical"] + (["sqlite_vector"] if hits is not None else [])
            report["vector_store_present"] = bool(before[vectors])
        elif action == "audit":
            report = dict(trajectory=store.trajectory_summary(40), stats=store.stats(), mode=cfg.mode)
        elif action == "hygiene":
            from .hygiene import strata_hygiene

            report = strata_hygiene(
                store=store,
                config=cfg,
                dry_run=True,
                user_id=user_id,
                archive_expired=archive_expired,
                rebuild_fts=rebuild_fts,
            )
        elif action == "digest":
            from ..pipeline.digest import run_digest

            report = run_digest(store, cfg, dry_run=True)
        else:
            if not before[vectors] and any(before[Path(str(vectors) + s)] for s in ("-wal", "-journal", "-shm")):
                raise ValueError
            index = _Vectors(vectors.parent, _reader(stack, vectors, before) if before[vectors] else None)
            if action == "doctor":
                from .doctor import strata_doctor

                report = strata_doctor(config=cfg, store=store, chroma=index)
            elif action == "stats":
                from .stats import strata_stats

                report = strata_stats(config=cfg, store=store, chroma=index, user_id=user_id)
            else:
                raise ValueError
            report["vector_store_present"] = bool(before[vectors])
    if snapshot() != before:
        return _failure("INSPECTION_CHANGED")
    return report
