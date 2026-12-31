"""Supported offline restoration preserves deletion and starts without credentials."""

import json
import sqlite3
import time

import pytest

from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.governance import ToolError
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.ops.recovery import RecoveryError, create_backup, restore_backup
from strata_memory.storage.truth_store import TruthStore
from tests.test_project_memory import env as env
from tests.test_project_memory import payload, store


def backup(env, name="backup"):
    return create_backup(
        registry_path=env[1].path, binding_id="a", destination=env[3] / name, maintenance_confirmed=True
    )


def restore(env, name="restored"):
    return restore_backup(
        registry_path=env[1].path,
        binding_id="a",
        backup_dir=env[3] / "backup",
        destination=env[3] / name,
        maintenance_confirmed=True,
    )


@pytest.mark.asyncio
async def test_restore_merges_all_deleted_keys_audit_and_preserves_survivor(env):
    service, registry, tokens, root = env
    request_a = payload()
    a = await service.remember(tokens["a"], request_a)
    await service.remember(tokens["a"], payload("alias"))
    survivor = payload(
        "survivor",
        fact_claim="Synthetic violet service listens on port 9019.",
        reason="Separate local service.",
        source={"kind": "manual", "ref": "synthetic"},
    )
    c = await service.remember(tokens["a"], survivor)
    with store(env)._conn() as conn:
        conn.execute("UPDATE memories SET supersedes_id=? WHERE id=?", (a["memory_id"], c["memory_id"]))
    backup(env)
    # A legacy scoped delete also produces authoritative deletion records.
    store(env).delete_ids([a["memory_id"]], tenant_id="t", user_id="u")
    request_b = payload("post-backup", fact_claim="Synthetic cobalt service listens on port 9020.")
    b = await service.remember(tokens["a"], request_b)
    service.forget(tokens["a"], {"memory_id": b["memory_id"]})
    registry.revoke(tokens["a"])
    source_before = (root / "a/truth/strata.db").read_bytes()
    control_before = registry.path.read_bytes()
    report = restore(env)
    assert report["status"] == "restored_disabled"
    assert source_before == (root / "a/truth/strata.db").read_bytes()
    assert control_before == registry.path.read_bytes()
    restored_registry = ProjectAccessRegistry(root / "restored/access.db")
    with restored_registry._conn() as conn:
        assert conn.execute("SELECT count(*) FROM credentials").fetchone()[0] == 0
        assert json.loads(conn.execute("SELECT allowed_ops FROM bindings").fetchone()[0]) == []
    with pytest.raises(ToolError) as error:
        restored_registry.authorize(tokens["a"], "get")
    assert error.value.code == "UNAUTHENTICATED"
    restored_registry.set_policy("a", allowed_ops=["get", "recall", "remember"], expires_at=time.time() + 300)
    new_token = restored_registry.issue_credential("a", expires_at=time.time() + 300)
    restored_service = ProjectMemoryService(restored_registry)
    for request in (request_a, payload("alias"), request_b):
        with pytest.raises(ToolError) as error:
            await restored_service.remember(new_token, request)
        assert error.value.code == "MEMORY_DELETED"
    for removed in (a, b):
        with pytest.raises(ToolError) as error:
            restored_service.get(new_token, {"memory_id": removed["memory_id"]})
        assert error.value.code == "NOT_FOUND_OR_FORBIDDEN"
    recalled = await restored_service.recall(new_token, {"query": "amber cobalt"})
    assert all(hit["id"] not in {a["memory_id"], b["memory_id"]} for hit in recalled["hits"])
    detail = restored_service.get(new_token, {"memory_id": c["memory_id"]})
    assert detail["reason"] == survivor["reason"]
    assert detail["source"] == survivor["source"]
    assert detail["supersedes_id"] is None
    target = TruthStore(root / "restored/palace/truth/strata.db")
    assert target.fts_search("amber", tenant_id="t", user_id="u") == []
    with target._conn() as conn:
        assert conn.execute("SELECT count(*) FROM memory_tombstones").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM idempotency_ledger WHERE state='deleted'").fetchone()[0] == 3
        audit = str([tuple(r) for r in conn.execute("SELECT before_snap,after_snap,summary FROM audit_log")])
        assert request_a["fact_claim"][:200] not in audit
    from strata_memory.ops.projection import dump_markdown_projection

    dump_markdown_projection(target, root / "new-projection")
    assert not (root / "restored/palace/projection").exists()
    assert request_a["fact_claim"] not in "".join(p.read_text() for p in (root / "new-projection").rglob("*.md"))
    assert restore(env, "restored-again")["restored_memories"] == report["restored_memories"]


