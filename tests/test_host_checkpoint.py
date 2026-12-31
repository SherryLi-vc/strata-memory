import hashlib
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from strata_memory.algorithms.recovery_inputs import affected_ids, checkpoint_gaps, stable_snapshot
from strata_memory.application.host_checkpoint import _git_snapshot, _Journal, capture_point, recover_point
from tests import test_host_bridge

point_host = test_host_bridge.host

SCOPE = ("tenant", "user", "project", "task", "host")
SNAP = ("rev", "v1", "a" * 64, 1, 1)


def test_impact_closure():
    assert affected_ids({"a": ("b",), "b": ("a",), "c": ("b",), "d": ()}, frozenset({"b"})) == ("a", "b", "c")
    for graph in ({"a": ("b",)}, {"a": ("a", "a")}, {"a": ("a",) * 1001}, {str(i): () for i in range(201)}):
        with pytest.raises(ValueError):
            affected_ids(graph, frozenset())


def test_gaps_and_invalid():
    assert checkpoint_gaps(1, (4, 2, 2), 2**63 - 1) == ((3, 3), (5, 2**63 - 1))
    for bad in (True, 0, -1, 5):
        with pytest.raises(ValueError):
            checkpoint_gaps(0, (bad,), 4)
    for bad in ((), SNAP[:-1] + (True,), ("rev", "v1", "A" * 64, 1, 1)):
        assert not stable_snapshot(bad, bad)


def test_order_replay_conflict_and_scope():
    db = sqlite3.connect(":memory:")
    j = _Journal(db, SCOPE)

    def add(i):
        return j.record(str(i), i, SNAP, "step" + str(i), "reported")

    assert add(3) == "new"
    assert j.resume(3, lambda: SNAP).state == "unknown"
    add(1)
    r = j.resume(4, lambda: SNAP)
    assert (r.state, r.continuous, r.gaps, r.step) == ("gap", 1, ((2, 2), (4, 4)), "step1")
    add(2)
    assert add(1) == "replay"
    assert j.resume(3, lambda: SNAP).step == "step3"
    for event in ("2", "dup"):
        with pytest.raises(ValueError, match="CONFLICT"):
            j.record(event, 2, SNAP, "different", "reported")
    for i in range(5):
        other = _Journal(db, SCOPE[:i] + ("other",) + SCOPE[i + 1 :])
        assert other.resume(3, lambda: SNAP).step is None
    with pytest.raises(ValueError):
        j.resume(2, lambda: SNAP)
    db.execute("UPDATE host_events_v1 SET body='[]' WHERE seq=3")
    db.commit()
    with pytest.raises(ValueError, match="CORRUPT"):
        j.resume(3, lambda: SNAP)


def test_recheck():
    j = _Journal(sqlite3.connect(":memory:"), SCOPE)
    j.record("e", 1, SNAP, "s", "test_failed")
    for i in range(5):
        new = SNAP[:i] + (("new", "v2", "b" * 64, 2, 2)[i],) + SNAP[i + 1 :]
        it = iter((SNAP, new))
        with pytest.raises(ValueError, match="RECHECK"):
            j.resume(1, it.__next__)
        if i >= 3:
            with pytest.raises(ValueError, match="UNAVAILABLE"):
                j.resume(1, lambda: new)
        else:
            assert j.resume(1, lambda: new).state == "stale"


def test_concurrent(tmp_path):
    def write(_):
        db = sqlite3.connect(tmp_path / "one.db")
        try:
            return _Journal(db, SCOPE).record("e", 1, SNAP, "s", "reported")
        finally:
            db.close()

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(write, range(16)))
    assert results.count("new") == 1 and results.count("replay") == 15


def test_restart_dirty_tree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            cwd=repo,
            check=True,
        )

    git("init", "-q")
    paths = tuple(f"p{i}.py" for i in range(7))
    for p in paths:
        (repo / p).write_text("value=1\n")
    git("add", ".")
    git("commit", "-qm", "initial")
    for p in paths:
        (repo / p).write_text("def unfinished(")
    db = tmp_path / "journal.db"

    def current():
        return _git_snapshot(repo, paths, "task1", 1, 1)

    code = f"""
import os,sqlite3
from pathlib import Path
from strata_memory.application.host_checkpoint import _Journal,_git_snapshot
db=sqlite3.connect({str(db)!r})
j=_Journal(db,{SCOPE!r})
snap=_git_snapshot(Path({str(repo)!r}),{paths!r},"task1",1,1)
j.record("e1",1,snap,"fix-api","test_failed")
db.set_trace_callback(lambda q:os._exit(71) if q=="COMMIT" else None)
j.record("e2",2,snap,"next","reported")
"""
    assert subprocess.run([sys.executable, "-c", code]).returncode == 71
    j = _Journal(sqlite3.connect(db), SCOPE)
    r = j.resume(1, current)
    assert (r.state, r.step, r.report) == ("current", "fix-api", "test_failed")
    assert j.resume(2, current).gaps == ((2, 2),)
    assert all((repo / p).read_text() == "def unfinished(" for p in paths)
    git("add", paths[0])
    assert j.resume(1, current).state == "stale"
    git("restore", "--staged", paths[0])
    (repo / paths[1]).write_text("def changed(): pass")
    assert j.resume(1, current).state == "stale"
    (repo / paths[1]).unlink()
    (repo / paths[1]).symlink_to(db)
    with pytest.raises(ValueError):
        current()
    for bad in ("../journal.db", ".git/config", "untracked"):
        with pytest.raises(ValueError):
            _git_snapshot(repo, (bad,), "task1", 1, 1)


