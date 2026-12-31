"""Preview must not initialize, migrate, scrub, or journal the source database."""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from strata_memory.config import Config, save_config, truth_db_path
from strata_memory.ops.migrate_v02 import main, migrate_palace
from strata_memory.storage.truth_store import TruthStore

CLAIM = "User prefers dark mode in the editor."
CLAIM_HASH = hashlib.sha256(CLAIM.lower().encode()).hexdigest()[:32]


def snapshot(root):
    return {
        str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
        for p in root.rglob("*")
    }


def drawer(root):
    p = root / "wings/users/alice/general/2026-12-08.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\nwing: users/alice\ncategory: preference\n---\n" + CLAIM)


def legacy_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE memories (id TEXT, tenant_id TEXT, user_id TEXT, "
        "content_hash TEXT, status TEXT, valid_to TEXT, created_at TEXT)"
    )
    conn.commit()
    return conn


def insert(conn, ident, tenant="", user="alice", status="active", valid_to=None, created="2026-12-08"):
    conn.execute(
        "INSERT INTO memories VALUES (?,?,?,?,?,?,?)", (ident, tenant, user, CLAIM_HASH, status, valid_to, created)
    )
    conn.commit()


def test_empty_preview_creates_nothing(tmp_path):
    report = migrate_palace(tmp_path)
    assert report.errors == 0
    assert snapshot(tmp_path) == {}


@pytest.mark.parametrize("config_mode", ["missing", "file", "injected"])
def test_markdown_preview_preserves_entire_tree(tmp_path, config_mode):
    drawer(tmp_path)
    config = Config(palace_path=str(tmp_path))
    if config_mode == "file":
        save_config(config)
    before = snapshot(tmp_path)
    report = migrate_palace(
        tmp_path,
        config=config if config_mode == "injected" else None,
        rebuild_vectors=True,
        embed_provider=object(),
        chroma=object(),
    )
    assert report.imported == 1 and report.errors == 0
    assert report.vector_rebuild is None
    assert snapshot(tmp_path) == before


