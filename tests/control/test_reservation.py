"""Control-only reservations: no business writer or apply capability."""

import json
import sqlite3
from pathlib import Path

import pytest
from test_s2_stage import migrated

from strata_memory.control import reservation as r
from strata_memory.governance.project_access import ProjectAccessRegistry


def setup(tmp_path):
    stages, store, bootstrap, authority = migrated(tmp_path)
    service = r.ReservationService.open_experiment(bootstrap_path=str(bootstrap))
    assert service.migrate_reservations().status == "migrated"
    with store.locked(readonly=True) as conn:
        a, b = service._identity(conn, "b")
        base = r._current(a, b)
    return service, store, bootstrap, base


@pytest.mark.parametrize(
    "kind,delta", [("reserve_canonical", (1, 0, 0)), ("reserve_delete", (1, 1, 1)), ("reserve_graph", (1, 0, 1))]
)
def test_prepare_replay_abort_and_other_pending(tmp_path, kind, delta):
    service, store, bootstrap, base = setup(tmp_path)
    kwargs = dict(binding_id="b", kind=kind, payload_digest="a" * 64, expected=base, request_key="one")
    result = service.prepare(**kwargs)
    assert isinstance(result, r.Reserved), result
    assert (
        result.reserved.canonical_epoch - base.canonical_epoch,
        result.reserved.deletion_epoch - base.deletion_epoch,
        result.reserved.graph_epoch - base.graph_epoch,
    ) == delta
    assert service.prepare(**kwargs) == result
    assert service.prepare(**{**kwargs, "payload_digest": "b" * 64}).reason == "KEY_CONFLICT"
    assert service.inspect(binding_id="b", operation_id=result.operation_id).status == "reserved"
    aborted = service.abort_unapplied(
        binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
    )
    assert aborted.status == "aborted"
    second = service.prepare(**{**kwargs, "expected": result.reserved, "request_key": "two"})
    assert second.status == "reserved"
    assert service.prepare(**kwargs) == aborted
    assert (
        service.abort_unapplied(binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved)
        == aborted
    )
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT pending_operation_id FROM control_bindings").fetchone()[0] == second.operation_id


def test_mutated_base_rejected(tmp_path):
    service, store, bootstrap, base = setup(tmp_path)
    object.__setattr__(base, "canonical_epoch", True)
    assert (
        service.prepare(
            binding_id="b", kind="reserve_graph", payload_digest="a" * 64, expected=base, request_key="k"
        ).reason
        == "INVALID_INPUT"
    )


def prepare(service, base, key="one", kind="reserve_graph", payload="a" * 64, binding="b"):
    return service.prepare(binding_id=binding, kind=kind, payload_digest=payload, expected=base, request_key=key)


def test_migration_explicit_partial_and_unknown_schema(tmp_path):
    from test_s2_stage import setup_experiment

    stages, store, bootstrap, _ = setup_experiment(tmp_path)
    service = r.ReservationService.open_experiment(bootstrap_path=str(bootstrap))
    before = store.db_path.read_bytes()
    assert service.migrate_reservations().reason == "CAPABILITY_UNAVAILABLE"
    assert before == store.db_path.read_bytes()
    assert stages.migrate_stage().status == "migrated"
    with store.locked() as conn:
        conn.execute(r.RESERVATION_DDL[0])
    before = store.db_path.read_bytes()
    assert service.migrate_reservations().reason == "CAPABILITY_UNAVAILABLE"
    assert before == store.db_path.read_bytes()


