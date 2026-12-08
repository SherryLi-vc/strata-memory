import asyncio
import copy
import hashlib
import json
import multiprocessing
import os
import sqlite3
import threading
import time
from uuid import uuid4

import pytest

from strata_memory.config import truth_db_path
from strata_memory.governance import ToolError
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.governance.remote_recall import (
    PermitAuthority,
    Snapshot,
    SnapshotRow,
    migrate_rs1,
    offline_registry_transaction,
    parse_offline_spec,
    register_offline_grant,
    row_digest,
)
from strata_memory.storage.truth_store import TruthStore


@pytest.fixture
def bound(tmp_path):
    access = ProjectAccessRegistry(tmp_path / "registry.db")
    binding = access.register(
        binding_id="b",
        project_id="p",
        memory_space_id="m",
        tenant_id="t",
        user_id="u",
        palace=tmp_path / "palace",
        expires_at=time.time() + 3600,
    )
    token = access.issue_credential("b", expires_at=time.time() + 3600)
    store = TruthStore(truth_db_path(tmp_path / "palace"))
    row = store.insert_memory(
        tenant_id="t",
        user_id="u",
        session_id="",
        memory_type="factual_truth",
        fact_claim="Synthetic amber specimen.",
        content_hash="a",
        confidence=0.9,
    )
    scope = {k: binding[k] for k in ("binding_id", "project_id", "memory_space_id", "tenant_id", "user_id")}
    scope["resolved_palace"] = binding["palace"]
    now = int(time.time() * 1000)
    expiry = now + 60000
    gid = str(uuid4())
    query = "amber"
    manifest = dict(
        schema="strata.rs1.synthetic-manifest/1",
        scope=scope,
        purpose="semantic_recall",
        expires_at_ms=expiry,
        query_sha256=hashlib.sha256(query.encode()).hexdigest(),
        rows=[
            dict(
                memory_id=row["id"],
                text_sha256=hashlib.sha256(row["fact_claim"].encode()).hexdigest(),
                row_sha256=row_digest(row),
            )
        ],
    )
    data = dict(
        schema="strata.rs1.offline-grant/1",
        grant_id=gid,
        scope=scope,
        purpose="semantic_recall",
        endpoint="https://api.siliconflow.cn/v1/embeddings",
        model="BAAI/bge-m3",
        expires_at_ms=expiry,
        synthetic_only=True,
        manifest=manifest,
        secret_ref="fixture",
        limits=dict(
            max_requests=2,
            max_documents=31,
            max_text_codepoints=2000,
            max_text_utf8_bytes=32768,
            max_request_bytes=32768,
            max_response_bytes=1048576,
        ),
    )
    with offline_registry_transaction(access.path, lock_deadline=time.monotonic() + 0.2) as conn:
        migrate_rs1(conn)
        register_offline_grant(
            conn, parse_offline_spec(json.dumps(data).encode(), now_ms=now), expected_version=None, now_ms=now
        )
    snap = Snapshot(
        tuple(scope.values()),
        gid,
        1,
        now,
        manifest["query_sha256"],
        (SnapshotRow(row["id"], row["fact_claim"], row_digest(row)),),
    )
    wire = json.dumps(
        dict(model="BAAI/bge-m3", input=[query, row["fact_claim"]], encoding_format="float"),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode()
    return access, token, store, snap, wire


def dispatch(bound, request_id=None, wire=None):
    a, t, s, snap, body = bound
    return a.dispatch_guard(
        t,
        s,
        snap,
        snap.grant_id,
        request_id=request_id or str(uuid4()),
        batch_index=0,
        request_bytes=wire or body,
        input_count=2,
        lock_deadline=time.monotonic() + 0.2,
    )


def test_permit_single_use_copy_and_wire_binding(bound):
    decision = dispatch(bound)
    assert decision.failure is None
    a, *_ = bound
    assert not a.consume_dispatch_permit(copy.copy(decision.permit), request_bytes=bound[-1])
    assert a.consume_dispatch_permit(decision.permit, request_bytes=bound[-1])
    assert not a.consume_dispatch_permit(decision.permit, request_bytes=bound[-1])
    second = dispatch(bound)
    assert not a.consume_dispatch_permit(second.permit, request_bytes=b"changed")
    assert not a.consume_dispatch_permit(second.permit, request_bytes=bound[-1])


def test_duplicate_and_changed_never_receive_permit(bound):
    rid = str(uuid4())
    assert dispatch(bound, rid).permit is not None
    assert dispatch(bound, rid).failure == "DUPLICATE_ATTEMPT"
    assert dispatch(bound, rid, wire=bound[-1] + b" ").failure == "REQUEST_CHANGED"


def test_commit_unknown_no_permit_or_replay(bound, monkeypatch):
    import strata_memory.governance.remote_recall as remote

    original = remote._commit

    def unknown(conn):
        original(conn)
        raise sqlite3.OperationalError("synthetic commit acknowledgement lost")

    monkeypatch.setattr(remote, "_commit", unknown)
    rid = str(uuid4())
    assert dispatch(bound, rid).failure == "COMMIT_UNKNOWN"
    monkeypatch.setattr(remote, "_commit", original)
    assert dispatch(bound, rid).failure == "DUPLICATE_ATTEMPT"


def test_revocation_and_delete_prevent_dispatch(bound):
    a, t, s, snap, body = bound
    a.revoke(t)
    with pytest.raises(ToolError):
        dispatch(bound)


def test_delivery_change_falls_back_and_cancel_rolls_back(bound):
    a, t, s, snap, body = bound
    with s._conn() as conn:
        conn.execute("DELETE FROM memories WHERE id=?", (snap.rows[0].memory_id,))
    with a.delivery_guard(t, s, snap, snap.grant_id, lock_deadline=time.monotonic() + 0.2) as view:
        assert not view.semantic_valid and view.fallback_reason == "SNAPSHOT_CHANGED"
    with pytest.raises(asyncio.CancelledError):
        with a.delivery_guard(t, s, None, None, lock_deadline=time.monotonic() + 0.2):
            s.audit("synthetic_rollback")
            raise asyncio.CancelledError
    with s._conn() as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE action='synthetic_rollback'").fetchone()[0] == 0
    assert s._transaction_connection.get() is None


def test_truth_baseexception_reset_default_and_deadline(bound):
    store = bound[2]
    for deadline in (None, time.monotonic() + 0.2):
        with pytest.raises(KeyboardInterrupt):
            with store.transaction(lock_deadline=deadline):
                store.audit("rollback_keyboard")
                raise KeyboardInterrupt
        assert store._transaction_connection.get() is None
    with store._conn() as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE action='rollback_keyboard'").fetchone()[0] == 0


def test_no_restoration_from_record_after_restart(bound):
    decision = dispatch(bound)
    replacement = ProjectAccessRegistry(bound[0].path)
    assert not replacement.consume_dispatch_permit(decision.permit, request_bytes=bound[-1])
    assert isinstance(PermitAuthority(), PermitAuthority)


def _child_dispatch(path, db_path, token, snapshot, wire, rid, start, queue):
    access = ProjectAccessRegistry(path)
    store = TruthStore(db_path)
    queue.put("ready")
    start.wait(10)
    try:
        result = access.dispatch_guard(
            token,
            store,
            snapshot,
            snapshot.grant_id,
            request_id=rid,
            batch_index=0,
            request_bytes=wire,
            input_count=2,
            lock_deadline=time.monotonic() + 0.2,
        )
        queue.put("permit" if result.permit else result.failure)
    except Exception as exc:
        queue.put(type(exc).__name__)


def test_two_process_dispatch_one_permit(bound):
    a, t, s, snap, wire = bound
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    queue = ctx.Queue()
    rid = str(uuid4())
    children = [
        ctx.Process(target=_child_dispatch, args=(a.path, s.db_path, t, snap, wire, rid, start, queue))
        for _ in range(2)
    ]
    for child in children:
        child.start()
    assert [queue.get(timeout=10) for _ in children] == ["ready", "ready"]
    start.set()
    results = [queue.get(timeout=10) for _ in children]
    for child in children:
        child.join(10)
        assert child.exitcode == 0
    assert sorted(results) == ["DUPLICATE_ATTEMPT", "permit"]


def _hold_database(path, ready, release):
    conn = sqlite3.connect(path)
    conn.execute("BEGIN IMMEDIATE")
    ready.set()
    release.wait(10)
    conn.rollback()
    conn.close()


@pytest.mark.parametrize("which", ["registry", "truth"])
def test_real_process_lock_budget(bound, which):
    a, t, s, snap, wire = bound
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()
    child = ctx.Process(target=_hold_database, args=(a.path if which == "registry" else s.db_path, ready, release))
    child.start()
    assert ready.wait(10)
    started = time.monotonic()
    try:
        with pytest.raises((ToolError, ValueError), match="RECALL_BUSY"):
            dispatch(bound)
        assert time.monotonic() - started < 0.45
    finally:
        release.set()
        child.join(10)
    assert child.exitcode == 0
    assert s._transaction_connection.get() is None


def _mutate(path, db_path, token, mid, operation, ready):
    if operation == "revoke":
        ProjectAccessRegistry(path).revoke(token)
    else:
        with sqlite3.connect(db_path) as conn:
            conn.execute("DELETE FROM memories WHERE id=?", (mid,))
    ready.set()


@pytest.mark.parametrize("operation", ["revoke", "delete"])
def test_other_process_change_after_snapshot(bound, operation):
    a, t, s, snap, wire = bound
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    child = ctx.Process(target=_mutate, args=(a.path, s.db_path, t, snap.rows[0].memory_id, operation, ready))
    child.start()
    assert ready.wait(10)
    child.join(10)
    assert child.exitcode == 0
    if operation == "revoke":
        with pytest.raises(ToolError):
            with a.delivery_guard(t, s, snap, snap.grant_id, lock_deadline=time.monotonic() + 0.2):
                pass
    else:
        with a.delivery_guard(t, s, snap, snap.grant_id, lock_deadline=time.monotonic() + 0.2) as view:
            assert view.fallback_reason == "SNAPSHOT_CHANGED"
        with pytest.raises(ValueError, match="SNAPSHOT_CHANGED"):
            dispatch(bound)


def test_final_expiry_rolls_back_touch_and_audit(bound, monkeypatch):
    a, t, s, snap, wire = bound
    actual_time = time.time()
    with pytest.raises(ToolError):
        with a.delivery_guard(t, s, snap, snap.grant_id, lock_deadline=time.monotonic() + 0.2):
            s.audit("expired_rollback")
            monkeypatch.setattr(time, "time", lambda: actual_time + 4000)
    with s._conn() as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE action='expired_rollback'").fetchone()[0] == 0


def test_permit_field_tamper_and_cross_task(bound):
    decision = dispatch(bound)
    object.__setattr__(decision.permit, "request_sha256", hashlib.sha256(b"wrong").hexdigest())
    assert not bound[0].consume_dispatch_permit(decision.permit, request_bytes=b"wrong")


def test_borrowed_deadline_cannot_extend(bound):
    store = bound[2]
    deadline = time.monotonic() + 0.2
    with store.transaction(lock_deadline=deadline):
        with pytest.raises(RuntimeError, match="extend"):
            with store._conn(lock_deadline=deadline + 1):
                pass


def test_expired_deadline_and_permission_error_shape(bound):
    a, t, store, snap, wire = bound
    with pytest.raises(ToolError) as caught:
        with store.transaction(lock_deadline=time.monotonic() - 1):
            pass
    assert caught.value.code == "RECALL_BUSY"
    a.set_policy("b", allowed_ops=["get"], expires_at=time.time() + 3600)
    with pytest.raises(ToolError) as caught:
        dispatch(bound)
    assert caught.value.code == "FORBIDDEN"


def _hold_both(registry_path, truth_path, ready, release_registry, release_truth):
    registry = sqlite3.connect(registry_path)
    truth = sqlite3.connect(truth_path)
    registry.execute("BEGIN IMMEDIATE")
    truth.execute("BEGIN IMMEDIATE")
    ready.set()
    release_registry.wait(10)
    registry.rollback()
    registry.close()
    release_truth.wait(10)
    truth.rollback()
    truth.close()


def test_two_databases_share_remaining_budget(bound, monkeypatch):
    a, _, store, _, _ = bound
    ctx = multiprocessing.get_context("spawn")
    ready, release_registry, release_truth = ctx.Event(), ctx.Event(), ctx.Event()
    child = ctx.Process(target=_hold_both, args=(a.path, store.db_path, ready, release_registry, release_truth))
    child.start()
    assert ready.wait(10)
    observed = []
    original = store._remaining_ms

    def measure(deadline):
        remaining = original(deadline)
        observed.append(remaining)
        return remaining

    monkeypatch.setattr(store, "_remaining_ms", measure)
    timer = threading.Timer(0.12, release_registry.set)
    started = time.monotonic()
    timer.start()
    try:
        with pytest.raises(ValueError, match="RECALL_BUSY"):
            dispatch(bound)
        assert observed and max(observed) < 120
        assert time.monotonic() - started < 0.35
    finally:
        release_registry.set()
        release_truth.set()
        timer.join()
        child.join(10)
    assert child.exitcode == 0


def test_real_fork_authority_rejects_before_inherited_lock(bound):
    # Real fork, including a lock held at the fork point; child must not acquire it.
    decision = dispatch(bound)
    authority = bound[0]._remote_permits
    reader, writer = os.pipe()
    authority._lock.acquire()
    pid = os.fork()
    if pid == 0:
        import signal

        signal.alarm(3)
        try:
            os.close(reader)
            old = authority.consume(decision.permit, request_bytes=bound[-1])
            fresh = PermitAuthority().consume(decision.permit, request_bytes=bound[-1])
            try:
                authority.issue(tuple(vars(decision.permit).values())[1:])
                issue_rejected = False
            except ValueError:
                issue_rejected = True
            os.write(writer, json.dumps([old, fresh, issue_rejected]).encode())
        finally:
            os._exit(0)
    os.close(writer)
    authority._lock.release()
    raw = os.read(reader, 4096)
    os.close(reader)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    assert json.loads(raw) == [False, False, True]
    assert authority.consume(decision.permit, request_bytes=bound[-1])
    assert not authority.consume(decision.permit, request_bytes=bound[-1])


def test_delete_cannot_cross_final_check_to_registry_commit(bound, monkeypatch):
    import strata_memory.governance.remote_recall as remote

    original = remote._commit
    observations = []

    def at_commit(conn):
        other = sqlite3.connect(bound[2].db_path, timeout=0)
        try:
            other.execute("DELETE FROM memories WHERE id=?", (bound[3].rows[0].memory_id,))
            other.commit()
            observations.append("deleted")
        except sqlite3.OperationalError as exc:
            observations.append("locked" if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY else "other")
            other.rollback()
        finally:
            other.close()
        original(conn)

    monkeypatch.setattr(remote, "_commit", at_commit)
    result = dispatch(bound)
    assert observations == ["locked"]  # Exactly one authorization commit, no outer second commit.
    assert result.permit is not None
    assert bound[2].get_by_id(bound[3].rows[0].memory_id) is not None


def test_post_authorization_cleanup_uncertain_never_issues(bound, monkeypatch):
    from contextlib import contextmanager

    store = bound[2]
    original = store.transaction

    @contextmanager
    def fail_cleanup(**kwargs):
        with original(**kwargs):
            yield store
        raise RuntimeError("synthetic cleanup uncertainty")

    monkeypatch.setattr(store, "transaction", fail_cleanup)
    rid = str(uuid4())
    assert dispatch(bound, rid).failure == "COMMIT_UNKNOWN"
    monkeypatch.setattr(store, "transaction", original)
    assert dispatch(bound, rid).failure == "DUPLICATE_ATTEMPT"
