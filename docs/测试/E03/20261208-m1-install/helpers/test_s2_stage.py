"""Isolated S2-A candidate declarations, never production approvals."""

import copy
import hashlib
import importlib
import json
import os
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import pytest

from strata_memory.control import contracts as c
from strata_memory.control.store import LEGACY_DDL, ControlStore
from strata_memory.control.trust_stage import TrustStageInitializationError, TrustStageService
from strata_memory.governance.project_access import ProjectAccessRegistry


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def setup_experiment(tmp_path):
    root = tmp_path / "experiment"
    root.mkdir(mode=0o700)
    palace = root / "palace"
    (palace / "truth").mkdir(parents=True)
    target = palace / "truth/strata.db"
    target.write_bytes(b"opaque synthetic instance; never SQLite-open")
    db = root / "control.db"
    with sqlite3.connect(db) as conn:
        for sql in LEGACY_DDL:
            conn.execute(sql)
        conn.execute(
            "INSERT INTO bindings VALUES(?,?,?,?,?,?,?,?)",
            ("b", "p", "m", "", "u", str(palace), '["get"]', time.time() + 3600),
        )
        conn.execute(
            "INSERT INTO credentials VALUES(?,?,?,?,0)", (sha(b"fixture-token"), "b", '["get"]', time.time() + 3600)
        )
    fixture = c.SyntheticInstanceFixture(str(uuid4()), "b", str(uuid4()), str(target))
    store = ControlStore(db, root / "activation.json", root / "control.lock")
    authority = store.migrate_experiment((fixture,))
    deployment = c.ExperimentDeployment(
        str(db),
        str(store.activation_path),
        str(store.lock_path),
        (fixture,),
        c.digest("synthetic_fixtures", (fixture,)),
    )
    bootstrap = root / "bootstrap.json"
    bootstrap.write_bytes(
        encoded(
            dict(
                schema=1, admin_id="admin", admin_uid=os.getuid(), control=asdict(deployment), max_staged_bytes=67108864
            )
        )
    )
    bootstrap.chmod(0o600)
    service = TrustStageService.open_experiment(bootstrap_path=str(bootstrap))
    return service, store, bootstrap, authority


def declarations():
    scope = dict(tenant_id="", user_id="u", binding_id="b", project_id="p", memory_space_id="m", module_id=None)
    start, end = "2020-01-01T00:00:00.000000Z", "2021-01-01T00:00:00.000000Z"
    config = dict(
        schema="strata.trust-config-declaration/1",
        config_id=str(uuid4()),
        scope=scope,
        valid_from=start,
        valid_until=end,
        maintainers=[
            dict(subject_id="owner", purposes=["answer"], domain_ids=["domain"], valid_from=start, valid_until=end)
        ],
        repositories=[
            dict(
                repository_id="repo",
                git_root="/must-not-be-opened/repo",
                commit_algorithm="sha1",
                maintainer_ids=["owner"],
            )
        ],
        domains=[
            dict(
                domain_id="domain", repository_ids=["repo"], purposes=["answer"], subject_ids=["owner"], rule_id="rule"
            )
        ],
    )
    source = dict(
        source_id="source",
        repository_id="repo",
        document_id="doc",
        commit_algorithm="sha1",
        commit="a" * 40,
        path="docs/a.md",
        section=dict(kind="line_range", start_line=1, end_line=2, blob_sha256="a" * 64),
        section_sha256="b" * 64,
    )
    manifest = dict(
        schema="strata.trust-manifest-declaration/1",
        release_id=str(uuid4()),
        config_id=config["config_id"],
        config_sha256=sha(encoded(config)),
        scope=scope,
        sources=[source],
        approvals=[
            dict(
                approval_id="approval",
                source_id="source",
                domain_id="domain",
                purpose="answer",
                subject_id="owner",
                valid_from=start,
                valid_until=end,
                decision_source_id="source",
            )
        ],
        revocations=[],
        replacements=[],
        conflicts=[],
        coverage_declarations=[],
    )
    return config, manifest


