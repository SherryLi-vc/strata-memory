import asyncio
import json
import multiprocessing
import os
import sqlite3
import sys
import time
from contextlib import closing

import pytest

from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.governance import ToolError
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.ops import source_loss as loss
from strata_memory.ops.recovery import RecoveryError
from tests.test_project_memory import env as env
from tests.test_project_memory import payload


@pytest.fixture
def protected(env):
    service, registry, tokens, root = env
    first = asyncio.run(service.remember(tokens["a"], payload("first")))
    opts = dict(witness=root / "witness", archive=root / "archive")
    result = loss.enroll(registry_path=registry.path, binding_id="a", maintenance_confirmed=True, **opts)
    return dict(opts, series=result["series"]), first["memory_id"]


def recover(opts, root):
    return loss.restore_loss(**opts, maintenance_confirmed=True, destination=root / "new")


def lose(root):
    for name in ("a", "access.db"):
        (root / name).rename(root / (name + ".lost"))


@pytest.mark.asyncio
async def test_loss(env, protected):
    opts, old = protected
    service, registry, tokens, root = env
    token = tokens["a"]
    with loss.protected_write(**opts):
        doomed = await service.remember(token, payload("two", fact_claim="Beta release used a disposable blue marker."))
        saved = await service.remember(
            token, payload("keep", fact_claim="Current deployment uses the phoenix gateway.")
        )
    with loss.protected_write(**opts):
        for mid in (old, doomed["memory_id"]):
            assert service.forget(token, dict(memory_id=mid))["deleted_count"] == 1
    registry.revoke(token)
    lose(root)
    report = recover(opts, root)
    assert report["generation"] == 5 and report["restored_memories"] == 1 and report["tombstones"] == 2
    assert report["credentials"] == report["allowed_operations"] == 0
    new = ProjectAccessRegistry.open_existing(root / "new/access.db")
    with pytest.raises(ToolError):
        new.authenticate(token)
    ops = ["get", "remember", "recall"]
    new.set_policy("a", allowed_ops=ops, expires_at=time.time() + 300)
    fresh = new.issue_credential("a", allowed_ops=ops, expires_at=time.time() + 300)
    reader = ProjectMemoryService(new)
    assert (await reader.recall(fresh, dict(query="phoenix")))["hits"][0]["id"] == saved["memory_id"]
    for request in [payload("first"), payload("two", fact_claim="Beta release used a disposable blue marker.")]:
        with pytest.raises(ToolError) as exc:
            await reader.remember(fresh, request)
        assert exc.value.code == "MEMORY_DELETED"
    with pytest.raises(RecoveryError, match="ALREADY_RESTORED"):
        loss.restore_loss(**opts, destination=root / "other", maintenance_confirmed=True)


@pytest.mark.asyncio
async def test_unwrapped_and_task(env, protected):
    opts, old = protected
    service, _, tokens, root = env

    def raw():
        with closing(sqlite3.connect(root / "a/truth/strata.db")) as db, db:
            db.execute("DELETE FROM memories")

    with pytest.raises(sqlite3.Error):
        raw()
    with pytest.raises(sqlite3.Error):
        service.forget(tokens["a"], dict(memory_id=old))
    with loss.protected_write(**opts):
        with pytest.raises(sqlite3.Error):
            await asyncio.create_task(service.remember(tokens["a"], payload("cross")))
        with pytest.raises(BlockingIOError):
            with loss.protected_write(**opts):
                pytest.fail("second writer")
    assert service.get(tokens["a"], dict(memory_id=old))["status"] == "active"


@pytest.mark.parametrize("mode", ["stale", "bad", "log", "tip", "old_head", "wrong_series"])
def test_damage(env, protected, mode):
    opts, old = protected
    service, _, tokens, root = env
    archive = opts["archive"]
    head = opts["witness"] / "HEAD"
    original = head.read_bytes()
    with loss.protected_write(**opts):
        service.forget(tokens["a"], dict(memory_id=old))
    lose(root)
    latest = next(archive.glob("*-3.db"))
    if mode == "stale":
        latest.write_bytes(next(archive.glob("*-1.db")).read_bytes())
    if mode == "bad":
        latest.write_bytes(b"broken")
    if mode == "log":
        (opts["witness"] / "1.json").write_bytes(b"{}")
    if mode == "tip":
        for index in (3, 4):
            (opts["witness"] / f"{index}.json").unlink()
    if mode == "old_head":
        head.write_bytes(original)
    if mode == "wrong_series":
        opts["series"] = "0" * 32
    with pytest.raises(RecoveryError):
        recover(opts, root)
    assert not (root / "new").exists()


