"""S1 pure value contract checks; no authority/permission is created here."""

import asyncio
import copy
import hashlib
import importlib
import json
import os
import pickle
import sqlite3
import threading
import time
from dataclasses import asdict, replace
from dataclasses import asdict as fixture_asdict
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from test_s1_migration import make_store

from strata_memory.control import contracts as c
from strata_memory.control import service as svc
from strata_memory.control.cli import main
from strata_memory.control.store import ControlStore


def api():
    try:
        return importlib.import_module("strata_memory.control.contracts")
    except ModuleNotFoundError:
        pytest.fail("approved S1 value contract is not implemented")


def rules(c):
    return c.RuleVersions("strata.control-snapshot/1", "strata.control-json/1", "control.inspect/1")


def vector(c, **overrides):
    data = dict(
        schema_version=1,
        authority_id="00000000-0000-4000-8000-000000000001",
        activation_id="00000000-0000-4000-8000-000000000002",
        activation_generation=1,
        purpose_revision=1,
        canonical_instance_id="00000000-0000-4000-8000-000000000003",
        principal_id="00000000-0000-4000-8000-000000000004",
        principal_revision=1,
        policy_revision=1,
        canonical_epoch=1,
        deletion_epoch=1,
        graph_epoch=1,
        trust_revision=1,
        trust_state="unconfigured",
        approval_config_revision=None,
        registration_revision=None,
        approval_revision=None,
        conflict_revision=None,
        release_id=None,
        release_manifest_digest=None,
        rules=rules(c),
    )
    data.update(overrides)
    return c.VersionVector(**data)


def test_version_vector_keeps_independent_deletion_epoch():
    c = api()
    old = vector(c)
    new = vector(c, deletion_epoch=2)
    assert old != new and old.canonical_epoch == new.canonical_epoch
    assert c.digest("version_vector", old) != c.digest("version_vector", new)


@pytest.mark.parametrize("invalid", [True, 0, -1, 2**63, 1.0, "1"])
def test_revision_does_not_coerce_invalid_values(invalid):
    c = api()
    with pytest.raises(ValueError):
        vector(c, deletion_epoch=invalid)


@pytest.mark.parametrize(
    "overrides",
    [
        dict(trust_state="active"),
        dict(trust_state="unknown"),
        dict(trust_state="unconfigured", registration_revision=1),
        dict(trust_state="configured"),
        dict(schema_version=True),
    ],
)
def test_incomplete_or_unknown_vector_never_becomes_available(overrides):
    c = api()
    with pytest.raises(ValueError):
        vector(c, **overrides)


def test_configured_is_distinct_from_active():
    c = api()
    v = vector(c, trust_state="configured", approval_config_revision=1)
    assert v.registration_revision is None
    assert v.trust_state != "active"


def test_scope_root_is_explicit_and_immutable():
    c = api()
    s = c.ScopeKey("", "user", "binding", "project", "memory", None)
    assert s.module_id is None
    with pytest.raises((AttributeError, TypeError)):
        s.user_id = "other"
    with pytest.raises(ValueError):
        c.ScopeKey("", " user", "binding", "project", "memory", None)


def test_time_not_applicable_is_not_unknown_or_naive_time():
    c = api()
    t = c.Instant(datetime(2026, 12, 8, 1, 2, 3, 4, tzinfo=timezone.utc))
    encoded = c.canonical_bytes("use_context", {"as_of": t, "known_at": c.NotApplicable()})
    assert b"2026-12-08T01:02:03.000004Z" in encoded
    assert b'"known_at":{"kind":"not_applicable"}' in encoded
    with pytest.raises(ValueError):
        c.Instant(datetime(2026, 12, 8))


def test_canonical_golden_preserves_unicode_and_domain():
    c = api()
    raw = c.canonical_bytes("question", "为什么?")
    expected = '{"encoding":"strata.control-json/1","kind":"question","value":"为什么?"}'.encode()
    assert raw == expected
    assert c.digest("question", "为什么?") == hashlib.sha256(expected).hexdigest()
    assert c.digest("question", "x") != c.digest("claim", "x")


