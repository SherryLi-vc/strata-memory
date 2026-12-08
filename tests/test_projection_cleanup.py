"""Managed projections must not retain forgotten data or cross scope boundaries."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from strata_memory.ops.projection import dump_markdown_projection as dump
from strata_memory.pipeline.forget import forget_memories
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def env(tmp_path):
    return TruthStore(tmp_path / "truth" / "strata.db"), tmp_path


def insert(store, user="alice", tenant="", claim="Private amber deployment detail"):
    return store.insert_memory(
        tenant_id=tenant,
        user_id=user,
        session_id="",
        memory_type="factual_truth",
        fact_claim=claim,
        content_hash=claim,
        confidence=0.95,
    )


def files(root):
    return list((root / "projection").rglob("*.md"))


def blob(root):
    return "\n".join(p.read_text() for p in files(root))


def test_forget_cleans_multiple_registered_roots_after_restart(env, tmp_path):
    store, root = env
    row = insert(store)
    other = tmp_path / "other"
    for out in (root, other):
        dump(store, out, user_id="alice")
        assert row["fact_claim"] in blob(out)
    restarted = TruthStore(store.db_path)
    result = forget_memories(store=restarted, user_id="alice", memory_id=row["id"])
    assert result["projection_cleanup"]["status"] == "ok"
    assert result["cleanup_complete"] is True
    for out in (root, other):
        assert row["fact_claim"] not in blob(out)
        assert not list((out / "projection" / "users" / "alice").glob("*.md"))


@pytest.mark.parametrize("change", ["delete", "archive", "expire"])
def test_rebuild_removes_empty_user_snapshot(env, change):
    store, root = env
    row = insert(store)
    dump(store, root)
    if change == "delete":
        store.delete_ids([row["id"]], user_id="alice")
    elif change == "archive":
        store.archive(row["id"])
    else:
        with store._conn() as conn:
            conn.execute("UPDATE memories SET expires_at='2000-01-01' WHERE id=?", (row["id"],))
    dump(store, root)
    assert row["fact_claim"] not in blob(root)


def test_tenant_and_user_isolation_including_empty_tenant(env):
    store, root = env
    default = insert(store, claim="Empty tenant fact")
    acme = insert(store, tenant="acme", claim="Acme private fact")
    bob = insert(store, user="bob", claim="Bob private fact")
    dump(store, root)
    assert acme["fact_claim"] not in blob(root)
    dump(store, root, tenant_id="acme")
    assert default["fact_claim"] in blob(root)
    assert acme["fact_claim"] in (root / "projection/tenants/acme/users/alice/factual_truth.md").read_text()
    forget_memories(store=store, user_id="alice", tenant_id="acme", memory_id=acme["id"])
    assert default["fact_claim"] in blob(root)
    assert bob["fact_claim"] in blob(root)
    assert acme["fact_claim"] not in blob(root)
    store.archive(default["id"])
    dump(store, root, user_id="alice")
    assert bob["fact_claim"] in blob(root)


def test_preview_does_not_invalidate(env):
    store, root = env
    insert(store)
    dump(store, root)
    before = {p: p.read_bytes() for p in files(root)}
    result = forget_memories(store=store, user_id="alice", match_all=True)
    assert result["error_code"] == "CONFIRMATION_REQUIRED"
    assert before == {p: p.read_bytes() for p in files(root)}


def test_unsafe_identifiers_are_encoded(env):
    store, root = env
    insert(store, user="../../escape", tenant="../outside")
    dump(store, root, tenant_id="../outside")
    expected = root / "projection/tenants/..%2Foutside/users/..%2F..%2Fescape/factual_truth.md"
    assert expected.is_file()
    assert not (root.parent / "escape").exists()


@pytest.mark.parametrize("kind", ["user_file", "symlink", "readme", "readme_symlink"])
def test_conflicting_files_are_preserved(env, kind, tmp_path):
    store, root = env
    insert(store)
    path = root / ("projection/README.md" if kind.startswith("readme") else "projection/users/alice/factual_truth.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    note = tmp_path / "note.txt"
    note.write_text("User note must survive")
    if "symlink" in kind:
        path.symlink_to(note)
    else:
        path.write_text("User note must survive")
    with pytest.raises((ValueError, OSError)):
        dump(store, root)
    assert path.read_text() == "User note must survive"
    assert note.read_text() == "User note must survive"


def test_two_databases_cannot_share_projection_root(env, tmp_path):
    store, root = env
    other = TruthStore(store.db_path.with_name("other.db"))
    insert(store)
    insert(other, claim="Other database private content")
    dump(store, root)
    before = blob(root)
    with pytest.raises(ValueError):
        dump(other, root)
    assert blob(root) == before
    dump(other, tmp_path / "other-root")
    assert store.db_path.with_name("strata.db.projection_registry.json").is_file()
    assert store.db_path.with_name("other.db.projection_registry.json").is_file()


def test_corrupt_registry_reports_partial_after_authoritative_delete(env):
    store, root = env
    row = insert(store)
    dump(store, root)
    store.db_path.with_name("strata.db.projection_registry.json").write_text("invalid json")
    result = forget_memories(store=store, user_id="alice", memory_id=row["id"])
    assert result["status"] == "partial"
    assert not result["cleanup_complete"]
    assert result["projection_cleanup"]["status"] == "error"
    assert store.get_by_id(row["id"]) is None
    assert "invalid json" not in str(result)


@pytest.mark.parametrize("truncated", [False, True])
def test_crash_temporary_file_is_cleaned_or_explicitly_blocked(env, truncated):
    store, root = env
    row = insert(store)
    dump(store, root)
    final = root / "projection/users/alice/factual_truth.md"
    temp = final.with_name(".factual_truth.md.strata-tmp")
    temp.write_text("incomplete" if truncated else final.read_text())
    result = forget_memories(store=store, user_id="alice", memory_id=row["id"])
    assert result["status"] == ("partial" if truncated else "ok")
    assert temp.exists() == truncated
    if not truncated:
        assert row["fact_claim"] not in blob(root)


def test_cleanup_failure_can_retry_without_remaining_rows(env, monkeypatch):
    store, root = env
    row = insert(store)
    dump(store, root)
    path = root / "projection/users/alice/factual_truth.md"
    from pathlib import Path

    original = Path.unlink

    def fail(self, *args, **kwargs):
        if self == path:
            raise PermissionError("private failure detail")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail)
        result = forget_memories(store=store, user_id="alice", memory_id=row["id"])
    assert result["status"] == "partial"
    assert "private failure detail" not in str(result)
    assert store.get_by_id(row["id"]) is None
    retry = forget_memories(store=store, user_id="alice", match_all=True, confirm=True)
    assert retry["status"] == "ok"
    assert retry["deleted_count"] == 0
    assert not path.exists()


def test_forget_cannot_be_followed_by_stale_inflight_projection(env, monkeypatch):
    store, root = env
    row = insert(store)
    other = TruthStore(store.db_path)
    read, release, deleting = Event(), Event(), Event()
    original = store.iter_for_index

    def snapshot(**kwargs):
        rows = original(**kwargs)
        read.set()
        assert release.wait(10)
        return rows

    original_delete = other.delete_ids

    def delete(*args, **kwargs):
        deleting.set()
        return original_delete(*args, **kwargs)

    monkeypatch.setattr(store, "iter_for_index", snapshot)
    monkeypatch.setattr(other, "delete_ids", delete)
    with ThreadPoolExecutor(max_workers=2) as pool:
        projected = pool.submit(dump, store, root)
        assert read.wait(10)
        forgotten = pool.submit(forget_memories, store=other, user_id="alice", memory_id=row["id"])
        try:
            assert deleting.wait(10)
            assert other.get_by_id(row["id"]) is not None
        finally:
            release.set()
        projected.result(timeout=10)
        assert forgotten.result(timeout=10)["status"] == "ok"
    assert row["fact_claim"] not in blob(root)


def test_scope_marker_alone_does_not_own_user_note(env):
    store, root = env
    insert(store)
    note = root / "projection/users/alice/factual_truth.md"
    note.parent.mkdir(parents=True)
    note.write_text('strata_scope: ["", "alice"]\nUser note')
    with pytest.raises(ValueError):
        dump(store, root)
    assert "User note" in note.read_text()


def test_unregistered_legacy_user_is_not_certified_clean(env):
    store, root = env
    insert(store, user="bob")
    row = insert(store)
    dump(store, root, user_id="bob")
    legacy = root / "projection/users/alice/factual_truth.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("strata_projection: true\nLegacy private text")
    result = forget_memories(store=store, user_id="alice", memory_id=row["id"])
    assert result["status"] == "partial"
    assert legacy.exists()


def test_symlinked_user_directory_is_not_followed(env, tmp_path):
    store, root = env
    insert(store)
    directory = root / "projection/users"
    directory.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    (directory / "alice").symlink_to(external, target_is_directory=True)
    with pytest.raises(ValueError):
        dump(store, root)
    assert list(external.iterdir()) == []


def test_vector_failure_is_partial_without_rolling_back_deletion(env):
    store, _ = env
    row = insert(store)

    class FailingIndex:
        def delete_by_ids(self, ids):
            raise OSError("private backend exception")

    result = forget_memories(store=store, user_id="alice", memory_id=row["id"], chroma=FailingIndex())
    assert result["status"] == "partial"
    assert result["index_removed"] is False
    assert not result["cleanup_complete"]
    assert "private backend" not in str(result)
    assert store.get_by_id(row["id"]) is None


@pytest.mark.parametrize("kind", ["empty", "legacy", "symlink", "file"])
def test_unregistered_default_projection_state(env, kind, tmp_path):
    store, root = env
    row = insert(store)
    directory = root / "projection"
    if kind == "symlink":
        external = tmp_path / "external"
        external.mkdir()
        directory.symlink_to(external, target_is_directory=True)
    elif kind == "file":
        directory.write_text("User note")
    else:
        directory.mkdir()
        if kind == "legacy":
            (directory / "legacy.md").write_text("Legacy private text")
    result = forget_memories(store=store, user_id="alice", memory_id=row["id"])
    assert result["status"] == ("ok" if kind == "empty" else "partial")


def test_partial_cleanup_reports_files_already_removed(env, monkeypatch):
    from pathlib import Path

    store, root = env
    row = insert(store)
    dump(store, root)
    blocked = root / "projection/users/alice/factual_truth.md"
    original = Path.unlink

    def fail(self, *args, **kwargs):
        if self == blocked:
            raise PermissionError("blocked")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail)
    result = forget_memories(store=store, user_id="alice", memory_id=row["id"])
    assert result["status"] == "partial"
    assert result["projection_cleanup"]["files_removed"] == 1


@pytest.mark.asyncio
async def test_mcp_partial_cleanup_is_recorded_as_partial(env, monkeypatch):
    import json

    from strata_memory import server
    from strata_memory.config import Config

    store, root = env
    row = insert(store)
    dump(store, root)
    store.db_path.with_name("strata.db.projection_registry.json").write_text("broken")
    config = Config(palace_path=str(root))
    monkeypatch.setattr(server, "_get_state", lambda **kwargs: (config, store, None, None, None))
    monkeypatch.setattr(server, "is_initialized", lambda: True)
    response = await server.handle_call_tool("forget_memory", {"user_id": "alice", "memory_id": row["id"]})
    assert json.loads(response[0].text)["status"] == "partial"
    with store._conn() as conn:
        trajectory = conn.execute("SELECT result_status FROM trajectory WHERE tool_name='forget_memory'").fetchone()
    assert trajectory["result_status"] == "partial"
