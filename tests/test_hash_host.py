import fcntl
import json
import os

import pytest

from strata_memory.config import Config, save_config
from strata_memory.ops import hash_host as host


@pytest.fixture(autouse=True)
def restore_process_state():
    environment = os.environ.copy()
    old_umask = os.umask(0o077)
    os.umask(old_umask)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(environment)
        os.umask(old_umask)


def _empty(tmp_path):
    root = tmp_path / "private palace"
    root.parent.mkdir(parents=True, exist_ok=True)
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return root


def _store(tmp_path):
    root = _empty(tmp_path)
    (root / "truth").mkdir()
    (root / "l2_vector").mkdir()
    (root / "truth" / "strata.db").touch()
    save_config(Config(palace_path=str(root), embedding=host.SETTINGS))
    host.write_stamp(root / "l2_vector", host.STAMP)
    return root


def _reject(root):
    with pytest.raises(ValueError) as error:
        host.validate_palace(str(root))
    assert str(error.value) == "HASH_HOST_UNAVAILABLE"


def test_empty_and_initialized_validation_is_read_only(tmp_path, monkeypatch):
    empty = _empty(tmp_path)
    monkeypatch.setattr("strata_memory.config.load_config", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert host.validate_palace(str(empty)) == str(empty)
    assert list(empty.iterdir()) == []

    root = _store(tmp_path / "other")
    before = {str(path.relative_to(root)): path.stat().st_mode for path in root.rglob("*")}
    assert host.validate_palace(str(root)) == str(root)
    assert host.validate_palace(str(root)) == str(root)
    after = {str(path.relative_to(root)): path.stat().st_mode for path in root.rglob("*")}
    assert after == before


@pytest.mark.parametrize(
    "palace",
    [
        None,
        b"/tmp/palace",
        1,
        "relative",
        "",
        "/",
        "/tmp/../palace",
        "/tmp/./palace",
        "/tmp//palace",
        "/tmp/palace/",
        "/tmp/$PALACE",
        "/tmp/bad\nname",
        "/tmp/\udcff",
    ],
)
def test_invalid_path_type_and_syntax(palace):
    with pytest.raises(ValueError) as error:
        host.validate_palace(palace)
    assert str(error.value) == "HASH_HOST_UNAVAILABLE"


def test_path_requires_exact_str(tmp_path):
    class PathString(str):
        pass

    root = _empty(tmp_path)
    with pytest.raises(ValueError) as error:
        host.validate_palace(PathString(root))
    assert str(error.value) == "HASH_HOST_UNAVAILABLE"


@pytest.mark.parametrize("mode", [0o701, 0o710, 0o770, 0o777])
def test_root_must_be_private(tmp_path, mode):
    root = _empty(tmp_path)
    root.chmod(mode)
    _reject(root)


def test_root_symlink_is_rejected(tmp_path):
    root = _empty(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    _reject(link)


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "company"},
        {"tenant_id": "tenant"},
        {"storage_backend": "postgres"},
        {"embedding": {"provider": "openai"}},
        {"embedding": {"model": "hashing"}},
        {"embedding": {"dimension": 384.0}},
        {"embedding": {"dimension": True}},
        {"embedding": {"base_url": "http://localhost"}},
        {"embedding": {"api_key": "secret"}},
    ],
)
def test_incompatible_config_is_rejected(tmp_path, changes):
    root = _store(tmp_path)
    path = root / "config.json"
    data = json.loads(path.read_text())
    for key, value in changes.items():
        if key == "embedding":
            data[key].update(value)
        else:
            data[key] = value
    path.write_text(json.dumps(data))
    _reject(root)


@pytest.mark.parametrize("missing", ["config.json", "truth/strata.db", "l2_vector/embedder.json"])
def test_initialized_store_requires_all_markers(tmp_path, missing):
    root = _store(tmp_path)
    (root / missing).unlink()
    _reject(root)


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"{}",
        b'{"provider":"local","provider":"local","model":"hash","dimension":384,"backend":"hashing"}',
        b'{"provider":"local","model":"hash","dimension":384.0,"backend":"hashing"}',
        b'{"provider":"local","model":"hash","dimension":384,"backend":"hash"}',
        b'{"provider":"local","model":"hash","dimension":384,"backend":"hashing","extra":0}',
        b"\xff",
        b" " * 65537,
    ],
)
def test_malformed_or_inexact_stamp_is_rejected(tmp_path, raw):
    root = _store(tmp_path)
    (root / "l2_vector" / "embedder.json").write_bytes(raw)
    _reject(root)


def test_duplicate_and_large_config_are_rejected_without_output(tmp_path):
    root = _store(tmp_path)
    path = root / "config.json"
    path.write_text('{"mode":"personal","mode":"company"}')
    _reject(root)
    path.write_bytes(b" " * 65537)
    _reject(root)


def test_unstamped_vector_data_is_rejected(tmp_path):
    root = _store(tmp_path)
    stamp = root / "l2_vector" / "embedder.json"
    stamp.unlink()
    (root / "l2_vector" / "vectors.sqlite3").touch()
    _reject(root)


def test_matching_stamp_allows_vector_payload_without_reading_it(tmp_path):
    root = _store(tmp_path)
    payload = root / "l2_vector" / "vectors.sqlite3"
    payload.write_bytes(b"private vector payload")
    payload.chmod(0)
    assert host.validate_palace(str(root)) == str(root)