def stage(service, authority, config, manifest, key="key"):
    return service.stage(
        config_bytes=encoded(config),
        manifest_bytes=encoded(manifest),
        expected_activation_id=authority["activation_id"],
        expected_activation_generation=authority["activation_generation"],
        request_key=key,
    )


def migrated(tmp_path):
    service, store, bootstrap, authority = setup_experiment(tmp_path)
    assert service.migrate_stage().status == "migrated"
    return service, store, bootstrap, authority


def test_explicit_migration_and_stage_read_are_unverified(tmp_path):
    service, store, bootstrap, a = setup_experiment(tmp_path)
    config, manifest = declarations()
    before = store.db_path.read_bytes()
    assert stage(service, a, config, manifest).reason == "CAPABILITY_UNAVAILABLE"
    assert store.db_path.read_bytes() == before
    assert service.migrate_stage().status == "migrated"
    assert service.migrate_stage().status == "already_present"
    with store.locked(readonly=True) as conn:
        versions = tuple(conn.execute("SELECT * FROM control_bindings").fetchone())
    result = stage(service, a, config, manifest)
    assert (
        result.status == "staged_unverified"
        and result.decision_authenticated is False
        and result.coverage_evaluated is False
    )
    read = service.read_staged(stage_id=result.stage_id)
    assert (
        read.status == "stored_unverified"
        and read.config_bytes == encoded(config)
        and read.manifest_bytes == encoded(manifest)
    )
    before = store.db_path.read_bytes()
    assert service.read_staged(stage_id=result.stage_id) == read
    assert store.db_path.read_bytes() == before
    with store.locked(readonly=True) as conn:
        assert tuple(conn.execute("SELECT * FROM control_bindings").fetchone()) == versions
        assert conn.execute("SELECT count(*) FROM trust_stage_audit").fetchone()[0] == 1


def test_whitespace_replay_and_release_key_conflicts(tmp_path):
    s, store, _, a = migrated(tmp_path)
    config, manifest = declarations()
    first = stage(s, a, config, manifest)
    replay = s.stage(
        config_bytes=json.dumps(config).encode(),
        manifest_bytes=json.dumps(manifest).encode(),
        expected_activation_id=a["activation_id"],
        expected_activation_generation=a["activation_generation"],
        request_key="key",
    )
    assert replay.status == "replayed_unverified" and replay.stage_id == first.stage_id
    assert stage(s, a, config, manifest, "different").reason == "KEY_CONFLICT"
    manifest["release_id"] = str(uuid4())
    assert stage(s, a, config, manifest).reason == "KEY_CONFLICT"


@pytest.mark.parametrize(
    "change",
    [
        "extra",
        "source_missing",
        "bad_oid",
        "bad_path",
        "duplicate_location",
        "scope",
        "config_hash",
        "unknown_subject",
        "bad_interval",
        "complete",
    ],
)
def test_invalid_declarations_write_nothing(tmp_path, change):
    s, store, _, a = migrated(tmp_path)
    config, manifest = declarations()
    if change == "extra":
        manifest["signature_valid"] = True
    elif change == "source_missing":
        manifest["approvals"][0]["decision_source_id"] = "missing"
    elif change == "bad_oid":
        manifest["sources"][0]["commit"] = "main"
    elif change == "bad_path":
        manifest["sources"][0]["path"] = "a/../b"
    elif change == "duplicate_location":
        source = copy.deepcopy(manifest["sources"][0])
        source["source_id"] = "other"
        manifest["sources"].append(source)
    elif change == "scope":
        manifest["scope"] = dict(manifest["scope"], user_id="other")
    elif change == "config_hash":
        manifest["config_sha256"] = "c" * 64
    elif change == "unknown_subject":
        manifest["approvals"][0]["subject_id"] = "stranger"
    elif change == "bad_interval":
        manifest["approvals"][0]["valid_until"] = "2023-01-01T00:00:00.000000Z"
    else:
        manifest["coverage_declarations"] = [{"complete": True}]
    assert stage(s, a, config, manifest).status == "unavailable"
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM trust_stage_candidates").fetchone()[0] == 0


