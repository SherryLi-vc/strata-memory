import json

import pytest
from test_s1_migration import make_store

from strata_memory.control.store import ControlStorageError, ControlStore


def test_activation_rotates_and_read_is_byte_stable(tmp_path):
    store, fixtures = make_store(tmp_path)
    first = store.migrate_experiment(fixtures)
    before = store.db_path.read_bytes(), store.activation_path.read_bytes()
    with store.locked(readonly=True) as c:
        assert c.execute("PRAGMA query_only").fetchone()[0] == 1
    assert before == (store.db_path.read_bytes(), store.activation_path.read_bytes())
    after = store.activate()
    assert after["activation_id"] != first["activation_id"]
    assert after["activation_generation"] == 2


@pytest.mark.parametrize("damage", ["missing", "corrupt", "duplicate", "unknown"])
def test_bad_file_never_auto_repaired(tmp_path, damage):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    if damage == "missing":
        store.activation_path.unlink()
    elif damage == "corrupt":
        store.activation_path.write_text("{")
    elif damage == "duplicate":
        store.activation_path.write_text('{"format_version":1,"format_version":1}')
    else:
        value = json.loads(store.activation_path.read_text())
        value["extra"] = 1
        store.activation_path.write_text(json.dumps(value))
    with pytest.raises(ControlStorageError):
        with store.locked(readonly=True):
            pass
    with pytest.raises(ControlStorageError):
        store.activate()


def test_alternative_lock_and_symlink_rejected(tmp_path):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    other = ControlStore(store.db_path, store.activation_path, store.lock_path.with_name("other.lock"))
    with pytest.raises(ControlStorageError):
        with other.locked():
            pass
    assert not other.lock_path.exists()
    link = store.db_path.with_name("alias.db")
    link.symlink_to(store.db_path)
    with pytest.raises(ControlStorageError):
        ControlStore(link, store.activation_path, store.lock_path)


def test_restore_old_db_uses_external_highwater(tmp_path):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    old = store.db_path.read_bytes()
    store.activate()
    store.activate()
    store.db_path.write_bytes(old)
    with pytest.raises(ControlStorageError):
        with store.locked():
            pass
    assert store.activate()["activation_generation"] == 4


def test_cross_process_shared_lock_blocks_activation_and_releases_on_death(tmp_path):
    import subprocess
    import sys

    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    program = """import sys
from strata_memory.control.store import ControlStore
s=ControlStore(*sys.argv[1:])
with s.locked(readonly=True):
 print('shared-held',flush=True)
 sys.stdin.readline()
"""
    child = subprocess.Popen(
        [sys.executable, "-c", program, str(store.db_path), str(store.activation_path), str(store.lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        import selectors

        ready = selectors.DefaultSelector()
        ready.register(child.stdout, selectors.EVENT_READ)
        assert ready.select(5)
        assert child.stdout.readline().strip() == "shared-held"
        ready.close()
        competing = ControlStore(store.db_path, store.activation_path, store.lock_path, lock_timeout=0.05)
        with pytest.raises(ControlStorageError) as exc:
            competing.activate()
        assert exc.value.reason == "CONTROL_BUSY"
        child.kill()
        child.wait(timeout=5)
        assert competing.activate()["activation_generation"] == 2
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        child.communicate(timeout=5)


def test_replaced_lock_rejected_across_store_instances(tmp_path):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    old = store.lock_path.with_name("old-lock")
    store.lock_path.rename(old)
    store.lock_path.touch(mode=0o600)
    other = ControlStore(store.db_path, store.activation_path, store.lock_path)
    with pytest.raises(ControlStorageError):
        with other.locked():
            pass


def test_unsafe_ancestor_rejected_even_when_immediate_parent_private(tmp_path):
    root = tmp_path / "writable"
    root.mkdir(mode=0o777)
    root.chmod(0o777)
    store, fixtures = make_store(root)
    with pytest.raises(ControlStorageError):
        store.migrate_experiment(fixtures)
    assert not store.activation_path.exists()


def test_nonlocal_filesystem_rejected_before_initialization(tmp_path, monkeypatch):
    from strata_memory.control import lifecycle

    store, fixtures = make_store(tmp_path)
    monkeypatch.setattr(lifecycle, "filesystem_type", lambda path: "nfs")
    with pytest.raises(ControlStorageError):
        store.migrate_experiment(fixtures)
    assert not store.lock_path.exists()
    assert not store.activation_path.exists()
