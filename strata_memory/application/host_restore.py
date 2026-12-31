"""Optional out-of-directory control witness for a trusted, single-host issuer."""

import hashlib
import os
import re
import secrets
import stat
from pathlib import Path


def _path(directory):
    canonical = Path(directory).resolve(strict=True)
    tag = hashlib.sha256(os.fsencode(canonical)).hexdigest()
    return canonical.parent / (".strata-control-" + tag)


def _parent(path):
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("UNSAFE_WITNESS_DIRECTORY")


def initial(directory, protect):
    """Never recreate a backed-up stream over an outstanding witness."""
    path = _path(directory)
    if protect:
        _parent(path)
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise ValueError("RESTORE_MISMATCH")


def check(directory, blob, control):
    if "protect_restore" not in control:
        initial(directory, False)
        return
    path = _path(directory)
    try:
        _parent(path)
        info = path.lstat()
        if (
            control["protect_restore"] is not True
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size != 32
        ):
            raise ValueError("RESTORE_MISMATCH")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not os.path.samestat(info, os.fstat(fd)) or os.read(fd, 33) != hashlib.sha256(blob).digest():
                raise ValueError("RESTORE_MISMATCH")
        finally:
            os.close(fd)
    except OSError:
        raise ValueError("RESTORE_MISMATCH") from None


def advance(directory, blob):
    """Under the grant lock. After replacement no old control can be accepted."""
    path = _path(directory)
    _parent(path)
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        name = ".strata-pending-" + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as out:
            out.write(hashlib.sha256(blob).digest())
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def _identity(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("INVALID_EVENT_STORE")
    db = (path / "observations.sqlite").lstat()
    if (
        not stat.S_ISREG(db.st_mode)
        or db.st_nlink != 1
        or any(s.st_uid != os.getuid() or s.st_mode & 0o077 for s in (info, db))
    ):
        raise ValueError("INVALID_EVENT_STORE")
    return [info.st_dev, info.st_ino, db.st_dev, db.st_ino]


def create_events(directory):
    """Only on first protected grant, before publishing a session."""
    from .host_observations import _store

    parent = _path(directory).parent
    token = secrets.token_hex(16)
    path = parent / (".strata-events-" + token)
    path.mkdir(mode=0o700)
    with _store(path, create=True):
        pass
    for target in (path, parent):
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return [token, _identity(path)]


def events(directory, grant):
    """Use the same execution records even after restoring the session directory."""
    if "event_store" not in grant:
        return directory
    token, expected = grant["event_store"]
    if grant.get("protect_restore") is not True or not re.fullmatch("[0-9a-f]{32}", token):
        raise ValueError("INVALID_EVENT_STORE")
    path = _path(directory).parent / (".strata-events-" + token)
    try:
        _parent(path)
        if _identity(path) != expected:
            raise ValueError("INVALID_EVENT_STORE")
    except OSError:
        raise ValueError("INVALID_EVENT_STORE") from None
    return path