def test_inspect_is_readonly_and_full_cas(tmp_path):
    from dataclasses import replace

    service, store, bootstrap, base = setup(tmp_path)
    assert service.migrate_reservations().status == "already_present"
    for name in (
        "activation_generation",
        "policy_revision",
        "canonical_epoch",
        "deletion_epoch",
        "graph_epoch",
        "trust_revision",
    ):
        assert prepare(service, replace(base, **{name: getattr(base, name) + 1})).reason == "STATE_CHANGED"
    result = prepare(service, base)
    before = store.db_path.read_bytes()
    assert service.inspect(binding_id="b", operation_id=result.operation_id).status == "reserved"
    assert before == store.db_path.read_bytes()
    assert prepare(service, result.reserved, "other").reason == "OPERATION_PENDING"
    assert (
        service.abort_unapplied(binding_id="b", operation_id=result.operation_id, expected_reserved=base).reason
        == "STATE_CHANGED"
    )


def test_revision_overflow_atomic(tmp_path):
    service, store, bootstrap, base = setup(tmp_path)
    with store.locked() as conn:
        conn.execute("UPDATE control_bindings SET canonical_epoch=?", (2**63 - 1,))
        a, b = service._identity(conn, "b")
        base = r._current(a, b)
    before = store.db_path.read_bytes()
    assert prepare(service, base).reason == "STATE_CHANGED"
    assert before == store.db_path.read_bytes()


@pytest.mark.parametrize(
    "tamper",
    [
        "status='mystery'",
        "execution_capability='apply'",
        "base_json=x'7b7d'",
        "reserved_json=x'7b7d'",
        "canonical_instance_id='11111111-1111-1111-1111-111111111111'",
        "request_digest='" + "f" * 64 + "'",
    ],
)
def test_corrupt_record_never_clears_pending(tmp_path, tamper):
    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base)
    with store.locked() as conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute("UPDATE control_reservations SET " + tamper)
    before = store.db_path.read_bytes()
    assert service.inspect(binding_id="b", operation_id=result.operation_id).status == "unavailable"
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        ).status
        == "unavailable"
    )
    assert before == store.db_path.read_bytes()


def test_b1_compatibility_and_pending_rejection(tmp_path):
    from test_s2_config import publish, setup_config

    config, stages, store, bootstrap, a, created, _, _ = setup_config(tmp_path)
    assert config.migrate_config().status == "migrated"
    assert publish(config, a, created).status == "configured"
    service = r.ReservationService.open_experiment(bootstrap_path=str(bootstrap))
    assert service.migrate_reservations().status == "migrated"
    with store.locked(readonly=True) as conn:
        authority, binding = service._identity(conn, "b")
        base = r._current(authority, binding)
    assert stages.migrate_stage().status == "already_present"
    assert config.migrate_config().status == "already_present"
    result = prepare(service, base)
    assert config.read_current_config(binding_id="b").reason == "STATE_CHANGED"
    assert publish(config, a, created, trust=2, revision=1, key="another").reason == "STATE_CHANGED"
    assert stages.read_staged(stage_id=created.stage_id).reason == "STATE_CHANGED"
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        ).status
        == "aborted"
    )
    assert config.read_current_config(binding_id="b").status == "configured_snapshot"