@pytest.mark.parametrize(
    "raw",
    [
        b'{"x":1,"x":2}',
        b'{"x":NaN}',
        b'{"x":1.2}',
        b'{"x":true}',
        b"[" * 17 + b"]" * 17,
        b'{"x":"\\ud800"}',
        b'{"x":"\\u0000"}',
        b"\xef\xbb\xbf{}",
        b"\xff",
    ],
)
def test_strict_parser_rejection(tmp_path, raw):
    s, _, _, a = migrated(tmp_path)
    _, manifest = declarations()
    result = s.stage(
        config_bytes=raw,
        manifest_bytes=encoded(manifest),
        expected_activation_id=a["activation_id"],
        expected_activation_generation=a["activation_generation"],
        request_key="key",
    )
    assert result.status == "unavailable"


def test_bootstrap_uid_permissions_and_replacement(tmp_path):
    s, store, path, a = migrated(tmp_path)
    config, manifest = declarations()
    other = path.with_suffix(".new")
    other.write_bytes(path.read_bytes())
    other.chmod(0o600)
    os.replace(other, path)
    assert stage(s, a, config, manifest).reason == "ADMIN_UNAVAILABLE"
    data = json.loads(path.read_bytes())
    data["admin_uid"] = os.getuid() + 1
    path.write_bytes(encoded(data))
    with pytest.raises(TrustStageInitializationError):
        TrustStageService.open_experiment(bootstrap_path=str(path))
    data["admin_uid"] = os.getuid()
    path.write_bytes(encoded(data))
    path.chmod(0o644)
    with pytest.raises(TrustStageInitializationError):
        TrustStageService.open_experiment(bootstrap_path=str(path))


def test_old_activation_and_corrupt_blob_fail_closed(tmp_path):
    s, store, _, a = migrated(tmp_path)
    config, manifest = declarations()
    result = stage(s, a, config, manifest)
    with store.locked() as conn:
        conn.execute("UPDATE trust_stage_candidates SET manifest_canonical=?", (b"{}",))
    assert s.read_staged(stage_id=result.stage_id).status == "unavailable"
    store.activate()
    assert s.read_staged(stage_id=result.stage_id).status == "unavailable"
    assert stage(s, a, config, manifest).reason == "STATE_CHANGED"


def test_node_budget_rejects_before_json_decoder(monkeypatch):
    from strata_memory.control import trust_stage as t

    def forbidden(*args, **kwargs):
        raise AssertionError("decoder must not run")

    monkeypatch.setattr(t.json, "loads", forbidden)
    with pytest.raises(t._Failure) as exc:
        t._parse(b"[" + b"0," * 100000 + b"0]", t.MANIFEST_LIMIT, t._Budget())
    assert exc.value.reason == "LIMIT_EXCEEDED"


def test_utc_only_ascii_digits(tmp_path):
    s, _, _, a = migrated(tmp_path)
    config, manifest = declarations()
    manifest["approvals"][0]["valid_from"] = "２０２０-01-01T00:00:00.000000Z"
    assert stage(s, a, config, manifest).status == "unavailable"