@pytest.mark.parametrize("operation", ["backup", "restore"])
def test_maintenance_and_missing_registry_fail_without_creation(tmp_path, operation):
    fn = create_backup if operation == "backup" else restore_backup
    args = dict(registry_path=tmp_path / "missing.db", binding_id="a", destination=tmp_path / "out")
    if operation == "restore":
        args["backup_dir"] = tmp_path / "missing-backup"
    with pytest.raises(RecoveryError):
        fn(**args)
    with pytest.raises(RecoveryError):
        fn(**args, maintenance_confirmed=True)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["hash", "manifest", "source_missing", "scope", "future", "missing_tombstone", "conflict"]
)
async def test_invalid_restore_inputs_fail_without_output(env, damage):
    service, _, tokens, root = env
    a = await service.remember(tokens["a"], payload())
    backup(env)
    if damage == "hash":
        with (root / "backup/truth.db").open("ab") as stream:
            stream.write(b"changed")
    elif damage == "manifest":
        (root / "backup/manifest.json").write_text("{}")
    elif damage == "source_missing":
        (root / "a/truth/strata.db").unlink()
    else:
        if damage in {"missing_tombstone", "conflict"}:
            service.forget(tokens["a"], {"memory_id": a["memory_id"]})
        with store(env)._conn() as conn:
            if damage == "scope":
                conn.execute("UPDATE memories SET tenant_id='other'")
            elif damage == "future":
                conn.execute("UPDATE schema_meta SET value='999' WHERE key='version'")
            elif damage == "missing_tombstone":
                conn.execute("DELETE FROM memory_tombstones")
            else:
                conn.execute("UPDATE idempotency_ledger SET payload_digest=?", ("b" * 64,))
    with pytest.raises(RecoveryError):
        restore(env)
    assert not (root / "restored").exists()
    if damage == "source_missing":
        assert not (root / "a/truth/strata.db").exists()


def test_existing_intersecting_and_symlink_paths_are_rejected(env):
    root = env[3]
    backup(env)
    with pytest.raises(RecoveryError):
        backup(env)
    assert (root / "backup/manifest.json").exists()
    for destination in (root / "a/inside", root / "backup/inside"):
        with pytest.raises(RecoveryError):
            restore_backup(
                registry_path=env[1].path,
                binding_id="a",
                backup_dir=root / "backup",
                destination=destination,
                maintenance_confirmed=True,
            )
        assert not destination.exists()
    (root / "linked").symlink_to(root / "backup", target_is_directory=True)
    with pytest.raises(RecoveryError):
        restore_backup(
            registry_path=env[1].path,
            binding_id="a",
            backup_dir=root / "linked",
            destination=root / "out",
            maintenance_confirmed=True,
        )


def test_injected_failure_removes_only_owned_destination(env, monkeypatch):
    import strata_memory.ops.recovery as module

    root = env[3]
    backup(env)
    before = (root / "backup/truth.db").read_bytes()

    def fail(*args, **kwargs):
        raise RuntimeError("private failure")

    monkeypatch.setattr(module.ProjectAccessRegistry, "register", fail)
    with pytest.raises(RecoveryError) as error:
        restore(env)
    assert "private" not in str(error.value)
    assert not (root / "restored").exists()
    assert (root / "backup/truth.db").read_bytes() == before


def test_backup_includes_committed_wal_without_checkpoint(env):
    root = env[3]
    conn = sqlite3.connect(root / "a/truth/strata.db")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "INSERT INTO audit_log(action,agent_id,target,created_at) VALUES ('wal-probe','test','synthetic','2026')"
        )
        conn.commit()
        backup(env)
        with sqlite3.connect(root / "backup/truth.db") as snap:
            assert snap.execute("SELECT count(*) FROM audit_log WHERE action='wal-probe'").fetchone()[0] == 1
    finally:
        conn.close()


