"""Scoped S2-B1 policy adoption; no release or business-decision authentication."""

import copy
import json
import os
import sqlite3
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from test_s2_stage import declarations, encoded, migrated, sha, stage

from strata_memory.control import contracts as c
from strata_memory.control.service import ControlService
from strata_memory.control.trust_config import TrustConfigService
from strata_memory.control.trust_stage import TrustStageService
from strata_memory.governance.project_access import ProjectAccessRegistry


def valid_declarations():
    config, manifest = declarations()
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    end = (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    config.update(valid_from=start, valid_until=end)
    for row in config["maintainers"]:
        row.update(valid_from=start, valid_until=end)
    for row in manifest["approvals"]:
        row.update(valid_from=start, valid_until=end)
    manifest["config_sha256"] = sha(encoded(config))
    return config, manifest


def setup_config(tmp_path):
    stages, store, bootstrap, authority = migrated(tmp_path)
    service = TrustConfigService.open_experiment(bootstrap_path=str(bootstrap))
    config, manifest = valid_declarations()
    created = stage(stages, authority, config, manifest)
    assert created.status == "staged_unverified"
    return service, stages, store, bootstrap, authority, created, config, manifest


def publish(service, a, created, *, trust=1, revision=None, key="publish"):
    return service.publish_config(
        stage_id=created.stage_id,
        expected_activation_id=a["activation_id"],
        expected_activation_generation=a["activation_generation"],
        expected_trust_revision=trust,
        expected_config_revision=revision,
        request_key=key,
    )


def test_explicit_config_migration_publish_read_and_stage_compatibility(tmp_path):
    service, stages, store, bootstrap, a, created, config, manifest = setup_config(tmp_path)
    before = store.db_path.read_bytes()
    assert publish(service, a, created).reason == "CAPABILITY_UNAVAILABLE"
    assert store.db_path.read_bytes() == before
    assert service.migrate_config().status == "migrated"
    assert service.migrate_config().status == "already_present"
    result = publish(service, a, created)
    assert result.status == "configured" and result.trust_revision == 2 and result.approval_config_revision == 1
    assert (
        result.authentication == "local_admin_policy"
        and result.trust_state == "configured"
        and result.release_available is False
    )
    before = store.db_path.read_bytes()
    read = service.read_current_config(binding_id="b")
    assert (
        read.status == "configured_snapshot"
        and read.config_bytes == encoded(config)
        and read.publication_id == result.publication_id
    )
    assert store.db_path.read_bytes() == before
    assert stages.read_staged(stage_id=created.stage_id).decision_authenticated is False
    reopened = TrustStageService.open_experiment(bootstrap_path=str(bootstrap))
    assert reopened.migrate_stage().status == "already_present"
    newmanifest = dict(manifest, release_id=str(uuid4()))
    assert stage(reopened, a, config, newmanifest, "next-stage").status == "staged_unverified"
    with store.locked(readonly=True) as conn:
        row = conn.execute("SELECT * FROM control_bindings").fetchone()
        assert row["registration_revision"] is None and row["release_id"] is None
        assert row["canonical_epoch"] == row["deletion_epoch"] == row["graph_epoch"] == row["policy_revision"] == 1
        assert conn.execute("SELECT count(*) FROM trust_config_audit").fetchone()[0] == 1


def test_replay_cas_and_republication_are_separate(tmp_path):
    service, _, store, _, a, created, _, _ = setup_config(tmp_path)
    service.migrate_config()
    first = publish(service, a, created)
    replay = publish(service, a, created)
    assert replay.status == "replayed_configured" and replay.publication_id == first.publication_id
    assert publish(service, a, created, trust=2, revision=1).reason == "KEY_CONFLICT"
    assert publish(service, a, created, key="new").reason == "STATE_CHANGED"
    second = publish(service, a, created, trust=2, revision=1, key="new")
    assert second.approval_config_revision == 2 and second.trust_revision == 3
    assert publish(service, a, created).reason == "STATE_CHANGED"
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM trust_config_objects").fetchone()[0] == 1


@pytest.mark.parametrize("case", ["expired", "future"])
def test_configuration_time_not_stage_success_controls_publication(tmp_path, case):
    stages, store, path, a = migrated(tmp_path)
    service = TrustConfigService.open_experiment(bootstrap_path=str(path))
    service.migrate_config()
    config, manifest = declarations()
    if case == "future":
        start = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        end = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        config.update(valid_from=start, valid_until=end)
        for row in config["maintainers"]:
            row.update(valid_from=start, valid_until=end)
        for row in manifest["approvals"]:
            row.update(valid_from=start, valid_until=end)
        manifest["config_sha256"] = sha(encoded(config))
    created = stage(stages, a, config, manifest)
    assert created.status == "staged_unverified"
    assert publish(service, a, created).reason == "CONFIG_EXPIRED"
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT trust_revision FROM control_bindings").fetchone()[0] == 1


def test_earlier_control_context_becomes_stale(tmp_path):
    service, _, store, path, a, created, _, _ = setup_config(tmp_path)
    service.migrate_config()
    raw = json.loads(path.read_bytes())["control"]
    fixtures = tuple(c.SyntheticInstanceFixture(**f) for f in raw["fixtures"])
    deployment = c.ExperimentDeployment(**{**raw, "fixtures": fixtures})
    control = ControlService.for_experiment(deployment=deployment)
    opened = control.begin_context(
        credential_token="fixture-token",
        operation="get",
        requested_scope=c.ScopeKey("", "u", "b", "p", "m", None),
        use=c.UseRequest("control_only", "control.inspect/1", "", None, c.NotApplicable(), c.NotApplicable(), 30000),
    )
    assert hasattr(opened, "context")
    assert publish(service, a, created).status == "configured"
    assert control.revalidate(context=opened.context, expected=opened.snapshot.versions, phase="read").status == "stale"
    new = control.begin_context(
        credential_token="fixture-token",
        operation="get",
        requested_scope=c.ScopeKey("", "u", "b", "p", "m", None),
        use=c.UseRequest("control_only", "control.inspect/1", "", None, c.NotApplicable(), c.NotApplicable(), 30000),
    )
    assert new.snapshot.versions.trust_state == "configured" and new.snapshot.versions.approval_config_revision == 1


def test_new_activation_needs_new_stage_and_explicit_head_replacement(tmp_path):
    service, stages, store, _, a, created, config, manifest = setup_config(tmp_path)
    service.migrate_config()
    publish(service, a, created)
    new = store.activate()
    assert service.read_current_config(binding_id="b").reason == "STATE_CHANGED"
    assert publish(service, new, created, trust=2, revision=1, key="restored").reason == "STATE_CHANGED"
    fresh = stage(stages, new, config, dict(manifest, release_id=str(uuid4())), "fresh")
    result = publish(service, new, fresh, trust=2, revision=1, key="restored")
    assert result.status == "configured" and result.approval_config_revision == 2
    assert service.read_current_config(binding_id="b").activation_id == new["activation_id"]


def test_other_bootstrap_admin_cannot_read_or_adopt_existing_stage(tmp_path):
    service, _, store, path, a, created, _, _ = setup_config(tmp_path)
    service.migrate_config()
    publish(service, a, created)
    data = json.loads(path.read_bytes())
    data["admin_id"] = "another"
    path.write_bytes(encoded(data))
    other = TrustConfigService.open_experiment(bootstrap_path=str(path))
    assert other.read_current_config(binding_id="b").reason == "ADMIN_UNAVAILABLE"
    assert publish(other, a, created, trust=2, revision=1, key="other").reason == "ADMIN_UNAVAILABLE"


def test_half_migration_is_not_repaired(tmp_path):
    service, _, store, _, _, _, _, _ = setup_config(tmp_path)
    with store.locked() as conn:
        conn.execute("CREATE TABLE trust_config_objects(fake TEXT)")
    before = store.db_path.read_bytes()
    assert service.migrate_config().reason == "CAPABILITY_UNAVAILABLE"
    assert store.db_path.read_bytes() == before


@pytest.mark.parametrize("method", ["publish", "read"])
@pytest.mark.parametrize("change", ["expired", "bootstrap"])
def test_last_check_rejects_late_expiry_or_admin_change(tmp_path, monkeypatch, method, change):
    from strata_memory.control import trust_config as module

    service, _, store, path, a, created, config, _ = setup_config(tmp_path)
    service.migrate_config()
    if method == "read":
        assert publish(service, a, created).status == "configured"
    before = store.db_path.read_bytes()

    class LateClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.strptime(config["valid_until"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                tzinfo=timezone.utc
            ) + timedelta(seconds=1)

    def change_late(point):
        if point in ("publish_before_commit", "read_before_return"):
            if change == "expired":
                monkeypatch.setattr(module, "datetime", LateClock)
            else:
                path.write_bytes(path.read_bytes() + b" ")

    monkeypatch.setattr(service, "_checkpoint", change_late)
    result = publish(service, a, created) if method == "publish" else service.read_current_config(binding_id="b")
    assert result.reason == ("CONFIG_EXPIRED" if change == "expired" else "ADMIN_UNAVAILABLE")
    assert store.db_path.read_bytes() == before


@pytest.mark.parametrize("damage", ["object_blob", "object_interval", "head_revision", "unknown_schema"])
def test_corruption_fails_without_repair(tmp_path, damage):
    service, _, store, _, a, created, _, _ = setup_config(tmp_path)
    service.migrate_config()
    publish(service, a, created)
    with store.locked() as conn:
        if damage == "object_blob":
            conn.execute("UPDATE trust_config_objects SET config_canonical=?", (b"{}",))
        elif damage == "object_interval":
            conn.execute("UPDATE trust_config_objects SET valid_until='2099-01-01T00:00:00.000000Z'")
        elif damage == "head_revision":
            conn.execute("UPDATE trust_config_publications SET trust_revision=9")
        else:
            conn.execute("ALTER TABLE trust_config_heads ADD COLUMN unknown TEXT")
    before = store.db_path.read_bytes()
    assert service.read_current_config(binding_id="b").status == "unavailable"
    assert store.db_path.read_bytes() == before


def test_active_state_and_overflow_reject_without_reset(tmp_path):
    service, _, store, _, a, created, _, _ = setup_config(tmp_path)
    service.migrate_config()
    with store.locked() as conn:
        conn.execute(
            "UPDATE control_bindings SET "
            "trust_state='active',approval_config_revision=1,registration_revision=1,approval_revision=1,conflict_revision=1,release_id=?,release_manifest_digest=?",
            (str(uuid4()), "a" * 64),
        )
    assert publish(service, a, created).reason == "CAPABILITY_UNAVAILABLE"
    with store.locked() as conn:
        conn.execute(
            "UPDATE control_bindings SET "
            "trust_state='unconfigured',approval_config_revision=NULL,registration_revision=NULL,approval_revision=NULL,conflict_revision=NULL,release_id=NULL,release_manifest_digest=NULL,trust_revision=?",
            (2**63 - 1,),
        )
    before = store.db_path.read_bytes()
    assert publish(service, a, created, trust=2**63 - 1).reason == "STATE_CHANGED"
    assert store.db_path.read_bytes() == before


def test_migration_transaction_rollback_and_readonly_schema_compatibility(tmp_path, monkeypatch):
    service, stages, store, _, _, created, _, _ = setup_config(tmp_path)

    def crash(point):
        if point == "migration_before_commit":
            raise RuntimeError("owned fault")

    monkeypatch.setattr(service, "_checkpoint", crash)
    with pytest.raises(RuntimeError):
        service.migrate_config()
    with store.locked(readonly=True) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'trust_config_%'").fetchone()
    assert stages.read_staged(stage_id=created.stage_id).status == "stored_unverified"


_WORKER = """import json,os,signal,sys,time
from dataclasses import asdict
from pathlib import Path
from strata_memory.control.trust_config import TrustConfigService
s=TrustConfigService.open_experiment(bootstrap_path=sys.argv[1])
request=json.loads(Path(sys.argv[2]).read_text())
if sys.argv[3]!='none':
 def stop(point):
  if point==sys.argv[3]:
   print('kill-point:'+point,flush=True)
   os.kill(os.getpid(),signal.SIGKILL)
 s._checkpoint=stop
if sys.argv[4]!='none':
 while not Path(sys.argv[4]).exists():time.sleep(.005)
result=s.publish_config(**request)
print(json.dumps(asdict(result),sort_keys=True),flush=True)
"""


def request_for(a, created, *, trust=1, revision=None, key="publish"):
    return dict(
        stage_id=created.stage_id,
        expected_activation_id=a["activation_id"],
        expected_activation_generation=a["activation_generation"],
        expected_trust_revision=trust,
        expected_config_revision=revision,
        request_key=key,
    )


def worker_args(tmp_path, bootstrap, request, *, kill="none", barrier="none"):
    import sys

    path = tmp_path / (str(uuid4()) + ".json")
    path.write_bytes(encoded(request))
    return [sys.executable, "-c", _WORKER, str(bootstrap), str(path), kill, str(barrier)]


@pytest.mark.parametrize("point", ["publish_before_commit", "publish_after_commit"])
def test_real_commit_kill_is_atomic_and_retry_not_incremented_twice(tmp_path, point):
    import subprocess

    service, _, store, path, a, created, _, _ = setup_config(tmp_path)
    service.migrate_config()
    process = subprocess.run(
        worker_args(tmp_path, path, request_for(a, created), kill=point), capture_output=True, text=True, timeout=15
    )
    print(process.stdout.strip())
    assert process.returncode == -9 and process.stdout.strip() == "kill-point:" + point
    with store.locked() as conn:
        counts = [
            conn.execute("SELECT count(*) FROM " + table).fetchone()[0]
            for table in (
                "trust_config_objects",
                "trust_config_publications",
                "trust_config_heads",
                "trust_config_operations",
                "trust_config_audit",
            )
        ]
        before = conn.execute("SELECT approval_config_revision,trust_revision FROM control_bindings").fetchone()
    committed = point == "publish_after_commit"
    assert counts == [int(committed)] * 5
    assert tuple(before) == ((1, 2) if committed else (None, 1))
    retry = publish(service, a, created)
    assert (
        retry.status == ("replayed_configured" if committed else "configured") and retry.approval_config_revision == 1
    )


@pytest.mark.parametrize("same", [True, False])
def test_two_process_same_key_publication(tmp_path, same):
    from test_s2_stage import run_pair

    service, stages, store, path, a, created, config, manifest = setup_config(tmp_path)
    service.migrate_config()
    other = created if same else stage(stages, a, config, dict(manifest, release_id=str(uuid4())), "other-stage")
    barrier = tmp_path / "go"
    results = run_pair(
        [worker_args(tmp_path, path, request_for(a, item), barrier=barrier) for item in (created, other)], barrier
    )
    assert sum(row["status"] == "configured" for row in results) == 1
    if same:
        assert {row["status"] for row in results} == {"configured", "replayed_configured"} and len(
            {row["publication_id"] for row in results}
        ) == 1
    else:
        assert sum(row.get("reason") == "KEY_CONFLICT" for row in results) == 1
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM trust_config_publications").fetchone()[0] == 1


def test_restored_database_requires_new_activation_and_new_stage(tmp_path):
    service, stages, store, _, a, created, config, manifest = setup_config(tmp_path)
    service.migrate_config()
    publish(service, a, created)
    old_database = store.db_path.read_bytes()
    publish(service, a, created, trust=2, revision=1, key="later")
    store.activate()
    store.db_path.write_bytes(old_database)
    assert service.read_current_config(binding_id="b").status == "unavailable"
    new = store.activate()
    assert service.read_current_config(binding_id="b").reason == "STATE_CHANGED"
    fresh = stage(stages, new, config, dict(manifest, release_id=str(uuid4())), "new-era")
    result = publish(service, new, fresh, trust=2, revision=1, key="new-era")
    assert (
        result.status == "configured"
        and result.approval_config_revision == 2
        and result.activation_id != a["activation_id"]
    )


def two_bindings(tmp_path):
    from strata_memory.control.store import LEGACY_DDL, ControlStore

    root = tmp_path / "two"
    root.mkdir(mode=0o700)
    db = root / "registry.db"
    authority_id = str(uuid4())
    fixtures = []
    with sqlite3.connect(db) as conn:
        for sql in LEGACY_DDL:
            conn.execute(sql)
        for number in (1, 2):
            palace = root / ("palace" + str(number))
            (palace / "truth").mkdir(parents=True)
            target = palace / "truth/strata.db"
            target.write_bytes(b"isolated fixture")
            conn.execute(
                "INSERT INTO bindings VALUES(?,?,?,?,?,?,?,?)",
                (
                    f"b{number}",
                    f"p{number}",
                    f"m{number}",
                    "",
                    "u",
                    str(palace),
                    '["get"]',
                    datetime.now(timezone.utc).timestamp() + 3600,
                ),
            )
            conn.execute(
                "INSERT INTO credentials VALUES(?,?,?,?,0)",
                (
                    sha(("token" + str(number)).encode()),
                    f"b{number}",
                    '["get"]',
                    datetime.now(timezone.utc).timestamp() + 3600,
                ),
            )
            fixtures.append(c.SyntheticInstanceFixture(authority_id, f"b{number}", str(uuid4()), str(target)))
    store = ControlStore(db, root / "activation", root / "lock")
    a = store.migrate_experiment(tuple(fixtures))
    deployment = c.ExperimentDeployment(
        str(db),
        str(store.activation_path),
        str(store.lock_path),
        tuple(fixtures),
        c.digest("synthetic_fixtures", tuple(fixtures)),
    )
    bootstrap = root / "bootstrap"
    bootstrap.write_bytes(
        encoded(
            dict(
                schema=1, admin_id="admin", admin_uid=os.getuid(), control=asdict(deployment), max_staged_bytes=67108864
            )
        )
    )
    bootstrap.chmod(0o600)
    stages = TrustStageService.open_experiment(bootstrap_path=str(bootstrap))
    stages.migrate_stage()
    service = TrustConfigService.open_experiment(bootstrap_path=str(bootstrap))
    service.migrate_config()
    entries = []
    for number in (1, 2):
        config, manifest = valid_declarations()
        scope = dict(config["scope"], binding_id=f"b{number}", project_id=f"p{number}", memory_space_id=f"m{number}")
        config["scope"] = scope
        manifest["scope"] = scope
        manifest["config_sha256"] = sha(encoded(config))
        created = stage(stages, a, config, manifest, f"stage-{number}")
        assert created.status == "staged_unverified"
        result = publish(service, a, created, key=f"publish-{number}")
        assert result.status == "configured"
        entries.append((created, config, manifest, result))
    return service, stages, store, bootstrap, a, entries


def test_real_row_quota_race_across_bindings(tmp_path):
    from test_s2_stage import run_pair

    service, _, store, path, a, entries = two_bindings(tmp_path)
    created = entries[0][0]
    with store.locked() as conn:
        base = dict(conn.execute("SELECT * FROM trust_config_publications WHERE binding_id='b1'").fetchone())
        for revision in range(2, 999):
            row = dict(
                base, publication_id=str(uuid4()), approval_config_revision=revision, trust_revision=revision + 1
            )
            conn.execute(
                "INSERT INTO trust_config_publications("
                + ",".join(row)
                + ") VALUES("
                + ",".join("?" for _ in row)
                + ")",
                tuple(row.values()),
            )
            req = request_for(a, created, trust=revision, revision=revision - 1, key="seed-" + str(revision))
            digest_request = {key: value for key, value in req.items() if key != "request_key"}
            digest_request["schema"] = "strata.trust-config-request/1"
            conn.execute(
                "INSERT INTO trust_config_operations VALUES(?,?,?,?,?,?,?)",
                (
                    row["authority_id"],
                    row["activation_id"],
                    "b1",
                    row["admin_id"],
                    sha(req["request_key"].encode()),
                    sha(encoded(digest_request)),
                    row["publication_id"],
                ),
            )
            conn.execute(
                "INSERT INTO trust_config_audit VALUES(?,?,?,?,?)",
                (str(uuid4()), row["publication_id"], "config_published", row["admin_id"], row["created_at"]),
            )
        conn.execute("UPDATE trust_config_heads SET publication_id=? WHERE binding_id='b1'", (row["publication_id"],))
        conn.execute(
            "UPDATE control_bindings SET approval_config_revision=998,trust_revision=999 WHERE binding_id='b1'"
        )
        assert conn.execute("SELECT count(*) FROM trust_config_publications").fetchone()[0] == 999
        assert conn.execute("SELECT count(*) FROM trust_config_operations").fetchone()[0] == 999
    barrier = tmp_path / "row-go"
    requests = [
        request_for(a, entries[0][0], trust=999, revision=998, key="race1"),
        request_for(a, entries[1][0], trust=2, revision=1, key="race2"),
    ]
    results = run_pair([worker_args(tmp_path, path, req, barrier=barrier) for req in requests], barrier)
    assert sum(r["status"] == "configured" for r in results) == 1, results
    assert sum(r.get("reason") == "LIMIT_EXCEEDED" for r in results) == 1, results
    with store.locked(readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM trust_config_publications").fetchone()[0] == 1000
        assert conn.execute("SELECT count(*) FROM trust_config_operations").fetchone()[0] == 1000
        assert conn.execute("SELECT count(*) FROM trust_config_audit").fetchone()[0] == 1000


def large_config(config, manifest):
    config = copy.deepcopy(config)
    manifest = copy.deepcopy(manifest)
    config["config_id"] = str(uuid4())
    config["repositories"] = [
        dict(
            repository_id=f"repo{i:03}",
            git_root="/" + str(i).zfill(3) + "x" * 4090,
            commit_algorithm="sha1",
            maintainer_ids=["owner"],
        )
        for i in range(120)
    ]
    config["domains"][0]["repository_ids"] = [row["repository_id"] for row in config["repositories"]]
    manifest["sources"][0]["repository_id"] = "repo000"
    manifest.update(config_id=config["config_id"], config_sha256=sha(encoded(config)), release_id=str(uuid4()))
    return config, manifest


def test_real_object_byte_quota_competition_and_existing_object_reuse(tmp_path):
    from test_s2_stage import run_pair

    service, stages, store, path, a, entries = two_bindings(tmp_path)
    configs = []
    candidates = []
    for index, (_, config, manifest, _) in enumerate(entries):
        config, manifest = large_config(config, manifest)
        configs.append(config)
        created = stage(stages, a, config, manifest, "large-" + str(index))
        assert created.status == "staged_unverified"
        candidates.append(created)
    size = len(encoded(configs[0]))
    assert size == len(encoded(configs[1]))
    # Preseed bounded, valid immutable objects as historical storage fixtures;
    # runtime constants remain 16MiB/1000, not monkeypatched smaller quotas.
    with store.locked() as conn:
        used = conn.execute("SELECT sum(length(config_canonical)) FROM trust_config_objects").fetchone()[0]
        count = (16777216 - used) // size - 1
        assert 1 < count < 1000
        for _ in range(count):
            config = dict(configs[0], config_id=str(uuid4()))
            raw = encoded(config)
            conn.execute(
                "INSERT INTO trust_config_objects VALUES(?,?,?,?,?)",
                (sha(raw), config["config_id"], raw, config["valid_from"], config["valid_until"]),
            )
        used = conn.execute("SELECT sum(length(config_canonical)) FROM trust_config_objects").fetchone()[0]
        assert size <= 16777216 - used < 2 * size
    barrier = tmp_path / "byte-go"
    results = run_pair(
        [
            worker_args(
                tmp_path, path, request_for(a, candidate, trust=2, revision=1, key="bytes-" + str(i)), barrier=barrier
            )
            for i, candidate in enumerate(candidates)
        ],
        barrier,
    )
    assert sum(r["status"] == "configured" for r in results) == 1, results
    assert sum(r.get("reason") == "LIMIT_EXCEEDED" for r in results) == 1, results
    winner = next(i for i, r in enumerate(results) if r["status"] == "configured")
    with store.locked(readonly=True) as conn:
        before = conn.execute("SELECT sum(length(config_canonical)) FROM trust_config_objects").fetchone()[0]
    reused = publish(service, a, candidates[winner], trust=3, revision=2, key="reuse")
    assert reused.status == "configured"
    with store.locked(readonly=True) as conn:
        assert (
            conn.execute("SELECT sum(length(config_canonical)) FROM trust_config_objects").fetchone()[0]
            == before
            <= 16777216
        )


def test_same_activation_generation_corruption_is_not_historical_restore(tmp_path):
    service, stages, store, _, _, _, config, manifest = setup_config(tmp_path)
    service.migrate_config()
    a = store.activate()
    created = stage(stages, a, config, dict(manifest, release_id=str(uuid4())), "era2")
    publish(service, a, created)
    with store.locked() as conn:
        conn.execute("UPDATE trust_config_publications SET activation_generation=1")
    assert publish(service, a, created, trust=2, revision=1, key="cannot-repair").reason == "STATE_CHANGED"


@pytest.mark.parametrize(
    "marker",
    [
        "trust_config_objects",
        "trust_config_publications",
        "trust_config_heads",
        "trust_config_operations",
        "trust_config_audit",
    ],
)
def test_b1_reserved_markers_block_legacy_connections(tmp_path, marker):
    path = tmp_path / "registry.db"
    registry = ProjectAccessRegistry(path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE " + marker + "(id TEXT)")
    with pytest.raises(ValueError, match="Controlled registry"):
        ProjectAccessRegistry.open_existing(path)
    with pytest.raises(ValueError, match="Controlled registry"):
        with registry._conn():
            pytest.fail("B1 marker allowed a legacy connection")