def interrupt(opts, root, token, old):
    registry = ProjectAccessRegistry.open_existing(root / "access.db")
    with loss.protected_write(**opts):
        ProjectMemoryService(registry).forget(token, dict(memory_id=old))
        os._exit(45)


def test_interrupt(env, protected):
    opts, old = protected
    _, _, tokens, root = env
    process = multiprocessing.get_context("spawn").Process(target=interrupt, args=(opts, root, tokens["a"], old))
    process.start()
    process.join(25)
    assert process.exitcode == 45
    with pytest.raises(RecoveryError, match="RECOVERY_PENDING"):
        recover(opts, root)
    with pytest.raises(RecoveryError, match="RECOVERY_PENDING"):
        with loss.protected_write(**opts):
            pytest.fail("pending")
    assert loss.repair(**opts, maintenance_confirmed=True)["generation"] == 3
    lose(root)
    assert recover(opts, root)["restored_memories"] == 0


def test_open_writer_is_not_published(env, protected):
    opts, old = protected
    srv, _, tokens, root = env
    _, store, _ = srv._context(tokens["a"], "get")
    transaction = store.transaction()
    try:
        with pytest.raises(sqlite3.OperationalError):
            with loss.protected_write(**opts):
                transaction.__enter__()
                store.archive(old)
        with pytest.raises(RecoveryError, match="RECOVERY_PENDING"):
            recover(opts, root)
    finally:
        transaction.__exit__(None, None, None)
    assert loss.repair(**opts, maintenance_confirmed=True)["generation"] == 3


def test_restore_interruption(env, protected, monkeypatch):
    opts, _ = protected
    root = env[3]
    lose(root)
    with monkeypatch.context() as patch:

        def interrupt(*_):
            raise InterruptedError

        patch.setattr(loss.shutil, "copyfileobj", interrupt)
        with pytest.raises(RecoveryError):
            recover(opts, root)
        assert not (root / "new").exists()
    assert recover(opts, root)["status"] == "restored_disabled"


def test_foreign_table(env):
    _, registry, _, root = env
    with closing(sqlite3.connect(root / "a/truth/strata.db")) as db, db:
        db.execute("CREATE TABLE credentials(token TEXT)")
    with pytest.raises(RecoveryError, match="UNEXPECTED_TABLE"):
        loss.enroll(
            registry_path=registry.path,
            binding_id="a",
            maintenance_confirmed=True,
            witness=root / "witness",
            archive=root / "archive",
        )
    assert not (root / "archive").exists()


def test_copied_witness(env, protected):
    import shutil

    opts, old = protected
    srv, _, tokens, root = env
    stale = dict(opts, witness=root / "stale")
    shutil.copytree(opts["witness"], stale["witness"])
    with loss.protected_write(**opts):
        srv.forget(tokens["a"], dict(memory_id=old))
    lose(root)
    with pytest.raises(RecoveryError, match="WITNESS_LOCATION_CHANGED"):
        recover(stale, root)
    assert recover(opts, root)["restored_memories"] == 0


# UX-PREFLIGHT-24: the sealed-image inspector is supplied by SAFE-IMAGE-24. These
# solo tests install a double with raising=False; the double never substitutes for
# the hash/parser checks, which are exercised only by the inspector's own tests.


def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _tip(witness):
    """The HEAD-pinned witness record, which carries digest/snapshot/identity."""
    seq = json.loads((witness / "HEAD").read_bytes())["seq"]
    return json.loads((witness / f"{seq}.json").read_bytes())