@pytest.mark.parametrize(
    "point", ["prepare_before_commit", "prepare_after_commit", "abort_before_commit", "abort_after_commit"]
)
def test_real_kill_atomic_prepare_abort(tmp_path, point):
    import json
    import subprocess
    from dataclasses import asdict

    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base) if point.startswith("abort") else None
    program = """import json,os,signal,sys
from strata_memory.control.reservation import ReservationService,ReservationBase
s=ReservationService.open_experiment(bootstrap_path=sys.argv[1])
s._checkpoint=lambda p:os.kill(os.getpid(),signal.SIGKILL) if p==sys.argv[2] else None
base=ReservationBase(**json.loads(sys.argv[3]))
if sys.argv[2].startswith('prepare'):
 s.prepare(binding_id='b',kind='reserve_graph',payload_digest='a'*64,expected=base,request_key='one')
else:s.abort_unapplied(binding_id='b',operation_id=sys.argv[4],expected_reserved=base)
"""
    child = subprocess.run(
        [
            "/tmp/strata-explore-venv/bin/python",
            "-c",
            program,
            str(bootstrap),
            point,
            json.dumps(asdict(result.reserved if result else base)),
            result.operation_id if result else "",
        ],
        capture_output=True,
        timeout=20,
    )
    assert child.returncode == -9, child.stderr
    reopened = r.ReservationService.open_experiment(bootstrap_path=str(bootstrap))
    with store.locked(readonly=True) as conn:
        row = conn.execute("SELECT * FROM control_bindings").fetchone()
        count = conn.execute("SELECT count(*) FROM control_reservations").fetchone()[0]
        audits = conn.execute("SELECT count(*) FROM control_reservation_audit").fetchone()[0]
    if point == "prepare_before_commit":
        assert (
            count == audits == 0
            and row["pending_operation_id"] is None
            and row["canonical_epoch"] == base.canonical_epoch
        )
    else:
        assert count == 1 and row["canonical_epoch"] == base.canonical_epoch + 1
        opid = result.operation_id if result else row["pending_operation_id"]
        status = reopened.inspect(binding_id="b", operation_id=opid)
        assert status.status == ("aborted" if point == "abort_after_commit" else "reserved")
        assert audits == (2 if point == "abort_after_commit" else 1)
        if status.status == "reserved":
            assert (
                reopened.abort_unapplied(binding_id="b", operation_id=opid, expected_reserved=status.reserved).status
                == "aborted"
            )


def test_late_admin_or_budget_change_rolls_back(tmp_path):
    service, store, bootstrap, base = setup(tmp_path)
    original = bootstrap.read_bytes()

    def change(point):
        if point == "prepare_before_commit":
            bootstrap.write_bytes(original + b" ")

    service._checkpoint = change
    before = store.db_path.read_bytes()
    assert prepare(service, base).reason == "ADMIN_UNAVAILABLE"
    assert before == store.db_path.read_bytes()


def test_inherited_fork_cannot_inspect(tmp_path):
    import os

    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base)
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read)
        answer = service.inspect(binding_id="b", operation_id=result.operation_id)
        os.write(write, answer.reason.encode())
        os._exit(0)
    os.close(write)
    message = os.read(read, 4096)
    os.close(read)
    _, status = os.waitpid(pid, 0)
    assert status == 0 and message == b"ADMIN_UNAVAILABLE"


@pytest.mark.parametrize("method", ["prepare", "inspect", "abort"])
def test_required_none_is_invalid(tmp_path, method):
    service, store, bootstrap, base = setup(tmp_path)
    if method == "prepare":
        result = service.prepare(binding_id="b", kind=None, payload_digest="a" * 64, expected=base, request_key="one")
    elif method == "inspect":
        result = service.inspect(binding_id="b", operation_id=None)
    else:
        result = service.abort_unapplied(binding_id="b", operation_id=None, expected_reserved=base)
    assert result.reason == "INVALID_INPUT"


def test_control_context_pending_and_postabort_control_only(tmp_path):
    from strata_memory.control import contracts as c
    from strata_memory.control.service import ControlService

    service, store, bootstrap, base = setup(tmp_path)
    control = ControlService.for_experiment(deployment=service._administrator._deployment)

    def begin():
        return control.begin_context(
            credential_token="fixture-token",
            operation="get",
            requested_scope=c.ScopeKey("", "u", "b", "p", "m", None),
            use=c.UseRequest(
                "control_only", "control.inspect/1", "", None, c.NotApplicable(), c.NotApplicable(), 30000
            ),
        )

    opened = begin()
    assert hasattr(opened, "context")
    result = prepare(service, base)
    assert not hasattr(begin(), "context")
    assert (
        control.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status
        == "unavailable"
    )
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        ).status
        == "aborted"
    )
    fresh = begin()
    assert fresh.snapshot.versions.canonical_epoch == base.canonical_epoch + 1
    assert fresh.snapshot.versions.trust_state == "unconfigured"
    assert control.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status == "stale"