@pytest.mark.parametrize("bad", [float("nan"), 1.1, "\ud800", {1: "not a string key"}])
def test_encoding_rejects_noncanonical_values(bad):
    c = api()
    with pytest.raises(ValueError):
        c.canonical_bytes("question", bad)


def test_rules_do_not_accept_unregistered_versions():
    c = api()
    with pytest.raises(ValueError):
        c.RuleVersions("made-up", "strata.control-json/1", "control.inspect/1")


def test_use_request_enforces_boundaries_without_granting_authority():
    c = api()
    request = c.UseRequest(
        "control_only", "control.inspect/1", "question", None, c.NotApplicable(), c.NotApplicable(), 1000
    )
    assert request.question == "question"
    with pytest.raises(ValueError):
        c.UseRequest("control_only", "control.inspect/1", "q", None, c.NotApplicable(), c.NotApplicable(), True)
    with pytest.raises(ValueError):
        c.UseRequest("control_only", "control.inspect/1", "q" * 8193, None, c.NotApplicable(), c.NotApplicable(), 1000)


def test_failures_have_closed_safe_shape():
    c = api()
    failure = c.ControlFailure("INVALID_HANDLE")
    assert failure.status == "unavailable"
    assert not hasattr(failure, "payload")
    with pytest.raises(ValueError):
        c.ControlFailure("secret-value")


def test_fixture_deployment_rejects_duplicates_and_mutable_fixture_lists(tmp_path):
    c = api()
    assert hasattr(c, "SyntheticInstanceFixture"), "fixture contract missing"
    f = c.SyntheticInstanceFixture(
        "00000000-0000-4000-8000-000000000001",
        "binding",
        "00000000-0000-4000-8000-000000000003",
        str(tmp_path / "test.db"),
    )
    assert hasattr(c, "ExperimentDeployment"), "deployment contract missing"
    with pytest.raises(ValueError):
        c.ExperimentDeployment(
            str(tmp_path / "control.db"), str(tmp_path / "active.json"), str(tmp_path / "control.lock"), [f], "0" * 64
        )
    with pytest.raises(ValueError):
        c.ExperimentDeployment(
            str(tmp_path / "control.db"),
            str(tmp_path / "active.json"),
            str(tmp_path / "control.lock"),
            (f, f),
            "0" * 64,
        )


def test_snapshot_cannot_mix_purpose_revisions():
    c = api()
    assert hasattr(c, "ControlSnapshot"), "snapshot contract missing"
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    use = c.UseContext("control_only", "control.inspect/1", 2, "0" * 64, None, c.NotApplicable(), c.NotApplicable())
    with pytest.raises(ValueError):
        c.ControlSnapshot(1, c.ScopeKey("", "u", "b", "p", "m", None), vector(c), use, now, now, now)


def test_safe_closed_result_types_never_carry_current_versions():
    c = api()
    assert hasattr(c, "StaleContext"), "result contract missing"
    assert c.StaleContext().status == "stale"
    assert c.StaleContext().reason == "STATE_CHANGED"
    assert c.DeniedContext().reason == "RESOURCE_UNAVAILABLE"
    assert c.ContextClosed().status == "closed"
    assert not hasattr(c.DeniedContext(), "versions")


def test_canonical_utc_year_is_four_digits():
    c = api()
    t = c.Instant(datetime(1, 1, 1, tzinfo=timezone.utc))
    assert b"0001-01-01T00:00:00.000000Z" in c.canonical_bytes("use_context", {"as_of": t})


def test_existing_registry_open_never_creates_a_database(tmp_path):
    from strata_memory.governance.project_access import ProjectAccessRegistry

    path = tmp_path / "missing.db"
    assert hasattr(ProjectAccessRegistry, "open_existing"), "no-create registry open is missing"
    with pytest.raises(ValueError):
        ProjectAccessRegistry.open_existing(path)
    assert not path.exists()


