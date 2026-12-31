"""Offline, private host checkpoints. Requires an authorized, dedicated local store.

Host reports are hints, never attestations or permission to replay a write.
"""

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from strata_memory.algorithms.recovery_inputs import (
    _plan_resume,
    changed_refs,
    checkpoint_gaps,
    measure_pack,
    report_grade,
    stable_snapshot,
    tracked_entries,
)


def _hash(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _id(value):
    return type(value) is str and 0 < len(value) <= 256 and bool(value.strip()) and "\0" not in value


@dataclass(frozen=True)
class _Resume:
    continuous: int
    gaps: tuple
    step: str | None
    report: str | None
    state: str


class _Journal:
    def __init__(self, db: sqlite3.Connection, scope: tuple):
        if type(scope) is not tuple or len(scope) != 5 or not all(map(_id, scope)) or db.in_transaction:
            raise ValueError("INVALID_CONTEXT")
        self.db = db
        self.scope = _hash(scope)
        db.execute("""CREATE TABLE IF NOT EXISTS host_events_v1(
            stream TEXT NOT NULL, event TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq BETWEEN 1 AND 10000),
            body TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(stream,event), UNIQUE(stream,seq))""")

    def record(self, event, seq, snapshot, step, outcome, *, guard=None, index=None):
        if (
            not _id(event)
            or type(seq) is not int
            or not 1 <= seq <= 10000
            or not stable_snapshot(snapshot, snapshot)
            or not _id(step)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", step)
            or type(outcome) is not str
            or outcome not in ("reported", "reconciled", "test_failed", "test_passed")
        ):
            raise ValueError("INVALID_EVENT")
        key = _hash(event)
        body = json.dumps([snapshot, step, outcome], separators=(",", ":"))
        digest = _hash([self.scope, key, seq, body])
        db = self.db
        if db.in_transaction:
            raise ValueError("BUSY_CONTEXT")
        db.execute("BEGIN IMMEDIATE")
        try:
            old = db.execute(
                "SELECT seq,body,digest FROM host_events_v1 WHERE stream=? AND event=?", (self.scope, key)
            ).fetchone()
            if old is not None:
                if tuple(old) != (seq, body, digest):
                    raise ValueError("EVENT_CONFLICT")
            else:
                try:
                    db.execute("INSERT INTO host_events_v1 VALUES(?,?,?,?,?)", (self.scope, key, seq, body, digest))
                except sqlite3.IntegrityError:
                    raise ValueError("SEQUENCE_CONFLICT") from None
            if index is not None:
                from .host_index import store_index

                store_index(db, self.scope, seq, digest, index, replay=old is not None)
            if guard is not None:
                guard()
            db.commit()
        except BaseException:
            db.rollback()
            raise
        return "replay" if old else "new"

    def _rows(self):
        if self.db.in_transaction:
            raise ValueError("BUSY_CONTEXT")
        return self.db.execute(
            "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (self.scope,)
        ).fetchall()

    def resume(self, upper, current):
        return self._recover(upper, current, None)[0]

    def resume_plan(self, upper, current, inputs):
        if not callable(inputs):
            raise ValueError("INVALID_PLANNER")
        return self._recover(upper, current, inputs)

    def resume_pack(self, upper, current, inputs, encode, count, proof=None):
        """Trusted callbacks must be local and side-effect free; no pre-check delivery."""
        if not all(map(callable, (inputs, encode, count))):
            raise ValueError("INVALID_PLANNER")
        return self._recover(upper, current, inputs, (encode, count, proof))[1]

    def _recover(self, upper, current, inputs, pack=None):
        if type(upper) is not int or not 0 <= upper <= 10000:
            raise ValueError("INVALID_CURSOR")
        before = current()
        if not stable_snapshot(before, before):
            raise ValueError("UNAVAILABLE")
        rows = self._rows()
        for seq, key, digest, body in rows:
            if digest != _hash([self.scope, key, seq, body]):
                raise ValueError("CORRUPT_CHECKPOINT")
        observed = tuple(row[0] for row in rows)
        gaps = checkpoint_gaps(0, observed, upper)
        cursor = gaps[0][0] - 1 if gaps else upper
        result = _Resume(cursor, gaps, None, None, "unknown")
        if cursor:
            saved, step, report = json.loads(rows[cursor - 1][3])
            if tuple(saved[3:]) != before[3:]:
                raise ValueError("UNAVAILABLE")
            if stable_snapshot(tuple(saved), before):
                result = _Resume(cursor, gaps, step, report, "gap" if gaps else "current")
            else:
                result = _Resume(cursor, gaps, None, None, "stale")
        plan = None
        if inputs is not None:
            if result.state != "current":
                raise ValueError("RECOVERY_UNAVAILABLE")
            params = dict(inputs(result))
            plan = _plan_resume(**params)
            if pack is not None:
                encode, count, proof = pack
                expected = (self.scope, rows[cursor - 1][2], _hash(before), result.step)
                grade = report_grade(result.report, expected, proof)
                payload = encode(result.step, grade, plan[0])
                plan = payload, measure_pack(payload, params["total"], params["reserved"], count)
        if not stable_snapshot(before, current()) or rows != self._rows():
            raise ValueError("RECHECK")
        return result, plan


def _fingerprint(root, path, *, capture=None, blob=None):
    # Open each component relative to its parent. Never follow a repository symlink.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = path.split("/")
        for i, part in enumerate(parts):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if i + 1 < len(parts):
                flags |= os.O_DIRECTORY
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4 * 1024 * 1024:
            raise ValueError("UNSUPPORTED_FILE")
        h = hashlib.sha256()
        remaining = info.st_size
        # Compute the raw Git object alongside the existing bounded stream.
        if blob is not None:
            blob.update(b"blob " + str(remaining).encode("ascii") + b"\0")
        while remaining:
            block = os.read(fd, min(65536, remaining))
            if not block:
                raise ValueError("RECHECK")
            if capture is not None and info.st_size <= 262144:
                capture.extend(block)
            h.update(block)
            if blob is not None:
                blob.update(block)
            remaining -= len(block)
        end = os.fstat(fd)
        if (end.st_size, end.st_mtime_ns, end.st_ctime_ns) != (info.st_size, info.st_mtime_ns, info.st_ctime_ns):
            raise ValueError("RECHECK")
        return (info.st_mode, h.hexdigest())
    finally:
        os.close(fd)


def _git_snapshot(root: Path, paths: tuple, task_revision, policy_epoch, deletion_epoch):
    return _inspect_git(root, paths, task_revision, policy_epoch, deletion_epoch)[0]


def _inspect_git(root: Path, paths: tuple, task_revision, policy_epoch, deletion_epoch, *, details=None):
    """Trusted host supplies the repo root and a pre-filtered exact allowlist."""
    if (
        type(paths) is not tuple
        or not 1 <= len(paths) <= 200
        or not stable_snapshot(
            ("rev", task_revision, "0" * 64, policy_epoch, deletion_epoch),
            ("rev", task_revision, "0" * 64, policy_epoch, deletion_epoch),
        )
    ):
        raise ValueError("INVALID_SNAPSHOT")
    for path in paths:
        if not _id(path) or any(part.lower() in (".git", "", "..", ".") for part in path.split("/")):
            raise ValueError("INVALID_PATH")
    if len(set(paths)) != len(paths):
        raise ValueError("INVALID_PATH")
    root = root.resolve(strict=True)

    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", *args],
            cwd=root,
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
            stderr=subprocess.DEVNULL,
            timeout=10,
        )

    def version():
        # Batch each side of the consistency check, retaining the exact
        # branch bytes (including the newline) used by saved fingerprints.
        raw = git("rev-parse", "--revs-only", "--show-prefix", "HEAD", "--abbrev-ref", "HEAD", "--")
        parts = raw.split(b"\n")
        if len(parts) != 4 or parts[0] or parts[3] or not parts[2]:
            raise ValueError("INVALID_REPOSITORY")
        if not re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})", parts[1]):
            raise ValueError("INVALID_HEAD")
        return parts[1].decode("ascii"), (parts[2] + b"\n").hex()

    try:
        head, branch = version()
        files = sorted(paths)

        def index():
            return git("ls-files", "--stage", "-z", "--", *files)

        entries = index()
        stage = tracked_entries(entries, frozenset(os.fsencode(path) for path in files))

        def manifest():
            return {_hash(p): _hash(_fingerprint(root, p)) for p in files}

        work = manifest()
        if changed_refs(work, manifest()):
            raise ValueError("RECHECK")
        if entries != index() or version() != (head, branch):
            raise ValueError("RECHECK")
        st = root.stat()
        dirty = _hash([str(root), st.st_dev, st.st_ino, branch, hashlib.sha256(entries).hexdigest(), work])
        anchor = _hash([str(root), st.st_dev, st.st_ino, head, branch, hashlib.sha256(entries).hexdigest()])
        if details is not None:
            details.update(
                base=_hash([head, branch]),
                index={os.fsdecode(path): _hash([mode.hex(), oid.hex()]) for path, mode, oid in stage},
            )
        return (head, task_revision, dirty, policy_epoch, deletion_epoch), anchor, work
    except (OSError, subprocess.SubprocessError):
        raise ValueError("SNAPSHOT_UNAVAILABLE") from None