def test_new_activation_cannot_abort_older_pending(tmp_path):
    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base)
    store.activate()
    before = store.db_path.read_bytes()
    assert service.inspect(binding_id="b", operation_id=result.operation_id).reason == "STATE_CHANGED"
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        ).reason
        == "STATE_CHANGED"
    )
    assert store.db_path.read_bytes() == before
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT pending_operation_id FROM control_bindings").fetchone()[0] == result.operation_id


def test_final_budget_expiry_rolls_back(tmp_path, monkeypatch):
    service, store, bootstrap, base = setup(tmp_path)
    original = r.stage._Budget.check

    def exhausted(self, force=False):
        if force:
            raise r.stage._Failure("LIMIT_EXCEEDED")
        return original(self, force)

    service._checkpoint = lambda p: (
        monkeypatch.setattr(r.stage._Budget, "check", exhausted) if p == "prepare_before_commit" else None
    )
    before = store.db_path.read_bytes()
    assert prepare(service, base).reason == "LIMIT_EXCEEDED"
    assert before == store.db_path.read_bytes()


def concurrent(bootstrap, bases, payloads, barrier, bindings=("b", "b")):
    import json
    import subprocess
    from dataclasses import asdict

    program = """import json,sys,time
from pathlib import Path
from dataclasses import asdict
from strata_memory.control.reservation import ReservationService,ReservationBase
s=ReservationService.open_experiment(bootstrap_path=sys.argv[1])
while not Path(sys.argv[2]).exists():time.sleep(.002)
r=s.prepare(binding_id=sys.argv[5],kind='reserve_graph',payload_digest=sys.argv[4],expected=ReservationBase(**json.loads(sys.argv[3])),request_key='concurrent')
print(json.dumps(asdict(r)))
"""
    children = []
    try:
        for base, payload, binding in zip(bases, payloads, bindings, strict=True):
            children.append(
                subprocess.Popen(
                    [
                        "/tmp/strata-explore-venv/bin/python",
                        "-c",
                        program,
                        str(bootstrap),
                        str(barrier),
                        json.dumps(asdict(base)),
                        payload,
                        binding,
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        barrier.touch()
        results = []
        for child in children:
            out, err = child.communicate(timeout=20)
            assert child.returncode == 0, err
            results.append(json.loads(out))
        return results
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


@pytest.mark.parametrize("conflict", [False, True])
def test_true_process_same_key_single_reservation(tmp_path, conflict):
    service, store, bootstrap, base = setup(tmp_path)
    answers = concurrent(bootstrap, [base, base], ["a" * 64, ("b" if conflict else "a") * 64], tmp_path / "start")
    if conflict:
        assert (
            sorted(a["status"] for a in answers) == ["reserved", "unavailable"]
            and next(a for a in answers if a["status"] == "unavailable")["reason"] == "KEY_CONFLICT"
        )
    else:
        assert answers[0] == answers[1] and answers[0]["status"] == "reserved"
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM control_reservations").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM control_reservation_audit").fetchone()[0] == 1
        assert conn.execute("SELECT canonical_epoch FROM control_bindings").fetchone()[0] == base.canonical_epoch + 1


def test_actual_thousand_operation_quota_race(tmp_path):
    from dataclasses import asdict
    from uuid import uuid4

    from test_s2_config import two_bindings

    config, stages, store, bootstrap, a, entries = two_bindings(tmp_path)
    service = r.ReservationService.open_experiment(bootstrap_path=str(bootstrap))
    assert service.migrate_reservations().status == "migrated"
    # Valid historical, terminal rows, including their audits, count against quota.
    with store.locked() as conn:
        authority, binding = service._identity(conn, "b1")
        base = r._current(authority, binding)
        for index in range(999):
            reserved = r._next(base, "reserve_canonical")
            op = str(uuid4())
            now = store._now()
            key = r.stage._sha(str(index).encode())
            conn.execute(
                "INSERT INTO control_reservations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    op,
                    base.authority_id,
                    base.activation_id,
                    base.activation_generation,
                    "b1",
                    base.canonical_instance_id,
                    service._administrator._admin,
                    service._administrator._bootstrap_sha,
                    "reserve_canonical",
                    key,
                    r._request("b1", "reserve_canonical", "a" * 64, base),
                    "a" * 64,
                    r.stage._canonical(asdict(base)),
                    r.stage._canonical(asdict(reserved)),
                    "aborted",
                    r.CAPABILITY,
                    now,
                    now,
                ),
            )
            for event in ("reserved", "aborted"):
                conn.execute(
                    "INSERT INTO control_reservation_audit VALUES(?,?,?,?,?)",
                    (str(uuid4()), op, event, service._administrator._admin, now),
                )
            base = reserved
        conn.execute("UPDATE control_bindings SET canonical_epoch=? WHERE binding_id=?", (base.canonical_epoch, "b1"))
        authority, binding = service._identity(conn, "b2")
        base2 = r._current(authority, binding)
    answers = concurrent(bootstrap, [base, base2], ["a" * 64] * 2, tmp_path / "start", bindings=("b1", "b2"))
    assert sorted(a["status"] for a in answers) == ["reserved", "unavailable"]
    assert next(a for a in answers if a["status"] == "unavailable")["reason"] == "LIMIT_EXCEEDED"
    winner = next(a for a in answers if a["status"] == "reserved")
    replay = prepare(service, r.ReservationBase(**winner["base"]), "concurrent", binding=winner["binding_id"])
    assert replay.operation_id == winner["operation_id"]
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM control_reservations").fetchone()[0] == 1000
        assert (
            conn.execute("SELECT count(*) FROM control_bindings WHERE pending_operation_id IS NOT NULL").fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("point", ["inspect_before_return", "abort_before_commit"])
def test_late_admin_check_protects_read_and_abort(tmp_path, point):
    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base)
    service._checkpoint = lambda p: bootstrap.chmod(0o644) if p == point else None
    before = store.db_path.read_bytes()
    output = (
        service.inspect(binding_id="b", operation_id=result.operation_id)
        if point.startswith("inspect")
        else service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        )
    )
    assert output.reason == "ADMIN_UNAVAILABLE"
    assert before == store.db_path.read_bytes()


