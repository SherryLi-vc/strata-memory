import json
import multiprocessing
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest

from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.governance.remote_recall import (
    OfflineGrantSpec,
    RS1Error,
    migrate_rs1,
    offline_registry_transaction,
    parse_offline_spec,
    prune_offline_attempts,
    read_remote_grant,
    register_offline_grant,
    revoke_offline_grant,
    validate_offline_mapping,
    validate_rs1_schema,
)

NOW = 1800000000000


def spec_dict():
    scope = dict(
        binding_id="b",
        project_id="p",
        memory_space_id="m",
        tenant_id="t",
        user_id="u",
        resolved_palace="/tmp/rs1-synthetic-palace",
    )
    return dict(
        schema="strata.rs1.offline-grant/1",
        grant_id=str(uuid4()),
        scope=scope,
        purpose="semantic_recall",
        endpoint="https://api.siliconflow.cn/v1/embeddings",
        model="BAAI/bge-m3",
        expires_at_ms=NOW + 10000,
        synthetic_only=True,
        manifest=dict(
            schema="strata.rs1.synthetic-manifest/1",
            scope=scope.copy(),
            purpose="semantic_recall",
            expires_at_ms=NOW + 10000,
            query_sha256="a" * 64,
            rows=[],
        ),
        limits=dict(
            max_requests=2,
            max_documents=31,
            max_text_codepoints=2000,
            max_text_utf8_bytes=32768,
            max_request_bytes=32768,
            max_response_bytes=1048576,
        ),
        secret_ref="synthetic.fixture",
    )


def spec(data=None):
    return parse_offline_spec(json.dumps(data or spec_dict()).encode(), now_ms=NOW)


@pytest.fixture
def registry(tmp_path):
    path = tmp_path / "registry.sqlite"
    ProjectAccessRegistry(path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO bindings VALUES (?,?,?,?,?,?,?,?)",
            ("b", "p", "m", "t", "u", "/tmp/rs1-synthetic-palace", '["recall"]', (NOW + 86400000) / 1000),
        )
    return path


def transaction(path):
    return offline_registry_transaction(path, lock_deadline=time.monotonic() + 0.2)


def test_explicit_migration_and_cas_revocation(registry):
    value = spec()
    with transaction(registry) as conn:
        with pytest.raises(RS1Error, match="RS1_SCHEMA_INVALID"):
            validate_rs1_schema(conn)
        migrate_rs1(conn)
        migrate_rs1(conn)
        first = register_offline_grant(conn, value, expected_version=None, now_ms=NOW)
        assert first.version == 1 and not first.revoked
        with pytest.raises(RS1Error, match="RS1_VERSION_CONFLICT"):
            register_offline_grant(conn, value, expected_version=None, now_ms=NOW)
        second = register_offline_grant(conn, value, expected_version=1, now_ms=NOW)
        assert second.version == 2
        revoked = revoke_offline_grant(conn, second.grant_id, expected_version=2, now_ms=NOW)
        assert revoked.version == 3 and revoked.revoked
        with pytest.raises(RS1Error, match="RS1_GRANT_REVOKED"):
            register_offline_grant(conn, value, expected_version=3, now_ms=NOW)
    with transaction(registry) as conn:
        assert read_remote_grant(conn, first.grant_id, now_ms=NOW).revoked
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(synthetic_only=False),
        lambda d: d.update(extra=1),
        lambda d: d.update(grant_id="not-a-uuid"),
        lambda d: d["limits"].update(max_requests=True),
        lambda d: d["scope"].update(user_id=" u"),
        lambda d: d.update(secret_ref="/tmp/key"),
        lambda d: d.update(expires_at_ms=NOW),
        lambda d: d.update(expires_at_ms=NOW + 86400001),
        lambda d: d["manifest"].update(query_sha256="A" * 64),
        lambda d: d["manifest"].update(rows=[{"memory_id": "z", "text_sha256": "a" * 64, "row_sha256": "b" * 64}] * 2),
        lambda d: d["manifest"]["scope"].update(project_id="other"),
    ],
)
def test_invalid_specs(mutate):
    data = spec_dict()
    mutate(data)
    with pytest.raises(RS1Error, match="RS1_SPEC_INVALID"):
        spec(data)


