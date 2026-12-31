import asyncio
import hashlib
import json
import subprocess

import pytest

from strata_memory.application.host_bridge import _Bridge, _server


@pytest.fixture
def host(tmp_path):
    root = tmp_path / "work"
    root.mkdir()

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
            cwd=root,
            check=True,
        )

    git("init", "-q")
    (root / "code.py").write_text("a=1")
    git("add", "code.py")
    git("commit", "-qm", "init")
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)

    def config(role, upper, **changes):
        c = dict(
            role=role,
            enabled=True,
            root=str(root),
            scope=["tenant", "user", "project", "task", "git"],
            paths=["code.py"],
            upper=upper,
            event=f"ev-{upper}",
            revision="r",
            policy=1,
            deletion=1,
            epoch="generation",
            observed_epoch="generation",
        )
        c.update(changes)
        path = folder / (role + str(upper) + ".json")
        path.write_text(json.dumps(c))
        path.chmod(0o600)
        grant = {k: c[k] for k in ("enabled", "root", "paths", "scope", "epoch", "revision", "policy", "deletion")}
        auth = folder / "control.json"
        grant["sessions"] = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()}
        auth.write_text(json.dumps(grant))
        auth.chmod(0o600)
        return path

    return root, config


def test_two_hosts(host):
    root, c = host
    writer = _Bridge(c("write", 0))
    assert writer.resume_checkpoint() == {"state": "unavailable"}
    assert writer.save_checkpoint("first", "second", "secret:bad")["state"] == "unavailable"
    assert writer.save_checkpoint("first", "second", "D1")["state"] == "new"
    assert writer.save_checkpoint("first", "second", "D1")["state"] == "replay"
    assert writer.save_checkpoint("first", "second", "D2")["state"] == "unavailable"
    nxt = _Bridge(c("continue", 1))
    assert nxt.save_checkpoint("second", "done", "D1")["state"] == "unavailable"
    assert nxt.resume_checkpoint()["decision"] == "D1"
    (root / "code.py").write_text("a=2")
    assert nxt.save_checkpoint("second", "done", "D1")["state"] == "new"
    reader = _Bridge(c("read", 2))
    assert reader.resume_checkpoint()["completed"] == "second"
    assert reader.save_checkpoint("bad", "bad", "bad") == {"state": "unavailable"}
    assert nxt.resume_checkpoint()["state"] == "unavailable"


def test_visibility_and_freshness(host):
    root, c = host
    assert _Bridge(c("write", 0)).save_checkpoint("x", "y", "d")["state"] == "new"
    for change in (
        dict(scope=["tenant", "other", "project", "task", "git"]),
        dict(policy=2),
        dict(deletion=2),
        dict(revision="new"),
        dict(epoch="x", observed_epoch="x"),
    ):
        assert _Bridge(c("read", 1, **change)).resume_checkpoint() == {"state": "unavailable"}
    reader = _Bridge(c("read", 1))
    c("read", 1, enabled=False)
    assert reader.resume_checkpoint() == {"state": "unavailable"}
    (root / "code.py").write_text("changed")
    assert _Bridge(c("read", 1)).resume_checkpoint() == {"state": "unavailable"}
    with pytest.raises(ValueError):
        _Bridge(c("write", 0, observed_epoch="unknown"))


def test_guard_rollback(host, monkeypatch):
    _, c = host
    writer = _Bridge(c("write", 0))
    snap = writer._current()
    it = iter([snap, (*snap[:-1], 2)])
    monkeypatch.setattr(writer, "_current", lambda: next(it))
    assert writer.save_checkpoint("a", "b", "c") == {"state": "unavailable"}
    assert _Bridge(c("write", 0)).save_checkpoint("a", "b", "c")["state"] == "new"


def test_role_specific_mcp_surface(host):
    _, c = host
    for role, expected in (("write", ["save_checkpoint"]), ("read", ["resume_checkpoint"])):
        assert [tool.name for tool in asyncio.run(_server(c(role, 0)).list_tools())] == expected


def test_external_watermark():
    from strata_memory.algorithms.recovery_inputs import resume_cursor

    assert resume_cursor(3, None, "a", "a") == ("unknown", None)
    assert resume_cursor(3, 2, "a", "a") == ("recheck", None)
    assert resume_cursor(3, 3, "a", "b") == ("recheck", None)
    assert resume_cursor(3, 5, "a", "a") == ("bounded", 5)
    for bad in (-1, True, 10001):
        with pytest.raises(ValueError):
            resume_cursor(3, bad, "a", "a")