def _fake_inspect(monkeypatch, result=None, *, before=None):
    calls = []

    def inspect(*, path, expected_sha256, identity):
        calls.append(dict(path=path, expected_sha256=expected_sha256, identity=identity))
        if before is not None:
            before()
        if isinstance(result, BaseException):
            raise result
        return dict(result) if isinstance(result, dict) else result

    monkeypatch.setattr(loss.r, "inspect_sealed_image", inspect, raising=False)
    return calls


COUNTS = dict(memories=1, tombstones=0, deleted_requests=0)


def test_preflight_ready_is_read_only(env, protected, monkeypatch):
    opts, _ = protected
    root = env[3]
    head = _tip(opts["witness"])
    assert head["state"] == "ready"
    calls = _fake_inspect(monkeypatch, COUNTS)
    before = {name: _tree(opts[name]) for name in ("witness", "archive")}
    result = loss.preflight_loss(**opts)
    assert result == dict(status="verified_disabled", generation=1, can_activate=False, **COUNTS)
    assert calls == [
        dict(
            path=opts["archive"] / f"{head['series']}-1.db",
            expected_sha256=head["digest"],
            identity=head["identity"],
        )
    ]
    assert {name: _tree(opts[name]) for name in ("witness", "archive")} == before
    assert not (root / "new").exists()
    assert _tip(opts["witness"]) == head


def test_preflight_after_source_loss_does_not_consume(env, protected, monkeypatch):
    opts, old = protected
    srv, _, tokens, root = env
    with loss.protected_write(**opts):
        srv.forget(tokens["a"], dict(memory_id=old))
    lose(root)
    _fake_inspect(monkeypatch, dict(memories=0, tombstones=1, deleted_requests=1))
    # enroll leaves the tip at 2.json (generation 1); one protected write leaves it at 4.json.
    result = loss.preflight_loss(**opts)
    assert result == dict(
        status="verified_disabled", generation=3, can_activate=False, memories=0, tombstones=1, deleted_requests=1
    )
    assert recover(opts, root)["status"] == "restored_disabled"


def test_preflight_cli(env, protected, monkeypatch, capsys):
    opts, _ = protected
    root = env[3]
    _fake_inspect(monkeypatch, COUNTS)
    argv = [
        "source_loss",
        "preflight",
        "--witness",
        str(opts["witness"]),
        "--archive",
        str(opts["archive"]),
        "--series",
        opts["series"],
    ]
    monkeypatch.setattr(sys, "argv", argv)
    loss.main()
    assert json.loads(capsys.readouterr().out) == dict(
        status="verified_disabled", generation=1, can_activate=False, **COUNTS
    )
    monkeypatch.setattr(sys, "argv", [*argv, "--minimum-generation", "2"])
    with pytest.raises(SystemExit) as exc:
        loss.main()
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert json.loads(out) == dict(status="error", code="STALE_GENERATION")
    assert str(root) not in out and opts["series"] not in out
    for forbidden in ("--destination", "--maintenance-confirmed"):
        monkeypatch.setattr(sys, "argv", [*argv, forbidden, str(root / "new")])
        with pytest.raises(SystemExit) as exc:
            loss.main()
        assert exc.value.code == 2
    monkeypatch.setattr(sys, "argv", [*argv, "--minimum-generation", str(2**63)])
    with pytest.raises(SystemExit) as exc:
        loss.main()
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out) == dict(status="error", code="INVALID_RECOVERY_INPUT")


def test_preflight_stale_generation(env, protected, monkeypatch):
    opts, _ = protected
    calls = _fake_inspect(monkeypatch, COUNTS)
    for floor in (2, 2**63 - 1):
        with pytest.raises(RecoveryError, match="STALE_GENERATION"):
            loss.preflight_loss(**opts, minimum_generation=floor)
    assert calls == []
    assert loss.preflight_loss(**opts, minimum_generation=1)["generation"] == 1


@pytest.mark.parametrize("floor", [0, -1, True, False, 1.0, "1", None, 2**63])
def test_preflight_rejects_invalid_floor(env, protected, monkeypatch, floor):
    opts, _ = protected
    calls = _fake_inspect(monkeypatch, COUNTS)
    with pytest.raises(RecoveryError, match="INVALID_RECOVERY_INPUT"):
        loss.preflight_loss(**opts, minimum_generation=floor)
    assert calls == []


