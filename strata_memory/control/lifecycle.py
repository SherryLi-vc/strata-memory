"""Local experimental control activation: flock, SQLite, and durable file ordering."""

from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import stat
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from .contracts import MAX_REVISION


class ControlStorageError(Exception):
    def __init__(self, reason="CONTROL_STORAGE_UNAVAILABLE"):
        self.reason = reason
        super().__init__(reason)


class _DarwinStatFS(ctypes.Structure):
    # macOS SDK sys/mount.h __DARWIN_STRUCT_STATFS64, sys/param.h
    # MAXPATHLEN=1024. Local C ABI probe: sizeof=2168, flags offset=64,
    # fstypename offset=72. Explicitly unsupported on other platforms.
    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024),
        ("f_flags_ext", ctypes.c_uint32),
        ("f_reserved", ctypes.c_uint32 * 7),
    ]


def filesystem_type(path):
    """Mac-only experimental deployment; unknown/nonlocal FS fails closed."""
    if sys.platform != "darwin" or ctypes.sizeof(_DarwinStatFS) != 2168:
        raise ControlStorageError("CAPABILITY_UNAVAILABLE")
    try:
        function = ctypes.CDLL(None, use_errno=True).statfs
        function.argtypes = [ctypes.c_char_p, ctypes.POINTER(_DarwinStatFS)]
        function.restype = ctypes.c_int
        value = _DarwinStatFS()
        if function(os.fsencode(path), ctypes.byref(value)) != 0:
            raise ControlStorageError("CONTROL_STORAGE_UNAVAILABLE")
        if not value.f_flags & 0x00001000:  # SDK MNT_LOCAL
            return "nonlocal"
        return value.f_fstypename.decode("ascii", errors="strict")
    except (AttributeError, UnicodeError, OSError):
        raise ControlStorageError("CONTROL_STORAGE_UNAVAILABLE") from None


def require_local(path):
    # Deliberately narrow until each additional platform/filesystem is validated.
    if filesystem_type(path) not in ("apfs", "hfs"):
        raise ControlStorageError("CAPABILITY_UNAVAILABLE")


def checked_path(value, *, exists=True):
    path = Path(value)
    if not path.is_absolute() or path != path.resolve(strict=False):
        raise ControlStorageError("INSTANCE_MISMATCH")
    for ancestor in path.parents:
        entry = ancestor.lstat()
        if stat.S_ISLNK(entry.st_mode) or entry.st_uid not in (0, os.getuid()):
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        if entry.st_mode & 0o022:
            if entry.st_uid == 0 and entry.st_mode & stat.S_ISVTX:
                break
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ControlStorageError("ACTIVATION_UNAVAILABLE")
    if exists:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        if info.st_nlink != 1:
            raise ControlStorageError("INSTANCE_MISMATCH")
    elif path.exists() or path.is_symlink():
        checked_path(path)
    return path


def strict_object(raw):
    if len(raw) > 4096:
        raise ControlStorageError("ACTIVATION_UNAVAILABLE")

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError()
            value[key] = item
        return value

    try:
        data = json.loads(
            raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError())
        )
        if type(data) is not dict or set(data) != {
            "format_version",
            "authority_id",
            "activation_id",
            "control_identity_digest",
            "generation",
        }:
            raise ValueError()
        if type(data["format_version"]) is not int or data["format_version"] != 1:
            raise ValueError()
        if type(data["generation"]) is not int or not 1 <= data["generation"] <= MAX_REVISION:
            raise ValueError()
        for key in ("authority_id", "activation_id"):
            if type(data[key]) is not str or str(UUID(data[key])) != data[key]:
                raise ValueError()
        digest = data["control_identity_digest"]
        if type(digest) is not str or len(digest) != 64 or any(x not in "0123456789abcdef" for x in digest):
            raise ValueError()
        return data
    except (UnicodeError, ValueError, TypeError, AttributeError):
        raise ControlStorageError("ACTIVATION_UNAVAILABLE") from None