def test_legacy_registry_cannot_write_after_control_marker_appears(tmp_path):
    import sqlite3

    from strata_memory.governance.project_access import ProjectAccessRegistry

    path = tmp_path / "registry.db"
    legacy = ProjectAccessRegistry(path)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE control_authority(singleton INTEGER PRIMARY KEY)")
    with pytest.raises(ValueError, match="Controlled registry"):
        with legacy._conn() as db:
            db.execute("CREATE TABLE forbidden_write(x)")
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='forbidden_write'").fetchall()
    with pytest.raises(ValueError, match="Controlled registry"):
        ProjectAccessRegistry(path)


def test_control_cli_rejects_unprotected_deployment_without_echo(tmp_path, capsys):
    try:
        cli = importlib.import_module("strata_memory.control.cli")
    except ModuleNotFoundError:
        pytest.fail("explicit experimental control CLI missing")
    deployment = tmp_path / "deployment.json"
    deployment.write_text('{"token": "DO-NOT-ECHO-SENTINEL"}')
    deployment.chmod(0o644)
    assert cli.main(["migrate", "--experimental", "--deployment", str(deployment)]) == 2
    captured = capsys.readouterr()
    assert "DO-NOT-ECHO-SENTINEL" not in captured.out + captured.err
    assert not (tmp_path / "control.db").exists()


# Service integration cases: real experimental registry and immutable fixtures.
"""S1 real SQLite regressions: authorization is current, handles are service-owned."""


@pytest.fixture
def deployed(tmp_path):
    tmp_path.chmod(0o700)
    palace = tmp_path / "palace"
    (palace / "truth").mkdir(parents=True)
    db = palace / "truth" / "strata.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE protected_memory (body TEXT)")
        conn.execute("INSERT INTO protected_memory VALUES ('must not read or mutate')")
    db.chmod(0o600)
    registry = tmp_path / "registry.db"
    token = "synthetic-test-token"
    expiry = time.time() + 3600
    with sqlite3.connect(registry) as conn:
        conn.execute(
            (
                "CREATE TABLE bindings (binding_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, "
                "memory_space_id TEXT NOT NULL, tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, "
                "palace TEXT NOT NULL UNIQUE, allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, "
                "UNIQUE(tenant_id,user_id,project_id,memory_space_id))"
            )
        )
        conn.execute(
            (
                "CREATE TABLE credentials (token_hash TEXT PRIMARY KEY, "
                "binding_id TEXT NOT NULL REFERENCES bindings(binding_id), "
                "allowed_ops TEXT NOT NULL, expires_at REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0)"
            )
        )
        conn.execute(
            "INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?)",
            ("b", "p", "m", "", "u", str(palace), '["get","recall"]', expiry),
        )
        conn.execute(
            "INSERT INTO credentials VALUES (?,?,?,?,0)",
            (hashlib.sha256(token.encode()).hexdigest(), "b", '["get","recall"]', expiry),
        )
    registry.chmod(0o600)
    fixture = c.SyntheticInstanceFixture(str(uuid4()), "b", str(uuid4()), str(db))
    deployment = c.ExperimentDeployment(
        str(registry),
        str(tmp_path / "active.json"),
        str(tmp_path / "active.lock"),
        (fixture,),
        c.digest("synthetic_fixtures", [asdict(fixture)]),
    )
    store = ControlStore(registry, tmp_path / "active.json", tmp_path / "active.lock")
    store.migrate_experiment((fixture,))
    store.activate()
    service = svc.ControlService.for_experiment(deployment=deployment)
    scope = c.ScopeKey("", "u", "b", "p", "m", None)
    use = c.UseRequest("control_only", "control.inspect/1", "", None, c.NotApplicable(), c.NotApplicable(), 30000)
    return service, store, deployment, scope, use, token, db


def begin(d, **kw):
    service, _, _, scope, use, token, _ = d
    return service.begin_context(
        **({"credential_token": token, "operation": "get", "requested_scope": scope, "use": use} | kw)
    )


def test_control_snapshot_is_readonly_and_revalidates(deployed):
    service, _, _, _, _, token, db = deployed
    before = (db.read_bytes(), db.stat().st_mtime_ns)
    opened = begin(deployed)
    assert type(opened) is svc.ContextOpened
    assert opened.snapshot.versions.trust_state == "unconfigured"
    assert service.snapshot(context=opened.context).versions == opened.snapshot.versions
    assert (
        service.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status == "allowed"
    )
    assert (db.read_bytes(), db.stat().st_mtime_ns) == before
    assert token not in repr(opened.context)