def provenance(outcome):
    if outcome == "reconciled":
        return {"recovery": {"origin": "host_reconciled", "interval": "unknown"}}
    return {}


_POINT_DATABASE = "points.sqlite"
_POINT_JOURNAL = _POINT_DATABASE + "-journal"
_POINT_TABLE_SQL = """CREATE TABLE host_events_v1(
            stream TEXT NOT NULL, event TEXT NOT NULL, seq INTEGER NOT NULL CHECK(seq BETWEEN 1 AND 10000),
            body TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(stream,event), UNIQUE(stream,seq))"""
_POINT_OBJECTS = {
    ("table", "host_events_v1", "host_events_v1", _POINT_TABLE_SQL),
    ("index", "sqlite_autoindex_host_events_v1_1", "host_events_v1", None),
    ("index", "sqlite_autoindex_host_events_v1_2", "host_events_v1", None),
}


@dataclass(frozen=True)
class _PointContext:
    bridge: object
    spool: Path
    stream: tuple
    host_identity: list
    root_identity: list
    spool_identity: list
    host_fd: int
    spool_fd: int


def _point_directory_identity(path):
    canonical = path.resolve(strict=True)
    info = canonical.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("INVALID_DIRECTORY")
    return [str(canonical), info.st_dev, info.st_ino]