def test_control_revocation_and_client_scope(host):
    from strata_memory.application.host_session import session_args

    _, cfg = host
    path = cfg("write", 0)
    writer = _Bridge(path)
    assert writer.save_checkpoint("alpha", "beta", "id")["state"] == "new"
    path = cfg("read", 1)
    reader = _Bridge(path)
    for client in ("claude", "codex"):
        args = session_args(client, path)
        assert "resume_checkpoint" in str(args) and "save_checkpoint" not in str(args)
        assert reader.pin in str(args)
    assert writer.save_checkpoint("alpha", "beta", "id") == {"state": "unavailable"}
    with pytest.raises(ValueError):
        _Bridge(path, "0" * 64)
    auth = path.parent / "control.json"
    grant = json.loads(auth.read_text())
    grant["policy"] = True
    auth.write_text(json.dumps(grant))
    assert reader.resume_checkpoint() == {"state": "unavailable"}
    with pytest.raises(ValueError):
        session_args("codex", path)
    auth.unlink()
    assert reader.resume_checkpoint() == {"state": "unavailable"}


def test_same_head_branch_change_and_replaced_prefix(host):
    import sqlite3

    root, c = host
    assert _Bridge(c("write", 0)).save_checkpoint("a", "b", "c")["state"] == "new"
    path = c("continue", 1)
    bridge = _Bridge(path)
    assert bridge.resume_checkpoint()["state"] == "current"
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "switch", "-q", "-c", "another"], cwd=root, check=True)
    assert bridge.save_checkpoint("b", "c", "d") == {"state": "unavailable"}
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "switch", "-q", "-"], cwd=root, check=True)
    with sqlite3.connect(path.parent / "journal.sqlite") as db:
        db.execute("UPDATE host_events_v1 SET digest='bad'")
    assert bridge.save_checkpoint("b", "c", "d") == {"state": "unavailable"}
    assert db.execute("SELECT count(*) FROM host_events_v1").fetchone() == (1,)
    db.close()


def test_unapproved_dirty_paths(host):
    root, c = host
    writer = _Bridge(c("write", 0, editable=[]))
    (root / "code.py").write_text("a=unauthorized")
    assert writer.save_checkpoint("a", "b", "c") == {"state": "unavailable"}
    with pytest.raises(ValueError):
        _Bridge(c("write", 0, editable=["not-authorized"]))