def test_resume_selection_rechecks_after_generation():
    from strata_memory.algorithms.recovery_optimizer import _Candidate

    db = sqlite3.connect(":memory:")
    journal = _Journal(db, SCOPE)
    journal.record("e", 1, SNAP, "fix", "test_failed")

    def inputs(point):
        assert point.step == "fix"
        return dict(
            candidates=(_Candidate("api", 2, 1, (), (), True), _Candidate("fix", 1, 1, ("api",), (), True)),
            required=(point.step,),
            required_coverage=(),
            conflicts=(),
            total=6,
            envelope=1,
            reserved=1,
            changed=b"",
            evidence={"api": (b"api.py",), "fix": (b"fix.py",)},
        )

    assert journal.resume_plan(1, lambda: SNAP, inputs)[1] == (("api", "fix"), 1)
    with pytest.raises(ValueError, match="RECOVERY_UNAVAILABLE"):
        journal.resume_plan(2, lambda: SNAP, inputs)
    with pytest.raises(ValueError, match="RECOVERY_UNAVAILABLE"):
        journal.resume_plan(1, lambda: SNAP, lambda point: dict(inputs(point), changed=b"D\0api.py\0"))
    it = iter((SNAP, SNAP[:-1] + (2,)))
    with pytest.raises(ValueError, match="RECHECK"):
        journal.resume_plan(1, it.__next__, inputs)

    def race(point):
        journal.record("next", 2, SNAP, "other", "reported")
        return inputs(point)

    with pytest.raises(ValueError, match="RECHECK"):
        journal.resume_plan(1, lambda: SNAP, race)
    db.execute("UPDATE host_events_v1 SET body='[]' WHERE seq=1")
    db.commit()
    with pytest.raises(ValueError, match="CORRUPT"):
        journal.resume(2, lambda: SNAP)


def test_proof_strict_types_and_changed_refs():
    from strata_memory.algorithms.recovery_inputs import changed_refs, report_grade

    class Spoof(str):
        pass

    a, b, c = "a" * 64, "b" * 64, "c" * 64
    expected = (a, b, c, "case")
    assert report_grade("test_passed", expected, expected + (0,)) == "matched_pass"
    assert report_grade("test_failed", expected, expected + (2,)) == "matched_fail"
    for invalid in ((Spoof(a), b, c, "case", 0), expected + (False,), expected + (1,), None):
        assert report_grade("test_passed", expected, invalid) == "reported"
    assert changed_refs({"a": a, "b": b, "c": c}, {"a": a, "b": c, "d": a}) == ("b", "c", "d")
    with pytest.raises(ValueError):
        changed_refs({"x": a.upper()}, {})


def test_final_encoded_meter():
    from strata_memory.algorithms.recovery_optimizer import _Candidate

    j = _Journal(sqlite3.connect(":memory:"), SCOPE)
    j.record("e", 1, SNAP, "step", "test_passed")

    def inputs(_):
        return dict(
            candidates=(_Candidate("a", 1, 1, (), (), True),),
            required=("a",),
            required_coverage=(),
            conflicts=(),
            total=4,
            envelope=1,
            reserved=1,
            changed=b"",
            evidence={"a": (b"x",)},
        )

    def encode(step, grade, order):
        assert (step, grade, order) == ("step", "reported", ("a",))
        return b"abc"

    calls = []

    def count(payload):
        calls.append(payload)
        return len(payload)

    assert j.resume_pack(1, lambda: SNAP, inputs, encode, count) == (b"abc", 0)
    assert calls == [b"abc"]
    for invalid in [lambda _: 4, lambda _: True, lambda _: 1 / 0]:
        with pytest.raises(ValueError):
            j.resume_pack(1, lambda: SNAP, inputs, encode, invalid)
    live = [SNAP]

    def revoke(_):
        live[0] = SNAP[:-1] + (2,)
        return 1

    with pytest.raises(ValueError, match="RECHECK"):
        j.resume_pack(1, lambda: live[0], inputs, encode, revoke)