def _point_private_directory(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("INVALID_DIRECTORY")
    return _point_directory_identity(path)


def _point_private_file(path):
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ValueError("INVALID_STORE")
    return info


def _point_entries(spool):
    entries = set(os.listdir(spool))
    if not entries <= {_POINT_DATABASE, _POINT_JOURNAL}:
        raise ValueError("UNEXPECTED_STORE_ENTRY")
    if _POINT_JOURNAL in entries:
        _point_private_file(spool / _POINT_JOURNAL)
    return entries


def _point_database_identity(path):
    before = _point_private_file(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        opened = os.fstat(fd)
        if not os.path.samestat(before, opened):
            raise ValueError("STORE_REPLACED")
        header = os.read(fd, 100)
        page_size = int.from_bytes(header[16:18], "big") if len(header) == 100 else 0
        if page_size == 1:
            page_size = 65536
        if (
            len(header) != 100
            or header[:16] != b"SQLite format 3\0"
            or header[18:20] != b"\1\1"
            or page_size < 512
            or page_size > 65536
            or page_size & (page_size - 1)
            or opened.st_size < page_size
            or opened.st_size % page_size
        ):
            raise ValueError("INVALID_DATABASE")
        after = os.fstat(fd)
        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        ):
            raise ValueError("STORE_CHANGED")
        return opened.st_dev, opened.st_ino
    finally:
        os.close(fd)


def _point_same_database(path, identity):
    info = _point_private_file(path)
    if (info.st_dev, info.st_ino) != identity:
        raise ValueError("STORE_REPLACED")


def _point_check_schema(db):
    # The schema read is also where SQLite performs any valid hot-journal recovery.
    objects = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master").fetchall()
    if len(objects) != len(_POINT_OBJECTS) or set(objects) != _POINT_OBJECTS:
        raise ValueError("INVALID_SCHEMA")
    if db.execute("PRAGMA journal_mode").fetchall() != [("delete",)]:
        raise ValueError("INVALID_JOURNAL_MODE")
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("CORRUPT_DATABASE")


def _point_open(context, *, create):
    path = context.spool / _POINT_DATABASE
    entries = _point_entries(context.spool)
    exists = _POINT_DATABASE in entries
    if not exists:
        if not create or _POINT_JOURNAL in entries:
            raise ValueError("MISSING_DATABASE")
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
                raise ValueError("INVALID_STORE")
            identity = info.st_dev, info.st_ino
        finally:
            os.close(fd)
    else:
        identity = _point_database_identity(path)

    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)
    try:
        _point_same_database(path, identity)
        if exists:
            _point_check_schema(db)
            journal = _Journal(db, context.stream)
        else:
            journal = _Journal(db, context.stream)
            _point_check_schema(db)
        _point_same_database(path, identity)
        return db, journal, identity
    except BaseException:
        db.close()
        raise


