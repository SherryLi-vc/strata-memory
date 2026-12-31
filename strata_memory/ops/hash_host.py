"""Trusted single-user stdio with a fixed, offline hashing profile."""

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

from ..embedder_stamp import write_stamp

SETTINGS = dict(provider="local", model="hash", dimension=384)
STAMP = dict(**SETTINGS, backend="hashing")
_LIMIT = 65536


def _identity(info):
    # Directory link count and timestamps legitimately change during first init.
    return info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode


def _canonical(palace):
    if type(palace) is not str or not palace.startswith("/") or palace == "/":
        raise ValueError
    if "$" in palace or not palace.isprintable():
        raise ValueError
    palace.encode("utf-8")
    parts = palace.split("/")[1:]
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError
    return palace


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _bad_constant(_value):
    raise ValueError


def _read_json(path):
    # NONBLOCK prevents a replaced FIFO from waiting for a writer; fstat closes
    # the race between directory inspection and opening the bounded JSON file.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(_LIMIT + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > _LIMIT:
        raise ValueError
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_bad_constant)


def _regular(path):
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError


def _scan(directory):
    # Metadata only: memory databases and vector payloads are never opened.
    with os.scandir(directory) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                _scan(entry.path)
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                # This also rejects symlinks, FIFOs, sockets and device nodes.
                raise ValueError


def _exact_stamp(value):
    if type(value) is not dict or set(value) != set(STAMP):
        raise ValueError
    for key, expected in STAMP.items():
        if type(value[key]) is not type(expected) or value[key] != expected:
            raise ValueError


def _root(palace):
    root = Path(_canonical(palace))
    current = Path("/")
    info = None
    # Check the complete physical path before reading any store contents.
    for part in root.parts[1:]:
        current /= part
        info = os.lstat(current)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError
    return root, _identity(info)


def _validate(palace, *, allow_unstamped_empty=False):
    root, identity = _root(palace)
    with os.scandir(root) as entries:
        if next(entries, None) is None:
            return str(root), True, identity, False

    _scan(root)
    _regular(root / "truth" / "strata.db")
    config = _read_json(root / "config.json")
    if type(config) is not dict or type(config.get("embedding")) is not dict:
        raise ValueError
    embedding = config["embedding"]
    if (
        config.get("mode") != "personal"
        or type(config.get("tenant_id")) is not str
        or config["tenant_id"] != ""
        or config.get("storage_backend") != "sqlite"
        or type(embedding.get("provider")) is not str
        or embedding["provider"] != "local"
        or type(embedding.get("model")) is not str
        or embedding["model"] != "hash"
        or type(embedding.get("dimension")) is not int
        or embedding["dimension"] != 384
        or type(embedding.get("base_url")) is not str
        or embedding["base_url"] != ""
        or type(embedding.get("api_key")) is not str
        or embedding["api_key"] != ""
    ):
        raise ValueError

    index = root / "l2_vector"
    stamp_path = index / "embedder.json"
    if not os.path.lexists(stamp_path):
        if not allow_unstamped_empty:
            raise ValueError
        # The only acceptable unstamped state is the just-created empty index.
        with os.scandir(index) as entries:
            if next(entries, None) is not None:
                raise ValueError
        return str(root), False, identity, False
    _exact_stamp(_read_json(stamp_path))
    return str(root), False, identity, True


def validate_palace(palace: str) -> str:
    """Return the unchanged canonical path, or fail without disclosing details."""
    try:
        root, empty, _identity_, _stamped = _validate(palace)
        if empty:
            return root
        return root
    except Exception:
        raise ValueError("HASH_HOST_UNAVAILABLE") from None


def _check_identity(root, fd, expected):
    if _identity(os.fstat(fd)) != expected or _identity(os.lstat(root)) != expected:
        raise ValueError


async def serve(palace: str):
    """Initialize if empty, validate, then run stdio without holding the lock."""
    import fcntl

    os.umask(0o077)
    # A concurrent first opener may be mid-initialization; inspect only the
    # stable root identity before waiting for its exclusive lock.
    root, identity = _root(palace)
    root = str(root)
    for key in list(os.environ):
        if key.startswith(("STRATA_", "OPENAI_", "SILICONFLOW_", "ANTHROPIC_", "HF_")):
            del os.environ[key]
    os.environ.update(
        STRATA_PALACE=root,
        STRATA_EMBEDDING_PROVIDER="local",
        STRATA_EMBEDDING_MODEL="hash",
        STRATA_EMBEDDING_DIMENSION="384",
        STRATA_LOCAL_EMBED_BACKEND="hash",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
    )
    # Import only after all inherited provider and online-model settings are gone.
    from .. import server

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_identity(root, fd, identity)
        fcntl.flock(fd, fcntl.LOCK_EX)
        _check_identity(root, fd, identity)
        root, empty, current, _stamped = _validate(root)
        _check_identity(root, fd, identity)
        if current != identity:
            raise ValueError
        if empty:
            result = await server._handle_init({})
            if type(result) is not dict or result.get("status") != "ok":
                raise ValueError
            _check_identity(root, fd, identity)
            root, partial, current, stamped = _validate(root, allow_unstamped_empty=True)
            if partial or stamped or current != identity:
                raise ValueError
            _check_identity(root, fd, identity)
            write_stamp(Path(root) / "l2_vector", STAMP)
        root, empty, current, stamped = _validate(root)
        _check_identity(root, fd, identity)
        if empty or not stamped or current != identity:
            raise ValueError
    finally:
        os.close(fd)
    server._fixed_local_model = "hash"
    await server.run()


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError
        asyncio.run(serve(sys.argv[1]))
    except BaseException:
        sys.exit("HASH_HOST_UNAVAILABLE")