def test_set_reordering_normalizes_and_replacement_cycle_rejected(tmp_path):
    s, _, _, a = migrated(tmp_path)
    config, manifest = declarations()
    config["maintainers"][0]["purposes"] = ["answer", "write"]
    config["domains"][0]["purposes"] = ["answer", "write"]
    config["maintainers"].append(dict(config["maintainers"][0], subject_id="second"))
    config["domains"][0]["subject_ids"] = ["owner", "second"]
    config["repositories"][0]["maintainer_ids"] = ["owner", "second"]
    manifest["config_sha256"] = sha(encoded(config))
    other = copy.deepcopy(manifest["sources"][0])
    other.update(source_id="zsource", path="docs/z.md", document_id="zdoc")
    manifest["sources"].append(other)
    first = stage(s, a, config, manifest)
    assert first.status == "staged_unverified"
    config["maintainers"].reverse()
    config["repositories"][0]["maintainer_ids"].reverse()
    config["domains"][0]["subject_ids"].reverse()
    for row in config["maintainers"]:
        row["purposes"].reverse()
    config["domains"][0]["purposes"].reverse()
    manifest["sources"].reverse()
    replay = stage(s, a, config, manifest)
    assert replay.status == "replayed_unverified" and replay.stage_id == first.stage_id
    manifest["release_id"] = str(uuid4())
    manifest["replacements"] = [
        dict(
            replacement_id="one",
            old_source_id="source",
            new_source_id="zsource",
            subject_id="owner",
            decision_source_id="source",
            effective_at="2020-02-01T00:00:00.000000Z",
        ),
        dict(
            replacement_id="two",
            old_source_id="zsource",
            new_source_id="source",
            subject_id="owner",
            decision_source_id="source",
            effective_at="2020-02-01T00:00:00.000000Z",
        ),
    ]
    assert stage(s, a, config, manifest, "cycle").reason == "DECLARATION_INVALID"


def test_coverage_digest_conflict_and_revocation_references(tmp_path):
    s, _, _, a = migrated(tmp_path)
    config, manifest = declarations()
    other = copy.deepcopy(manifest["sources"][0])
    other.update(source_id="zsource", path="docs/z.md")
    manifest["sources"].append(other)
    conflict = dict(
        conflict_id="conflict",
        left_source_id="source",
        right_source_id="zsource",
        domain_id="domain",
        purpose="answer",
        subject_id="owner",
        claim_key="claim",
        applicability_key="condition",
        conclusion="unresolved",
        decision_source_id="source",
        valid_from=config["valid_from"],
        valid_until=config["valid_until"],
    )
    manifest["conflicts"] = [conflict]
    manifest["revocations"] = [
        dict(
            revocation_id="revocation",
            target_kind="conflict",
            target_id="conflict",
            subject_id="owner",
            decision_source_id="source",
            effective_at="2030-01-01T00:00:00.000000Z",
        )
    ]
    sets = dict(
        source_ids=["source", "zsource"],
        approval_ids=["approval"],
        conflict_ids=["conflict"],
        revocation_ids=["revocation"],
        replacement_ids=[],
    )
    manifest["coverage_declarations"] = [
        dict(
            domain_id="domain",
            purpose="answer",
            subject_id="owner",
            rule_id="rule",
            **sets,
            declarations_sha256=sha(encoded(sets)),
        )
    ]
    first = stage(s, a, config, manifest)
    assert first.status == "staged_unverified"
    assert s.read_staged(stage_id=first.stage_id).coverage_evaluated is False
    manifest["release_id"] = str(uuid4())
    manifest["coverage_declarations"][0]["declarations_sha256"] = "d" * 64
    assert stage(s, a, config, manifest, "bad").reason == "DECLARATION_INVALID"


@pytest.mark.parametrize("damage", ["symlink", "writable", "replacement"])
def test_fixture_identity_failure_is_safe_on_all_methods(tmp_path, damage):
    s, store, path, a = migrated(tmp_path)
    config, manifest = declarations()
    created = stage(s, a, config, manifest)
    fixture = Path(json.loads(path.read_bytes())["control"]["fixtures"][0]["test_database_path"])
    if damage == "symlink":
        original = fixture.with_suffix(".old")
        fixture.rename(original)
        fixture.symlink_to(original)
    elif damage == "writable":
        fixture.chmod(0o666)
    else:
        new = fixture.with_suffix(".new")
        new.write_bytes(fixture.read_bytes())
        os.replace(new, fixture)
    for result in (stage(s, a, config, manifest), s.read_staged(stage_id=created.stage_id), s.migrate_stage()):
        assert result.reason == "ADMIN_UNAVAILABLE"
    if damage != "replacement":
        with pytest.raises(TrustStageInitializationError):
            TrustStageService.open_experiment(bootstrap_path=str(path))