def _point_verify_rows(rows, scope):
    if type(rows) is not list:
        raise ValueError("CORRUPT_CHECKPOINT")
    for row in rows:
        if len(row) != 4:
            raise ValueError("CORRUPT_CHECKPOINT")
        seq, key, digest, body = row
        if (
            type(seq) is not int
            or not 1 <= seq <= 10000
            or type(key) is not str
            or type(digest) is not str
            or type(body) is not str
            or digest != _hash([scope, key, seq, body])
        ):
            raise ValueError("CORRUPT_CHECKPOINT")
    return rows


def _point_rows(db, journal):
    return _point_verify_rows(journal._rows(), journal.scope)


def _point_recheck(context, identity):
    for fd, expected in (
        (context.host_fd, context.host_identity),
        (context.spool_fd, context.spool_identity),
    ):
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (expected[1], expected[2]):
            raise ValueError("DIRECTORY_REPLACED")
    if _point_directory_identity(Path(context.host_identity[0])) != context.host_identity:
        raise ValueError("DIRECTORY_REPLACED")
    if _point_directory_identity(Path(context.root_identity[0])) != context.root_identity:
        raise ValueError("DIRECTORY_REPLACED")
    if _point_private_directory(context.spool) != context.spool_identity:
        raise ValueError("DIRECTORY_REPLACED")
    if context.bridge._read() != context.bridge.raw:
        raise ValueError("GRANT_CHANGED")
    _point_same_database(context.spool / _POINT_DATABASE, identity)
    _point_entries(context.spool)


@contextmanager
def _point_locked(config, pin, spool):
    # Local imports keep the existing grant/bridge dependency direction acyclic.
    from .host_bridge import _Bridge
    from .host_grant import _directory_lock

    config = Path(config).absolute()
    with _directory_lock(config.parent, shared=True) as host_fd:
        bridge = _Bridge(config, pin)
        if bridge.c["role"] not in ("write", "continue"):
            raise ValueError("INVALID_ROLE")
        host_identity = _point_private_directory(bridge.path.parent)
        root_identity = _point_directory_identity(bridge.root)
        info = os.fstat(host_fd)
        if (info.st_dev, info.st_ino) != (host_identity[1], host_identity[2]):
            raise ValueError("DIRECTORY_REPLACED")
        if not isinstance(spool, Path) or not spool.is_absolute() or spool.resolve(strict=True) != spool:
            raise ValueError("INVALID_SPOOL")
        spool_identity = _point_private_directory(spool)
        host = Path(host_identity[0])
        for other in (host, bridge.root):
            if spool.is_relative_to(other) or other.is_relative_to(spool):
                raise ValueError("INVALID_SPOOL_LOCATION")
        stream = (
            *bridge.scope[:4],
            _hash(
                [
                    "offline-point-v1",
                    bridge.scope,
                    host_identity,
                    root_identity,
                    bridge.path.name,
                    bridge.pin,
                ]
            ),
        )
        with _directory_lock(spool) as spool_fd:
            context = _PointContext(
                bridge, spool, stream, host_identity, root_identity, spool_identity, host_fd, spool_fd
            )
            yield context