@pytest.mark.parametrize(
    "raw",
    [b"{}", b'{"x":1,"x":2}', b'{"x":NaN}', b"\xef\xbb\xbf{}", b"\xff", b" " * 65537, b"[" * 20 + b"0" + b"]" * 20],
)
def test_wire_rejected(raw):
    with pytest.raises(RS1Error, match="RS1_SPEC_INVALID"):
        parse_offline_spec(raw, now_ms=NOW)


def test_collision_key_rejected_before_callback():
    class Key(str):
        calls = 0

        def __hash__(self):
            return str.__hash__(self)

        def __eq__(self, other):
            type(self).calls += 1
            raise AssertionError("callback")

    data = spec_dict()
    data["scope"] = {Key("binding_id"): "b"}
    Key.calls = 0
    with pytest.raises(RS1Error, match="RS1_SPEC_INVALID"):
        validate_offline_mapping(data, now_ms=NOW)
    assert Key.calls == 0


@pytest.mark.parametrize("tamper", ["partial", "trigger", "index", "check", "foreign_keys"])
def test_schema_tampering_fails_closed(registry, tamper):
    with transaction(registry) as conn:
        migrate_rs1(conn)
    with sqlite3.connect(registry) as conn:
        if tamper == "partial":
            conn.execute("DROP TABLE remote_dispatch_attempts")
        elif tamper == "trigger":
            conn.execute("CREATE TRIGGER rogue AFTER INSERT ON remote_recall_grants BEGIN SELECT 1; END")
        elif tamper == "index":
            conn.execute("CREATE INDEX rogue ON remote_recall_grants(secret_ref)")
        elif tamper == "check":
            sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='remote_dispatch_attempts'").fetchone()[0]
            conn.execute("DROP TABLE remote_dispatch_attempts")
            conn.execute(sql.replace("CHECK(state='authorized_attempt')", "CHECK(1)"))
    with transaction(registry) as conn:
        if tamper == "foreign_keys":
            # PRAGMA foreign_keys cannot change within a transaction.
            conn.rollback()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(RS1Error, match="RS1_SCHEMA_INVALID"):
            migrate_rs1(conn)


def test_baseexception_rolls_back_ddl_and_closes(registry):
    with pytest.raises(KeyboardInterrupt):
        with transaction(registry) as conn:
            migrate_rs1(conn)
            raise KeyboardInterrupt
    with sqlite3.connect(registry) as check:
        assert check.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'remote_%'").fetchall() == []
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_partial_migration_failure_rolls_back(registry):
    with pytest.raises(RS1Error):
        with transaction(registry) as conn:

            def deny_second(action, arg1, *rest):
                return (
                    sqlite3.SQLITE_DENY
                    if action == sqlite3.SQLITE_CREATE_TABLE and arg1 == "remote_dispatch_attempts"
                    else sqlite3.SQLITE_OK
                )

            conn.set_authorizer(deny_second)
            migrate_rs1(conn)
    with sqlite3.connect(registry) as check:
        assert check.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'remote_%'").fetchall() == []


def test_forged_spec_and_scope_do_not_register(registry):
    data = spec_dict()
    data["scope"]["project_id"] = "other"
    data["manifest"]["scope"]["project_id"] = "other"
    with transaction(registry) as conn:
        migrate_rs1(conn)
        with pytest.raises(RS1Error, match="RS1_BINDING_INVALID"):
            register_offline_grant(conn, spec(data), expected_version=None, now_ms=NOW)
        with pytest.raises(RS1Error, match="RS1_SPEC_INVALID"):
            register_offline_grant(conn, OfflineGrantSpec(b"{}"), expected_version=None, now_ms=NOW)


def test_missing_registry_not_created(tmp_path):
    path = tmp_path / "missing.sqlite"
    with pytest.raises(RS1Error):
        with transaction(path):
            pass
    assert not path.exists()