def test_nested_symlink_fifo_and_hardlink_are_rejected(tmp_path):
    for kind in ("symlink", "fifo", "hardlink"):
        root = _store(tmp_path / kind)
        nested = root / "nested"
        nested.mkdir()
        path = nested / kind
        if kind == "symlink":
            path.symlink_to(root / "config.json")
        elif kind == "fifo":
            os.mkfifo(path)
        else:
            outside = root.parent / "outside"
            outside.write_text("not read")
            os.link(outside, path)
        _reject(root)


def test_config_fifo_is_rejected_without_blocking(tmp_path):
    root = _store(tmp_path)
    path = root / "config.json"
    path.unlink()
    os.mkfifo(path)
    _reject(root)


@pytest.mark.asyncio
async def test_serve_initializes_once_repeats_and_clears_hostile_environment(tmp_path, monkeypatch):
    from strata_memory import server

    root = _empty(tmp_path)
    initializations = []
    runs = []
    original_init = server._handle_init

    async def checked_init(args):
        initializations.append(args)
        assert os.environ["STRATA_PALACE"] == str(root)
        assert os.environ["STRATA_EMBEDDING_PROVIDER"] == "local"
        assert os.environ["STRATA_EMBEDDING_MODEL"] == "hash"
        assert os.environ["STRATA_EMBEDDING_DIMENSION"] == "384"
        assert os.environ["STRATA_LOCAL_EMBED_BACKEND"] == "hash"
        assert os.environ["HF_HUB_OFFLINE"] == "1"
        assert os.environ["TRANSFORMERS_OFFLINE"] == "1"
        assert "OPENAI_API_KEY" not in os.environ
        assert "STRATA_API_KEY" not in os.environ
        return await original_init(args)

    async def checked_run():
        runs.append(server._fixed_local_model)
        assert server._fixed_local_model == "hash"
        assert os.umask(0o077) == 0o077
        # A second nonblocking flock proves the initialization lock was released.
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    monkeypatch.setattr(server, "_handle_init", checked_init)
    monkeypatch.setattr(server, "run", checked_run)
    monkeypatch.setattr(server, "_fixed_local_model", None)
    os.environ.update(
        OPENAI_API_KEY="secret-openai",
        SILICONFLOW_API_KEY="secret-siliconflow",
        ANTHROPIC_API_KEY="secret-anthropic",
        STRATA_API_KEY="secret-strata",
        STRATA_EMBEDDING_PROVIDER="openai",
        STRATA_EMBEDDING_MODEL="remote-secret",
        HF_HUB_OFFLINE="0",
    )
    await host.serve(str(root))
    assert host.validate_palace(str(root)) == str(root)
    await host.serve(str(root))
    assert initializations == [{}]
    assert runs == ["hash", "hash"]
    assert json.loads((root / "l2_vector" / "embedder.json").read_text()) == host.STAMP
    assert (await server._handle_init({"provider": "openai"}))["error_code"] == "LOCAL_PROFILE_FIXED"


@pytest.mark.asyncio
async def test_partial_store_fails_closed_before_initialization(tmp_path, monkeypatch):
    from strata_memory import server

    root = _empty(tmp_path)
    (root / "config.json").write_text("partial secret")
    called = False

    async def forbidden_init(_args):
        nonlocal called
        called = True
        raise AssertionError("must not initialize")

    monkeypatch.setattr(server, "_handle_init", forbidden_init)
    with pytest.raises(Exception):
        await host.serve(str(root))
    assert not called
    assert [path.name for path in root.iterdir()] == ["config.json"]
    assert (root / "config.json").read_text() == "partial secret"


def test_symlinked_parent_is_rejected(tmp_path):
    root = _empty(tmp_path / "actual")
    alias = tmp_path / "alias"
    alias.symlink_to(root.parent, target_is_directory=True)
    _reject(alias / root.name)


@pytest.mark.asyncio
async def test_simultaneous_first_openers_serialize_initialization(tmp_path, monkeypatch):
    import asyncio
    import threading

    from strata_memory import server

    root = _empty(tmp_path)
    original_init = server._handle_init
    original_flock = fcntl.flock
    initialized = threading.Event()
    release_init = threading.Event()
    second_waiting = threading.Event()
    labels = threading.local()
    initializations = []
    runs = []

    async def checked_init(args):
        initializations.append(args)
        result = await original_init(args)
        # The first opener now has valid but unstamped partial state.
        initialized.set()
        assert await asyncio.to_thread(release_init.wait, 5)
        return result

    async def checked_run():
        runs.append(server._fixed_local_model)

    def watched_flock(fd, operation):
        if getattr(labels, "name", None) == "second" and operation == fcntl.LOCK_EX:
            second_waiting.set()
        return original_flock(fd, operation)

    def run_serve(label):
        labels.name = label
        return asyncio.run(host.serve(str(root)))

    monkeypatch.setattr(server, "_handle_init", checked_init)
    monkeypatch.setattr(server, "run", checked_run)
    monkeypatch.setattr(server, "_fixed_local_model", None)
    monkeypatch.setattr(fcntl, "flock", watched_flock)

    first = asyncio.create_task(asyncio.to_thread(run_serve, "first"))
    second = None
    try:
        assert await asyncio.to_thread(initialized.wait, 5)
        second = asyncio.create_task(asyncio.to_thread(run_serve, "second"))
        while not second_waiting.is_set() and not second.done():
            await asyncio.sleep(0)
        release_init.set()
        await asyncio.gather(first, second)
        assert second_waiting.is_set()
        assert initializations == [{}]
        assert runs == ["hash", "hash"]
        assert host.validate_palace(str(root)) == str(root)
    finally:
        release_init.set()
        tasks = [first] if second is None else [first, second]
        await asyncio.gather(*tasks, return_exceptions=True)