def file_bytes(authority, activation_id, generation):
    return json.dumps(
        dict(
            format_version=1,
            authority_id=authority["authority_id"],
            activation_id=activation_id,
            generation=generation,
            control_identity_digest=authority["control_identity_digest"],
        ),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def read_activation(path):
    checked_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (path.stat().st_dev, path.stat().st_ino):
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        raw = os.read(fd, 4097)
        return strict_object(raw), raw
    finally:
        os.close(fd)


def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def file_lock(path, *, exclusive, timeout, create=False):
    checked_path(path, exists=not create)
    flags = os.O_RDWR | os.O_NOFOLLOW
    if create:
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
            os.fsync(fd)
            fsync_directory(path.parent)
        except FileExistsError:
            fd = os.open(path, flags)
    else:
        fd = os.open(path, flags)
    try:
        checked_path(path)
        identity = os.fstat(fd)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ControlStorageError("CONTROL_BUSY") from None
                time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        current = path.stat()
        if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
            raise ControlStorageError("INSTANCE_MISMATCH")
        yield identity
        current = path.stat()
        if (identity.st_dev, identity.st_ino) != (current.st_dev, current.st_ino):
            raise ControlStorageError("INSTANCE_MISMATCH")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


class ActivationLifecycle:
    """Mixin; caller's explicit administrator operations, never ordinary reads."""

    def _checkpoint(self, name):
        # Tests override this method on an owned process; never a request callback.
        pass

    def _prepare(self, conn, authority, generation):
        if type(generation) is not int or not 1 <= generation <= MAX_REVISION:
            raise ControlStorageError("VERSION_UNAVAILABLE")
        new = str(uuid4())
        raw = file_bytes(authority, new, generation)
        now = self._now()
        conn.execute("UPDATE control_authority SET state=?,changed_at=? WHERE singleton=1", ("maintenance", now))
        conn.execute(
            "INSERT INTO activation_transition VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid4()),
                authority["authority_id"],
                authority["activation_id"],
                authority["activation_generation"],
                new,
                generation,
                str(self.activation_path),
                authority["control_identity_digest"],
                hashlib.sha256(raw).hexdigest(),
                "prepared",
                now,
                None,
            ),
        )

    def _finish(self, conn, authority):
        rows = conn.execute("SELECT * FROM activation_transition WHERE phase='prepared'").fetchall()
        if len(rows) != 1 or authority["state"] != "maintenance":
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        transition = rows[0]
        raw = file_bytes(authority, transition["new_activation_id"], transition["new_generation"])
        if (
            transition["authority_id"] != authority["authority_id"]
            or transition["target_file_path"] != str(self.activation_path)
            or transition["control_identity_digest"] != authority["control_identity_digest"]
            or transition["expected_file_digest"] != hashlib.sha256(raw).hexdigest()
            or transition["old_activation_id"] != authority["activation_id"]
            or transition["old_generation"] != authority["activation_generation"]
            or transition["new_activation_id"] == transition["old_activation_id"]
            or (
                transition["old_generation"] is not None
                and transition["new_generation"] <= transition["old_generation"]
            )
        ):
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        existing = None
        if self.activation_path.exists() or self.activation_path.is_symlink():
            existing, old_raw = read_activation(self.activation_path)
            new_matches = old_raw == raw
            old_matches = (
                existing["authority_id"] == authority["authority_id"]
                and existing["control_identity_digest"] == authority["control_identity_digest"]
                and existing["activation_id"] == transition["old_activation_id"]
                and existing["generation"] == transition["old_generation"]
            )
            # Restoration may start from an external high-water newer than the DB.
            highwater_matches = (
                existing["authority_id"] == authority["authority_id"]
                and existing["control_identity_digest"] == authority["control_identity_digest"]
                and existing["generation"] < transition["new_generation"]
                and transition["new_generation"] == existing["generation"] + 1
            )
            if not (new_matches or old_matches or highwater_matches):
                raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        else:
            # A restored PREPARED database alone cannot establish a surviving
            # external high-water. Only never-activated initialization may
            # create its first file; reactivation must retain old or new proof.
            if transition["old_generation"] is not None:
                raise ControlStorageError("ACTIVATION_UNAVAILABLE")
            new_matches = False
        if not new_matches:
            temporary = self.activation_path.with_name(
                self.activation_path.name + "." + transition["transition_id"] + ".tmp"
            )
            # Do not overwrite unknown/stale temporary files; recovery may safely
            # remove only this exact, validated transition's regular private file.
            if temporary.exists():
                checked_path(temporary)
                temporary.unlink()
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                view = memoryview(raw)
                while view:
                    view = view[os.write(fd, view) :]
                self._checkpoint("file_written")
                os.fsync(fd)
                self._checkpoint("file_fsynced")
            finally:
                os.close(fd)
            checked_path(self.activation_path, exists=False)
            os.replace(temporary, self.activation_path)
            self._checkpoint("file_replaced")
        # Even an already-matching file must be synced on recovery.
        fd = os.open(self.activation_path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        fsync_directory(self.activation_path.parent)
        self._checkpoint("directory_fsynced")
        actual, actual_raw = read_activation(self.activation_path)
        if actual_raw != raw:
            raise ControlStorageError("ACTIVATION_UNAVAILABLE")
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                (
                    "UPDATE activation_transition SET phase='completed',completed_at=? WHERE transition_id"
                    "=? AND phase='prepared'"
                ),
                (self._now(), transition["transition_id"]),
            ).rowcount
            if changed != 1:
                raise ControlStorageError("ACTIVATION_UNAVAILABLE")
            conn.execute(
                (
                    "UPDATE control_authority SET state='active',activation_id=?,activation_generation=?,c"
                    "hanged_at=? WHERE singleton=1 AND state='maintenance'"
                ),
                (actual["activation_id"], actual["generation"], self._now()),
            )
            self._checkpoint("before_active_commit")
            conn.commit()
            self._checkpoint("active_committed")
        except BaseException:
            conn.rollback()
            raise
        return dict(conn.execute("SELECT * FROM control_authority").fetchone())

    def activate(self):
        with self._administrative() as conn:
            authority = self._authority(conn)
            if conn.execute("SELECT 1 FROM activation_transition WHERE phase='prepared'").fetchone():
                raise ControlStorageError("ACTIVATION_UNAVAILABLE")
            external, _ = read_activation(self.activation_path)
            if (
                external["authority_id"] != authority["authority_id"]
                or external["control_identity_digest"] != authority["control_identity_digest"]
            ):
                raise ControlStorageError("ACTIVATION_UNAVAILABLE")
            generation = max(external["generation"], authority["activation_generation"] or 0) + 1
            if generation > MAX_REVISION:
                raise ControlStorageError("VERSION_UNAVAILABLE")
            conn.execute("BEGIN IMMEDIATE")
            self._prepare(conn, authority, generation)
            conn.commit()
            self._checkpoint("prepared")
            return self._finish(conn, self._authority(conn))

    def recover_activation(self):
        with self._administrative() as conn:
            authority = self._authority(conn)
            if authority["state"] == "active":
                self._check_active(conn)
                return dict(authority)
            return self._finish(conn, authority)