def _point_primitives(client, event, number, step, kind):
    if (
        type(client) is not str
        or client not in ("claude", "codex")
        or type(event) is not str
        or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", event) is None
        or type(number) is not int
        or not 1 <= number <= 10000
        or type(step) is not str
        or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", step) is None
        or type(kind) is not str
        or kind not in ("edit", "test_failed", "exit")
    ):
        raise ValueError("INVALID_POINT_INPUT")


def _point_pin(pin):
    if type(pin) is not str or re.fullmatch(r"[0-9a-f]{64}", pin) is None:
        raise ValueError("INVALID_PIN")


def capture_point(config, pin, *, spool, client, event, sequence, step, kind):
    """Record only a host-supplied diagnostic hint in the dedicated private spool."""
    try:
        _point_pin(pin)
        _point_primitives(client, event, sequence, step, kind)
        with _point_locked(config, pin, spool) as context:
            snapshot = context.bridge._current()
            db, journal, identity = _point_open(context, create=True)
            with closing(db):
                rows = _point_rows(db, journal)
                key = _hash(event)
                old = next((row for row in rows if row[1] == key), None)
                maximum = rows[-1][0] if rows else 0
                if old is not None:
                    if old[0] != sequence:
                        raise ValueError("EVENT_CONFLICT")
                elif sequence <= maximum:
                    raise ValueError("BACKFILL")

                checked = []

                def guard():
                    current = db.execute(
                        "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq",
                        (journal.scope,),
                    ).fetchall()
                    _point_verify_rows(current, journal.scope)
                    if old is not None:
                        if current != rows:
                            raise ValueError("RECHECK")
                    elif (
                        len(current) != len(rows) + 1
                        or current[:-1] != rows
                        or current[-1][0] != sequence
                        or current[-1][1] != key
                    ):
                        raise ValueError("RECHECK")
                    if context.bridge._current() != snapshot:
                        raise ValueError("RECHECK")
                    _point_recheck(context, identity)
                    checked.append(current)

                state = journal.record(
                    event,
                    sequence,
                    snapshot,
                    f"{client}:{kind}:{step}",
                    "test_failed" if kind == "test_failed" else "reported",
                    guard=guard,
                )
                if len(checked) != 1 or state not in ("new", "replay") or _point_rows(db, journal) != checked[0]:
                    raise ValueError("RECHECK")
                _point_recheck(context, identity)
                return {"state": state, "sequence": sequence}
    except Exception:
        raise ValueError("POINT_UNAVAILABLE") from None


def recover_point(config, pin, *, spool, upper):
    """Diagnose the saved hint stream without creating or repairing its database."""
    try:
        _point_pin(pin)
        _point_primitives("claude", "event", upper, "step", "edit")
        with _point_locked(config, pin, spool) as context:
            db, journal, identity = _point_open(context, create=False)
            with closing(db):
                rows = _point_rows(db, journal)
                maximum = rows[-1][0] if rows else 0
                if upper < maximum:
                    raise ValueError("CURSOR_BEHIND_STREAM")
                result = journal.resume(upper, context.bridge._current)
                if _point_rows(db, journal) != rows:
                    raise ValueError("RECHECK")
                _point_recheck(context, identity)
                client = step = kind = None
                if result.gaps:
                    state = "gap"
                elif result.state == "current":
                    labels = result.step.split(":")
                    if (
                        len(labels) != 3
                        or labels[0] not in ("claude", "codex")
                        or labels[1] not in ("edit", "test_failed", "exit")
                        or re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", labels[2]) is None
                        or result.report != ("test_failed" if labels[1] == "test_failed" else "reported")
                    ):
                        raise ValueError("INVALID_SAVED_POINT")
                    state = "current"
                    client, kind, step = labels
                elif result.state == "stale":
                    state = "stale"
                else:
                    raise ValueError("INVALID_RECOVERY_STATE")
                return {
                    "state": state,
                    "continuous": result.continuous,
                    "gaps": result.gaps,
                    "files": len(context.bridge.c["paths"]),
                    "client": client,
                    "step": step,
                    "kind": kind,
                }
    except Exception:
        raise ValueError("POINT_UNAVAILABLE") from None