@pytest.mark.parametrize("override", ["token", "scope", "operation", "module", "mode"])
def test_cannot_mint_context_from_wrong_identity_or_capability(deployed, override):
    kw = {
        "token": {"credential_token": "wrong"},
        "scope": {"requested_scope": replace(deployed[3], project_id="other")},
        "operation": {"operation": "forget"},
        "module": {"requested_scope": replace(deployed[3], module_id="private")},
        "mode": {"use": replace(deployed[4], use_mode="formal")},
    }[override]
    assert type(begin(deployed, **kw)) is c.ControlFailure


def test_current_revocation_wins_over_version_comparison(deployed):
    service, store, _, _, _, token, _ = deployed
    opened = begin(deployed)
    store.revoke(token)
    result = service.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="return")
    assert result.status == "denied"
    assert result.reason == "RESOURCE_UNAVAILABLE"


def test_policy_version_change_is_stale_and_cannot_refresh_context(deployed):
    service, store, _, _, _, _, _ = deployed
    opened = begin(deployed)
    store.set_policy("b", allowed_ops=["get"], expires_at=time.time() + 3500)
    assert service.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status == "stale"
    newer = service.snapshot(context=opened.context)
    assert type(newer) is c.ControlFailure and newer.reason == "STATE_CHANGED"


def test_handles_reject_forgery_copy_cross_service_thread_and_close(deployed):
    service, _, deployment, _, _, _, _ = deployed
    opened = begin(deployed)
    handle = opened.context
    assert service.snapshot(context={}).reason == "INVALID_HANDLE"
    for copier in (copy.copy, copy.deepcopy, pickle.dumps):
        with pytest.raises(TypeError):
            copier(handle)
    other = svc.ControlService.for_experiment(deployment=deployment)
    assert other.snapshot(context=handle).reason == "INVALID_HANDLE"
    results = []
    t = threading.Thread(target=lambda: results.append(service.snapshot(context=handle)))
    t.start()
    t.join()
    assert results[0].reason == "INVALID_HANDLE"
    assert service.close_context(context=handle).status == "closed"
    assert service.close_context(context=handle).status == "closed"
    assert service.snapshot(context=handle).reason == "CONTEXT_CLOSED"


def test_handle_cannot_cross_async_task(deployed):
    async def run():
        opened = begin(deployed)

        async def foreign():
            return deployed[0].snapshot(context=opened.context)

        assert (await asyncio.create_task(foreign())).reason == "INVALID_HANDLE"

    asyncio.run(run())


def test_deadline_and_credential_expiry_are_checked_again(deployed, monkeypatch):
    opened = begin(deployed)
    monkeypatch.setattr(svc.time, "monotonic", lambda: float("inf"))
    assert deployed[0].snapshot(context=opened.context).reason == "DEADLINE_EXCEEDED"


def test_fixture_replacement_fails_closed(deployed):
    opened = begin(deployed)
    db = deployed[-1]
    replacement = db.with_suffix(".replacement")
    replacement.write_bytes(db.read_bytes())
    replacement.chmod(0o600)
    os.replace(replacement, db)
    assert deployed[0].snapshot(context=opened.context).reason == "INSTANCE_MISMATCH"


def test_invalid_expected_vector_cannot_become_new_baseline(deployed):
    opened = begin(deployed)
    result = deployed[0].revalidate(
        context=opened.context, expected=replace(opened.snapshot.versions, canonical_epoch=2), phase="read"
    )
    assert result.status != "allowed"


def test_bad_fixture_digest_or_symlink_cannot_construct_service(deployed):
    bad = copy.copy(deployed[2])
    object.__setattr__(bad, "fixtures_digest", "0" * 64)
    with pytest.raises(svc.ControlInitializationError):
        svc.ControlService.for_experiment(deployment=bad)


def test_combined_input_limit_counts_json_escaping(deployed):
    text = "\x01" * 8192
    use = replace(deployed[4], question=text, claim=text)
    assert begin(deployed, use=use).reason == "INVALID_INPUT"


