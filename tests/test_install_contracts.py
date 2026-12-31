"""Install acceptance failures must remain visible; migration must preserve old data."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_runner_refuses_existing_output(tmp_path):
    marker = tmp_path / "keep"
    marker.write_text("untouched")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/accept_install/run.py"),
            "--python",
            sys.executable,
            "--output",
            str(tmp_path),
        ],
        capture_output=True,
    )
    assert result.returncode == 2
    assert b"OUTPUT_EXISTS" in result.stderr
    assert marker.read_text() == "untouched"


def test_failure_dominates_blocked():
    from accept_install.run import result_code

    assert result_code(["pass", "blocked"]) == 2
    assert result_code(["blocked", "fail"]) == 1
    assert result_code(["pass"]) == 0
    assert result_code(["not_tested"]) == 2


def test_guard_blocks_child_and_records_no_text(tmp_path):
    from accept_install.run import guarded_env

    events = tmp_path / "events.jsonl"
    env = guarded_env(tmp_path, events)
    result = subprocess.run(
        [sys.executable, "-c", "import socket; socket.create_connection(('example.invalid', 443))"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "E03_NETWORK_BLOCKED" in result.stderr
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    assert rows and all(set(row) == {"event", "pid"} for row in rows)
    assert "example.invalid" not in events.read_text()


def test_environment_removes_inherited_configuration(tmp_path, monkeypatch):
    from accept_install.run import clean_env

    for key in ["STRATA_API_KEY", "STRATA_PALACE", "PYTHONPATH", "PYTHONHOME", "HF_TOKEN", "HTTP_PROXY"]:
        monkeypatch.setenv(key, "must-not-leak")
    env = clean_env(tmp_path)
    assert not any("must-not-leak" in v for v in env.values())
    assert env["PYTHONNOUSERSITE"] == "1"


def snapshot(path):
    with sqlite3.connect(path) as conn:
        return list(conn.iterdump())


def old_database(path):
    # Frozen synthetic schema-2 surface, independent of current MEMORIES_DDL.
    with sqlite3.connect(path) as conn:
        conn.executescript("""
        CREATE TABLE schema_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO schema_meta VALUES('version','2');
        CREATE TABLE memories (
          id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL DEFAULT '', user_id TEXT NOT NULL,
          session_id TEXT NOT NULL DEFAULT '', memory_type TEXT NOT NULL, fact_claim TEXT NOT NULL,
          summary TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', confidence REAL DEFAULT .5,
          importance REAL DEFAULT .5, emotional_salience REAL DEFAULT 0, content_hash TEXT NOT NULL,
          layer TEXT DEFAULT 'L2', status TEXT DEFAULT 'active', is_negative_schema INTEGER DEFAULT 0,
          is_scratch INTEGER DEFAULT 0, usage_count INTEGER DEFAULT 0, context_tags TEXT DEFAULT '[]',
          room TEXT DEFAULT 'general', ttl_seconds INTEGER, expires_at TEXT, valid_from TEXT, valid_to TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_accessed TEXT,
          source TEXT NOT NULL DEFAULT 'commit_memory');
        CREATE VIRTUAL TABLE memories_fts USING fts5(id UNINDEXED,fact_claim,summary,detail,context_tags,
          content='memories',content_rowid='rowid');
        INSERT INTO memories(id,tenant_id,user_id,memory_type,fact_claim,content_hash,status,source,
          created_at,updated_at,usage_count) VALUES
          ('old-a','t','u','factual_truth','Synthetic violet endpoint uses port 9019.','ha','active','legacy-import',
           '2026-01-01','2026-01-01',7),
          ('old-b','t','u','factual_truth','Synthetic amber endpoint uses port 9020.','hb','archived','manual',
           '2026-01-01','2026-01-01',2);
        INSERT INTO memories_fts(memories_fts) VALUES('rebuild');
        """)


def test_old_schema_preserves_rows_sources_and_search(tmp_path):
    from strata_memory.storage.truth_store import TruthStore

    path = tmp_path / "old.db"
    old_database(path)
    store = TruthStore(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM schema_meta WHERE key='version'").fetchone() == ("5",)
        assert conn.execute("SELECT id,status,source,usage_count FROM memories ORDER BY id").fetchall() == [
            ("old-a", "active", "legacy-import", 7),
            ("old-b", "archived", "manual", 2),
        ]
        assert conn.execute("SELECT id FROM memories_fts WHERE memories_fts MATCH 'violet'").fetchall() == [("old-a",)]
    assert store.fts_search("violet", tenant_id="t", user_id="u")[0]["id"] == "old-a"


def test_failed_schema_upgrade_rolls_back_ddl_and_rows(tmp_path, monkeypatch):
    from strata_memory.storage.truth_store import TruthStore

    path = tmp_path / "old.db"
    old_database(path)
    before = snapshot(path)
    original = TruthStore._migrate_schema

    def fail_after_columns(self, conn):
        original(self, conn)
        raise RuntimeError("injected after ALTER")

    monkeypatch.setattr(TruthStore, "_migrate_schema", fail_after_columns)
    with pytest.raises(RuntimeError, match="injected after ALTER"):
        TruthStore(path)
    assert snapshot(path) == before


def test_future_schema_is_rejected_without_logical_changes(tmp_path):
    from strata_memory.storage.truth_store import TruthStore

    path = tmp_path / "future.db"
    old_database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE schema_meta SET value='999'")
    before = snapshot(path)
    with pytest.raises(ValueError, match="newer"):
        TruthStore(path)
    assert snapshot(path) == before


def test_markdown_migration_preserves_source_and_deduplicates(tmp_path):
    from strata_memory.ops.migrate_v02 import migrate_palace
    from strata_memory.storage.truth_store import TruthStore

    drawer = tmp_path / "wings/users/synthetic/general/2026-01-01.md"
    drawer.parent.mkdir(parents=True)
    drawer.write_text("---\ncategory: fact\n---\nSynthetic violet endpoint uses port 9019.\n")
    original = drawer.read_bytes()
    first = migrate_palace(tmp_path, dry_run=False)
    second = migrate_palace(tmp_path, dry_run=False)
    assert (first.imported, first.errors, second.imported, second.deduped) == (1, 0, 0, 1)
    store = TruthStore(tmp_path / "truth/strata.db")
    with store._conn() as conn:
        assert conn.execute("SELECT source FROM memories").fetchall()[0][0] == "migrate_v02"
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
    assert drawer.read_bytes() == original


def test_markdown_dry_run_does_not_create_database(tmp_path):
    from strata_memory.ops.migrate_v02 import migrate_palace

    report = migrate_palace(tmp_path)
    assert report.dry_run is True
    assert not (tmp_path / "truth/strata.db").exists()


def test_command_timeout_is_failure(tmp_path):
    from accept_install.run import clean_env, command

    row = command(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        cwd=tmp_path,
        env=clean_env(tmp_path),
        log=tmp_path / "timeout.log",
        timeout=0.1,
    )
    assert row["status"] == "fail" and row["exit_code"] == 124
    assert "E03_TIMEOUT" in (tmp_path / "timeout.log").read_text()


def test_missing_dependency_is_explicit_failure(tmp_path):
    # -S disables site-packages in a separate process; the source path only supplies Strata.
    cp = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import strata_memory.config",
            str(ROOT),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert cp.returncode != 0
    assert "No module named 'pydantic'" in cp.stderr


def test_runner_records_missing_interpreter_failure(tmp_path):
    output = tmp_path / "run"
    cp = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/accept_install/run.py"),
            "--python",
            str(tmp_path / "missing-python"),
            "--output",
            str(output),
        ],
        capture_output=True,
    )
    assert cp.returncode == 1
    report = json.loads((output / "report.json").read_text())
    assert report["checks"]["python"] == "fail"
    assert report["commands"][0]["exit_code"] == 127
    assert report["exit_code"] == 1


def test_probe_without_guard_stops_before_creating_palace(tmp_path):
    from accept_install.run import clean_env

    palace = tmp_path / "palace"
    cp = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/accept_install/probe.py"),
            "--palace",
            str(palace),
            "--output",
            str(tmp_path / "probe.json"),
        ],
        env=clean_env(tmp_path),
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert cp.returncode == 2
    assert "E03_GUARD_REQUIRED" in cp.stderr
    assert not palace.exists()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("missing-hash", "E03_HASH_REQUIRED"),
        ("semantic-hash", "E03_HASH_REQUIRED"),
        ("cloud-provider", "E03_LOCAL_REQUIRED"),
        ("runtime-dist", "E03_MODEL_RUNTIME_PRESENT"),
        ("runtime-module", "E03_MODEL_RUNTIME_PRESENT"),
        ("remote-version", "E03_DEPENDENCY_INVALID"),
    ],
)
def test_guarded_probe_prerequisite_failure_has_no_product_side_effects(tmp_path, case, expected):
    from accept_install.run import guarded_env

    events = tmp_path / "events.jsonl"
    env = guarded_env(tmp_path, events)
    if case == "missing-hash":
        env.pop("STRATA_LOCAL_EMBED_BACKEND")
    elif case == "semantic-hash":
        env["STRATA_LOCAL_EMBED_BACKEND"] = "semantic"
    elif case == "cloud-provider":
        env["STRATA_EMBEDDING_PROVIDER"] = "openai_compatible"
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    marker = tmp_path / "product-imported"
    runtime_marker = tmp_path / "runtime-imported"
    if case in {"runtime-dist", "remote-version"}:
        name = "fastembed" if case == "runtime-dist" else "mcp"
        dist = fixture / (name + "-0.0.0.dist-info")
        dist.mkdir()
        (dist / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 0.0.0\n")
    if case == "remote-version":
        dist = fixture / "strata_memory_mcp-2.2.1.dist-info"
        dist.mkdir()
        (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: strata-memory-mcp\nVersion: 2.2.1\n")
    if case == "runtime-module":
        (fixture / "fastembed.py").write_text(
            f'from pathlib import Path\nPath({str(runtime_marker)!r}).touch()\nraise RuntimeError("never import")\n'
        )
    # The real guarded subprocess runs the probe; a product import itself is a
    # forbidden side effect on prerequisite failure, stronger than counting embed calls.
    worker = """import sys,runpy
