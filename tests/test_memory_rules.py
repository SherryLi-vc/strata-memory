import json
import sys
from dataclasses import replace

import pytest

from strata_memory import cli
from strata_memory.algorithms import memory_rules as m
from tests.test_cli_inspection import init, signature
from tests.test_cli_inspection import palace as palace

AT = "2026-12-01T00:00:00+00:00"
SCOPE = ("", "owner")
BASE = m.Record("local", *SCOPE, "decision_record", "active", None, None, AT, AT, None, None)


def test_real_chain(palace, monkeypatch, capsys):
    store = init(palace)

    def add(who, key, prior=None):
        return store.insert_memory(
            tenant_id="",
            user_id=who,
            session_id=key,
            memory_type="decision_record",
            fact_claim="private_text",
            content_hash=key,
            confidence=0.9,
            supersedes_id=prior,
            apply_supersede_archive=bool(prior),
        )["id"]

    old = add("owner", "first")
    new = add("owner", "second", old)
    foreign = add("other", "third")

    def inspect(exitcode):
        monkeypatch.setattr(sys, "argv", ["cmd", "doctor", "--rules", "--user", "owner"])
        before = signature(palace)
        if exitcode:
            with pytest.raises(SystemExit) as ex:
                cli.cmd_doctor()
            assert ex.value.code == exitcode
        else:
            cli.cmd_doctor()
        assert signature(palace) == before
        text = capsys.readouterr().out
        assert foreign not in text and "private_text" not in text
        return json.loads(text)

    good = inspect(0)
    assert good["rows"] == 2 and not good["issues"]
    with store._conn() as db:
        db.execute("UPDATE memories SET supersedes_id=? WHERE id=?", (foreign, new))
        db.commit()
        bad = inspect(1)
        assert bad["counts"]["MRC-004"] == 1 and bad["revision"] != good["revision"]
        db.execute("UPDATE memories SET supersedes_id='missing' WHERE id=?", (new,))
        db.commit()
        assert inspect(1)["issues"] == bad["issues"]
        db.execute("INSERT INTO project_identity VALUES(1,'b','p','m','t','u')")
        db.commit()
        assert inspect(2)["status"] == "degraded"


def test_deep_tail_and_reverse_cycle():
    rows = tuple(replace(BASE, id=str(i), supersedes_id=str(i - 1) if i else None) for i in range(4000))
    assert not m.check(SCOPE, rows, ("MRC-002",))["issues"]
    loop = (replace(rows[0], supersedes_id="1"), *rows[1:])
    assert m.check(SCOPE, loop)["counts"]["MRC-002"] == 2
    assert m.check(SCOPE, (replace(BASE, superseded_by="local"),))["counts"]["MRC-002"] == 1


def test_fork_and_transition():
    prior = replace(BASE, id="older", superseded_by="local")
    a = replace(BASE, supersedes_id="older")
    b = replace(a, id="b")
    result = m.check(SCOPE, (prior, a, b))
    assert result["counts"]["MRC-009"] == result["counts"]["MRC-001"] == 1
    assert result["counts"]["MRC-002"] == 0
    assert m.check(SCOPE, (b, a, prior))["revision"] == result["revision"]
    assert "older" not in str(result)


@pytest.mark.parametrize(
    "delta",
    [
        dict(valid_from="2026-12-01"),
        dict(expires_at=AT),
        dict(valid_to="2026-02-01T01:00:00Z"),
        dict(valid_from="not a timestamp"),
        dict(valid_from=AT, valid_to=AT),
        dict(created_at=None),
    ],
)
def test_invalid(delta):
    assert m.check(SCOPE, (replace(BASE, **delta),))["counts"]["MRC-003"] == 1


def test_limits():
    rows = tuple(replace(BASE, id=str(i), supersedes_id="absent") for i in range(101))
    result = m.check(SCOPE, rows)
    assert len(result["issues"]) == 100 and result["omitted"] == 102
    for bad in ((BASE, BASE), (replace(BASE, user_id="other"),), (replace(BASE, tenant_id="else"),)):
        with pytest.raises(ValueError):
            m.check(SCOPE, bad)
    assert not m.check(SCOPE, (replace(BASE, status="archived", valid_to=AT),))["issues"]


def test_changed_snapshot(palace, monkeypatch):
    from strata_memory.ops.inspection import inspect_local

    init(palace)
    original = m.check

    def changed(*args, **kwargs):
        report = original(*args, **kwargs)
        with (palace / "config.json").open("a") as f:
            f.write(" ")
        return report

    monkeypatch.setattr(m, "check", changed)
    result = inspect_local("rules", user_id="owner")
    assert result["issues"][0]["code"] == "INSPECTION_CHANGED" and "revision" not in result


def test_deleted_residue(palace):
    from strata_memory.ops.inspection import inspect_local
    from strata_memory.storage.sqlite_vectors import SqliteVectorStore

    store = init(palace)
    key = store.insert_memory(
        tenant_id="",
        user_id="owner",
        session_id="",
        memory_type="decision_record",
        fact_claim="deleted-content",
        content_hash="one",
        confidence=0.9,
    )["id"]
    vec = SqliteVectorStore(palace / "l2_vector")
    try:
        vec._db.execute("INSERT INTO vectors VALUES(?,'deleted-copy','{}',?,1)", (key, bytes(4)))
        vec._db.commit()
        with store._conn() as db:
            db.execute("DELETE FROM memories WHERE id=?", (key,))
            db.commit()
            before = signature(palace)
            result = inspect_local("rules", user_id="owner")
            assert result["counts"]["MRC-007"] == 1
            assert result["issues"][0]["observed"] == "sqlite_vector_residue"
            assert all(v not in str(result) for v in [key, "deleted-content", "deleted-copy"])
            assert inspect_local("rules", user_id="other")["status"] == "ok"
            assert before == signature(palace)
        vec.delete_by_ids([key])
        assert inspect_local("rules", user_id="owner")["status"] == "ok"
    finally:
        vec.close()