def test_partial_and_unknown_migration_schema_fail_without_repair(tmp_path):
    s, store, _, _ = setup_experiment(tmp_path)
    with store.locked() as conn:
        conn.execute("CREATE TABLE trust_stage_candidates(fake TEXT)")
    before = store.db_path.read_bytes()
    assert s.migrate_stage().reason == "CAPABILITY_UNAVAILABLE"
    assert store.db_path.read_bytes() == before


def test_migration_fault_rolls_back_ddl(tmp_path, monkeypatch):
    s, store, _, _ = setup_experiment(tmp_path)

    def crash(point):
        if point == "migration_before_commit":
            raise RuntimeError("owned test interruption")

    monkeypatch.setattr(s, "_checkpoint", crash)
    with pytest.raises(RuntimeError):
        s.migrate_stage()
    with store.locked(readonly=True) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='trust_stage_candidates'").fetchone()


def test_replay_does_not_select_blob_columns(tmp_path, monkeypatch):
    from contextlib import contextmanager

    s, store, _, a = migrated(tmp_path)
    config, manifest = declarations()
    stage(s, a, config, manifest)
    statements = []
    original = s._store.locked

    @contextmanager
    def traced(*args, **kwargs):
        with original(*args, **kwargs) as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    monkeypatch.setattr(s._store, "locked", traced)
    assert stage(s, a, config, manifest).status == "replayed_unverified"
    selects = [
        sql.lower()
        for sql in statements
        if sql.lower().startswith("select") and "from trust_stage_candidates" in sql.lower()
    ]
    assert selects and all(
        "config_canonical" not in sql and "manifest_canonical" not in sql and "select *" not in sql for sql in selects
    )


def test_inherited_service_rejected_in_fork(tmp_path):
    s, _, _, _ = migrated(tmp_path)
    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_fd)
            result = s.migrate_stage()
            os.write(write_fd, result.reason.encode())
        finally:
            os._exit(0)
    os.close(write_fd)
    try:
        import select

        assert select.select([read_fd], [], [], 5)[0]
        assert os.read(read_fd, 128) == b"ADMIN_UNAVAILABLE"
    finally:
        os.close(read_fd)
        os.waitpid(pid, 0)


_WORKER = """import json,os,signal,sys,time
from dataclasses import asdict
from pathlib import Path
from strata_memory.control.trust_stage import TrustStageService
s=TrustStageService.open_experiment(bootstrap_path=sys.argv[1])
a=json.loads(Path(sys.argv[2]).read_text())
config=Path(sys.argv[3]).read_bytes();manifest=Path(sys.argv[4]).read_bytes()
if sys.argv[6]!='none':
 def stop(point):
  if point==sys.argv[6]:
   print('kill-point:'+point,flush=True)
   os.kill(os.getpid(),signal.SIGKILL)
 s._checkpoint=stop
if sys.argv[7]!='none':
 while not Path(sys.argv[7]).exists():time.sleep(.005)
r=s.stage(config_bytes=config,manifest_bytes=manifest,expected_activation_id=a['activation_id'],expected_activation_generation=a['activation_generation'],request_key=sys.argv[5])
print(json.dumps(asdict(r),sort_keys=True),flush=True)
"""


def worker_args(root, bootstrap, authority, config, manifest, key, *, kill="none", barrier="none"):
    import sys

    run = root / str(uuid4())
    run.mkdir()
    for name, value in [("authority", authority), ("config", config), ("manifest", manifest)]:
        (run / name).write_bytes(encoded(value))
    return [
        sys.executable,
        "-c",
        _WORKER,
        str(bootstrap),
        str(run / "authority"),
        str(run / "config"),
        str(run / "manifest"),
        key,
        kill,
        str(barrier),
    ]


