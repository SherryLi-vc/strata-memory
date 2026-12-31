"""Local operator CLI checks. Never initialize, migrate or repair a source store."""

import json
import os
import sqlite3
import stat
import tempfile
from contextlib import ExitStack, closing, contextmanager
from datetime import date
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


_MARKDOWN_FILE_LIMIT = 8 * 1024 * 1024
_MARKDOWN_REGISTRY_LIMIT = 1024 * 1024
_MARKDOWN_MARKER_LIMIT = 128


def _markdown_file_state(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_nlink


def _markdown_dir_state(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_nlink


def _markdown_read(path, before, limit, directories=()):
    """Read one bounded regular file without following a final symbolic link."""
    if before is None:
        return None
    if before[2] > limit:
        raise ValueError
    for directory in directories:
        if _markdown_dir_state(directory) is None:
            raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise ValueError
        signature = (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
            opened.st_mode,
            opened.st_nlink,
        )
        if signature != before:
            raise ValueError
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, limit + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                raise ValueError
        if (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
            opened.st_mode,
            opened.st_nlink,
        ) != before:
            raise ValueError
    finally:
        os.close(fd)
    if _markdown_file_state(path) != before:
        raise ValueError
    for directory in directories:
        if _markdown_dir_state(directory) is None:
            raise ValueError
    return b"".join(chunks)


def _markdown_json(raw):
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if type(key) is not str or key in result:
                raise ValueError
            result[key] = value
        return result

    def reject_constant(_):
        raise ValueError

    return json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
    )


def _markdown_registry(raw):
    data = _markdown_json(raw)
    if (
        type(data) is not dict
        or set(data) != {"version", "entries"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or type(data["entries"]) is not list
    ):
        raise ValueError
    seen = set()
    for entry in data["entries"]:
        if (
            type(entry) is not dict
            or set(entry) != {"root", "tenant_id", "user_id"}
            or any(type(value) is not str for value in entry.values())
            or not entry["user_id"]
            or not Path(entry["root"]).is_absolute()
        ):
            raise ValueError
        key = (entry["root"], entry["tenant_id"], entry["user_id"])
        if key in seen:
            raise ValueError
        seen.add(key)
    return data["entries"]


def _markdown_rows(db, tenant_id, user_id):
    """Match iter_for_index's selection, with an explicit empty-tenant filter."""
    from ..algorithms.memory_rules import LIMIT
    from ..storage.episode_dependencies import filter_rows
    from ..storage.truth_store import _utcnow

    now = _utcnow()
    where = (
        " FROM memories WHERE status='active' AND valid_to IS NULL AND is_scratch=0"
        " AND (expires_at IS NULL OR expires_at > ?)"
        " AND tenant_id COLLATE BINARY=? AND user_id COLLATE BINARY=?"
    )
    order_limit = " ORDER BY created_at ASC LIMIT ?"
    columns = [row[1] for row in db.execute("PRAGMA table_info(memories)")]
    if not columns or any(type(column) is not str or not column for column in columns):
        raise ValueError

    def quoted(column):
        return '"' + column.replace('"', '""') + '"'

    sizes = "+".join(f"COALESCE(length(CAST({quoted(column)} AS BLOB)),0)" for column in columns)
    params = (now, tenant_id, user_id, LIMIT + 1)
    # The byte preflight and data read use the same statement parameters and
    # transaction. No large source field is fetched before this aggregate.
    preflight = db.execute(
        f"SELECT COUNT(*),COALESCE(SUM(payload_bytes),0) FROM (SELECT {sizes} AS payload_bytes"
        + where
        + order_limit
        + ")",
        params,
    ).fetchone()
    if (
        type(preflight[0]) is not int
        or not 0 <= preflight[0] <= LIMIT
        or type(preflight[1]) is not int
        or not 0 <= preflight[1] <= _MARKDOWN_FILE_LIMIT
    ):
        raise ValueError
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MARKDOWN_FILE_LIMIT)
    rows = db.execute("SELECT *" + where + order_limit, params).fetchall()
    if len(rows) > LIMIT:
        raise ValueError
    return filter_rows(db, rows)


def _markdown_scan(store, root, db, tenant_id, user_id, deleted):
    from . import projection_state

    registry_path = projection_state.registry_path(store)
    projection = root / "projection"
    registry_state = _markdown_file_state(registry_path)
    projection_state_before = _markdown_dir_state(projection)
    if registry_state is None and projection_state_before is None:
        if _markdown_file_state(registry_path) is not None or _markdown_dir_state(projection) is not None:
            raise ValueError
        return dict(status="not_registered", residue=None, stale_files=None)

    directory = projection_state.user_dir(root, tenant_id, user_id)
    relative = directory.relative_to(projection)
    directories = [projection]
    current = projection
    for part in relative.parts:
        current = current / part
        directories.append(current)
    marker = projection / ".strata-owner"
    paths = [registry_path, marker, *projection_state.scope_paths(root, tenant_id, user_id)]

    def capture():
        states = {path: _markdown_file_state(path) for path in paths}
        states.update({path: _markdown_dir_state(path) for path in directories})
        return states

    before = capture()
    registry_raw = _markdown_read(registry_path, before[registry_path], _MARKDOWN_REGISTRY_LIMIT)
    entries = _markdown_registry(registry_raw) if registry_raw is not None else []
    exact = {"root": str(root), "tenant_id": tenant_id, "user_id": user_id}
    matches = [entry for entry in entries if entry == exact]
    if len(matches) > 1:
        raise ValueError
    expected_owner = projection_state.owner(store)
    marker_raw = _markdown_read(marker, before[marker], _MARKDOWN_MARKER_LIMIT, directories[:1])
    if marker_raw is not None and marker_raw.decode("utf-8") != expected_owner:
        raise ValueError
    if matches and marker_raw is None:
        raise ValueError

    managed_names = set(projection_state.NAMES)
    scoped_entries = []
    if before[directory] is not None:
        with os.scandir(directory) as scan:
            for index, entry in enumerate(scan):
                if index >= len(managed_names):
                    raise ValueError
                scoped_entries.append(entry.name)
    if any(name not in managed_names for name in scoped_entries) or (scoped_entries and not matches):
        raise ValueError
    # A crash temporary is never evidence of a complete published snapshot.
    if any(before[path] is not None for path in projection_state.scope_paths(root, tenant_id, user_id)[1::2]):
        raise ValueError
    if not matches:
        if capture() != before:
            raise ValueError
        return dict(status="not_registered", residue=None, stale_files=None)

    # These are intentionally late imports: solo installations without either
    # managed-Markdown peer must report unavailable, never a successful scan.
    from ..algorithms.markdown_check import compare
    from .projection import render_user

    scope = projection_state.scope_line(tenant_id, user_id)
    rows = _markdown_rows(db, tenant_id, user_id)
    rendered = render_user(tenant_id, user_id, rows, generated=date.today().isoformat())
    if (
        type(rendered) is not dict
        or not set(rendered) <= managed_names
        or any(type(value) is not str or not value for value in rendered.values())
    ):
        raise ValueError

    texts = {}
    for name in projection_state.NAMES:
        path = directory / name
        raw = _markdown_read(path, before[path], _MARKDOWN_FILE_LIMIT, directories)
        texts[name] = raw.decode("utf-8") if raw is not None else None
    if capture() != before:
        raise ValueError

    residue = set()
    stale = []
    for name in projection_state.NAMES:
        state, hits = compare(
            texts[name],
            scope_line=scope,
            filename=name,
            expected=rendered.get(name),
            deleted=frozenset(deleted),
        )
        if (
            state not in ("current", "stale", "unverified")
            or type(hits) is not frozenset
            or not hits <= deleted
            or texts[name] is None
            and hits
        ):
            raise ValueError
        if state == "unverified":
            raise ValueError
        residue.update(hits)
        if state == "stale":
            stale.append(name)
    if capture() != before:
        raise ValueError
    return dict(status="checked", residue=residue, stale_files=stale)


def _inspect_markdown(report, store, root, db, tenant_id, user_id, deleted):
    try:
        outcome = _markdown_scan(store, root, db, tenant_id, user_id, deleted)
    except Exception:
        outcome = dict(status="unavailable", residue=None, stale_files=None)

    if outcome["status"] != "checked":
        report["markdown"] = dict(
            status=outcome["status"],
            coverage="default_root_only",
            residue=None,
            stale_files=None,
        )
        if outcome["status"] == "unavailable":
            report["status"] = "degraded"
        return

    residue = outcome["residue"]
    stale = outcome["stale_files"]
    report["markdown"] = dict(
        status="checked",
        coverage="default_root_only",
        residue=len(residue),
        stale_files=len(stale),
    )
    report["deletion_checks"].append("markdown_default")
    report["counts"]["MRC-007"] += len(residue)
    report["counts"]["MRC-014"] = len(stale)

    findings = [
        dict(
            rule_id="MRC-007",
            severity="critical",
            affected_ref="markdown",
            expected="absent",
            observed="markdown_residue",
            recommendation="isolate_projection",
        )
        for _ in sorted(residue)
    ]
    findings.extend(
        dict(
            rule_id="MRC-014",
            severity="warning",
            affected_ref="markdown",
            expected="current",
            observed="stale_projection",
            recommendation="rebuild_projection",
        )
        for _ in stale
    )
    available = max(0, 100 - len(report["issues"]))
    report["issues"].extend(findings[:available])
    report["omitted"] += len(findings) - min(len(findings), available)
    if findings:
        report["status"] = "issues"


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
            _inspect_markdown(report, store, root, db, cfg.tenant_id, user_id, deleted)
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