def _point_pin(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _point_spool(tmp_path, name="points"):
    spool = tmp_path / name
    spool.mkdir(mode=0o700)
    return spool


def _point_call(path, spool, event="event-1", sequence=1, step="fix-api", kind="edit"):
    return capture_point(
        path,
        _point_pin(path),
        spool=spool,
        client="claude",
        event=event,
        sequence=sequence,
        step=step,
        kind=kind,
    )


def test_point_capture_replay_restart_and_official_isolation(point_host, tmp_path):
    root, config = point_host
    path = config("write", 0)
    spool = _point_spool(tmp_path)
    assert _point_call(path, spool, kind="test_failed") == {"state": "new", "sequence": 1}
    assert _point_call(path, spool, kind="test_failed") == {"state": "replay", "sequence": 1}
    assert recover_point(path, _point_pin(path), spool=spool, upper=1) == {
        "state": "current",
        "continuous": 1,
        "gaps": (),
        "files": 1,
        "client": "claude",
        "step": "fix-api",
        "kind": "test_failed",
    }
    assert not (path.parent / "journal.sqlite").exists()
    with sqlite3.connect(spool / "points.sqlite") as db:
        assert db.execute("SELECT event,body FROM host_events_v1").fetchone()[0] != "event-1"
        assert db.execute("SELECT count(*) FROM host_events_v1").fetchone() == (1,)
    (root / "code.py").write_text("a=2")
    changed = recover_point(path, _point_pin(path), spool=spool, upper=1)
    assert changed["state"] == "stale"
    assert (changed["client"], changed["step"], changed["kind"]) == (None, None, None)


def test_point_sequence_conflicts_backfill_and_gap_priority(point_host, tmp_path):
    root, config = point_host
    path = config("write", 0)
    spool = _point_spool(tmp_path)
    _point_call(path, spool, sequence=1)
    _point_call(path, spool, event="event-3", sequence=3, step="later", kind="exit")
    assert _point_call(path, spool, sequence=1) == {"state": "replay", "sequence": 1}
    for kwargs in (
        dict(event="event-1", sequence=2),
        dict(event="event-1", sequence=1, step="different"),
        dict(event="backfill", sequence=2),
        dict(event="ordinal", sequence=3),
    ):
        with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
            _point_call(path, spool, **kwargs)
    with sqlite3.connect(spool / "points.sqlite") as db:
        assert db.execute("SELECT seq FROM host_events_v1 ORDER BY seq").fetchall() == [(1,), (3,)]
    (root / "code.py").write_text("a=changed")
    result = recover_point(path, _point_pin(path), spool=spool, upper=3)
    assert result == {
        "state": "gap",
        "continuous": 1,
        "gaps": ((2, 2),),
        "files": 1,
        "client": None,
        "step": None,
        "kind": None,
    }
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        recover_point(path, _point_pin(path), spool=spool, upper=2)


def test_point_changed_index_and_guard_rollback(point_host, tmp_path, monkeypatch):
    root, config = point_host
    path = config("write", 0)
    spool = _point_spool(tmp_path)
    from strata_memory.application.host_bridge import _Bridge

    original = _Bridge._current
    calls = 0

    def race(bridge):
        nonlocal calls
        calls += 1
        if calls == 3:
            (root / "code.py").write_text("a=racing")
        return original(bridge)

    monkeypatch.setattr(_Bridge, "_current", race)
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        _point_call(path, spool)
    monkeypatch.setattr(_Bridge, "_current", original)
    (root / "code.py").write_text("a=1")
    with sqlite3.connect(spool / "points.sqlite") as db:
        assert db.execute("SELECT count(*) FROM host_events_v1").fetchone() == (0,)
    _point_call(path, spool)
    (root / "code.py").write_text("a=staged")
    subprocess.run(["git", "add", "code.py"], cwd=root, check=True)
    assert recover_point(path, _point_pin(path), spool=spool, upper=1)["state"] == "stale"


def test_point_regrant_revocation_and_stream_isolation(point_host, tmp_path):
    _, config = point_host
    path = config("write", 0)
    spool = _point_spool(tmp_path)
    old_pin = _point_pin(path)
    _point_call(path, spool)
    path = config("write", 0, enabled=False)
    revoked_pin = _point_pin(path)
    for pin in (old_pin, revoked_pin):
        with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
            recover_point(path, pin, spool=spool, upper=1)
    path = config("write", 0, epoch="next", observed_epoch="next")
    new_pin = _point_pin(path)
    empty = recover_point(path, new_pin, spool=spool, upper=2)
    assert empty["state"] == "gap" and empty["continuous"] == 0 and empty["gaps"] == ((1, 2),)
    assert _point_call(path, spool, sequence=1, step="new-generation") == {"state": "new", "sequence": 1}
    assert recover_point(path, new_pin, spool=spool, upper=1)["step"] == "new-generation"
    with sqlite3.connect(spool / "points.sqlite") as db:
        assert db.execute("SELECT count(DISTINCT stream) FROM host_events_v1").fetchone() == (2,)


def test_point_private_store_rejection_and_missing_recovery(point_host, tmp_path):
    root, config = point_host
    path = config("write", 0)
    pin = _point_pin(path)
    spool = _point_spool(tmp_path)
    assert not (spool / "points.sqlite").exists()
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        recover_point(path, pin, spool=spool, upper=1)
    assert list(spool.iterdir()) == []

    unexpected = _point_spool(tmp_path, "unexpected")
    (unexpected / "other.sqlite").write_bytes(b"")
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        _point_call(path, unexpected)
    assert not (unexpected / "points.sqlite").exists()

    for name in ("zero", "schema"):
        invalid = _point_spool(tmp_path, name)
        database = invalid / "points.sqlite"
        if name == "zero":
            database.write_bytes(b"")
        else:
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE wrong(value TEXT)")
        database.chmod(0o600)
        before = database.read_bytes()
        for operation in (
            lambda: _point_call(path, invalid),
            lambda: recover_point(path, pin, spool=invalid, upper=1),
        ):
            with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
                operation()
            assert database.read_bytes() == before

    linked = _point_spool(tmp_path, "linked")
    source = tmp_path / "source.sqlite"
    source.write_bytes(b"")
    (linked / "points.sqlite").symlink_to(source)
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        _point_call(path, linked)

    inside = root / "points"
    inside.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        _point_call(path, inside)
    (tmp_path / "points.sqlite-journal").write_bytes(b"orphan")
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        _point_call(path, tmp_path)


def test_point_input_and_file_mode_validation(point_host, tmp_path):
    _, config = point_host
    path = config("write", 0)
    pin = _point_pin(path)
    spool = _point_spool(tmp_path)
    invalid = (
        dict(client="CLAUDE"),
        dict(client=True),
        dict(event="bad event"),
        dict(event="x" * 65),
        dict(sequence=True),
        dict(sequence=0),
        dict(sequence=10001),
        dict(step="Upper"),
        dict(step="a" * 33),
        dict(kind="passed"),
    )
    for changes in invalid:
        kwargs = dict(client="claude", event="event", sequence=1, step="valid", kind="edit")
        kwargs.update(changes)
        with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
            capture_point(path, pin, spool=spool, **kwargs)
    for upper in (True, 0, -1, 10001, "1"):
        with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
            recover_point(path, pin, spool=spool, upper=upper)
    for bad_pin in (pin.upper(), pin[:-1], True):
        with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
            recover_point(path, bad_pin, spool=spool, upper=1)
    assert list(spool.iterdir()) == []
    _point_call(path, spool)
    database = spool / "points.sqlite"
    database.chmod(0o640)
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        recover_point(path, pin, spool=spool, upper=1)
    database.chmod(0o600)
    hardlink = _point_spool(tmp_path, "hardlink")
    import os

    os.link(database, hardlink / "points.sqlite")
    with pytest.raises(ValueError, match="^POINT_UNAVAILABLE$"):
        recover_point(path, pin, spool=hardlink, upper=1)


def test_point_hot_rollback_recovery(point_host, tmp_path):
    _, config = point_host
    path = config("write", 0)
    spool = _point_spool(tmp_path)
    _point_call(path, spool, kind="test_failed")
    database = spool / "points.sqlite"
    journal = spool / "points.sqlite-journal"
    code = f"""
import os,sqlite3
db=sqlite3.connect({str(database)!r})
db.execute("PRAGMA cache_size=1")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE host_events_v1 SET body=randomblob(1048576) WHERE seq=1")
db.set_trace_callback(lambda q:os._exit(71) if q=="COMMIT" else None)
db.execute("COMMIT")
"""
    assert subprocess.run([sys.executable, "-c", code]).returncode == 71
    assert journal.exists() and journal.stat().st_size > 0
    result = recover_point(path, _point_pin(path), spool=spool, upper=1)
    assert result["state"] == "current" and result["kind"] == "test_failed"
    assert not journal.exists()