def test_uid_and_fixture_replacement_rejected(tmp_path, monkeypatch):
    import os

    service, store, bootstrap, base = setup(tmp_path)
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    assert prepare(service, base).reason == "ADMIN_UNAVAILABLE"
    monkeypatch.undo()
    target = service._administrator._fixtures["b"].test_database_path
    from pathlib import Path

    path = Path(target)
    path.unlink()
    path.symlink_to(bootstrap)
    assert prepare(service, base).reason == "ADMIN_UNAVAILABLE"


def test_restored_older_database_cannot_unlock(tmp_path):
    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base)
    original = store.db_path.read_bytes()
    store.activate()
    # Owned restored DB behind external activation highwater is not a new grant.
    store.db_path.write_bytes(original)
    assert service.inspect(binding_id="b", operation_id=result.operation_id).reason == "STATE_CHANGED"
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        ).reason
        == "STATE_CHANGED"
    )
    assert store.db_path.read_bytes() == original


@pytest.mark.parametrize("damage", ["boolean", "unknown_key", "not_canonical", "too_large", "bad_mapping"])
def test_persisted_json_exact_validation(tmp_path, damage):
    from dataclasses import asdict

    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base)
    value = asdict(result.reserved)
    if damage == "boolean":
        value["canonical_epoch"] = True
    if damage == "unknown_key":
        value["x"] = 1
    if damage == "bad_mapping":
        value["canonical_epoch"] += 1
    blob = r.stage._canonical(value)
    if damage == "not_canonical":
        blob = b" " + blob
    if damage == "too_large":
        blob = b" " * 8193
    with store.locked() as conn:
        conn.execute("PRAGMA ignore_check_constraints=ON")
        conn.execute("UPDATE control_reservations SET reserved_json=?", (blob,))
    before = store.db_path.read_bytes()
    assert service.inspect(binding_id="b", operation_id=result.operation_id).reason == "CONTROL_STORAGE_UNAVAILABLE"
    assert before == store.db_path.read_bytes()


