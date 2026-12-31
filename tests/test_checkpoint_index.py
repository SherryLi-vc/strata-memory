"""Opt-in local checkpoints across real edits and an interrupted handoff."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from strata_memory.application.host_bridge import _Bridge
from strata_memory.application.host_grant import issue_session, revoke_session
from strata_memory.application.host_reconcile import confirm


@pytest.fixture
def indexed(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    host = tmp_path / "controller"
    host.mkdir(mode=0o700)
    files = {f"unit{i}": f"fixture{i}.py" for i in range(7)}
    for path in files.values():
        (repo / path).write_text("def private_fixture_name(x): return x")

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Developer",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            cwd=repo,
            check=True,
        )

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "initial")
    index = dict(module="project", sources=files, depends={"unit2": ["unit1"]})

    def issue(role, n, pin, **extra):
        catalog = index if role == "write" else dict(index, facts=[])
        params = dict(
            root=repo,
            scope=("tenant", "actor", "project", "task", "stream"),
            paths=tuple(files.values()),
            revision="r1",
            policy=1,
            deletion=1,
            epoch="first",
            observed_epoch="first",
            upper=n,
            role=role,
            event=f"event-{n}",
            editable=() if role == "read" else tuple(files.values()),
            previous=pin,
            catalog=catalog,
            track=True,
        )
        return issue_session(host, **dict(params, **extra))

    return repo, host, index, issue


def test_seven_dirty_files_restart_and_continue(indexed):
    repo, host, index, issue = indexed
    path, pin = issue("write", 0, None)
    writer = _Bridge(path)
    assert writer.project_context() == {"state": "unavailable"}
    (repo / "fixture0.py").write_text("def private_fixture_name(x, y): return x")
    assert writer.save_checkpoint("initial", "code", "v1")["state"] == "new"
    assert writer.save_checkpoint("initial", "code", "v1")["state"] == "replay"
    died = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "from pathlib import Path\nimport os\nfor i in range(7):\n"
            "    Path(f'fixture{i}.py').write_text('def private_fixture_name(x,' if i==1 else 'def newer(y): pass')\n"
            "os._exit(37)",
        ],
        cwd=repo,
    )
    assert died.returncode == 37
    dirty = {p: p.read_bytes() for p in repo.glob("*.py")}
    path, pin = issue("read", 1, pin)
    assert "baseline" not in json.loads(path.read_text())["catalog"]
    seen = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys,json; from strata_memory.application.host_reconcile import preview;"
                "print(json.dumps(preview(sys.argv[1])))",
                str(path),
            ]
        )
    )
    impacts = seen["project"]["changes"]
    assert impacts["direct"] == sorted(index["sources"]) and impacts["interfaces"]["unit1"] == {"level": "file"}
    assert "private_fixture_name" not in json.dumps(seen)
    opts = dict(event="confirmed", completed="inspected", next_step="fix", decision="v2")
    assert confirm(host, pin, seen, **opts)["state"] == "new"
    assert confirm(host, pin, seen, **opts)["state"] == "replay"
    assert all(p.read_bytes() == body for p, body in dirty.items())
    path, pin = issue("continue", 2, pin)
    next_agent = _Bridge(path)
    current = next_agent.resume_checkpoint()
    assert current["next_step"] == "fix" and current["project"]["changes"]["direct"] == []
    (repo / "fixture1.py").write_text("def repaired(x): return x")
    assert next_agent.save_checkpoint("fixed", "verify", "v2")["state"] == "new"
    path, pin = issue("read", 3, pin)
    assert _Bridge(path).resume_checkpoint()["project"]["changes"]["direct"] == []
    with closing(sqlite3.connect(host / "journal.sqlite")) as db:
        rows = db.execute("SELECT seq,payload FROM checkpoint_index_v1 ORDER BY seq").fetchall()
        assert [r[0] for r in rows] == [2, 3]
        for _, payload in rows:
            assert all(s not in payload for s in ("fixture1.py", "private_fixture_name", "def repaired", str(repo)))
    revoke_session(host, pin)
    with pytest.raises(ValueError):
        _Bridge(path)


def test_index_binding_and_corruption(indexed):
    _, host, index, issue = indexed
    for bad in (dict(index, facts=[]), dict(index, baseline={}), dict(index, decisions=[])):
        with pytest.raises(ValueError):
            issue("write", 0, None, catalog=bad)
    path, pin = issue("write", 0, None)
    assert _Bridge(path).save_checkpoint("one", "two", "three")["state"] == "new"
    for change in (dict(baseline={}), dict(module="other"), dict(depends={})):
        with pytest.raises(ValueError):
            issue("read", 1, pin, catalog=dict(index, facts=[], **change))
    path, pin = issue("read", 1, pin)
    with closing(sqlite3.connect(host / "journal.sqlite")) as db, db:
        db.execute("UPDATE checkpoint_index_v1 SET payload='{}'")
    with pytest.raises(ValueError):
        _Bridge(path)
    with pytest.raises(ValueError):
        issue("read", 1, pin)


def test_transaction_rollback(indexed, monkeypatch):
    from strata_memory.application import host_index

    _, host, _, issue = indexed
    path, _ = issue("write", 0, None)
    writer = _Bridge(path)
    store = host_index.store_index

    def fault(*args, **kwargs):
        store(*args, **kwargs)
        raise ValueError("failure after snapshot insert")

    monkeypatch.setattr(host_index, "store_index", fault)
    assert writer.save_checkpoint("a", "b", "c") == {"state": "unavailable"}
    with closing(sqlite3.connect(host / "journal.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM host_events_v1").fetchone() == (0,)
    monkeypatch.setattr(host_index, "store_index", store)
    assert writer.save_checkpoint("a", "b", "c") == {"state": "new", "sequence": 1}


def test_git_snapshot_compatibility(indexed, monkeypatch):
    from strata_memory.application.host_checkpoint import _git_snapshot

    repo, _, index, _ = indexed
    paths = tuple(index["sources"].values())
    original = subprocess.check_output
    seen = []

    def counted(*args, **kwargs):
        seen.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", counted)

    def snapshot():
        seen.clear()
        result = _git_snapshot(repo, paths, "r", 1, 1)
        assert len(seen) == 4
        return result

    old = snapshot()
    subprocess.run(["git", "switch", "-q", "-c", "parallel"], cwd=repo, check=True)
    parallel = snapshot()
    subprocess.run(["git", "switch", "-q", "--detach"], cwd=repo, check=True)
    detached = snapshot()
    assert old[0] == parallel[0] == detached[0]
    assert len({old[2], parallel[2], detached[2]}) == 3
    nested = repo / "nested"
    nested.mkdir()
    with pytest.raises(ValueError):
        _git_snapshot(nested, paths, "r", 1, 1)
    subprocess.run(["git", "init", "-q"], cwd=nested, check=True)
    with pytest.raises(ValueError):
        _git_snapshot(nested, paths, "r", 1, 1)


def test_reopen_moved_from_journal(indexed):
    repo, host, index, issue = indexed
    writer, pin = issue("write", 0, None)
    assert _Bridge(writer).save_checkpoint("private-step", "b", "c")["sequence"] == 1
    subprocess.run(["git", "mv", "fixture1.py", "changed.py"], cwd=repo, check=True)
    sources = dict(index["sources"], unit1="changed.py")
    transition = dict(sources=index["sources"], depends=index["depends"])
    catalog = dict(index, sources=sources, facts=[], transition=transition)

    def inspect(upper=1, **extra):
        return issue("inspect", upper, pin, paths=tuple(sources.values()), editable=(), catalog=dict(catalog, **extra))

    with pytest.raises(ValueError):
        inspect(2)
    with pytest.raises(ValueError):
        inspect(baseline={})
    with pytest.raises(ValueError):
        inspect(transition=dict(transition, depends={}))
    moved, _ = inspect()
    assert "baseline" not in json.loads(moved.read_bytes())["catalog"]
    observer = _Bridge(moved)
    view = observer.project_context()
    assert view["changes"]["recheck"] == ["unit1", "unit2"]
    assert "private-step" not in json.dumps(view)
    assert observer.resume_checkpoint() == observer.save_checkpoint("d", "e", "f") == {"state": "unavailable"}
    with closing(sqlite3.connect(host / "journal.sqlite")) as db:
        db.execute("UPDATE checkpoint_index_v1 SET payload='{}'")
        db.commit()
    with pytest.raises(ValueError, match="INDEX_MISMATCH"):
        _Bridge(moved)


def test_confirm_transition_and_continue(indexed):
    from strata_memory.application.host_reconcile import preview

    repo, host, index, issue = indexed
    writer, pin = issue("write", 0, None)
    assert _Bridge(writer).save_checkpoint("old", "private", "label")["sequence"] == 1
    subprocess.run(["git", "mv", "fixture1.py", "changed.py"], cwd=repo, check=True)
    subprocess.run(["git", "rm", "-q", "fixture5.py"], cwd=repo, check=True)
    sources = dict(index["sources"], unit1="changed.py")
    del sources["unit5"]
    paths = tuple(sources.values())
    catalog = dict(index, sources=sources, facts=[])
    transition = dict(sources=index["sources"], depends=index["depends"])
    observer, pin = issue("inspect", 1, pin, paths=paths, editable=(), catalog=dict(catalog, transition=transition))
    review = preview(observer)
    assert review["interval"] == "unknown" and "private" not in json.dumps(review)
    args = dict(event="host-reviewed", completed="reviewed", next_step="repair", decision="review")
    old = repo / "fixture5.py"
    old.write_text("back")
    with pytest.raises(ValueError):
        confirm(host, pin, review, **args)
    old.unlink()
    subprocess.run(["git", "switch", "-qc", "different"], cwd=repo, check=True)
    with pytest.raises(ValueError):
        confirm(host, pin, review, **args)
    subprocess.run(["git", "switch", "-q", "-"], cwd=repo, check=True)
    assert confirm(host, pin, review, **args) == {"state": "new", "sequence": 2}
    assert confirm(host, pin, review, **args) == {"state": "replay", "sequence": 2}
    with pytest.raises(ValueError):
        issue("continue", 2, pin, paths=paths, editable=("fixture1.py",), catalog=catalog)
    reader, pin = issue("continue", 2, pin, paths=paths, editable=("changed.py",), catalog=catalog)
    with pytest.raises(ValueError):
        confirm(host, pin, review, **args)
    bridge = _Bridge(reader)
    assert bridge.resume_checkpoint()["next_step"] == "repair"
    (repo / "changed.py").write_text("def repaired(x, y): return x")
    assert bridge.save_checkpoint("fixed", "verify", "review")["sequence"] == 3
    final, pin = issue("read", 3, pin, paths=paths, catalog=catalog)
    assert _Bridge(final).resume_checkpoint()["next_step"] == "verify"
    revoke_session(host, pin)
    with pytest.raises(ValueError):
        _Bridge(final)


def test_durable_receipt(indexed):
    from strata_memory.application.host_session import verify_save

    repo, host, _, issue = indexed
    path, pin = issue("write", 0, None)
    assert verify_save(path) == {"state": "unavailable"}
    assert not (host / "journal.sqlite").exists()
    assert _Bridge(path).save_checkpoint("private", "edit", "id")["sequence"] == 1
    assert verify_save(path) == {"state": "recorded", "sequence": 1, "grade": "reported"}
    editor, pin = issue("continue", 1, pin)
    assert verify_save(path) == verify_save(editor) == {"state": "unavailable"}
    resumed = _Bridge(editor)
    assert resumed.resume_checkpoint()["sequence"] == 1
    (repo / "fixture0.py").write_text("def next_fn(): pass")
    assert verify_save(editor) == {"state": "unavailable"}
    assert resumed.save_checkpoint("new", "test", "id")["sequence"] == 2
    assert verify_save(editor) == {"state": "recorded", "sequence": 2, "grade": "reported"}
    (repo / "fixture0.py").write_text("def other(): pass")
    assert verify_save(editor) == {"state": "unavailable"}
    (repo / "fixture0.py").write_text("def next_fn(): pass")
    with closing(sqlite3.connect(host / "journal.sqlite")) as db, db:
        db.execute("UPDATE checkpoint_index_v1 SET payload='{}' WHERE seq=2")
    assert verify_save(editor) == {"state": "unavailable"}
    revoke_session(host, pin)
    assert verify_save(editor) == {"state": "unavailable"}


@pytest.fixture
def exact(indexed):
    import hashlib

    from strata_memory.application.host_recovery import arm

    repo, host, _, issue = indexed
    root, pin = issue("write", 0, None)
    assert _Bridge(root).save_checkpoint("start", "edit", "decision")["sequence"] == 1
    path, pin = issue("continue", 1, pin, editable=("fixture0.py",))
    labels = dict(completed="updated", next_step="run_tests", decision="decision")
    content = b"def renamed(x): return x+1\n"
    expected = {"unit0": hashlib.sha256(content).hexdigest()}
    ticket = arm(path, pin, expected=expected, **labels)
    return path, pin, ticket, labels, content


def test_controller_recovers_terminal_edit_once(indexed, exact):
    from concurrent.futures import ThreadPoolExecutor

    from strata_memory.application.host_delta import poll
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_recovery import settle
    from strata_memory.application.host_session import verify_save

    repo, _, _, issue = indexed
    path, pin, ticket, labels, content = exact
    assert (
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import os,pathlib; pathlib.Path('fixture0.py').write_bytes(" + repr(content) + ");os._exit(44)",
            ],
            cwd=repo,
        ).returncode
        == 44
    )
    assert verify_save(path)["state"] == "unavailable"

    def attempt(_):
        return settle(path, pin, ticket, terminal=True, **labels)

    with ThreadPoolExecutor(2) as workers:
        assert list(workers.map(attempt, range(2))) == [dict(state="recovered", sequence=2)] * 2
    mark = dict(origin="host_reconciled", interval="unknown")
    assert verify_save(path) == dict(state="recorded", grade="reported", sequence=2, recovery=mark)
    read, pin = issue("read", 2, pin)
    report = _Bridge(read).resume_checkpoint()
    assert report["recovery"] == mark and report["grade"] == "reported"
    assert json.loads(compose(read, "handoff", 32000, 0, len)[0])["blocks"]["checkpoint"]["recovery"] == mark
    assert poll(read, "viewer")["changes"][-1]["recovery"] == mark
    after, pin = issue("continue", 2, pin)
    next_agent = _Bridge(after)
    assert next_agent.resume_checkpoint()["next_step"] == "run_tests"
    assert next_agent.save_checkpoint("continued", "verify", "decision")["sequence"] == 3


@pytest.mark.parametrize(
    "fault", ["ticket", "labels", "running", "revoked", "drift", "wrong", "staged", "mode", "index", "rollback", "none"]
)
def test_recovery_refuses_ambiguous_state(indexed, exact, fault, monkeypatch):
    from strata_memory.application import host_index
    from strata_memory.application.host_recovery import settle

    repo, host, _, issue = indexed
    path, pin, ticket, labels, content = exact
    target = repo / "fixture0.py"
    if fault != "none":
        target.write_bytes(content)
    if fault == "ticket":
        ticket = "0" * 64
    if fault == "labels":
        labels["decision"] = "changed"
    if fault == "revoked":
        revoke_session(host, pin)
    if fault == "drift":
        (repo / "fixture1.py").write_text("changed")
    if fault == "wrong":
        target.write_bytes(content + b" ")
    if fault == "mode":
        target.chmod(0o755)
    if fault == "staged":
        subprocess.run(["git", "add", "fixture0.py"], cwd=repo, check=True)
    if fault == "index":
        with closing(sqlite3.connect(host / "journal.sqlite")) as db, db:
            db.execute("UPDATE checkpoint_index_v1 SET payload='{}'")
    if fault == "rollback":
        original = host_index.store_index

        def corrupt(*args, **kwargs):
            original(*args, **kwargs)
            target.write_text("concurrent")

        monkeypatch.setattr(host_index, "store_index", corrupt)
    assert settle(path, pin, ticket, terminal=fault != "running", **labels) == dict(state="review_required")
    with closing(sqlite3.connect(host / "journal.sqlite")) as db:
        for table in ("host_events_v1", "checkpoint_index_v1"):
            assert db.execute(f"SELECT seq FROM {table}").fetchall() == [(1,)]


def test_arm_scope_and_normal_receipt(indexed, exact):
    from strata_memory.application.host_recovery import arm, settle

    repo, _, _, _ = indexed
    path, pin, ticket, labels, content = exact
    for bad in ({}, {"unit1": "1" * 64}, {"unit0": "bad"}, {"unit0": True}):
        with pytest.raises(ValueError):
            arm(path, pin, expected=bad, **labels)
    agent = _Bridge(path)
    assert agent.resume_checkpoint()["sequence"] == 1
    (repo / "fixture0.py").write_bytes(content)
    assert agent.save_checkpoint(**labels)["state"] == "new"
    assert settle(path, pin, ticket, terminal=True, **labels) == dict(state="recorded", sequence=2)


def test_new_observation_invalidates_approval(indexed):
    import hashlib

    from strata_memory.application.host_observations import begin
    from strata_memory.application.host_recovery import arm, settle

    repo, _, _, issue = indexed
    root, pin = issue("write", 0, None)
    assert _Bridge(root).save_checkpoint("start", "edit", "decision")["sequence"] == 1
    path, pin = issue("continue", 1, pin, actions=("unit",), environment="a" * 64)
    labels = dict(completed="updated", next_step="run_tests", decision="decision")
    ticket = arm(path, pin, expected={"unit0": hashlib.sha256(b"changed").hexdigest()}, **labels)
    begin(path, "trial", "unit")
    (repo / "fixture0.py").write_bytes(b"changed")
    assert settle(path, pin, ticket, terminal=True, **labels) == dict(state="review_required")


def test_interruption_pack_requires_stale_tracked_reader(indexed):
    import hashlib

    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_pack_server import _Delivery
    from strata_memory.application.host_session import budgeted_session

    repo, host, _, issue = indexed
    root, pin = issue("write", 0, None)
    assert _Bridge(root).save_checkpoint("private", "sensitive", "prior")["sequence"] == 1

    def pack(session, limit=65536):
        return compose(session, "interruption", limit, 0, len)[0]

    path, pin = issue("read", 1, pin)
    with pytest.raises(ValueError):
        pack(path)
    editor, pin = issue("continue", 1, pin)
    (repo / "fixture1.py").write_text("def half(")
    with pytest.raises(ValueError):
        pack(editor)
    raw, pin = issue("read", 1, pin, track=False)
    with pytest.raises(ValueError):
        pack(raw)
    path, pin = issue("read", 1, pin)
    payload = pack(path)
    body = json.loads(payload)
    assert body["read_only"] and body["recheck_before_action"]
    blocks = body["blocks"]
    assert blocks["changes"]["recheck"] == ["unit1", "unit2"]
    assert blocks["interruption"] == dict(last_sequence=1, interval="unknown", state="recheck", prior_tests="stale")
    assert not ({"checkpoint", "actions", "observations", "decisions"} & blocks.keys())
    assert b"sensitive" not in payload and b"private" not in payload
    with pytest.raises(ValueError):
        pack(path, 64)
    for client in ("claude", "codex"):
        spec, _ = budgeted_session(client, path, "interruption", 65536, 0, len)
        assert "save_checkpoint" not in str(spec)
    server = _Delivery(path, _Bridge(path).pin, "interruption", hashlib.sha256(payload).hexdigest())
    assert server.recovery_context().encode() == payload
    assert server.save_checkpoint("x", "y", "z") == dict(state="unavailable")
    (repo / "fixture1.py").write_text("def half(): pass")
    assert json.loads(server.recovery_context()) == dict(state="unavailable")
    revoke_session(host, pin)
    assert json.loads(server.recovery_context()) == dict(state="unavailable")


def test_previous_change_distinct_from_dirty_state(indexed, exact):
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_recovery import settle

    repo, host, index, issue = indexed
    path, pin, ticket, labels, content = exact
    with pytest.raises(ValueError):
        issue("read", 1, pin, compare_previous=True)
    agent = _Bridge(path)
    agent.resume_checkpoint()
    (repo / "fixture0.py").write_bytes(content)
    assert settle(path, pin, ticket, terminal=True, **labels)["state"] == "recovered"
    reader, pin = issue("read", 2, pin)
    assert "previous_change" not in _Bridge(reader).resume_checkpoint()["project"]
    opts = dict(
        compare_previous=True,
        environment="8" * 64,
        actions=("changed", "independent", "unmapped"),
        catalog=dict(index, facts=[], test_sources={"changed": ["unit0"], "independent": ["unit4"]}),
    )
    path, pin = issue("continue", 2, pin, **opts)
    bridge = _Bridge(path)
    context = bridge.resume_checkpoint()
    assert context["project"]["changes"]["direct"] == []
    last = context["project"]["previous_change"]
    assert (last["from_sequence"], last["to_sequence"]) == (1, 2)
    assert last["changes"]["direct"] == ["unit0"]
    assert last["retest"]["changed"] == "recheck" and last["retest"]["unmapped"] == "unknown"
    assert last["retest"]["independent"] == "no_known_impact" and context["tests"]["independent"] == "unknown"
    body = json.loads(compose(path, "handoff", 30000, 0, len)[0])
    assert body["blocks"]["previous_change"] == last
    assert body["blocks"]["checkpoint"]["recovery"]["interval"] == "unknown"
    (repo / "fixture1.py").write_text("def another(): pass")
    assert bridge.save_checkpoint("step", "inspect", "id")["state"] == "new"
    assert bridge.save_checkpoint("step", "inspect", "id")["state"] == "replay"
    path, pin = issue("read", 3, pin, **opts)
    bridge = _Bridge(path)
    assert bridge.resume_checkpoint()["project"]["previous_change"]["changes"]["recheck"] == ["unit1", "unit2"]
    with closing(sqlite3.connect(host / "journal.sqlite")) as db, db:
        db.execute("UPDATE checkpoint_index_v1 SET payload='{}' WHERE seq=2")
    assert bridge.resume_checkpoint() == dict(state="unavailable")
    with pytest.raises(ValueError):
        issue("read", 3, pin, **opts)
    assert _Bridge(path).pin == bridge.pin


def test_previous_comparison_not_replaced_on_index_loss(indexed, exact):
    import hashlib

    from strata_memory.application.host_recovery import arm, settle

    repo, host, _, issue = indexed
    path, pin, ticket, labels, content = exact
    (repo / "fixture0.py").write_bytes(content)
    assert settle(path, pin, ticket, terminal=True, **labels)["state"] == "recovered"
    editor, pin = issue("continue", 2, pin, compare_previous=True)
    bridge = _Bridge(editor)
    assert bridge.resume_checkpoint()["state"] == "current"
    after = b"def last(): pass"
    token = arm(editor, pin, expected={"unit1": hashlib.sha256(after).hexdigest()}, **labels)
    (repo / "fixture1.py").write_bytes(after)
    with closing(sqlite3.connect(host / "journal.sqlite")) as db, db:
        db.execute("DELETE FROM checkpoint_index_v1 WHERE seq=1")
    assert bridge.save_checkpoint(**labels) == {"state": "unavailable"}
    assert settle(editor, pin, token, terminal=True, **labels) == {"state": "review_required"}
    with closing(sqlite3.connect(host / "journal.sqlite")) as db:
        assert db.execute("SELECT max(seq) FROM host_events_v1").fetchone() == (2,)


def _transfer_options(indexed, event):
    repo, _, catalog, _ = indexed
    return dict(
        root=repo,
        scope=("tenant", "actor", "project", "task", "stream"),
        paths=tuple(catalog["sources"].values()),
        revision="r1",
        policy=1,
        deletion=1,
        epoch="first",
        observed_epoch="first",
        role="continue",
        event=event,
        editable=("fixture1.py",),
        catalog=dict(catalog, facts=[]),
        track=True,
    )


def test_only_one_successor_across_racing_hosts(indexed):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from strata_memory.application.host_transfer import transfer

    repo, _, _, issue = indexed
    writer, pin = issue("write", 0, None)
    old = _Bridge(writer)
    assert old.save_checkpoint("start", "step", "decision")["sequence"] == 1
    fence = Barrier(2, timeout=10)

    def attempt(name):
        def authorize(receipt):
            assert receipt == dict(state="recorded", sequence=1, grade="reported")
            fence.wait()
            return _transfer_options(indexed, name)

        try:
            return transfer(writer, pin, terminal=True, authorize=authorize)
        except ValueError as err:
            assert str(err) == "TRANSFER_UNAVAILABLE"
            return None

    with ThreadPoolExecutor(2) as workers:
        winners = [r for r in workers.map(attempt, ["first", "second"]) if r]
    assert len(winners) == 1
    new, current = winners[0]
    assert old.save_checkpoint("start", "step", "decision") == {"state": "unavailable"}
    agent = _Bridge(new)
    assert agent.resume_checkpoint()["decision"] == "decision"
    (repo / "fixture1.py").write_text("def changed(): pass")
    assert agent.save_checkpoint("updated", "review", "decision")["sequence"] == 2

    def read_only(receipt):
        assert receipt["sequence"] == 2
        return dict(_transfer_options(indexed, "verify"), role="read", editable=(), compare_previous=True)

    read, _ = transfer(new, current, terminal=True, authorize=read_only)
    reviewer = _Bridge(read)
    assert reviewer.resume_checkpoint()["project"]["previous_change"]["changes"]["direct"] == ["unit1"]
    assert reviewer.save_checkpoint("ignored", "ignored", "ignored") == dict(state="unavailable")


@pytest.mark.parametrize(
    "fault",
    [
        "inflight",
        "no_event",
        "stale",
        "denied",
        "error",
        "revoked",
        "modified",
        "index",
        "scope",
        "partial",
        "event",
        "stale_pin",
    ],
)
def test_transfer_does_not_guess_success(indexed, fault):
    from strata_memory.application.host_transfer import transfer

    repo, host, _, issue = indexed
    path, pin = issue("write", 0, None)
    if fault != "no_event":
        assert _Bridge(path).save_checkpoint("start", "step", "decision")["sequence"] == 1
    if fault == "stale":
        (repo / "fixture0.py").write_text("drift")
    seen = []

    def authorize(receipt):
        seen.append(receipt)
        params = _transfer_options(indexed, "edit")
        if fault == "denied":
            return None
        if fault == "error":
            raise RuntimeError("not public")
        if fault == "revoked":
            revoke_session(host, pin)
        if fault == "modified":
            (repo / "fixture0.py").write_text("edited during check")
            params.update(role="read", editable=())
        if fault == "index":
            with closing(sqlite3.connect(host / "journal.sqlite")) as db, db:
                db.execute("UPDATE checkpoint_index_v1 SET payload='{}'")
        if fault == "scope":
            params["policy"] = 2
        if fault == "partial":
            params.pop("editable")
        if fault == "event":
            params.update(role="read", editable=(), event="event-0")
        return params

    original = (host / "control.json").read_bytes()
    with pytest.raises(ValueError, match="^TRANSFER_UNAVAILABLE$"):
        transfer(path, pin if fault != "stale_pin" else "0" * 64, terminal=fault != "inflight", authorize=authorize)
    assert len(seen) == int(fault not in {"inflight", "no_event", "stale", "stale_pin"})
    if fault != "revoked":
        assert (host / "control.json").read_bytes() == original
    if fault == "no_event":
        assert not (host / "journal.sqlite").exists()


def test_bound_observations_and_previous_tests(indexed):
    from strata_memory.application.host_observations import begin, finish
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_transfer import transfer

    repo, host, catalog, issue = indexed
    start, pin = issue("write", 0, None)
    assert _Bridge(start).save_checkpoint("one", "two", "d")["state"] == "new"
    mapping = dict(api=["unit2"], lint=["unit4"], pending=["unit1"])
    opts = dict(
        catalog=dict(catalog, facts=[], test_sources=mapping), environment="a" * 64, actions=("api", "lint", "pending")
    )
    first, pin = issue("read", 1, pin, **opts)
    for test, code in (("api", 0), ("lint", 1)):
        finish(begin(first, test, test), subprocess.CompletedProcess([], code))
    begin(first, "not_done", "pending")
    changed = dict(opts, catalog=dict(opts["catalog"], test_sources=dict(mapping, api=["unit5"])))
    second, pin = issue("read", 1, pin, **changed)
    assert _Bridge(second).resume_checkpoint()["tests"] == dict(api="unknown", lint="failed", pending="unknown")
    writer, pin = issue("continue", 1, pin, **opts)
    agent = _Bridge(writer)
    assert agent.resume_checkpoint()["tests"]["api"] == "passed"
    (repo / "fixture1.py").write_text("def revised(): pass")
    assert agent.save_checkpoint("two", "three", "d")["sequence"] == 2

    def grant(receipt):
        return dict(_transfer_options(indexed, "review"), **opts, role="read", editable=(), compare_previous=True)

    reader, pin = transfer(writer, pin, terminal=True, authorize=grant)
    assert "previous_tests" not in _Bridge(reader).resume_checkpoint()["project"]["previous_change"]
    with pytest.raises(ValueError):
        issue("read", 2, pin, **opts, compare_tests=("api",))
    for invalid in (("api", "api"), ("hidden",), ("pending", False)):
        with pytest.raises(ValueError):
            issue("read", 2, pin, **opts, compare_previous=True, compare_tests=invalid)
    reader, pin = issue("read", 2, pin, **changed, compare_previous=True, compare_tests=("api",))
    before = _Bridge(reader).resume_checkpoint()["project"]["previous_change"]
    assert before["previous_tests"] == {"api": "unknown"}
    assert before["test_transitions"] == {"api": "unknown"}
    options = dict(opts, compare_previous=True, compare_tests=opts["actions"])
    reader, pin = issue("read", 2, pin, **dict(options, environment="b" * 64))
    assert set(_Bridge(reader).resume_checkpoint()["project"]["previous_change"]["previous_tests"].values()) == {
        "unknown"
    }
    writer, pin = issue("continue", 2, pin, **options)
    body = json.loads(compose(writer, "handoff", 15000, 100, len)[0])["blocks"]
    assert body["previous_change"]["test_transitions"] == dict(api="unconfirmed", lint="unconfirmed", pending="unknown")
    assert body["previous_change"]["previous_tests"] == dict(api="passed", lint="failed", pending="unknown")
    assert body["previous_change"]["retest"] == dict(api="recheck", lint="no_known_impact", pending="recheck")
    assert set(body["observations"]["tests"].values()) == {"unknown"}
    assert body["observations"]["failed_actions"] == []
    agent = _Bridge(writer)
    assert agent.resume_checkpoint()["state"] == "current"
    (host / "observations.sqlite").rename(host / "retired.sqlite")
    assert agent.save_checkpoint("three", "four", "d") == dict(state="unavailable")


def test_large_journal_receipt_keeps_read_only_and_file_checks(indexed):
    import os

    from strata_memory.application.host_session import verify_save
    from strata_memory.application.host_transfer import transfer

    _, host, _, issue = indexed
    path, pin = issue("write", 0, None)
    dbpath = host / "journal.sqlite"
    assert verify_save(path)["state"] == "unavailable" and not dbpath.exists()
    assert _Bridge(path).save_checkpoint("one", "two", "d")["sequence"] == 1
    with closing(sqlite3.connect(dbpath)) as db, db:
        db.execute("CREATE TABLE other_stream(data BLOB)")
        db.execute("INSERT INTO other_stream VALUES(zeroblob(98304))")
    assert dbpath.stat().st_size > 65536
    data = dbpath.read_bytes()
    assert verify_save(path)["sequence"] == 1
    with closing(_Bridge(path)._open(read_only=True)) as db, pytest.raises(sqlite3.OperationalError):
        db.execute("DELETE FROM other_stream")
    dbpath.chmod(0o644)
    assert verify_save(path)["state"] == "unavailable"
    dbpath.chmod(0o600)
    os.link(dbpath, host / "alias")
    assert verify_save(path)["state"] == "unavailable"
    (host / "alias").unlink()
    target, _ = transfer(path, pin, terminal=True, authorize=lambda _: _transfer_options(indexed, "resume"))
    assert _Bridge(target).resume_checkpoint()["sequence"] == 1
    assert dbpath.read_bytes() == data


def test_python_index_across_handoff(indexed):
    repo, host, index, issue = indexed
    enabled = dict(index, python_root=".")
    (repo / "fixture1.py").write_text("import fixture0")
    (repo / "fixture3.py").write_text("from fixture2 import missing")
    (repo / "fixture4.py").write_text("__import__('fixture0')")
    (repo / "fixture6.py").write_text("import fixture4")
    path, pin = issue("write", 0, None, catalog=enabled)
    assert _Bridge(path).save_checkpoint("one", "code", "v1")["state"] == "new"
    with pytest.raises(ValueError):
        issue("read", 1, pin)
    with pytest.raises(ValueError):
        issue("read", 1, pin, catalog=dict(enabled, facts=[], python_root="src"))
    catalog = dict(enabled, facts=[], map_refs=["unit0", "unit1", "unit3"])
    path, pin = issue("continue", 1, pin, catalog=catalog)
    bridge = _Bridge(path)
    assert bridge.resume_checkpoint()["project"]["dependency_map"]["requires"] == {
        "unit0": [],
        "unit1": ["unit0"],
        "unit3": [],
    }
    (repo / "fixture0.py").write_text("changed=True")
    assert bridge.save_checkpoint("two", "code", "v2")["state"] == "new"
    path, pin = issue("read", 2, pin, catalog=catalog, compare_previous=True)
    history = _Bridge(path).resume_checkpoint()["project"]["previous_change"]["changes"]
    assert history["python"] == "partial"
    assert history["direct"] == ["unit0"]
    assert history["recheck"] == ["unit0", "unit1", "unit2", "unit3", "unit4", "unit6"]
    assert history["routes"]["unit1"] == dict(distance=1, next_hop="unit0")
    assert "unit3" not in history["routes"]
    (repo / "fixture1.py").write_text("pass")
    path, pin = issue("read", 2, pin, catalog=catalog)
    view = _Bridge(path).resume_checkpoint()["project"]
    assert view["dependency_map"]["requires"]["unit1"] == []
    assert "unit3" in view["changes"]["recheck"]
    with closing(sqlite3.connect(host / "journal.sqlite")) as db:
        assert "fixture0" not in db.execute("SELECT payload FROM checkpoint_index_v1 WHERE seq=1").fetchone()[0]


def test_locations_explicit_per_grant(indexed):
    import hashlib

    from strata_memory.application.host_pack import compose

    repo, host, index, issue = indexed
    writer, pin = issue("write", 0, None)
    assert _Bridge(writer).save_checkpoint("setup", "repair", "v1")["state"] == "new"
    spec = dict(
        file="fixture1.py",
        digest=hashlib.sha256((repo / "fixture1.py").read_bytes()).hexdigest(),
        symbols=["private_fixture_name"],
    )
    catalog = dict(index, facts=[], map_refs=["unit1"], landmarks={"unit1": spec})
    with pytest.raises(ValueError):
        issue("read", 1, pin, catalog=dict(catalog, map_refs=["unit2"]))
    path, pin = issue("read", 1, pin, catalog=catalog)
    body, _ = compose(path, "handoff", 10000, 0, len)
    assert json.loads(body)["blocks"]["project"]["locations"] == {
        "unit1": dict(state="static", file="fixture1.py", spans={"private_fixture_name": [1, 1]})
    }
    assert b"fixture2.py" not in body
    with pytest.raises(ValueError):
        compose(path, "handoff", 100, 0, len)
    current = _Bridge(path)
    (repo / "fixture1.py").write_text("def other(")
    view = current.resume_checkpoint()["project"]
    assert view["locations"] == {"unit1": {"state": "verify"}}
    with pytest.raises(ValueError):
        compose(path, "handoff", 10000, 0, len)
    other, pin = issue("read", 1, pin)
    assert current.resume_checkpoint() == {"state": "unavailable"}
    assert "locations" not in _Bridge(other).resume_checkpoint()["project"]
    with closing(sqlite3.connect(host / "journal.sqlite")) as db:
        assert "fixture1.py" not in db.execute("SELECT payload FROM checkpoint_index_v1").fetchone()[0]


def test_previous_failure_evidence_is_separate(indexed):
    from strata_memory.application.host_observations import begin, finish
    from strata_memory.application.host_pack import compose

    repo, host, index, issue = indexed
    path, pin = issue("write", 0, None)
    _Bridge(path).save_checkpoint("start", "code", "x")
    catalog = dict(index, facts=[], test_sources={"api": ["unit0"], "lint": ["unit1"]})
    opts = dict(catalog=catalog, actions=("api", "lint"), environment="4" * 64, diagnostics=("api", "lint"))
    path, pin = issue("continue", 1, pin, **opts)
    for n, name in enumerate(("api", "api", "lint")):
        finish(
            begin(path, "err" + str(n), name), subprocess.CompletedProcess([], 1), comparison=("private", "private ")
        )
    prior = _Bridge(path)
    assert prior.resume_checkpoint()["failure_streaks"]["api"]["count"] == 2
    (repo / "fixture0.py").write_text("def improved(): pass")
    assert prior.save_checkpoint("candidate", "check", "x")["sequence"] == 2
    opts.update(compare_previous=True, compare_tests=("api", "lint"))
    path, pin = issue("read", 2, pin, **opts)
    assert "previous_failures" not in _Bridge(path).resume_checkpoint()["project"]["previous_change"]
    catalog["compare_diagnostics"] = ["api"]
    for invalid in (
        dict(compare_tests=("lint",)),
        dict(diagnostics=("lint",)),
        dict(catalog=dict(catalog, compare_diagnostics=["api", "api"])),
        dict(catalog=dict(catalog, compare_diagnostics=[])),
    ):
        with pytest.raises(ValueError):
            issue("read", 2, pin, **dict(opts, **invalid))
    for change in (
        dict(environment="9" * 64),
        dict(catalog=dict(catalog, test_sources={"api": ["unit4"], "lint": ["unit1"]})),
    ):
        path, pin = issue("read", 2, pin, **dict(opts, **change))
        assert "previous_failures" not in _Bridge(path).resume_checkpoint()["project"]["previous_change"]

    path, pin = issue("continue", 2, pin, **opts)

    def read():
        body = compose(path, "review", 12000, 0, len)[0]
        assert b"private" not in body
        blocks = json.loads(body)["blocks"]
        assert "failure_kinds" not in blocks["observations"]
        transitions = blocks["previous_change"]["test_transitions"]
        expected = {"failed": "failed_then_failed", "passed": "failed_then_passed", "unknown": "unconfirmed"}
        assert transitions["api"] == expected[blocks["observations"]["tests"]["api"]]
        failures = blocks["previous_change"]["previous_failures"]
        assert set(failures) == {"api"}
        return failures["api"]

    failure = read()
    assert failure == {
        "kind": "extra_whitespace",
        "location": "trailing",
        "streak": {"count": 2, "window_full": False},
        "retest": "pending_check",
    }
    finish(begin(path, "repeat", "api"), subprocess.CompletedProcess([], 1))
    assert read()["retest"] == "still_failing"
    finish(begin(path, "fixed", "api"), subprocess.CompletedProcess([], 0))
    assert read()["retest"] == "now_passing"
    begin(path, "pending", "api")
    assert read()["retest"] == "pending_check"
    viewer = _Bridge(path)
    assert viewer.resume_checkpoint()["state"] == "current"
    with closing(sqlite3.connect(host / "observations.sqlite")) as db, db:
        db.execute("UPDATE failure_location_v1 SET label='leading'")
    assert viewer.save_checkpoint("cannot", "reuse", "x") == dict(state="unavailable")
    assert read()["location"] == "leading"
    revoke_session(host, pin)
    with pytest.raises(ValueError):
        read()


def _supervisor_session(indexed):
    _, _, _, issue = indexed
    start, pin = issue("write", 0, None)
    assert _Bridge(start).save_checkpoint("begin", "edit", "design")["state"] == "new"
    return issue("continue", 1, pin)


def _launch_options(launch, **overrides):
    defaults = dict(
        client="codex", purpose="handoff", total=16000, reserved=512, count=len, allow=lambda: True, launch=launch
    )
    return dict(defaults, **overrides)


def _deliver(config):
    bridge = _Bridge(config)
    assert bridge.resume_checkpoint()["state"] == "current"
    assert bridge.save_checkpoint("edit", "review", "design")["sequence"] == 2
    return subprocess.CompletedProcess([], 0)


def test_supervised_launch_race_and_restart(indexed):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from strata_memory.application.host_supervisor import advance, run_once, status

    path, pin = _supervisor_session(indexed)
    calls = []
    assert status(path, pin) == {"state": "not_started"}

    def dispatch(client, args, attempt):
        assert type(args) is tuple
        assert status(path, pin) == {"state": "in_doubt", "attempt": attempt}
        calls.append(client)
        return _deliver(path)

    fence = Barrier(2, timeout=15)

    def contender(client):
        fence.wait()
        return run_once(path, pin, **_launch_options(dispatch, client=client))

    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(contender, ("claude", "codex")))
    assert len(calls) == 1
    assert any(a["state"] == "recorded" for a in answers)
    assert status(path, pin) == dict(state="recorded", sequence=2, grade="reported")
    assert run_once(path, pin, **_launch_options(dispatch, count=lambda _: pytest.fail()))["sequence"] == 2
    assert len(calls) == 1
    new, control = advance(path, pin, authorize=lambda receipt: _transfer_options(indexed, "finish"))
    assert status(path, pin) == {"state": "unavailable"}
    assert status(new, control) == {"state": "not_started"}
    assert _Bridge(new).resume_checkpoint()["next_step"] == "review"


def test_supervisor_lost_exit(indexed):
    from strata_memory.application.host_supervisor import advance, record_exit, run_once, status

    path, pin = _supervisor_session(indexed)

    def stopped(client, args, attempt):
        _deliver(path)
        raise TimeoutError("private")

    uncertain = run_once(path, pin, **_launch_options(stopped))
    assert uncertain["state"] == "in_doubt"
    assert run_once(path, pin, **_launch_options(lambda *_: pytest.fail())) == uncertain
    assert status(path, pin) == uncertain
    with pytest.raises(ValueError, match="TRANSFER_UNAVAILABLE"):
        advance(path, pin, authorize=lambda _: pytest.fail())

    def ack(attempt, code):
        return record_exit(path, pin, attempt=attempt, result=subprocess.CompletedProcess([], code))

    assert ack("bad", 0) == dict(state="unavailable")
    assert ack(uncertain["attempt"], True) == dict(state="unavailable")
    assert status(path, pin) == uncertain
    for _ in range(2):
        assert ack(uncertain["attempt"], 0)["sequence"] == 2
    assert ack(uncertain["attempt"], 1) == dict(state="unavailable")
    (indexed[0] / "fixture0.py").write_text("after=True")
    assert status(path, pin) == dict(state="review_required")
    with pytest.raises(ValueError):
        advance(path, pin, authorize=lambda _: pytest.fail())


@pytest.mark.parametrize("code,save", [(0, False), (1, True), (-9, False)])
def test_supervisor_requires_both_proofs(indexed, code, save):
    from strata_memory.application.host_supervisor import advance, run_once, status

    path, pin = _supervisor_session(indexed)

    def dispatch(*_):
        if save:
            _deliver(path)
        return subprocess.CompletedProcess([], code, stdout="sensitive")

    assert run_once(path, pin, **_launch_options(dispatch)) == dict(state="review_required")
    with pytest.raises(ValueError):
        advance(path, pin, authorize=lambda _: pytest.fail())
    assert status(path, pin) == dict(state="review_required")
    assert run_once(path, pin, **_launch_options(lambda *_: pytest.fail())) == dict(state="review_required")


def test_supervisor_same_event_or_corruption(indexed):
    from strata_memory.application.host_supervisor import run_once, status

    _, host, _, issue = indexed
    path, pin = _supervisor_session(indexed)
    opts = _launch_options(lambda *_: pytest.fail())
    assert run_once(path, pin, **dict(opts, allow=lambda: False)) == dict(state="unavailable")
    assert status(path, pin) == dict(state="not_started")
    assert run_once(path, pin, **dict(opts, launch=lambda *_: None))["state"] == "in_doubt"
    issued, second = issue("continue", 1, pin)
    assert run_once(issued, second, **opts) == dict(state="unavailable")
    (claim,) = host.glob("*.claim")
    claim.write_bytes(b"")
    assert status(issued, second) == dict(state="unavailable")
    assert run_once(issued, second, **opts) == dict(state="unavailable")


def test_supervisor_denies_changed_context(indexed):
    from strata_memory.application.host_supervisor import run_once, status

    path, pin = _supervisor_session(indexed)

    def allow():
        (indexed[0] / "fixture0.py").write_text("stale=True")
        return True

    result = run_once(path, pin, **_launch_options(lambda *_: pytest.fail(), allow=allow))
    assert result == {"state": "review_required"}
    assert status(path, pin) == result


def _context_cli(path, *args):
    return subprocess.run(
        [sys.executable, "-B", "-m", "strata_memory", "context", "--session", str(path), *args],
        capture_output=True,
        timeout=20,
    )


def test_context_command(indexed):
    from strata_memory.application.host_pack import compose

    repo, host, index, issue = indexed
    writer, pin = issue("write", 0, None)
    assert _context_cli(writer).returncode == 1
    assert not (host / "journal.sqlite").exists()
    assert _Bridge(writer).save_checkpoint("phase", "act", "old")["state"] == "new"
    reader, pin = issue("continue", 1, pin)

    def snapshot():
        return {f.name: (f.stat().st_mtime_ns, f.read_bytes()) for f in host.iterdir() if f.is_file()}

    before = snapshot()
    result = _context_cli(reader)
    assert result.returncode == 0 and result.stdout == compose(reader, "resume", 65536, 0, len)[0]
    assert before == snapshot()
    reader, pin = issue("read", 1, pin)
    (repo / "fixture1.py").write_text("def incomplete(")
    interruption = _context_cli(reader)
    assert interruption.stdout == compose(reader, "interruption", 65536, 0, len)[0]
    assert b'"purpose":"interruption"' in interruption.stdout and b"old" not in interruption.stdout
    assert _context_cli(reader, "--purpose", "resume").returncode == 1
    assert _context_cli(reader, "--purpose", "interruption").stdout == interruption.stdout
    revoke_session(host, pin)
    result = _context_cli(reader)
    assert result.returncode == 1 and result.stdout == b"" and result.stderr == b"CONTEXT_UNAVAILABLE\n"


def test_context_command_parameters(indexed):
    _, host, index, issue = indexed
    for bad in (("--total", "1"), ("--session", "/sensitive"), ("--purpose", "--all"), ("--purpose", "secrets")):
        result = _context_cli(host, *bad)
        assert result.returncode == 2 and not result.stdout and str(host).encode() not in result.stderr
    assert _context_cli("not-absolute").returncode == 2
    path, pin = issue("inspect", 0, None, track=False, editable=(), catalog=dict(index, facts=[]))
    assert json.loads(_context_cli(path).stdout)["purpose"] == "overview"
    assert not (host / "journal.sqlite").exists()
    failed = _context_cli(path, "--total", "100", "--reserved", "30", "--o200k-file", str(host / "not-real"))
    assert failed.returncode == 1 and failed.stderr == b"CONTEXT_UNAVAILABLE\n"


def test_supervisor_does_not_bypass_exact_recovery(indexed):
    import hashlib

    from strata_memory.application.host_recovery import arm, settle
    from strata_memory.application.host_supervisor import advance, run_once, status

    repo, _, _, _ = indexed
    path, pin = _supervisor_session(indexed)
    new = b"def changed(): return 42"
    labels = dict(completed="work", next_step="review", decision="approved")
    ticket = arm(path, pin, expected=dict(unit0=hashlib.sha256(new).hexdigest()), **labels)
    launches = []

    def no_save(*_):
        launches.append(1)
        (repo / "fixture0.py").write_bytes(new)
        return subprocess.CompletedProcess([], 0)

    assert run_once(path, pin, **_launch_options(no_save)) == dict(state="review_required")
    assert run_once(path, pin, **_launch_options(no_save)) == dict(state="review_required")
    assert len(launches) == 1
    wrong = dict(labels, decision="wrong")
    assert settle(path, pin, ticket, terminal=True, **wrong) == dict(state="review_required")
    with pytest.raises(ValueError):
        advance(path, pin, authorize=lambda _: pytest.fail())
    assert settle(path, pin, ticket, terminal=True, **labels) == dict(state="recovered", sequence=2)
    receipt = status(path, pin)
    assert receipt["recovery"] == dict(origin="host_reconciled", interval="unknown")

    def review(row):
        assert row == receipt
        return _transfer_options(indexed, "next")

    after, _ = advance(path, pin, authorize=review)
    assert _Bridge(after).resume_checkpoint()["recovery"] == receipt["recovery"]


def test_supervisor_revocation_and_private_records(indexed):
    from strata_memory.application.host_supervisor import run_once, status

    _, host, _, _ = indexed
    path, pin = _supervisor_session(indexed)

    def cancelled(*_):
        revoke_session(host, pin)
        return subprocess.CompletedProcess([], 0)

    assert run_once(path, pin, **_launch_options(cancelled)) == dict(state="unavailable")
    assert status(path, pin) == dict(state="unavailable")
    (claim,) = host.glob("*.claim")
    assert not claim.stat().st_mode & 0o077
    assert str(path) not in claim.read_text() and pin not in claim.read_text()
    assert not list(host.glob("*.exit"))


def test_ordered_interruption_tracked(indexed):
    from strata_memory.application.host_pack import compose

    repo, _, catalog, issue = indexed
    path, pin = issue("write", 0, None)
    assert _Bridge(path).save_checkpoint("done", "old", "stale")["sequence"] == 1
    (repo / "fixture0.py").write_text("def incomplete(")
    cat = dict(catalog, facts=[], action_order=["repair"], action_requirements={"repair": ["fact:goal:missing"]})
    path, _ = issue("read", 1, pin, catalog=cat)
    blocks = json.loads(compose(path, "interruption", 12000, 64, len)[0])["blocks"]
    assert "next_check" not in blocks and "checkpoint" not in blocks
    assert blocks["interruption"]["interval"] == "unknown"


def test_explicit_outcomes_only():
    from strata_memory.algorithms.recovery_inputs import test_transitions

    class Poison(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise AssertionError

    states = ("passed", "failed", "unknown")
    before = {str(i): states[i // 3] for i in range(9)}
    after = {str(i): states[i % 3] for i in reversed(range(9))}
    expected = (
        "stable_pass",
        "regressed",
        "unconfirmed",
        "recovered",
        "repeated_failure",
        "unconfirmed",
        "first_pass",
        "first_failure",
        "unknown",
    )
    assert test_transitions(before, after) == tuple(zip(before, expected))
    for malformed in ({}, {"0": "passed"}, {Poison("0"): "passed"}, {"bad/key": "failed"}, {"a": Poison("passed")}):
        with pytest.raises(ValueError):
            test_transitions(before, malformed)


def _checked_session(indexed):
    _, _, index, issue = indexed
    start, pin = issue("write", 0, None)
    assert _Bridge(start).save_checkpoint("begin", "edit", "design")["state"] == "new"
    return issue(
        "continue",
        1,
        pin,
        actions=("unit",),
        environment="f" * 64,
        catalog=dict(index, facts=[], test_sources={"unit": ["unit0"]}),
    )


def test_checked_chain(indexed):
    from strata_memory.application.host_supervisor import advance, run_checked

    repo, _, _, _ = indexed
    path, pin = _checked_session(indexed)
    executions = []

    def check():
        executions.append("unit")
        return subprocess.CompletedProcess([], int("fixed" not in (repo / "fixture0.py").read_text()))

    def repair(*args):
        bridge = _Bridge(path)
        assert bridge.resume_checkpoint()["tests"] == {"unit": "failed"}
        (repo / "fixture0.py").write_text("fixed=True")
        assert bridge.save_checkpoint("repair", "verify", "decision")["sequence"] == 2
        return subprocess.CompletedProcess([], 0)

    params = dict(checks={"unit": check}, permit=lambda _: True, **_launch_options(repair))
    assert run_checked(path, pin, **dict(params, total=513))["state"] == "unavailable"
    for _ in range(2):
        assert run_checked(path, pin, **params)["sequence"] == 2
    assert executions == ["unit"]
    grant = _transfer_options(indexed, "after")
    grant.update(actions=("unit",), environment="f" * 64, compare_previous=True, compare_tests=("unit",))
    grant["catalog"]["test_sources"] = {"unit": ["unit0"]}
    next_path, key = advance(path, pin, authorize=lambda _: grant)

    def confirm(*args):
        bridge = _Bridge(next_path)
        value = bridge.resume_checkpoint()
        assert value["tests"] == {"unit": "passed"}
        assert value["project"]["previous_change"]["test_transitions"] == {"unit": "failed_then_passed"}
        assert bridge.save_checkpoint("verified", "review", "decision")["sequence"] == 3
        return subprocess.CompletedProcess([], 0)

    assert run_checked(next_path, key, **dict(params, launch=confirm, client="claude"))["sequence"] == 3
    assert executions == ["unit", "unit"]


def test_checked_race(indexed):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from strata_memory.application.host_supervisor import run_checked

    path, pin = _checked_session(indexed)
    started, release = Event(), Event()

    def check():
        started.set()
        assert release.wait(12)
        return subprocess.CompletedProcess([], 0)

    params = dict(checks={"unit": check}, permit=lambda _: True, **_launch_options(lambda *_: _deliver(path)))
    with ThreadPoolExecutor(2) as pool:
        running = pool.submit(run_checked, path, pin, **params)
        assert started.wait(10)
        try:
            assert run_checked(path, pin, **params)["state"] == "checks_pending"
        finally:
            release.set()
        assert running.result()["sequence"] == 2


@pytest.mark.parametrize("mode", ["denied", "changed", "lost", "extra", "invalid", "stale"])
def test_checked_refusal(indexed, mode):
    from strata_memory.application.host_supervisor import run_checked, status

    repo, _, _, _ = indexed
    path, pin = _checked_session(indexed)
    runs = []

    def check():
        runs.append(1)
        if mode == "lost":
            raise RuntimeError("private")
        if mode == "changed":
            (repo / "fixture1.py").write_text("unexpected")
        return subprocess.CompletedProcess([], True if mode == "invalid" else 0)

    params = dict(
        checks={"unit": check}, permit=lambda _: mode != "denied", **_launch_options(lambda *_: pytest.fail())
    )
    if mode == "extra":
        params["checks"]["unapproved"] = check
    for _ in range(2):
        result = run_checked(path, pin if mode != "stale" else "a" * 64, **params)
        assert result in ({"state": "unavailable"}, {"state": "checks_pending"})
    assert status(path, pin) == {"state": "not_started"}
    assert len(runs) == int(mode in ("changed", "lost", "invalid"))


def test_retest_order_authorized_evidence(indexed):
    from strata_memory.application.host_observations import begin, finish
    from strata_memory.application.host_pack import compose

    repo, _, catalog, issue = indexed
    start, pin = issue("write", 0, None)
    assert _Bridge(start).save_checkpoint("phase", "edit", "d")["sequence"] == 1
    aliases = ["lint", "api", "hidden", "pending"]
    data = dict(catalog, facts=[], test_sources={"api": ["unit2"], "lint": ["unit4"], "hidden": ["unit1"]})
    params = dict(actions=tuple(aliases), environment="b" * 64)
    writer, pin = issue("continue", 1, pin, catalog=data, **params)
    finish(begin(writer, "lint_prior", "lint"), subprocess.CompletedProcess([], 1))
    bridge = _Bridge(writer)
    assert bridge.resume_checkpoint()["state"] == "current"
    (repo / "fixture1.py").write_text("def updated(): pass")
    assert bridge.save_checkpoint("edited", "check", "d")["sequence"] == 2
    order = ["lint", "pending", "api"]
    for invalid in ([], ["lint", "lint"], ["private"], [None], "api"):
        with pytest.raises(ValueError):
            issue("read", 2, pin, catalog=dict(data, retest_order=invalid), compare_previous=True, **params)
    options = dict(params, catalog=dict(data, retest_order=order))
    with pytest.raises(ValueError):
        issue("read", 2, pin, **options)
    reader, pin = issue("read", 2, pin, **options, compare_previous=True)
    before = _Bridge(reader).resume_checkpoint()["project"]["previous_change"]
    assert [v["reason"] for v in before["check_priority"]] == ["affected", "unmapped", "no_known_impact"]
    reader, pin = issue("read", 2, pin, **options, compare_previous=True, compare_tests=("lint",))
    failed = _Bridge(reader).resume_checkpoint()["project"]["previous_change"]
    assert failed["check_mapping"] == {"unit1": "unmapped", "unit2": "mapped_pending"}
    assert failed["check_priority"][0] == dict(action="lint", reason="prior_failure")
    finish(begin(reader, "lint_now", "lint"), subprocess.CompletedProcess([], 0))
    finish(begin(reader, "api_now", "api"), subprocess.CompletedProcess([], 1))
    finish(begin(reader, "hidden_now", "hidden"), subprocess.CompletedProcess([], 1))
    begin(reader, "pending_now", "pending")
    raw, _ = compose(reader, "handoff", 16000, 0, len)
    previous = json.loads(raw)["blocks"]["previous_change"]
    # Even a failed check outside retest_order must not mark unit1.
    assert previous["check_mapping"] == {"unit1": "unmapped", "unit2": "mapped_failure"}
    assert previous["advisory_only"] is True
    assert previous["check_priority"] == [
        dict(action="api", reason="review_failure"),
        dict(action="pending", reason="unmapped"),
    ]
    with pytest.raises(ValueError):
        compose(reader, "handoff", 64, 0, len)


def _restriction(indexed):
    from strata_memory.application.host_grant import restrict_session
    from strata_memory.application.host_observations import begin, finish

    repo, host, _, issue = indexed
    start, pin = issue("write", 0, None)
    writer = _Bridge(start)
    (repo / "fixture1.py").write_text("work_in_progress = True")
    assert writer.save_checkpoint("restricted_label", "old_action", "secret_choice")["sequence"] == 1
    old, pin = issue("continue", 1, pin, environment="b" * 64, actions=("test",))
    client = _Bridge(old)
    finish(begin(old, "trial", "test"), subprocess.CompletedProcess([], 0))
    assert client.resume_checkpoint()["tests"] == {"test": "passed"}
    kept = ("fixture1.py", "fixture2.py")
    retired = restrict_session(host, pin, keep=kept, policy=2, deletion=3)
    assert client.resume_checkpoint()["state"] == "unavailable"
    assert client.save_checkpoint("done", "next", "d")["state"] == "unavailable"
    assert "fixture0" not in (host / "control.json").read_text()
    options = dict(
        _transfer_options(indexed, "after_restriction"),
        paths=kept,
        policy=2,
        deletion=3,
        epoch="second",
        observed_epoch="second",
        actions=("test",),
        environment="b" * 64,
        catalog=dict(module="project", sources={"a": kept[0], "b": kept[1]}, facts=[]),
    )
    return retired, options


def test_restricted_resume(indexed):
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_restricted import resume, review

    repo, host, _, issue = indexed
    retired, options = _restriction(indexed)
    private = repo / "fixture0.py"
    private.unlink()
    private.symlink_to("missing")
    ticket = review(host, retired, **options)
    path, pin = resume(host, retired, ticket, allow=lambda _: True, **options)
    payload = compose(path, "handoff", 65536, 0, len)[0]
    for forbidden in (b"restricted_label", b"old_action", b"secret_choice", b"fixture0", b"passed"):
        assert forbidden not in payload
    client = _Bridge(path)
    view = client.resume_checkpoint()
    assert view["recovery"]["interval"] == "unknown"
    assert view["tests"] == {"test": "unknown"}
    assert view["decision"] is None
    assert view["completed"] == "scope_reduced" and view["next_step"] == "verify_remaining"
    assert (repo / "fixture1.py").read_text() == "work_in_progress = True"
    (repo / "fixture1.py").write_text("work_in_progress = False")
    assert client.save_checkpoint("fixed", "review", "new")["sequence"] == 2
    with pytest.raises(ValueError):
        resume(host, retired, ticket, allow=lambda _: True, **options)
    private.unlink()
    private.write_text("restored")
    pin = revoke_session(host, pin)
    with pytest.raises(ValueError):
        issue("write", 0, pin, epoch="third", observed_epoch="third", policy=3, deletion=4)


def test_restricted_grant_refuses_drift(indexed):
    from strata_memory.application.host_restricted import resume, review

    repo, host, _, _ = indexed
    retired, options = _restriction(indexed)
    ticket = review(host, retired, **options)
    for change in [
        dict(paths=("fixture0.py",)),
        dict(epoch="first", observed_epoch="first"),
        dict(policy=1),
        dict(deletion=1),
        dict(compare_previous=True),
        dict(scope=("a",) * 5),
    ]:
        with pytest.raises(ValueError):
            review(host, retired, **dict(options, **change))
    for change in [dict(event="other"), dict(editable=()), dict(revision="r2")]:
        with pytest.raises(ValueError):
            resume(host, retired, ticket, allow=lambda _: True, **dict(options, **change))
    with pytest.raises(ValueError):
        resume(host, retired, ticket, allow=lambda _: 1, **options)

    def drift(_):
        (repo / "fixture2.py").write_text("unreviewed")
        return True

    with pytest.raises(ValueError):
        resume(host, retired, ticket, allow=drift, **options)
    assert not json.loads((host / "control.json").read_bytes())["enabled"]


def test_restricted_crash_and_race(indexed, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from strata_memory.application import host_grant
    from strata_memory.application.host_restricted import resume, review

    _, host, _, _ = indexed
    retired, options = _restriction(indexed)
    ticket = review(host, retired, **options)
    publish = host_grant._publish

    def fail(*args, **kwargs):
        if kwargs.get("activate"):
            raise OSError("private")
        return publish(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(host_grant, "_publish", fail)
        with pytest.raises(ValueError, match="RESTRICTED_UNAVAILABLE"):
            resume(host, retired, ticket, allow=lambda _: True, **options)

    def retry(_):
        try:
            return resume(host, retired, ticket, allow=lambda _: True, **options)
        except ValueError:
            return None

    with ThreadPoolExecutor(2) as pool:
        result = [v for v in pool.map(retry, range(2)) if v]
    assert len(result) == 1
    assert _Bridge(result[0][0]).resume_checkpoint()["sequence"] == 1


def test_invalid_restriction_still_retires(indexed):
    from strata_memory.application.host_grant import restrict_session

    _, host, _, issue = indexed
    path, pin = _supervisor_session(indexed)
    new = restrict_session(host, pin, keep=("unapproved.py",), policy=2, deletion=1)
    with pytest.raises(ValueError):
        _Bridge(path)
    with pytest.raises(ValueError):
        issue("write", 0, new, policy=2, epoch="new", observed_epoch="new")


def test_restricted_invalid_options_do_not_consume_seed(indexed):
    from strata_memory.application.host_restricted import resume, review

    _, host, _, _ = indexed
    retired, options = _restriction(indexed)
    for update in (dict(actions=("test", "test")), dict(diagnostics=("extra",))):
        bad = dict(options, **update)
        with pytest.raises(ValueError):
            resume(host, retired, review(host, retired, **bad), allow=lambda _: True, **bad)
    ticket = review(host, retired, **options)
    reader, _ = resume(host, retired, ticket, allow=lambda _: True, **options)
    assert _Bridge(reader).resume_checkpoint()["sequence"] == 1


def _before_launch(indexed):
    import shutil

    _, host, index, issue = indexed
    host.parent.chmod(0o700)
    writer, pin = issue("write", 0, None, protect_restore=True)
    assert _Bridge(writer).save_checkpoint("begin", "edit", "design")["state"] == "new"
    path, pin = issue(
        "continue",
        1,
        pin,
        actions=("unit",),
        environment="f" * 64,
        catalog=dict(index, facts=[], test_sources={"unit": ["unit0"]}),
    )
    backup = host.with_name("backup")
    shutil.copytree(host, backup)

    def restore():
        host.rename(host.with_name("retained"))
        shutil.copytree(backup, host)

    return path, pin, restore


@pytest.mark.parametrize("saved", [False, True])
def test_same_grant_restore_launch(indexed, saved):
    from strata_memory.application.host_supervisor import advance, run_once, status

    path, pin, restore = _before_launch(indexed)
    calls = []

    def launch(client, args, attempt):
        calls.append(client)
        if saved:
            return _deliver(path)

    first = run_once(path, pin, **_launch_options(launch))
    assert first["state"] == ("recorded" if saved else "in_doubt")
    restore()
    expected = {"state": "review_required"} if saved else first
    assert status(path, pin) == expected
    assert run_once(path, pin, **_launch_options(launch, client="claude")) == expected
    assert calls == ["codex"]
    with pytest.raises(ValueError):
        advance(path, pin, authorize=lambda _: pytest.fail())


@pytest.mark.parametrize("done", [False, True])
def test_same_grant_restore_check(indexed, done):
    from strata_memory.application.host_supervisor import run_checked

    path, pin, restore = _before_launch(indexed)
    calls = []

    def unit():
        calls.append("unit")
        if done:
            return subprocess.CompletedProcess([], 1)
        raise TimeoutError

    def launch(*args):
        assert _Bridge(path).resume_checkpoint()["tests"]["unit"] == "failed"
        calls.append("launch")
        return _deliver(path)

    opts = dict(checks={"unit": unit}, permit=lambda _: True, **_launch_options(launch))
    assert run_checked(path, pin, **dict(opts, allow=lambda: False))["state"] == "unavailable"
    restore()
    result = run_checked(path, pin, **opts)
    assert calls == (["unit", "launch"] if done else ["unit"])
    assert result["state"] == ("recorded" if done else "checks_pending")


@pytest.mark.parametrize("fault", ["missing", "permissions", "db", "directory"])
def test_execution_store_fail_closed_but_revoke(indexed, fault):
    import shutil

    from strata_memory.application.host_supervisor import run_once, status

    path, pin, _ = _before_launch(indexed)
    host = path.parent
    (events,) = host.parent.glob(".strata-events-*")
    db = events / "observations.sqlite"
    if fault == "db":
        other = events / "saved"
        db.rename(other)
        shutil.copy2(other, db)
    elif fault == "permissions":
        events.chmod(0o755)
    else:
        saved = events.with_name("saved")
        events.rename(saved)
        if fault == "directory":
            shutil.copytree(saved, events)
    assert status(path, pin)["state"] == "unavailable"
    assert run_once(path, pin, **_launch_options(lambda *_: pytest.fail()))["state"] == "unavailable"
    assert revoke_session(host, pin) != pin


def test_execution_store_transfer(indexed):
    from strata_memory.application.host_supervisor import advance, run_once, status

    path, pin, _ = _before_launch(indexed)
    assert run_once(path, pin, **_launch_options(lambda *_: _deliver(path)))["state"] == "recorded"
    new, pin2 = advance(path, pin, authorize=lambda _: _transfer_options(indexed, "new"))
    assert json.loads(path.read_bytes())["event_store"] == json.loads(new.read_bytes())["event_store"]
    assert status(new, pin2) == {"state": "not_started"}
    assert status(path, pin) == {"state": "unavailable"}


def _forward_setup(indexed):
    import hashlib

    repo, host, catalog, issue = indexed
    path, pin = issue("write", 0, None, protect_restore=True)
    assert _Bridge(path).save_checkpoint("old", "publish", "obsolete")["state"] == "new"
    pins = {ref: hashlib.sha256((repo / f).read_bytes()).hexdigest() for ref, f in catalog["sources"].items()}

    def head():
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo).decode().strip()

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Dev",
                "-c",
                "user.email=dev@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=repo,
            check=True,
        )

    source = head()
    facts = [
        dict(ref=ref, module="project", source=ref, field=field, text="safe", status="approved", digest=pins[ref])
        for ref, field in (("unit2", "stage"), ("unit4", "goal"))
    ]
    return dict(catalog, pins=pins, facts=facts, forward=dict(start=source, end=None)), head, git, pin


def test_forward_reverted_and_dirty(indexed):
    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_reconcile import preview

    repo, host, _, issue = indexed
    catalog, head, git, pin = _forward_setup(indexed)
    f = repo / "fixture1.py"
    original = f.read_bytes()
    f.write_text("def changed(a,b): return a")
    git("commit", "-qam", "interface")
    f.write_bytes(original)
    git("commit", "-qam", "restore")
    catalog["forward"]["end"] = head()
    dirty = repo / "fixture3.py"
    dirty.write_text("def unfinished(")
    path, pin = issue("read", 1, pin, catalog=catalog)
    report = preview(path)
    view = report["project"]
    changes = view["changes"]
    assert changes["basis"] == "linear_forward"
    assert changes["committed"] == ["unit1"]
    assert changes["workspace"] == ["unit3"]
    assert changes["recheck"] == ["unit1", "unit2", "unit3"]
    assert view["fields"]["stage"]["state"] == "verify"
    assert view["fields"]["goal"]["state"] == "known"
    payload, _ = compose(path, "interruption", 8192, 0, len)
    assert b"publish" not in payload and b"fixture1" not in payload
    opts = dict(event="accepted", completed="inspected", next_step="repair", decision="local")
    assert confirm(host, pin, report, **opts)["state"] == "new"
    assert confirm(host, pin, report, **opts)["state"] == "replay"
    path, _ = issue("continue", 2, pin, catalog=catalog, compare_previous=True)
    blocks = json.loads(compose(path, "handoff", 8192, 0, len)[0])["blocks"]
    assert blocks["checkpoint"]["next_step"] == "repair"
    assert blocks["previous_change"]["changes"] == changes
    assert blocks["stage"]["state"] == "verify"
    bridge = _Bridge(path)
    assert bridge.resume_checkpoint()["state"] == "current"
    assert dirty.read_text() == "def unfinished("
    dirty.write_text("def ready(): pass")
    assert bridge.save_checkpoint("fixed", "test", "local")["sequence"] == 3


@pytest.mark.parametrize("bad", ["branch", "merge", "untracked", "wrong", "detached", "unapproved", "history_gap"])
def test_forward_reject(indexed, bad):
    repo, _, _, issue = indexed
    c, head, git, pin = _forward_setup(indexed)
    if bad == "branch":
        git("switch", "-qc", "other")
    if bad == "merge":
        git("switch", "-qc", "side")
        git("commit", "--allow-empty", "-qm", "side")
        git("switch", "-q", "-")
    if bad == "history_gap":
        git("rm", "-q", "fixture1.py")
        git("commit", "-qm", "lost")
        git("restore", "--source", c["forward"]["start"], "--staged", "--worktree", "--", "fixture1.py")
    git("commit", "--allow-empty", "-qm", "new")
    if bad == "merge":
        git("merge", "--no-ff", "-qm", "joined", "side")
    if bad == "detached":
        git("switch", "--detach", "-q")
    c["forward"]["end"] = "0" * 40 if bad == "wrong" else head()
    if bad == "unapproved":
        from strata_memory.application.host_reconcile import preview

        c.pop("forward")
        path, _ = issue("read", 1, pin, catalog=c)
        assert _Bridge(path).resume_checkpoint()["project"]["changes"]["state"] == "base_changed"
        with pytest.raises(ValueError):
            preview(path)
    else:
        with pytest.raises(ValueError):
            issue("read", 1, pin, catalog=c, track=bad != "untracked")


def test_forward_compare_changed_during_review(indexed):
    from strata_memory.application.host_reconcile import preview

    _, host, _, issue = indexed
    c, head, git, pin = _forward_setup(indexed)
    git("commit", "--allow-empty", "-qm", "unrelated")
    c["forward"]["end"] = head()
    path, pin = issue("read", 1, pin, catalog=c)
    report = preview(path)
    assert report["project"]["changes"]["recheck"] == []
    git("commit", "--allow-empty", "-qm", "moved")
    with pytest.raises(ValueError):
        confirm(host, pin, report, event="wrong", completed="review", next_step="read", decision="local")
    assert _Bridge(path).resume_checkpoint() == dict(state="unavailable")


def test_forward_window_bound_and_private_paths(indexed):
    from strata_memory.application.host_reconcile import preview

    repo, _, _, issue = indexed
    catalog, head, git, pin = _forward_setup(indexed)
    (repo / "other-team.txt").write_text("secret-project")
    git("add", "other-team.txt")
    git("commit", "-qm", "other-team")
    for _ in range(15):
        git("commit", "--allow-empty", "-qm", "unrelated")
    catalog["forward"]["end"] = head()
    path, pin = issue("read", 1, pin, catalog=catalog)
    report = preview(path)
    assert "other-team" not in json.dumps(report) and "secret-project" not in json.dumps(report)
    assert report["project"]["changes"]["committed"] == []
    git("commit", "--allow-empty", "-qm", "past-limit")
    catalog["forward"]["end"] = head()
    with pytest.raises(ValueError, match="UNPROVEN_FORWARD"):
        issue("read", 1, pin, catalog=catalog)


def test_forward_unapproved_later_jump(indexed):
    from strata_memory.application.host_reconcile import preview

    repo, host, _, issue = indexed
    catalog, head, git, pin = _forward_setup(indexed)
    (repo / "fixture1.py").write_text("def original(a,b): pass")
    git("commit", "-qam", "changed")
    catalog["forward"]["end"] = head()
    path, pin = issue("read", 1, pin, catalog=catalog)
    summary = preview(path)
    changes = summary["project"]["changes"]
    assert changes["interfaces"]["unit1"]["changed"] + changes["interfaces"]["unit1"]["added"] == 1
    assert changes["committed"] == ["unit1"]
    assert changes["workspace"] == ["unit1"]
    assert (
        confirm(host, pin, summary, event="accepted", completed="seen", next_step="test", decision="local")["state"]
        == "new"
    )
    path, _ = issue("read", 2, pin, catalog=catalog, compare_previous=True)
    git("commit", "--allow-empty", "-qm", "unauthorized")
    with pytest.raises(ValueError):
        preview(path)
    assert _Bridge(path).resume_checkpoint() == {"state": "unavailable"}


def _sync_client(kind, options):
    import tomllib

    from strata_memory.application.host_pack_server import _Delivery

    cfg = (
        json.loads(options[2])["mcpServers"]["strata"]
        if kind == "claude"
        else tomllib.loads("\n".join(options[1::2]))["mcp_servers"]["strata"]
    )
    return _Delivery(*cfg["args"][-5:])


def test_startup_sync_two_clients(indexed):
    from strata_memory.application.host_supervisor import advance, run_once, status

    path, pin = _supervisor_session(indexed)
    packets = []

    def dispatch(kind, options, attempt):
        assert "private-owner" not in str(options)
        editor = _sync_client(kind, options)
        data = json.loads(editor.recovery_context())
        packets.append(data["blocks"]["sync"])
        assert editor.save_checkpoint("edited", "review", "design")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    for n, owner in enumerate(("private-owner", "tester", "private-owner", "private-owner", "tester"), 1):
        opts = _launch_options(dispatch, subscriber=owner, client="codex" if owner == "tester" else "claude")
        result = run_once(path, pin, **opts)
        assert result["state"] == "recorded" and result["sequence"] == n + 1
        assert status(path, pin) == run_once(path, pin, **opts) == result
        if n < 5:
            grant = _transfer_options(indexed, "task" + str(n))
            if n == 3:
                grant.update(actions=("unit",), environment="f" * 64)
            path, pin = advance(path, pin, authorize=lambda _: grant)
    assert [v["state"] for v in packets] == ["snapshot", "snapshot", "delta", "snapshot", "snapshot"]
    assert packets[2]["after"] == 1 and [c["sequence"] for c in packets[2]["changes"]] == [2, 3]
    assert packets[3]["discard_previous"] and "changes" not in packets[3]


@pytest.mark.parametrize("mode", ["no_read", "no_save", "bypass", "rollback"])
def test_startup_sync_unconsumed(indexed, mode, monkeypatch):
    from strata_memory.application import host_sync
    from strata_memory.application.host_supervisor import run_once

    path, pin = _supervisor_session(indexed)
    hits = []
    original = host_sync.record

    def fail(*a):
        original(*a)
        raise ValueError

    def dispatch(kind, options, attempt):
        hits.append(attempt)
        editor = _sync_client(kind, options)
        if mode == "bypass":
            return _deliver(path)
        if mode != "no_read":
            assert "sync" in json.loads(editor.recovery_context())["blocks"]
        if mode == "rollback":
            monkeypatch.setattr(host_sync, "record", fail)
        if mode != "no_save":
            assert editor.save_checkpoint("edited", "review", "design") == {"state": "unavailable"}
        return subprocess.CompletedProcess([], 0)

    opts = _launch_options(dispatch, subscriber="reviewer")
    assert run_once(path, pin, **dict(opts, total=513)) == {"state": "unavailable"}
    for _ in range(2):
        assert run_once(path, pin, **opts) == {"state": "review_required"}
    assert len(hits) == 1
    with closing(_Bridge(path)._open(read_only=True)) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='startup_receipts_v1'").fetchone()
        assert db.execute("SELECT count(*) FROM host_events_v1").fetchone()[0] == (2 if mode == "bypass" else 1)


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_supervisor_second_live_allow_positive(indexed, client):
    from strata_memory.application.host_supervisor import run_once, status

    path, pin = _supervisor_session(indexed)
    approvals = []
    launches = []

    def allow():
        approvals.append(len(approvals) + 1)
        return True

    def launch(actual, args, attempt):
        assert actual == client and type(args) is tuple and type(attempt) is str
        assert len(approvals) == 2
        launches.append(actual)
        return _deliver(path)

    result = run_once(path, pin, **_launch_options(launch, client=client, allow=allow))
    assert result == dict(state="recorded", sequence=2, grade="reported")
    assert status(path, pin) == result
    assert approvals == [1, 2] and launches == [client]


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize("answer", [False, None, 1, "error"])
def test_supervisor_second_live_allow_failure_survives_restart(indexed, client, answer):
    from strata_memory.application.host_supervisor import run_once, status

    path, pin, restore = _before_launch(indexed)
    approvals = []

    def allow():
        approvals.append(len(approvals) + 1)
        if len(approvals) == 1:
            return True
        if answer == "error":
            raise RuntimeError("synthetic authorization failure")
        return answer

    opts = _launch_options(lambda *_: pytest.fail("launch after second denial"), client=client, allow=allow)
    assert run_once(path, pin, **opts) == dict(state="review_required")
    assert status(path, pin) == dict(state="review_required")
    assert len(approvals) == 2

    restore()
    assert status(path, pin) == dict(state="review_required")
    assert run_once(path, pin, **opts) == dict(state="review_required")
    assert len(approvals) == 2


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_supervisor_second_live_allow_drift_is_not_launched(indexed, client):
    from strata_memory.application.host_supervisor import run_once, status

    repo, _, _, _ = indexed
    path, pin = _supervisor_session(indexed)
    approvals = []

    def allow():
        approvals.append(len(approvals) + 1)
        if len(approvals) == 2:
            (repo / "fixture0.py").write_text("changed_by_second_allow=True")
        return True

    opts = _launch_options(lambda *_: pytest.fail("launch after callback drift"), client=client, allow=allow)
    assert run_once(path, pin, **opts) == dict(state="review_required")
    assert status(path, pin) == dict(state="review_required")
    assert run_once(path, pin, **opts) == dict(state="review_required")
    assert len(approvals) == 2


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_observation_second_permit_positive_preview_and_cached(indexed, client):
    from strata_memory.application.host_supervisor import preview, run_checked

    path, pin = _checked_session(indexed)
    approvals = []
    executions = []
    launches = []

    def permit(action):
        approvals.append(action)
        return True

    def check():
        assert approvals == ["unit", "unit"]
        executions.append("unit")
        return subprocess.CompletedProcess([], 0)

    seen = preview(
        path,
        pin,
        client=client,
        total=16000,
        reserved=512,
        count=len,
        checks={"unit": check},
        permit=permit,
    )
    assert seen["state"] == "inspected"
    assert seen["packet"]["blocks"]["observations"]["tests"] == {"unit": "passed"}
    assert approvals == ["unit", "unit"] and executions == ["unit"]

    def launch(actual, args, attempt):
        assert actual == client and type(args) is tuple and type(attempt) is str
        assert approvals == ["unit", "unit", "unit"]
        launches.append(actual)
        return _deliver(path)

    opts = dict(checks={"unit": check}, permit=permit, **_launch_options(launch, client=client))
    assert run_checked(path, pin, **opts) == dict(state="recorded", sequence=2, grade="reported")
    assert run_checked(path, pin, **opts)["state"] == "recorded"
    assert approvals == ["unit", "unit", "unit"]
    assert executions == ["unit"] and launches == [client]


@pytest.mark.parametrize("answer", [False, None, 1, "true", "error"])
def test_observation_second_permit_denial_can_retry(indexed, answer):
    from strata_memory.application.host_supervisor import run_checked, status

    path, pin = _checked_session(indexed)
    approvals = []
    executions = []

    def permit(action):
        approvals.append(action)
        if len(approvals) == 2:
            if answer == "error":
                raise RuntimeError("synthetic permit failure")
            return answer
        return True

    def check():
        executions.append("unit")
        return subprocess.CompletedProcess([], 0)

    denied = dict(
        checks={"unit": check},
        permit=permit,
        **_launch_options(lambda *_: pytest.fail("runner client launched after permit denial")),
    )
    assert run_checked(path, pin, **denied) == {"state": "unavailable"}
    assert status(path, pin) == {"state": "not_started"}
    assert approvals == ["unit", "unit"] and executions == []

    assert run_checked(path, pin, **dict(denied, launch=lambda *_: _deliver(path))) == dict(
        state="recorded", sequence=2, grade="reported"
    )
    assert approvals == ["unit", "unit", "unit", "unit"]
    assert executions == ["unit"]


def test_observation_second_permit_denial_can_reopen(indexed):
    from strata_memory.application.host_supervisor import run_checked, status

    path, pin, restore = _before_launch(indexed)
    approvals = []
    executions = []

    def permit(action):
        approvals.append(action)
        return len(approvals) != 2

    def check():
        executions.append("unit")
        return subprocess.CompletedProcess([], 0)

    opts = dict(checks={"unit": check}, permit=permit, **_launch_options(lambda *_: _deliver(path)))
    assert run_checked(path, pin, **opts) == {"state": "unavailable"}
    assert executions == []
    restore()
    assert status(path, pin) == {"state": "not_started"}
    assert run_checked(path, pin, **opts) == dict(state="recorded", sequence=2, grade="reported")
    assert approvals == ["unit", "unit", "unit", "unit"]
    assert executions == ["unit"]


@pytest.mark.parametrize("approved", [True, False])
def test_observation_second_permit_tree_mutation_stays_pending(indexed, approved):
    from strata_memory.application.host_supervisor import run_checked, status

    repo, _, _, _ = indexed
    path, pin = _checked_session(indexed)
    target = repo / "fixture0.py"
    original = target.read_bytes()
    approvals = []
    executions = []

    def permit(action):
        approvals.append(action)
        if len(approvals) == 2:
            target.write_bytes(original + b"\n# synthetic callback drift\n")
            return approved
        return True

    def check():
        executions.append("unit")
        return subprocess.CompletedProcess([], 0)

    opts = dict(
        checks={"unit": check},
        permit=permit,
        **_launch_options(lambda *_: pytest.fail("client launched after tree drift")),
    )
    assert run_checked(path, pin, **opts) == {"state": "unavailable"}
    assert executions == []
    target.write_bytes(original)
    assert run_checked(path, pin, **opts) == {"state": "checks_pending"}
    assert approvals == ["unit", "unit", "unit"] and executions == []
    assert status(path, pin) == {"state": "not_started"}
    resumed = _Bridge(path).resume_checkpoint()
    assert resumed["state"] == "current" and resumed["tests"] == {"unit": "unknown"}


def test_observation_runner_failure_keeps_ambiguous_pending(indexed):
    from strata_memory.application.host_supervisor import preview, run_checked, status

    path, pin = _checked_session(indexed)
    approvals = []
    executions = []

    def permit(action):
        approvals.append(action)
        return True

    def check():
        executions.append("unit")
        raise TimeoutError("synthetic ambiguous runner failure")

    opts = dict(
        checks={"unit": check},
        permit=permit,
        **_launch_options(lambda *_: pytest.fail("client launched with ambiguous check")),
    )
    assert run_checked(path, pin, **opts) == {"state": "unavailable"}
    assert run_checked(path, pin, **opts) == {"state": "checks_pending"}
    assert preview(
        path,
        pin,
        client="codex",
        total=16000,
        reserved=512,
        count=len,
        checks={"unit": check},
        permit=permit,
    ) == {"state": "checks_pending"}
    assert approvals == ["unit", "unit", "unit", "unit"]
    assert executions == ["unit"]
    assert status(path, pin) == {"state": "not_started"}
    assert _Bridge(path).resume_checkpoint()["tests"] == {"unit": "unknown"}