@pytest.mark.parametrize("series", ["A" * 32, "0" * 31, "0" * 33, "g" * 32, " " + "0" * 31, "", 1, None])
def test_preflight_rejects_malformed_series(env, protected, monkeypatch, series):
    opts, _ = protected
    calls = _fake_inspect(monkeypatch, COUNTS)
    with pytest.raises(RecoveryError, match="INVALID_RECOVERY_INPUT"):
        loss.preflight_loss(**dict(opts, series=series))
    assert calls == []


def test_preflight_rejects_wrong_series_and_paths(env, protected, monkeypatch):
    opts, _ = protected
    root = env[3]
    calls = _fake_inspect(monkeypatch, COUNTS)
    with pytest.raises(RecoveryError, match="WITNESS_INVALID"):
        loss.preflight_loss(**dict(opts, series="0" * 32))
    with pytest.raises(RecoveryError, match="PATHS_INTERSECT"):
        loss.preflight_loss(**dict(opts, archive=opts["witness"]))
    other = root / "other"
    other.mkdir(mode=0o700)
    with pytest.raises(RecoveryError, match="ARCHIVE_CHANGED"):
        loss.preflight_loss(**dict(opts, archive=other))
    nested = opts["witness"] / "nested"
    nested.mkdir(mode=0o700)
    with pytest.raises(RecoveryError, match="PATHS_INTERSECT"):
        loss.preflight_loss(**dict(opts, archive=nested))
    public = root / "public"
    public.mkdir(mode=0o755)
    public.chmod(0o755)
    with pytest.raises(RecoveryError, match="UNSAFE_DIRECTORY"):
        loss.preflight_loss(**dict(opts, archive=public))
    with pytest.raises(RecoveryError, match="INPUT_MISSING_OR_INVALID"):
        loss.preflight_loss(**dict(opts, witness=root / "absent"))
    assert calls == []


def test_preflight_pending(env, protected, monkeypatch):
    opts, old = protected
    srv, _, tokens, root = env
    _, store, _ = srv._context(tokens["a"], "get")
    transaction = store.transaction()
    try:
        with pytest.raises(sqlite3.OperationalError):
            with loss.protected_write(**opts):
                transaction.__enter__()
                store.archive(old)
        calls = _fake_inspect(monkeypatch, COUNTS)
        with pytest.raises(RecoveryError, match="RECOVERY_PENDING"):
            loss.preflight_loss(**opts)
        assert calls == []
    finally:
        transaction.__exit__(None, None, None)
    # repair republishes the interrupted pending record 3.json as ready 4.json.
    assert loss.repair(**opts, maintenance_confirmed=True)["generation"] == 3
    assert loss.preflight_loss(**opts)["generation"] == 3
    assert not (root / "new").exists()


def test_preflight_consumed(env, protected, monkeypatch):
    opts, _ = protected
    root = env[3]
    lose(root)
    assert recover(opts, root)["status"] == "restored_disabled"
    calls = _fake_inspect(monkeypatch, COUNTS)
    with pytest.raises(RecoveryError, match="ALREADY_RESTORED"):
        loss.preflight_loss(**opts)
    assert calls == []


@pytest.mark.parametrize("mode,code", [("advanced", "WITNESS_CHANGED"), ("corrupt", "WITNESS_INVALID")])
def test_preflight_rechecks_tip_after_inspection(env, protected, monkeypatch, mode, code):
    opts, _ = protected
    head = _tip(opts["witness"])

    def mutate():
        if mode == "advanced":
            # A concurrent writer publishes a valid new pending tip while the image is read.
            loss._publish(opts["witness"], head, "pending")
        else:
            (opts["witness"] / "HEAD").write_bytes(b"{}")

    calls = _fake_inspect(monkeypatch, COUNTS, before=mutate)
    archive = _tree(opts["archive"])
    with pytest.raises(RecoveryError, match=code):
        loss.preflight_loss(**opts)
    assert len(calls) == 1
    assert _tree(opts["archive"]) == archive