def test_backup_never_initializes_current_source(env, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Source constructors must not run")

    monkeypatch.setattr(TruthStore, "__init__", forbidden)
    monkeypatch.setattr(ProjectAccessRegistry, "__init__", forbidden)
    assert backup(env)["status"] == "backup_created"


@pytest.mark.parametrize("damage", ["identity", "expired", "policy_changed"])
def test_identity_expiry_and_policy_change_fail_closed(env, monkeypatch, damage):
    import strata_memory.ops.recovery as module

    root = env[3]
    backup(env)
    if damage == "identity":
        manifest_path = root / "backup/manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["identity"]["binding_id"] = "b"
        manifest_path.write_text(json.dumps(manifest))
    elif damage == "expired":
        with env[1]._conn() as conn:
            conn.execute("UPDATE bindings SET expires_at=0 WHERE binding_id='a'")
    else:
        original = module._same_binding

        def change(registry, binding):
            # Deliberately violate the maintenance promise between the two checks.
            with sqlite3.connect(registry) as conn:
                conn.execute("UPDATE bindings SET allowed_ops='[]' WHERE binding_id='a'")
            original(registry, binding)

        monkeypatch.setattr(module, "_same_binding", change)
    with pytest.raises(RecoveryError):
        restore(env)
    assert not (root / "restored").exists()


def test_backup_and_restore_outputs_are_private_and_have_no_projection_paths(env):
    root = env[3]
    backup(env)
    restore(env)
    for directory in (root / "backup", root / "restored"):
        for path in (directory, *directory.rglob("*")):
            assert path.stat().st_mode & 0o777 == (0o700 if path.is_dir() else 0o600)
    assert set(p.name for p in (root / "backup").iterdir()) == {"truth.db", "manifest.json"}
    assert not list((root / "restored").rglob("*projection*"))


def test_cli_errors_are_fixed_codes_without_paths(tmp_path, monkeypatch, capsys):
    import sys

    from strata_memory.ops.recovery import main

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "recovery",
            "backup",
            "--registry",
            str(tmp_path / "private-registry"),
            "--binding",
            "private-binding",
            "--destination",
            str(tmp_path / "private-target"),
        ],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"status": "error", "code": "MAINTENANCE_REQUIRED"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage", ["none", "cycle", "broken", "fork", "mismatch", "gone", "concurrent", "restricted", "ledger"]
)
async def test_version_restore(env, damage, monkeypatch):
    from strata_memory.ops import recovery

    service, _, tokens, root = env
    pointer = dict(source_repo="https://example.com/project", source_path="docs/design.md", source_rev="a" * 40)
    old = (await service.remember(tokens["a"], payload(**pointer)))["memory_id"]
    backup(env)
    request = payload(
        "replacement",
        fact_claim="The gateway now uses blue deployment configuration on port 8018.",
        supersedes_id=old,
        **pointer,
    )
    new = (await service.remember(tokens["a"], request))["memory_id"]
    if damage == "none":
        assert restore(env)["restored_memories"] == 2
        reg = ProjectAccessRegistry.open_existing(root / "restored/access.db")
        reg.set_policy("a", allowed_ops=["remember"], expires_at=time.time() + 600)
        token = reg.issue_credential("a", allowed_ops=["remember"], expires_at=time.time() + 600)
        assert (await ProjectMemoryService(reg).remember(token, request))["memory_id"] == new
        return
    if damage == "fork":
        other = await service.remember(
            tokens["a"], payload("fork", fact_claim="The service stores tokens in an external cabinet.")
        )
    with store(env)._conn() as db:
        if damage == "cycle":
            db.execute("UPDATE memories SET supersedes_id=? WHERE id=?", (new, old))
            db.execute(
                "UPDATE memories SET status='archived',valid_to=created_at,superseded_by=? WHERE id=?", (old, new)
            )
        if damage == "broken":
            db.execute("UPDATE memories SET supersedes_id=NULL WHERE id=?", (new,))
        if damage == "fork":
            db.execute("UPDATE memories SET supersedes_id=? WHERE id=?", (old, other["memory_id"]))
        if damage == "mismatch":
            db.execute("UPDATE memories SET fact_claim='other' WHERE id=?", (old,))
        if damage == "restricted":
            db.execute("UPDATE memories SET sensitivity='restricted' WHERE id=?", (old,))
        if damage == "ledger":
            db.execute("UPDATE idempotency_ledger SET payload_digest=? WHERE memory_id=?", ("f" * 64, old))
        if damage == "gone":
            db.execute("UPDATE memories SET superseded_by='unknown' WHERE id=?", (old,))
    if damage == "concurrent":
        merge = recovery._merge

        def race(*args):
            result = merge(*args)
            service.forget(tokens["a"], dict(memory_id=new))
            return result

        monkeypatch.setattr(recovery, "_merge", race)
    with pytest.raises(RecoveryError) as error:
        restore(env)
    assert error.value.code == {"concurrent": "SOURCE_CHANGED", "ledger": "LEDGER_CONFLICT"}.get(
        damage, "VERSION_CONFLICT"
    )
    assert not (root / "restored").exists()