@pytest.mark.parametrize("kill", ["stage_before_commit", "stage_after_commit"])
def test_real_commit_kill_and_idempotent_retry(tmp_path, kill):
    import subprocess

    s, store, bootstrap, a = migrated(tmp_path)
    config, manifest = declarations()
    result = subprocess.run(
        worker_args(tmp_path, bootstrap, a, config, manifest, "key", kill=kill),
        capture_output=True,
        text=True,
        timeout=15,
    )
    print(result.stdout.strip())
    assert result.returncode == -9 and result.stdout.strip() == "kill-point:" + kill
    with store.locked() as conn:
        rows = conn.execute("SELECT stage_id FROM trust_stage_candidates").fetchall()
        audits = conn.execute("SELECT count(*) FROM trust_stage_audit").fetchone()[0]
    expected = 0 if kill == "stage_before_commit" else 1
    assert len(rows) == audits == expected
    retry = stage(s, a, config, manifest)
    assert retry.status == ("staged_unverified" if not expected else "replayed_unverified")
    if expected:
        assert retry.stage_id == rows[0]["stage_id"]


def run_pair(arguments, barrier):
    import subprocess

    children = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for args in arguments]
    try:
        barrier.touch()
        results = []
        for child in children:
            stdout, stderr = child.communicate(timeout=20)
            assert child.returncode == 0, (stdout, stderr)
            results.append(json.loads(stdout))
        return results
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=5)


@pytest.mark.parametrize("same_payload", [True, False])
def test_two_process_key_race(tmp_path, same_payload):
    _, store, bootstrap, a = migrated(tmp_path)
    config, manifest = declarations()
    other = copy.deepcopy(manifest)
    if not same_payload:
        other["release_id"] = str(uuid4())
    barrier = tmp_path / "go"
    results = run_pair(
        [worker_args(tmp_path, bootstrap, a, config, m, "key", barrier=barrier) for m in (manifest, other)], barrier
    )
    assert sum(r["status"] == "staged_unverified" for r in results) == 1
    if same_payload:
        assert {r["status"] for r in results} == {"staged_unverified", "replayed_unverified"} and len(
            {r["stage_id"] for r in results}
        ) == 1
    else:
        assert any(r.get("reason") == "KEY_CONFLICT" for r in results)
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM trust_stage_audit").fetchone()[0] == 1


def test_two_process_count_quota_race(tmp_path):
    s, store, bootstrap, a = migrated(tmp_path)
    config, manifest = declarations()
    stage(s, a, config, manifest)
    with store.locked() as conn:
        original = dict(conn.execute("SELECT * FROM trust_stage_candidates").fetchone())
        for index in range(998):
            row = dict(
                original, stage_id=str(uuid4()), release_id=str(uuid4()), request_key_digest=sha(str(index).encode())
            )
            declaration = dict(manifest, release_id=row["release_id"])
            row["manifest_canonical"] = encoded(declaration)
            row["manifest_sha256"] = sha(row["manifest_canonical"])
            row["manifest_raw_sha256"] = row["manifest_sha256"]
            conn.execute(
                "INSERT INTO trust_stage_candidates(" + ",".join(row) + ") VALUES(" + ",".join("?" for _ in row) + ")",
                tuple(row.values()),
            )
    barrier = tmp_path / "go"
    manifests = [dict(manifest, release_id=str(uuid4())) for _ in range(2)]
    results = run_pair(
        [
            worker_args(tmp_path, bootstrap, a, config, m, "race-" + str(i), barrier=barrier)
            for i, m in enumerate(manifests)
        ],
        barrier,
    )
    assert sum(r["status"] == "staged_unverified" for r in results) == 1
    assert sum(r.get("reason") == "LIMIT_EXCEEDED" for r in results) == 1
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM trust_stage_candidates").fetchone()[0] == 1000