@pytest.mark.parametrize(
    "result",
    [
        dict(memories=1, tombstones=0),
        dict(memories=1, tombstones=0, deleted_requests=0, extra=1),
        {"memories": 1, "tombstones": 0, "deleted_requests": 0, "path": "/x"},
        dict(memories=True, tombstones=0, deleted_requests=0),
        dict(memories=1, tombstones=False, deleted_requests=0),
        dict(memories=1, tombstones=-1, deleted_requests=0),
        dict(memories=1, tombstones=0, deleted_requests="0"),
        dict(memories=1.0, tombstones=0, deleted_requests=0),
        dict(memories=None, tombstones=0, deleted_requests=0),
        None,
        [1, 0, 0],
        "verified",
    ],
)
def test_preflight_rejects_malformed_result(env, protected, monkeypatch, result):
    opts, _ = protected
    before = {name: _tree(opts[name]) for name in ("witness", "archive")}
    _fake_inspect(monkeypatch, result)
    with pytest.raises(RecoveryError, match="PREFLIGHT_INVALID"):
        loss.preflight_loss(**opts)
    assert {name: _tree(opts[name]) for name in ("witness", "archive")} == before


def test_preflight_requires_inspection_helper(env, protected, monkeypatch):
    opts, _ = protected
    before = {name: _tree(opts[name]) for name in ("witness", "archive")}
    monkeypatch.delattr(loss.r, "inspect_sealed_image", raising=False)
    with pytest.raises(RecoveryError, match="PREFLIGHT_UNAVAILABLE"):
        loss.preflight_loss(**opts)
    for broken in (None, "inspect_sealed_image", 1):
        monkeypatch.setattr(loss.r, "inspect_sealed_image", broken, raising=False)
        with pytest.raises(RecoveryError, match="PREFLIGHT_UNAVAILABLE"):
            loss.preflight_loss(**opts)
    assert {name: _tree(opts[name]) for name in ("witness", "archive")} == before


def test_preflight_propagates_inspection_failure(env, protected, monkeypatch):
    opts, _ = protected
    for code in ("BACKUP_HASH_MISMATCH", "IDENTITY_MISMATCH", "UNEXPECTED_TABLE", "DELETION_STATE_INVALID"):
        _fake_inspect(monkeypatch, RecoveryError(code))
        with pytest.raises(RecoveryError, match=code):
            loss.preflight_loss(**opts)
    _fake_inspect(monkeypatch, ValueError(str(opts["archive"]) + "/private-value"))
    with pytest.raises(RecoveryError) as exc:
        loss.preflight_loss(**opts)
    assert exc.value.code == "RECOVERY_FAILED" and "private-value" not in str(exc.value)


@pytest.mark.parametrize(
    "mode,code", [("log", "RECOVERY_FAILED"), ("tip", "WITNESS_INVALID"), ("head", "WITNESS_INVALID")]
)
def test_preflight_damaged_witness_never_inspects(env, protected, monkeypatch, mode, code):
    opts, _ = protected
    witness = opts["witness"]
    if mode == "log":
        (witness / "1.json").write_bytes(b"{}")
    elif mode == "tip":
        # A truncated suffix must not select an earlier ready image.
        (witness / f"{_tip(witness)['seq']}.json").unlink()
    else:
        (witness / "HEAD").write_bytes(b"{}")
    calls = _fake_inspect(monkeypatch, COUNTS)
    before = {name: _tree(opts[name]) for name in ("witness", "archive")}
    with pytest.raises(RecoveryError, match=code):
        loss.preflight_loss(**opts)
    assert calls == []
    assert {name: _tree(opts[name]) for name in ("witness", "archive")} == before


def test_preflight_rejects_destination_and_maintenance(env, protected, monkeypatch):
    opts, _ = protected
    root = env[3]
    _fake_inspect(monkeypatch, COUNTS)
    with pytest.raises(RecoveryError, match="RECOVERY_FAILED"):
        loss.preflight_loss(**opts, destination=root / "new", maintenance_confirmed=True)
    assert not (root / "new").exists()