def test_migration_failure_is_atomic(tmp_path):
    stages, store, bootstrap, _ = migrated(tmp_path)
    service = r.ReservationService.open_experiment(bootstrap_path=str(bootstrap))
    before = store.db_path.read_bytes()

    def fail(point):
        if point == "migration_before_commit":
            raise OSError("owned injected fault")

    service._checkpoint = fail
    assert service.migrate_reservations().status == "unavailable"
    assert store.db_path.read_bytes() == before
    service._checkpoint = lambda point: None
    assert service.migrate_reservations().status == "migrated"
    with store.locked() as conn:
        conn.execute("CREATE TABLE unknown_extension(x)")
    assert service.migrate_reservations().reason == "CAPABILITY_UNAVAILABLE"


def test_terminal_replay_preserves_new_policy(tmp_path):
    import time

    service, store, bootstrap, base = setup(tmp_path)
    result = prepare(service, base)
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        ).status
        == "aborted"
    )
    store.set_policy("b", allowed_ops=[], expires_at=time.time() + 3600)
    before = store.db_path.read_bytes()
    assert prepare(service, base).status == "aborted"
    assert service.inspect(binding_id="b", operation_id=result.operation_id).status == "aborted"
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=result.operation_id, expected_reserved=result.reserved
        ).status
        == "aborted"
    )
    assert store.db_path.read_bytes() == before


@pytest.mark.parametrize("marker", ["control_reservations", "control_reservation_audit"])
def test_reservation_markers_block_legacy(tmp_path, marker):
    path = tmp_path / "registry.db"
    old = ProjectAccessRegistry(path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE " + marker + "(id TEXT)")
    with pytest.raises(ValueError, match="Controlled registry"):
        ProjectAccessRegistry.open_existing(path)
    with pytest.raises(ValueError, match="Controlled registry"):
        with old._conn():
            pytest.fail("reservation tables downgraded into legacy")


def test_reservation_never_connects_canonical_database(tmp_path, monkeypatch):
    service, store, bootstrap, base = setup(tmp_path)
    canonical = json.loads(bootstrap.read_bytes())["control"]["fixtures"][0]["test_database_path"]
    original = sqlite3.connect
    opened = []

    def checked_connect(database, *args, **kwargs):
        text = str(database)
        assert text != canonical and text != Path(canonical).as_uri()
        assert Path(canonical).name not in text or str(store.db_path) in text
        opened.append(text)
        return original(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", checked_connect)
    created = service.prepare(
        binding_id="b", kind="reserve_delete", payload_digest="a" * 64, expected=base, request_key="probe"
    )
    assert created.status == "reserved" and created.business_applied is False
    assert service.inspect(binding_id="b", operation_id=created.operation_id).status == "reserved"
    assert (
        service.abort_unapplied(
            binding_id="b", operation_id=created.operation_id, expected_reserved=created.reserved
        ).status
        == "aborted"
    )
    assert opened


def test_wrong_expected_object_rejected_without_callbacks(tmp_path):
    service, store, bootstrap, base = setup(tmp_path)
    observed = []

    class Trap:
        def __getattribute__(self, name):
            observed.append(name)
            raise AssertionError("foreign object inspected")

    result = service.prepare(
        binding_id="b", kind="reserve_canonical", payload_digest="a" * 64, expected=Trap(), request_key="probe"
    )
    assert result.reason == "INVALID_INPUT" and observed == []
    created = service.prepare(
        binding_id="b", kind="reserve_canonical", payload_digest="a" * 64, expected=base, request_key="probe"
    )
    result = service.abort_unapplied(binding_id="b", operation_id=created.operation_id, expected_reserved=Trap())
    assert result.reason == "INVALID_INPUT" and observed == []
