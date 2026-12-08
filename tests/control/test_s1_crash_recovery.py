import json

import pytest
from test_s1_migration import make_store

from strata_memory.control.store import ControlStorageError


@pytest.mark.parametrize("point", ["prepared", "file_fsynced", "file_replaced", "directory_fsynced"])
def test_interruption_recovers_same_prepared_identity(tmp_path, monkeypatch, point):
    store, fixtures = make_store(tmp_path)
    original = store.migrate_experiment(fixtures)

    def stop(at):
        if at == point:
            raise RuntimeError("simulated interruption")

    monkeypatch.setattr(store, "_checkpoint", stop)
    with pytest.raises(RuntimeError):
        store.activate()
    with pytest.raises(ControlStorageError):
        with store.locked():
            pass
    import sqlite3

    with sqlite3.connect(store.db_path) as c:
        expected = c.execute("SELECT new_activation_id FROM activation_transition WHERE phase='prepared'").fetchone()[0]
    monkeypatch.setattr(store, "_checkpoint", lambda at: None)
    result = store.recover_activation()
    assert result["activation_id"] == expected != original["activation_id"]
    assert result["activation_generation"] == 2


@pytest.mark.parametrize(
    "point",
    [
        "prepared",
        "file_written",
        "file_fsynced",
        "file_replaced",
        "directory_fsynced",
        "before_active_commit",
        "active_committed",
    ],
)
def test_real_process_death_and_restart(tmp_path, point):
    import sqlite3
    import subprocess
    import sys

    from strata_memory.control.store import ControlStore

    store, fixtures = make_store(tmp_path)
    first = store.migrate_experiment(fixtures)
    program = """import os,sys
from strata_memory.control.store import ControlStore
s=ControlStore(*sys.argv[1:4])
def hit(point):
 if point==sys.argv[4]:
  print('kill-point:'+point,flush=True)
  os._exit(71)
s._checkpoint=hit
s.activate()
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(store.db_path), str(store.activation_path), str(store.lock_path), point],
        capture_output=True,
        text=True,
        timeout=10,
    )
    print(result.stdout.strip())
    assert result.returncode == 71 and result.stdout.strip() == "kill-point:" + point
    restarted = ControlStore(store.db_path, store.activation_path, store.lock_path)
    with sqlite3.connect(store.db_path) as c:
        expected = c.execute(
            "SELECT new_activation_id FROM activation_transition ORDER BY new_generation DESC LIMIT 1"
        ).fetchone()[0]
    if point != "active_committed":
        with pytest.raises(ControlStorageError):
            with restarted.locked(readonly=True):
                pass
    recovered = restarted.recover_activation()
    assert recovered["activation_id"] == expected != first["activation_id"]
    assert recovered["activation_generation"] == 2


def test_fsync_failure_keeps_maintenance_and_matching_file_is_resynced(tmp_path, monkeypatch):
    import os

    from strata_memory.control import lifecycle

    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)
    real = os.fsync
    calls = []

    def fail(fd):
        calls.append(fd)
        raise OSError("synthetic fsync failure")

    monkeypatch.setattr(lifecycle.os, "fsync", fail)
    with pytest.raises(ControlStorageError):
        store.activate()
    with pytest.raises(ControlStorageError):
        with store.locked():
            pass
    monkeypatch.setattr(lifecycle.os, "fsync", real)
    recovered = store.recover_activation()
    assert recovered["activation_generation"] == 2

    # Stop after rename, then verify recovery syncs existing file and directory.
    def stop(point):
        if point == "file_replaced":
            raise RuntimeError()

    monkeypatch.setattr(store, "_checkpoint", stop)
    with pytest.raises(RuntimeError):
        store.activate()
    monkeypatch.setattr(store, "_checkpoint", lambda _: None)
    calls = []

    def count(fd):
        calls.append(fd)
        return real(fd)

    monkeypatch.setattr(lifecycle.os, "fsync", count)
    assert store.recover_activation()["activation_generation"] == 3
    assert len(calls) >= 2


def test_restored_old_prepared_without_external_highwater_refuses(tmp_path, monkeypatch):
    store, fixtures = make_store(tmp_path)
    store.migrate_experiment(fixtures)

    def stop(point):
        if point == "prepared":
            raise RuntimeError()

    monkeypatch.setattr(store, "_checkpoint", stop)
    with pytest.raises(RuntimeError):
        store.activate()
    old_prepared = store.db_path.read_bytes()
    monkeypatch.setattr(store, "_checkpoint", lambda _: None)
    store.recover_activation()
    store.activate()
    store.db_path.write_bytes(old_prepared)
    store.activation_path.unlink()
    with pytest.raises(ControlStorageError):
        store.recover_activation()
    assert not store.activation_path.exists()


@pytest.mark.parametrize("point", ["before_prepare_commit", "prepared"])
def test_first_migration_process_death(tmp_path, point):
    import sqlite3
    import subprocess
    import sys
    from dataclasses import asdict

    store, fixtures = make_store(tmp_path)
    fixture_json = json.dumps([asdict(f) for f in fixtures])
    program = """import json,os,sys
from strata_memory.control.store import ControlStore
from strata_memory.control.contracts import SyntheticInstanceFixture
store=ControlStore(*sys.argv[1:4])
fixtures=tuple(SyntheticInstanceFixture(**f) for f in json.loads(sys.argv[4]))
def stop(point):
 if point==sys.argv[5]:
  print('migration-kill:'+point,flush=True)
  os._exit(72)
store._checkpoint=stop
store.migrate_experiment(fixtures)
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            program,
            str(store.db_path),
            str(store.activation_path),
            str(store.lock_path),
            fixture_json,
            point,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    print(result.stdout.strip())
    assert result.returncode == 72
    assert result.stdout.strip() == "migration-kill:" + point
    assert not store.activation_path.exists()
    with pytest.raises(ControlStorageError):
        with store.locked(readonly=True):
            pass
    with sqlite3.connect(store.db_path) as conn:
        present = conn.execute("SELECT 1 FROM sqlite_master WHERE name='control_authority'").fetchone()
        if point == "before_prepare_commit":
            assert present is None
        else:
            expected = conn.execute(
                "SELECT new_activation_id FROM activation_transition WHERE phase='prepared'"
            ).fetchone()[0]
    if point == "before_prepare_commit":
        recovered = store.migrate_experiment(fixtures)
    else:
        recovered = store.recover_activation()
        assert recovered["activation_id"] == expected
    assert recovered["activation_generation"] == 1