# JOIN-24: end-to-end preflight against the genuine sealed-image inspector from
# SAFE-IMAGE-24. No verifier double and no symbol probes: if the helper is absent
# (old build) the first decisive assertion fails with status "unavailable".


def test_join24_preflight(env, protected):
    import hashlib

    opts, old = protected
    srv, _, tokens, root = env
    witness, archive = opts["witness"], opts["archive"]

    def trees():
        return {name: _tree(opts[name]) for name in ("witness", "archive")}

    def digests(tree):
        return {
            name: {p: hashlib.sha256(data).hexdigest() for p, data in files.items()} for name, files in tree.items()
        }

    # One real protected deletion of the fixture record publishes generation 3 (4.json).
    with loss.protected_write(**opts):
        assert srv.forget(tokens["a"], dict(memory_id=old))["deleted_count"] == 1
    lose(root)
    assert not (root / "a").exists() and not (root / "access.db").exists()

    before = trees()
    before_digests = digests(before)
    tip = _tip(witness)
    assert tip["state"] == "ready" and tip["snapshot"] == f"{opts['series']}-3.db"

    try:
        report = loss.preflight_loss(**opts, minimum_generation=3)
    except RecoveryError as exc:
        # Only an old build lacking the inspector may report unavailable; nothing else is tolerated.
        if exc.code != "PREFLIGHT_UNAVAILABLE":
            raise
        report = dict(status="unavailable")
    assert report["status"] == "verified_disabled"
    assert type(report) is dict
    assert set(report) == {"status", "generation", "memories", "tombstones", "deleted_requests", "can_activate"}
    assert report["can_activate"] is False
    assert report["generation"] == 3
    assert report["memories"] == 0
    assert report["tombstones"] == 1
    assert report["deleted_requests"] == 1
    text = json.dumps(report)
    assert tokens["a"] not in text and "amber" not in text
    # Read-only: file sets and byte hashes of the witness and archive are unchanged, tip included.
    after = trees()
    assert after == before and digests(after) == before_digests
    assert _tip(witness) == tip

    # A floor above the pinned generation is stale; nothing is touched.
    with pytest.raises(RecoveryError, match="STALE_GENERATION"):
        loss.preflight_loss(**opts, minimum_generation=4)
    assert trees() == before

    # A stale image (older sealed bytes under the pinned name) must fail the genuine hash
    # check before any parser runs. Tamper only inside this isolated temp archive, then
    # restore the original sealed bytes.
    latest = archive / tip["snapshot"]
    sealed = latest.read_bytes()
    stale = (archive / f"{opts['series']}-1.db").read_bytes()
    assert hashlib.sha256(sealed).hexdigest() == tip["digest"] and stale != sealed
    latest.write_bytes(stale)
    try:
        with pytest.raises(RecoveryError, match="BACKUP_HASH_MISMATCH"):
            loss.preflight_loss(**opts, minimum_generation=3)
        assert _tree(witness) == before["witness"]
        assert set(_tree(archive)) == set(before["archive"])
    finally:
        latest.write_bytes(sealed)
    assert trees() == before and digests(trees()) == before_digests
    assert loss.preflight_loss(**opts, minimum_generation=3) == report

    # The witness is one-use: restore once to a new disabled destination.
    restored = recover(opts, root)
    assert restored["status"] == "restored_disabled" and restored["generation"] == 3
    assert restored["restored_memories"] == 0 and restored["tombstones"] == 1
    assert restored["credentials"] == 0 and restored["allowed_operations"] == 0
    new = ProjectAccessRegistry.open_existing(root / "new/access.db")
    with new._conn() as db:
        assert not db.execute("SELECT 1 FROM credentials").fetchone()
        assert [json.loads(x[0]) for x in db.execute("SELECT allowed_ops FROM bindings")] == [[]]
    with pytest.raises(ToolError):
        new.authenticate(tokens["a"])
    assert _tree(archive) == before["archive"] and _tip(witness)["state"] == "consumed"

    with pytest.raises(RecoveryError, match="ALREADY_RESTORED"):
        loss.preflight_loss(**opts, minimum_generation=3)
