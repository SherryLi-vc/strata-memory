"""Local administrator pause for manual transcript imports only.

The registry transaction orders changes against each intake commit. Keep the
private palace, including its policy directory, under a single trusted owner.
"""

import hashlib
import json
import os
import secrets
import sqlite3
import stat
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..config import truth_db_path
from ..storage.project_state import IDENTITY_FIELDS

_expected = ContextVar("intake_version", default=None)


def _check(ok):
    if not ok:
        raise ValueError("CAPTURE_UNAVAILABLE")


def _scope(binding):
    data = [binding[k] for k in (*IDENTITY_FIELDS, "palace")]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def _check_file(path, directory=False, private=False):
    info = path.lstat()
    _check(info.st_uid == os.getuid() and not info.st_mode & (0o077 if private else 0o022))
    _check(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return info


def _directory(binding):
    root = Path(binding["palace"])
    _check(root.is_absolute() and root.resolve(strict=True) == root)
    return root / ".strata-intake-v1"


def _encode(scope, status, revision):
    raw = f"v1 {scope} {status} {revision}".encode("ascii")
    return raw + b" " + hashlib.sha256(raw).hexdigest().encode("ascii") + b"\n"


def _state(binding):
    directory = _directory(binding)
    try:
        _check_file(directory, directory=True, private=True)
    except FileNotFoundError:
        # Only the original unenrolled directory has no policy. A partial
        # initialization or a missing file within it must never mean enabled.
        return {"status": "enabled", "revision": None}
    target = directory / "state"
    info = _check_file(target, private=True)
    with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        _check(os.path.samestat(info, os.fstat(stream.fileno())))
        raw = stream.read(257)
        latest = _check_file(target, private=True)
        _check(os.path.samestat(info, latest) and info.st_ctime_ns == latest.st_ctime_ns and info.st_size == len(raw))
    _check(len(raw) <= 256)
    _, _, status, revision, _ = raw.decode("ascii").split()
    _check(status in ("enabled", "paused") and len(revision) == 64 and all(c in "0123456789abcdef" for c in revision))
    _check(raw == _encode(_scope(binding), status, revision))
    return {"status": status, "revision": revision}


def revision(binding):
    state = _state(binding)
    _check(state["status"] == "enabled")
    value = state["revision"]
    expected = _expected.get()
    _check(expected is None or expected == (_scope(binding), value))
    return value


@contextmanager
def before_input(registry, token):
    binding = registry.authorize(token, "remember")
    _check("get" in binding["allowed_ops"])
    with registry._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = registry._credential(conn, token)
        _check(
            {"remember", "get"} <= set(json.loads(current["allowed_ops"])) & set(json.loads(current["credential_ops"]))
        )
        _check(_scope(current) == _scope(binding))
        pin = (_scope(current), revision(current))
    marker = _expected.set(pin)
    try:
        yield
    finally:
        _expected.reset(marker)


def _write(binding, state):
    directory = _directory(binding)
    if directory.exists():
        _publish(directory, binding, state)
        return
    # Publish the first marker as a whole. A failed first write must not
    # leave a partially enrolled project that the administrator cannot pause.
    staging = directory.with_name(".intake-new-" + secrets.token_hex(16))
    staging.mkdir(mode=0o700)
    try:
        _publish(staging, binding, state)
        os.rename(staging, directory)
    except BaseException:
        (staging / "state").unlink(missing_ok=True)
        staging.rmdir()
        raise
    parent = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def _publish(directory, binding, state):
    _check_file(directory, directory=True, private=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        tmp = secrets.token_hex(16)
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as handle:
                handle.write(_encode(_scope(binding), **state))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, "state", src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass
    finally:
        os.close(fd)


def change(registry, binding_id, operation, *, expected=None):
    """Trusted local operator only. No project token can call this via MCP."""
    _check(operation in ("status", "pause", "resume"))
    _check(type(expected) is str if operation == "resume" else expected is None)
    _check_file(registry.path)
    _check_file(registry.path.parent, directory=True)
    with registry._conn() as auth:
        auth.execute("BEGIN IMMEDIATE")
        binding = auth.execute("SELECT * FROM bindings WHERE binding_id=?", (binding_id,)).fetchone()
        _check(binding)
        root = _directory(binding).parent
        _check_file(root, directory=True)
        path = truth_db_path(root)
        _check_file(path)
        _check(path.resolve(strict=True) == path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            identity = db.execute("SELECT * FROM project_identity WHERE singleton=1").fetchone()
            _check(identity and all(identity[key] == binding[key] for key in IDENTITY_FIELDS))
        old = _state(binding)
        if operation == "status" or (operation == "pause" and old["status"] == "paused"):
            return old
        if operation == "resume":
            _check(old["status"] == "paused" and old["revision"] == expected)
        result = dict(status="paused" if operation == "pause" else "enabled", revision=secrets.token_hex(32))
        _write(binding, result)
        _check(_state(binding) == result)
        return result