def test_cli_migration_and_no_implicit_tables(registry):
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, str(root / "scripts/rs1_offline_admin.py"), "migrate", "--registry", str(registry)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["result"] == "ok"
    with transaction(registry) as conn:
        validate_rs1_schema(conn)


def _cas_process(path, raw, start, queue):
    start.wait(5)
    try:
        with transaction(path) as conn:
            result = register_offline_grant(conn, OfflineGrantSpec(raw), expected_version=1, now_ms=NOW)
        queue.put(("ok", result.version))
    except RS1Error as exc:
        queue.put(("error", str(exc)))


def test_two_process_cas_one_winner(registry):
    value = spec()
    with transaction(registry) as conn:
        migrate_rs1(conn)
        register_offline_grant(conn, value, expected_version=None, now_ms=NOW)
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    queue = ctx.Queue()
    children = [ctx.Process(target=_cas_process, args=(registry, value.canonical_json, start, queue)) for _ in range(2)]
    for child in children:
        child.start()
    start.set()
    results = [queue.get(timeout=10) for _ in children]
    for child in children:
        child.join(10)
        assert child.exitcode == 0
    assert sorted(results) == [("error", "RS1_VERSION_CONFLICT"), ("ok", 2)]


def test_read_tombstone_after_expiry_and_max_version(registry):
    value = spec()
    with transaction(registry) as conn:
        migrate_rs1(conn)
        result = register_offline_grant(conn, value, expected_version=None, now_ms=NOW)
        revoked = revoke_offline_grant(conn, result.grant_id, expected_version=1, now_ms=NOW + 20000)
        assert read_remote_grant(conn, result.grant_id, now_ms=NOW + 30000) == revoked
        conn.execute("UPDATE remote_recall_grants SET version=2147483647,revoked=0")
        with pytest.raises(RS1Error, match="RS1_VERSION_CONFLICT"):
            revoke_offline_grant(conn, result.grant_id, expected_version=2147483647, now_ms=NOW + 20000)


def test_prune_only_old_inactive_attempts_and_keep_grant(registry):
    with transaction(registry) as conn:
        migrate_rs1(conn)
        grant = register_offline_grant(conn, spec(), expected_version=None, now_ms=NOW)
        old = NOW - 31 * 86400000
        for stamp in (old, NOW):
            conn.execute(
                "INSERT INTO remote_dispatch_attempts VALUES (?,?,?,?,?,?,?,?,?,?)",
                (str(uuid4()), 0, grant.grant_id, 1, "b", stamp, 1, 68, "a" * 64, "authorized_attempt"),
            )
        assert prune_offline_attempts(conn, now_ms=NOW) == 0
        revoke_offline_grant(conn, grant.grant_id, expected_version=1, now_ms=NOW)
        assert prune_offline_attempts(conn, now_ms=NOW) == 1
        assert conn.execute("SELECT count(*) FROM remote_dispatch_attempts").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM remote_recall_grants").fetchone()[0] == 1


def test_stored_manifest_tamper_rejected(registry):
    with transaction(registry) as conn:
        migrate_rs1(conn)
        grant = register_offline_grant(conn, spec(), expected_version=None, now_ms=NOW)
        conn.execute("UPDATE remote_recall_grants SET synthetic_manifest_sha256=?", ("f" * 64,))
        with pytest.raises(RS1Error, match="RS1_STORED_GRANT_INVALID"):
            read_remote_grant(conn, grant.grant_id, now_ms=NOW)


def test_same_schema_with_whitespace_variation_accepted(registry):
    with transaction(registry) as conn:
        migrate_rs1(conn)
        sql = conn.execute("SELECT sql FROM sqlite_schema WHERE name='remote_dispatch_attempts'").fetchone()[0]
        conn.execute("DROP TABLE remote_dispatch_attempts")
        # SQL-token equivalence, not a constraint change.
        conn.execute(sql.replace("PRIMARY KEY(request_id,batch_index)", "PRIMARY KEY ( request_id , batch_index )"))
        validate_rs1_schema(conn)