from pathlib import Path
class ProductImportSentinel:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'strata_memory':
            Path(sys.argv[2]).touch()
            raise RuntimeError('PRODUCT_IMPORTED_BEFORE_PREFLIGHT')
sys.meta_path.insert(0, ProductImportSentinel())
sys.path.insert(0, sys.argv[1])
sys.argv = sys.argv[3:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    cp = subprocess.run(
        [
            sys.executable,
            "-c",
            worker,
            str(fixture),
            str(marker),
            str(ROOT / "scripts/accept_install/probe.py"),
            "--palace",
            str(tmp_path / "palace"),
            "--output",
            str(tmp_path / "result.json"),
            "--profile",
            "remote" if case == "remote-version" else "base",
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert cp.returncode == 2, cp.stderr
    assert expected in cp.stderr
    if case == "remote-version":
        assert "remote dependency version mismatch" in cp.stderr
    assert not marker.exists()
    assert not runtime_marker.exists()
    assert not (tmp_path / "palace").exists()
    assert not events.exists() or not events.read_text().strip()


def test_command_evidence_has_times_and_log_hash(tmp_path):
    import hashlib

    from accept_install.run import clean_env, command

    row = command(
        [sys.executable, "-c", 'import sys; print("synthetic"); print("error-stream",file=sys.stderr)'],
        cwd=tmp_path,
        env=clean_env(tmp_path),
        log=tmp_path / "evidence.log",
    )
    assert row["exit_code"] == 0
    assert row["started_at_utc"] <= row["finished_at_utc"]
    assert row["started_at_shanghai"].endswith("+08:00")
    assert row["duration_seconds"] >= 0
    assert row["log_sha256"] == hashlib.sha256((tmp_path / "evidence.log").read_bytes()).hexdigest()
    assert "synthetic" in (tmp_path / "evidence.log").read_text()
    assert "error-stream" in (tmp_path / "evidence.log").read_text()


def test_source_fingerprint_detects_edits_without_following_directory_symlink(tmp_path):
    from accept_install.run import source_snapshot

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    (tmp_path / "tracked.txt").write_text("one")
    (tmp_path / "link").symlink_to("directory")
    git("add", "tracked.txt", "link")
    git("-c", "user.name=E03", "-c", "user.email=e03@example.invalid", "commit", "-m", "synthetic")
    first = source_snapshot(tmp_path)
    (tmp_path / "tracked.txt").write_text("two")
    second = source_snapshot(tmp_path)
    assert first["content_sha256"] != second["content_sha256"]
    assert first["dirty"] is False and second["dirty"] is True
    assert first["files"]["link"]["mode"] == "120000"


@pytest.mark.parametrize("change", ["missing", "symlink", "ancestor-symlink"])
def test_source_fingerprint_records_missing_and_replaced_links(tmp_path, change):
    from accept_install.run import source_snapshot

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    folder = tmp_path / "folder"
    folder.mkdir()
    tracked = folder / "tracked.txt"
    tracked.write_text("synthetic original")
    git("add", "folder/tracked.txt")
    git("-c", "user.name=E03", "-c", "user.email=e03@example.invalid", "commit", "-m", "synthetic")
    before = source_snapshot(tmp_path)
    tracked.unlink()
    if change == "symlink":
        tracked.symlink_to("nonexistent-target")
    elif change == "ancestor-symlink":
        folder.rmdir()
        folder.symlink_to("nonexistent-directory")
    after = source_snapshot(tmp_path)
    assert before["content_sha256"] != after["content_sha256"]
    assert after["dirty"] is True
    assert (
        after["files"]["folder/tracked.txt"]["kind"]
        == {"missing": "missing", "symlink": "symlink", "ancestor-symlink": "ancestor-symlink"}[change]
    )


def test_dry_run_failure_preserves_child_streams_and_snapshots(tmp_path):
    from accept_install.probe import dry_run_cli
    from accept_install.run import guarded_env

    executable = tmp_path / "synthetic-migrate.py"
    executable.write_text("""import sys,json
from pathlib import Path
palace=Path(sys.argv[sys.argv.index('--palace')+1])
(palace/'unexpected').write_text('synthetic side effect')
print(json.dumps(dict(dry_run=True,imported=1,errors=0)))
print('[dry-run] synthetic output after JSON')
print('synthetic stderr evidence',file=sys.stderr)
""")
    with pytest.raises(AssertionError, match="E03_DRY_RUN_MUTATED"):
        dry_run_cli(executable, guarded_env(tmp_path, tmp_path / "events.jsonl"), tmp_path / "legacy")
    evidence = json.loads((tmp_path / "dry-run-command.json").read_text())
    assert evidence["exit_code"] == 0
    assert "synthetic output after JSON" in evidence["stdout"]
    assert "synthetic stderr evidence" in evidence["stderr"]
    assert "unexpected" not in evidence["before"] and "unexpected" in evidence["after"]
    assert evidence["started_at_utc"] <= evidence["finished_at_utc"]


def test_runner_preserves_report_when_a_tracked_file_disappears(tmp_path):
    import shutil

    root = tmp_path / "source"
    scripts = root / "scripts/accept_install"
    scripts.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts/accept_install/run.py", scripts / "run.py")
    tracked = root / "tracked.txt"
    tracked.write_text("synthetic")
    for args in [
        ("init",),
        ("add", "."),
        ("-c", "user.name=E03", "-c", "user.email=e03@example.invalid", "commit", "-m", "synthetic"),
    ]:
        subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
    breaker = tmp_path / "synthetic-python"
    breaker.write_text(
        f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(tracked)!r}).unlink()\nraise SystemExit(1)\n"
    )
    breaker.chmod(0o700)
    cp = subprocess.run(
        [sys.executable, str(scripts / "run.py"), "--python", str(breaker), "--output", str(tmp_path / "run")],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert cp.returncode == 1
    report = json.loads((tmp_path / "run/report.json").read_text())
    assert report["checks"]["source-unchanged"] == "fail"
    assert report["source_after"]["files"]["tracked.txt"]["kind"] == "missing"
    assert report["commands"][0]["exit_code"] == 1