def test_two_process_byte_quota_race(tmp_path):
    # This is a fixed 64MiB correctness boundary, not a throughput benchmark.
    s, store, bootstrap, a = migrated(tmp_path)
    config, manifest = declarations()
    stage(s, a, config, manifest)
    large = copy.deepcopy(manifest)
    for index in range(1000):
        source = copy.deepcopy(manifest["sources"][0])
        source.update(source_id=f"z{index:04}", document_id="d" * 128, path=f"docs/{index:04}/" + ("p" * 498))
        large["sources"].append(source)
    config_bytes = encoded(config)
    sample = encoded(large)
    per_row = len(config_bytes) + len(sample)
    with store.locked() as conn:
        original = dict(conn.execute("SELECT * FROM trust_stage_candidates").fetchone())
        initial = len(original["config_canonical"]) + len(original["manifest_canonical"])
        count = (67108864 - initial) // per_row - 1
        assert 1 < count < 998
        for index in range(count):
            row = dict(
                original,
                stage_id=str(uuid4()),
                release_id=str(uuid4()),
                request_key_digest=sha(("bytes-" + str(index)).encode()),
            )
            canonical = encoded(dict(large, release_id=row["release_id"]))
            row.update(manifest_canonical=canonical, manifest_sha256=sha(canonical), manifest_raw_sha256=sha(canonical))
            conn.execute(
                "INSERT INTO trust_stage_candidates(" + ",".join(row) + ") VALUES(" + ",".join("?" for _ in row) + ")",
                tuple(row.values()),
            )
        used = conn.execute(
            "SELECT sum(length(config_canonical)+length(manifest_canonical)) FROM trust_stage_candidates"
        ).fetchone()[0]
        assert per_row <= 67108864 - used < 2 * per_row
    barrier = tmp_path / "byte-go"
    manifests = [dict(large, release_id=str(uuid4())) for _ in range(2)]
    results = run_pair(
        [
            worker_args(tmp_path, bootstrap, a, config, m, "byte-race-" + str(i), barrier=barrier)
            for i, m in enumerate(manifests)
        ],
        barrier,
    )
    assert sum(r["status"] == "staged_unverified" for r in results) == 1, results
    assert sum(r.get("reason") == "LIMIT_EXCEEDED" for r in results) == 1, results
    with store.locked(readonly=True) as conn:
        assert (
            conn.execute(
                "SELECT sum(length(config_canonical)+length(manifest_canonical)) FROM trust_stage_candidates"
            ).fetchone()[0]
            <= 67108864
        )


@pytest.mark.parametrize("case", ["raw_config", "raw_manifest", "string", "depth", "integer", "expired_deadline"])
def test_resource_boundaries(tmp_path, monkeypatch, case):
    from strata_memory.control import trust_stage as t

    s, store, _, a = migrated(tmp_path)
    config, manifest = declarations()
    cr, mr = encoded(config), encoded(manifest)
    if case == "raw_config":
        cr = b" " * (1048576 + 1)
    elif case == "raw_manifest":
        mr = b" " * (8388608 + 1)
    elif case == "string":
        cr = b'{"x":"' + b"x" * 4097 + b'"}'
    elif case == "depth":
        cr = b"[" * 17 + b"]" * 17
    elif case == "integer":
        cr = b'{"x":9223372036854775808}'
    else:
        original = t._Budget.__init__

        def expired(self):
            original(self)
            self.end = -1

        monkeypatch.setattr(t._Budget, "__init__", expired)
    result = s.stage(
        config_bytes=cr,
        manifest_bytes=mr,
        expected_activation_id=a["activation_id"],
        expected_activation_generation=a["activation_generation"],
        request_key="key",
    )
    assert result.reason == "LIMIT_EXCEEDED"
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM trust_stage_candidates").fetchone()[0] == 0


def test_read_refuses_other_admin_binding_and_unknown_schema(tmp_path):
    s, store, path, a = migrated(tmp_path)
    config, manifest = declarations()
    created = stage(s, a, config, manifest)
    raw = json.loads(path.read_bytes())
    raw["admin_id"] = "other"
    path.write_bytes(encoded(raw))
    other = TrustStageService.open_experiment(bootstrap_path=str(path))
    assert other.read_staged(stage_id=created.stage_id).reason == "ADMIN_UNAVAILABLE"
    with store.locked() as conn:
        conn.execute("ALTER TABLE trust_stage_audit ADD COLUMN unexpected TEXT")
    assert other.migrate_stage().reason == "CAPABILITY_UNAVAILABLE"