def test_expired_credential_is_denied_even_if_revision_did_not_change(deployed):
    opened = begin(deployed)
    with deployed[1].locked() as conn:
        conn.execute("UPDATE credentials SET expires_at=?", (time.time() - 1,))
    assert (
        deployed[0].revalidate(context=opened.context, expected=opened.snapshot.versions, phase="return").status
        == "denied"
    )


def test_observed_task_cancel_is_not_allowed(deployed):
    async def run():
        opened = begin(deployed)
        task = asyncio.current_task()
        task.cancel()
        assert deployed[0].snapshot(context=opened.context).reason == "CANCEL_OBSERVED"
        task.uncancel()
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


@pytest.mark.parametrize(
    "sql,reason",
    [
        (
            "UPDATE control_bindings SET pending_operation_id='00000000-0000-0000-0000-000000000001'",
            "OPERATION_PENDING",
        ),
        ("UPDATE control_purposes SET state='disabled'", "CAPABILITY_UNAVAILABLE"),
        ("UPDATE control_rule_set SET rules_digest='broken'", "VERSION_UNAVAILABLE"),
    ],
)
def test_incomplete_or_disabled_trusted_state_cannot_succeed(deployed, sql, reason):
    opened = begin(deployed)
    with deployed[1].locked() as conn:
        conn.execute(sql)
    assert deployed[0].snapshot(context=opened.context).reason == reason


def test_second_process_policy_change_invalidates_first_process_context(deployed):
    import subprocess
    import sys

    opened = begin(deployed)
    d = deployed[2]
    code = (
        "from strata_memory.control.store import ControlStore; import sys,time; s=ControlStore"
        '(*sys.argv[1:]); s.set_policy("b", allowed_ops=["get"], expires_at=time.time()+3500)'
    )
    subprocess.run(
        [sys.executable, "-c", code, d.control_db_path, d.activation_file_path, d.lock_file_path],
        check=True,
        timeout=10,
    )
    assert (
        deployed[0].revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status
        == "stale"
    )


def test_authority_reactivation_invalidates_old_context(deployed):
    opened = begin(deployed)
    deployed[1].activate()
    assert (
        deployed[0].revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status
        == "stale"
    )


def test_cli_safe_failure_and_explicit_success(tmp_path, capsys):
    store, fixtures = make_store(tmp_path)
    config = tmp_path / "deployment.json"
    config.write_text(
        json.dumps(
            dict(
                control_db_path=str(store.db_path),
                activation_file_path=str(store.activation_path),
                lock_file_path=str(store.lock_path),
                fixtures=[fixture_asdict(f) for f in fixtures],
                fixtures_digest=c.digest("synthetic_fixtures", fixtures),
            )
        )
    )
    config.chmod(0o600)
    args = ["--experimental", "--deployment", str(config)]
    assert main(["activate", *args]) == 2
    assert capsys.readouterr().out == '{"status":"unavailable"}\n'
    assert main(["migrate", *args]) == 0
    assert capsys.readouterr().out == '{"status":"completed"}\n'
    assert main(["activate", *args]) == 0
    assert capsys.readouterr().out == '{"status":"completed"}\n'


def test_oversized_aggregate_rejected_before_copy_or_encoding(deployed, monkeypatch):
    use = replace(deployed[4], question="\x01" * 8192, claim="\x01" * 8192)

    def forbidden(*args, **kwargs):
        pytest.fail("oversized request reached copy or encoding")

    monkeypatch.setattr(svc, "_clone", forbidden)
    monkeypatch.setattr(svc.json, "dumps", forbidden)
    assert begin(deployed, use=use).reason == "INVALID_INPUT"


def test_mutated_huge_field_rejected_without_copy_or_encoding(deployed, monkeypatch):
    use = copy.copy(deployed[4])
    object.__setattr__(use, "question", "x" * 65537)

    def forbidden(*args, **kwargs):
        pytest.fail("oversized field reached copy or encoding")

    monkeypatch.setattr(svc, "_clone", forbidden)
    monkeypatch.setattr(svc.json, "dumps", forbidden)
    assert begin(deployed, use=use).reason == "INVALID_INPUT"