def test_legacy_schema_dedup_is_scoped_and_does_not_upgrade(tmp_path):
    drawer(tmp_path)
    conn = legacy_db(truth_db_path(tmp_path))
    insert(conn, "old", created="2026-01-01")
    insert(conn, "new")
    insert(conn, "other-tenant", tenant="other", created="2099")
    insert(conn, "other-user", user="bob", created="2099")
    insert(conn, "deleted", status="deleted", created="2099")
    insert(conn, "expired", valid_to="2026-01-01", created="2099")
    conn.close()
    before = snapshot(tmp_path)
    report = migrate_palace(tmp_path)
    assert report.errors == 0 and report.deduped == 1 and report.imported == 0
    assert report.items[0].memory_id == "new"
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("injected", [False, True])
def test_existing_store_preview_does_not_scrub_audit_or_touch(tmp_path, injected):
    drawer(tmp_path)
    store = TruthStore(truth_db_path(tmp_path))
    applied = migrate_palace(tmp_path, dry_run=False, store=store)
    assert applied.imported == 1
    store.audit("recall_context", summary="q=synthetic historical text hits=1 tokens~1")
    before = snapshot(tmp_path)
    report = migrate_palace(tmp_path, store=store if injected else None)
    assert report.errors == 0 and report.deduped == 1
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("alias", [False, True])
def test_live_wal_is_rejected_without_touching_sidecars(tmp_path, alias):
    palace = tmp_path / "palace"
    drawer(palace)
    path = truth_db_path(palace)
    conn = legacy_db(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    insert(conn, "wal-only")
    assert Path(str(path) + "-wal").stat().st_size > 0
    store = None
    if alias:
        link = tmp_path / "alias.db"
        link.symlink_to(path)
        # Avoid the mutating constructor; model a caller-owned store path.
        store = object.__new__(TruthStore)
        store.db_path = link
    before = snapshot(tmp_path)
    try:
        report = migrate_palace(palace, store=store)
        assert report.errors == 1 and report.files_scanned == 0
        assert report.items[0].reason == "DRY_RUN_REQUIRES_QUIESCENT_DB"
        assert snapshot(tmp_path) == before
    finally:
        conn.close()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_orphan_sidecar_is_not_treated_as_empty_database(tmp_path, suffix):
    path = truth_db_path(tmp_path)
    path.parent.mkdir()
    Path(str(path) + suffix).write_bytes(b"")
    before = snapshot(tmp_path)
    report = migrate_palace(tmp_path)
    assert report.errors == 1
    assert report.items[0].reason == "DRY_RUN_REQUIRES_QUIESCENT_DB"
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("kind", ["corrupt", "unsupported"])
def test_unreadable_database_fails_without_repair(tmp_path, kind):
    path = truth_db_path(tmp_path)
    path.parent.mkdir()
    if kind == "corrupt":
        path.write_bytes(b"not a sqlite database")
    else:
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE other (id TEXT)")
        conn.close()
    before = snapshot(tmp_path)
    report = migrate_palace(tmp_path)
    assert report.errors == 1 and report.files_scanned == 0
    assert report.items[0].reason == "DRY_RUN_DATABASE_UNREADABLE"
    assert snapshot(tmp_path) == before


def test_relative_injected_path_and_uri_characters(tmp_path, monkeypatch):
    palace = tmp_path / "space ?# 宫殿"
    drawer(palace)
    conn = legacy_db(truth_db_path(palace))
    insert(conn, "match")
    conn.close()
    monkeypatch.chdir(tmp_path)
    store = object.__new__(TruthStore)
    store.db_path = truth_db_path(palace).relative_to(tmp_path)
    before = snapshot(tmp_path)
    report = migrate_palace(palace, store=store)
    assert report.deduped == 1 and report.errors == 0
    assert snapshot(tmp_path) == before


def test_cli_default_and_explicit_report(tmp_path, capsys):
    drawer(tmp_path)
    before = snapshot(tmp_path)
    assert main(["--palace", str(tmp_path)]) == 0
    assert snapshot(tmp_path) == before
    target = tmp_path / "preview.json"
    assert main(["--palace", str(tmp_path), "--report", str(target)]) == 0
    assert json.loads(target.read_text())["imported"] == 1
    after = snapshot(tmp_path)
    del after["preview.json"]
    assert after == before
    assert "No writes performed" not in capsys.readouterr().out


def test_dangling_sidecar_symlink_is_rejected(tmp_path):
    path = truth_db_path(tmp_path)
    path.parent.mkdir()
    sidecar = Path(str(path) + "-wal")
    sidecar.symlink_to(tmp_path / "missing")
    report = migrate_palace(tmp_path)
    assert report.errors == 1
    assert report.items[0].reason == "DRY_RUN_REQUIRES_QUIESCENT_DB"
    assert sidecar.is_symlink() and not path.exists()


def test_observed_database_change_invalidates_preview(tmp_path, monkeypatch):
    import strata_memory.ops.migrate_v02 as migration

    drawer(tmp_path)
    path = truth_db_path(tmp_path)
    conn = legacy_db(path)
    insert(conn, "match")
    conn.close()
    connect = sqlite3.connect

    def changed_while_opening(*args, **kwargs):
        # Simulate another process replacing data after the initial signature.
        with connect(path) as writer:
            writer.execute("UPDATE memories SET id='changed'")
        return connect(*args, **kwargs)

    monkeypatch.setattr(migration.sqlite3, "connect", changed_while_opening)
    report = migrate_palace(tmp_path)
    assert report.errors == 1 and report.files_scanned == 0
    assert report.items[0].reason == "DRY_RUN_REQUIRES_QUIESCENT_DB"


def test_cli_unreadable_database_returns_failure(tmp_path, capsys):
    path = truth_db_path(tmp_path)
    path.parent.mkdir()
    path.write_bytes(b"invalid")
    before = snapshot(tmp_path)
    assert main(["--palace", str(tmp_path)]) == 1
    assert "DRY_RUN_DATABASE_UNREADABLE" in capsys.readouterr().out
    assert snapshot(tmp_path) == before