def test_cli_rejects_missing_experimental_flag_without_opening_bootstrap(tmp_path, capsys):
    try:
        cli = importlib.import_module("strata_memory.control.trust_cli")
    except ModuleNotFoundError:
        pytest.fail("S2 CLI not implemented")
    assert cli.main(["migrate-stage", "--bootstrap", str(tmp_path / "missing-secret")]) == 2
    output = capsys.readouterr()
    assert output.out == '{"status":"unavailable"}\n'
    assert "missing-secret" not in output.out + output.err
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("marker", ["trust_stage_candidates", "trust_stage_audit"])
def test_staging_marker_disallows_legacy_downgrade(tmp_path, marker):
    path = tmp_path / "registry.db"
    registry = ProjectAccessRegistry(path)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE " + marker + "(id TEXT)")
    with pytest.raises(ValueError, match="Controlled registry"):
        ProjectAccessRegistry.open_existing(path)
    with pytest.raises(ValueError, match="Controlled registry"):
        with registry._conn():
            pytest.fail("downgraded staging registry")


def test_cli_input_limit_checked_before_read(tmp_path, monkeypatch):
    from strata_memory.control import trust_cli as cli

    path = tmp_path / "oversized.json"
    path.write_bytes(b"x" * 17)

    def forbidden_read(*args):
        pytest.fail("oversized input reached read")

    monkeypatch.setattr(cli.os, "read", forbidden_read)
    with pytest.raises(ValueError):
        cli._read_limited(path, 16)


def test_cli_refuses_symbolic_input_and_accepts_bounded_regular_file(tmp_path):
    from strata_memory.control import trust_cli as cli

    path = tmp_path / "source.json"
    path.write_bytes(b"{}")
    path.chmod(0o600)
    assert cli._read_limited(path, 2) == b"{}"
    alias = tmp_path / "alias.json"
    alias.symlink_to(path)
    with pytest.raises(OSError):
        cli._read_limited(alias, 2)


def test_cli_unknown_arguments_do_not_echo_private_path(capsys):
    from strata_memory.control import trust_cli as cli

    assert cli.main(["stage", "--bootstrap", "private-admin", "--unknown-secret-argument"]) == 2
    result = capsys.readouterr()
    assert result.out == '{"status":"unavailable"}\n' and result.err == ""


def test_real_admin_cli_migrate_stage_and_read(tmp_path, capsys):
    from strata_memory.control import trust_cli as cli

    _, store, bootstrap, authority = setup_experiment(tmp_path)
    common = ["--experimental", "--bootstrap", str(bootstrap)]
    assert cli.main(["migrate-stage", *common]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "migrated"
    config, manifest = declarations()
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    assert (
        cli.main(
            [
                "stage",
                *common,
                "--config",
                str(config_path),
                "--manifest",
                str(manifest_path),
                "--expected-activation-id",
                authority["activation_id"],
                "--expected-activation-generation",
                str(authority["activation_generation"]),
                "--request-key",
                "cli-fixture",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "staged_unverified" and result["decision_authenticated"] is False
    assert cli.main(["read-staged", *common, "--stage-id", result["stage_id"]]) == 0
    stored = json.loads(capsys.readouterr().out)
    assert stored["coverage_evaluated"] is False
    assert json.loads(stored["config_utf8"]) == config
    assert json.loads(stored["manifest_utf8"]) == manifest


def test_cli_fifo_without_writer_is_rejected_without_blocking(tmp_path):
    import subprocess
    import sys

    _, _, bootstrap, authority = setup_experiment(tmp_path)
    fifo = tmp_path / "private-fifo"
    os.mkfifo(fifo, 0o600)
    argv = [
        sys.executable,
        "-m",
        "strata_memory.control.trust_cli",
        "stage",
        "--experimental",
        "--bootstrap",
        str(bootstrap),
        "--config",
        str(fifo),
        "--manifest",
        str(tmp_path / "unused"),
        "--expected-activation-id",
        authority["activation_id"],
        "--expected-activation-generation",
        str(authority["activation_generation"]),
        "--request-key",
        "fifo-fixture",
    ]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=3)
    assert result.returncode == 2
    assert result.stdout == '{"status":"unavailable"}\n'
    assert result.stderr == ""