def test_preflight_accepts_exact_64kib_and_rejects_one_more_byte(deployed):
    use = replace(deployed[4], question="\x01" * 8192, claim="x" * 8192)
    payload = {
        "credential_token": deployed[5],
        "operation": "get",
        "scope": asdict(deployed[3]),
        "use": {
            "use_mode": use.use_mode,
            "purpose_id": use.purpose_id,
            "question": use.question,
            "claim": use.claim,
            "as_of": {"kind": "not_applicable"},
            "known_at": {"kind": "not_applicable"},
            "timeout_ms": use.timeout_ms,
        },
    }
    baseline = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    quoted = 65536 - baseline
    assert 0 <= quoted < 8192
    use = replace(use, claim='"' * quoted + "x" * (8192 - quoted))
    assert type(begin(deployed, use=use)) is svc.ContextOpened
    larger = replace(use, claim='"' * (quoted + 1) + "x" * (8191 - quoted))
    assert begin(deployed, use=larger).reason == "INVALID_INPUT"


def test_oversize_rejected_before_value_copy(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("oversize input reached copying")

    monkeypatch.setattr(c, "_json_value", forbidden)
    with pytest.raises(ValueError, match="INVALID_INPUT"):
        c.canonical_bytes("question", "x" * 65537)


@pytest.mark.parametrize("marker", ["control_migrations", "control_bindings", "activation_transition"])
def test_partial_control_marker_blocks_all_legacy_entrypoints(tmp_path, marker):
    from strata_memory.governance.project_access import ProjectAccessRegistry

    path = tmp_path / "registry.db"
    legacy = ProjectAccessRegistry(path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE " + marker + "(id TEXT)")
    with pytest.raises(ValueError, match="Controlled registry"):
        ProjectAccessRegistry(path)
    with pytest.raises(ValueError, match="Controlled registry"):
        ProjectAccessRegistry.open_existing(path)
    with pytest.raises(ValueError, match="Controlled registry"):
        with legacy._conn():
            pytest.fail("old live registry reached writable connection")


def test_fork_rejects_inherited_service_before_acl_read_and_allows_fresh_child(deployed):
    import select
    import signal

    service, _, deployment, scope, use, token, _ = deployed
    opened = begin(deployed)
    assert isinstance(opened, svc.ContextOpened)
    read_fd, write_fd = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(read_fd)
        try:
            reads = []

            def forbidden_read(**kwargs):
                reads.append(True)
                raise RuntimeError("inherited service reached ACL read")

            service._read = forbidden_read
            snap = service.snapshot(context=opened.context)
            check = service.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read")
            close = service.close_context(context=opened.context)
            inherited_begin = begin(deployed)
            fresh = svc.ControlService.for_experiment(deployment=deployment)
            fresh_open = fresh.begin_context(credential_token=token, operation="get", requested_scope=scope, use=use)
            fresh_check = fresh.revalidate(
                context=fresh_open.context, expected=fresh_open.snapshot.versions, phase="read"
            )
            report = {
                "pid": os.getpid(),
                "reads": len(reads),
                "reasons": [x.reason for x in (snap, check, close, inherited_begin)],
                "fresh_status": fresh_check.status,
            }
        except BaseException as exc:
            report = {"error": type(exc).__name__}
        os.write(write_fd, json.dumps(report).encode())
        os.close(write_fd)
        os._exit(0)
    os.close(write_fd)
    try:
        assert select.select([read_fd], [], [], 10)[0], "owned fork child timed out"
        report = json.loads(os.read(read_fd, 4096))
    finally:
        os.close(read_fd)
        done, _ = os.waitpid(child, os.WNOHANG)
        if done == 0:
            try:
                os.kill(child, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(child, 0)
    assert report == {"pid": child, "reads": 0, "reasons": ["INVALID_HANDLE"] * 4, "fresh_status": "allowed"}
    assert isinstance(service.snapshot(context=opened.context), c.ControlSnapshot)
    assert (
        service.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status == "allowed"
    )