def test_local_rotation(host, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from strata_memory.application.host_grant import issue_session, revoke_session

    root, _ = host
    folder = tmp_path / "coordinator"
    folder.mkdir(mode=0o700)
    params = dict(
        root=root,
        scope=("t", "u", "p", "task", "stream"),
        paths=("code.py",),
        revision="r1",
        policy=1,
        deletion=1,
        epoch="v1",
        observed_epoch="v1",
    )
    first, token = issue_session(
        folder, **params, upper=0, role="write", event="e", editable=("code.py",), previous=None
    )
    a = _Bridge(first)
    assert a.save_checkpoint("a", "b", "d")["state"] == "new"

    def rotate(_):
        try:
            return issue_session(
                folder, **params, upper=1, role="continue", event="e2", editable=("code.py",), previous=token
            )
        except ValueError as exc:
            assert str(exc) == "STALE_CONTROL"

    with ThreadPoolExecutor(2) as pool:
        results = [r for r in pool.map(rotate, range(2)) if r]
    assert len(results) == 1
    second, token2 = results[0]
    assert a.save_checkpoint("a", "b", "d") == {"state": "unavailable"}
    b = _Bridge(second)
    assert b.resume_checkpoint()["decision"] == "d"
    (root / "code.py").write_text("x=42")
    assert b.save_checkpoint("b", "c", "d")["state"] == "new"
    with pytest.raises(ValueError, match="STALE_CONTROL"):
        revoke_session(folder, token)
    revoked = revoke_session(folder, token2)
    assert b.resume_checkpoint() == {"state": "unavailable"}
    with pytest.raises(ValueError, match="REVOKED"):
        issue_session(folder, **params, upper=2, role="read", event="r", editable=(), previous=revoked)
    params.update(epoch="v2", observed_epoch="v2")
    third, _ = issue_session(folder, **params, upper=0, role="write", event="e", editable=(), previous=revoked)
    assert _Bridge(third).save_checkpoint("new", "next", "id")["state"] == "new"


def test_exact_index():
    from strata_memory.algorithms.recovery_inputs import tracked_entries

    path = b"a\tb\nc"
    allowed = frozenset({path})

    def entry(oid, stage=b"0", mode=b"100644", name=path):
        return mode + b" " + oid + b" " + stage + b"\t" + name + b"\0"

    for n in (40, 64):
        oid = b"a" * n
        raw = entry(oid)
        assert tracked_entries(raw, allowed) == ((path, b"100644", oid),)
        for bad in (
            raw + raw,
            raw[:-1],
            entry(oid, b"1"),
            entry(oid, mode=b"120000"),
            entry(b"0" * n),
            entry(oid.upper()),
            entry(oid, name=b"other"),
            entry(oid, name=b"../x"),
        ):
            with pytest.raises(ValueError):
                tracked_entries(bad, allowed)
    with pytest.raises(ValueError):
        tracked_entries(entry(b"a" * 40) + entry(b"b" * 64, name=b"b"), allowed | {b"b"})


def test_delta_cross_session(host):
    from concurrent.futures import ThreadPoolExecutor

    from strata_memory.application.host_delta import acknowledge, poll

    root, c = host
    assert _Bridge(c("write", 0)).save_checkpoint("a", "b", "id")["state"] == "new"
    path = c("continue", 1)
    first = poll(path, "client")
    assert first["state"] == "pending" and first == poll(path, "client")
    assert acknowledge(path, "another", first["token"]) == {"state": "reset"}
    next_client = _Bridge(path)
    assert next_client.resume_checkpoint()["state"] == "current"
    (root / "code.py").write_text("a=2")
    assert acknowledge(path, "client", first["token"]) == {"state": "reset"}
    assert next_client.save_checkpoint("b", "c", "id")["state"] == "new"
    path = c("read", 2)
    assert acknowledge(path, "client", first["token"]) == {"state": "reset"}
    second = poll(path, "client")
    assert [r["sequence"] for r in second["changes"]] == [1, 2]
    assert second["changes"][0]["grade"] == "historical_report"
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: acknowledge(path, "client", second["token"])["state"], range(2)))
    assert sorted(results) == ["acknowledged", "duplicate"]
    assert poll(path, "client") == {"state": "current", "changes": []}
    assert poll(path, "another")["state"] == "pending"
    (path.parent / "control.json").unlink()
    assert poll(path, "client") == {"state": "reset"}
    assert acknowledge(path, "client", second["token"]) == {"state": "reset"}


def test_action_isolation(host):
    from strata_memory.application.host_delta import check_actions

    _, c = host
    assert _Bridge(c("write", 0)).save_checkpoint("a", "b", "id")["state"] == "new"
    path = c("read", 1)
    requirements = {"migration": ("schema", "approval"), "investigate": ("source",), "test": ("contract",)}
    evidence = {"schema": "current", "source": "current", "contract": "disputed"}
    result = check_actions(path, "client", requirements, evidence)
    assert dict(result["actions"]) == {"migration": "blocked", "investigate": "ready_for_host_check", "test": "verify"}
    assert check_actions(path, "client", {"unsafe": ()}, evidence) == {"state": "reset"}
    assert check_actions(path, "client", requirements, {"contract": "reported"}) == {"state": "reset"}
    (path.parent / "control.json").unlink()
    assert check_actions(path, "client", requirements, evidence) == {"state": "reset"}


def test_invalid_action_and_ack():
    from strata_memory.algorithms.recovery_inputs import acknowledge_delta, action_states

    with pytest.raises(ValueError):
        action_states({"test": ([],)}, {})
    assert acknowledge_delta(2, (0, 1), 1) == ("duplicate", 2)
    assert acknowledge_delta(1, (0, 2), 2) == ("recheck", 1)
    assert acknowledge_delta(1, (1, 2), 2) == ("advance", 2)
    for bad in (1, True, -1, 10001):
        with pytest.raises(ValueError):
            acknowledge_delta(1, (1, 2), bad)