@pytest.mark.asyncio
async def test_inspect_sealed_image_counts_after_source_and_registry_loss(env):
    import hashlib

    from strata_memory.ops.recovery import inspect_sealed_image

    service, registry, tokens, root = env
    removed = await service.remember(tokens["a"], payload("sealed-remove"))
    await service.remember(tokens["a"], payload("sealed-keep", fact_claim="A synthetic survivor remains."))
    service.forget(tokens["a"], {"memory_id": removed["memory_id"]})
    backup(env)
    image = root / "backup/truth.db"
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    identity = dict(binding_id="a", project_id="a", memory_space_id="shared", tenant_id="t", user_id="u")
    registry.path.rename(root / "registry.lost")
    (root / "a").rename(root / "source.lost")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    result = inspect_sealed_image(path=image, expected_sha256=digest, identity=identity)
    after = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert result == {"memories": 1, "tombstones": 1, "deleted_requests": 1}
    assert all(type(value) is int and value >= 0 for value in result.values())
    assert before == after
    assert {path.name for path in image.parent.iterdir()} == {"truth.db", "manifest.json"}


def test_inspect_sealed_image_wrong_hash_precedes_sqlite(env, monkeypatch):
    import strata_memory.ops.recovery as module

    root = env[3]
    backup(env)
    image = root / "backup/truth.db"

    def forbidden(*args, **kwargs):
        pytest.fail("Unverified bytes reached SQLite")

    monkeypatch.setattr(module.sqlite3, "connect", forbidden)
    with pytest.raises(RecoveryError) as error:
        module.inspect_sealed_image(path=image, expected_sha256="0" * 64, identity={})
    assert error.value.code == "BACKUP_HASH_MISMATCH"
    assert str(image) not in str(error.value)


@pytest.mark.parametrize("damage", ["project", "schema"])
def test_inspect_sealed_image_rejects_wrong_project_and_schema(env, damage):
    import hashlib

    from strata_memory.ops.recovery import inspect_sealed_image

    root = env[3]
    backup(env)
    image = root / "backup/truth.db"
    identity = dict(binding_id="a", project_id="a", memory_space_id="shared", tenant_id="t", user_id="u")
    if damage == "project":
        identity["project_id"] = "other"
        expected = "IDENTITY_MISMATCH"
    else:
        with sqlite3.connect(image) as db:
            db.execute("UPDATE schema_meta SET value='999' WHERE key='version'")
        expected = "UNSUPPORTED_SCHEMA"
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    with pytest.raises(RecoveryError) as error:
        inspect_sealed_image(path=image, expected_sha256=digest, identity=identity)
    assert error.value.code == expected


@pytest.mark.asyncio
async def test_inspect_sealed_image_rejects_tampered_deleted_ledger(env):
    import hashlib

    from strata_memory.ops.recovery import inspect_sealed_image

    service, _, tokens, root = env
    removed = await service.remember(tokens["a"], payload("sealed-ledger"))
    service.forget(tokens["a"], {"memory_id": removed["memory_id"]})
    backup(env)
    image = root / "backup/truth.db"
    with sqlite3.connect(image) as db:
        db.execute("UPDATE idempotency_ledger SET response_json=? WHERE state='deleted'", ('{"private":"alias"}',))
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    identity = dict(binding_id="a", project_id="a", memory_space_id="shared", tenant_id="t", user_id="u")
    with pytest.raises(RecoveryError) as error:
        inspect_sealed_image(path=image, expected_sha256=digest, identity=identity)
    assert error.value.code == "LEDGER_STATE_INVALID"
    assert "alias" not in str(error.value)


def test_inspect_sealed_image_rejects_symlink_without_sidecars(env):
    import hashlib

    from strata_memory.ops.recovery import inspect_sealed_image

    root = env[3]
    backup(env)
    image = root / "backup/truth.db"
    linked = root / "linked.db"
    linked.symlink_to(image)
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    with pytest.raises(RecoveryError) as error:
        inspect_sealed_image(path=linked, expected_sha256=digest, identity={})
    assert error.value.code == "SYMLINK_REJECTED"
    assert {path.name for path in image.parent.iterdir()} == {"truth.db", "manifest.json"}


@pytest.mark.parametrize("damage", ["table", "wal"])
def test_inspect_sealed_image_rejects_extra_table_and_wal(env, damage):
    import hashlib

    from strata_memory.ops.recovery import inspect_sealed_image

    root = env[3]
    backup(env)
    image = root / "backup/truth.db"
    with sqlite3.connect(image) as db:
        if damage == "table":
            db.execute("CREATE TABLE unexpected_private_rows(value TEXT)")
        else:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    before = image.read_bytes()
    identity = dict(binding_id="a", project_id="a", memory_space_id="shared", tenant_id="t", user_id="u")
    with pytest.raises(RecoveryError) as error:
        inspect_sealed_image(path=image, expected_sha256=digest, identity=identity)
    assert error.value.code == ("UNEXPECTED_TABLE" if damage == "table" else "BACKUP_NOT_FINALIZED")
    assert image.read_bytes() == before
