import re

import pytest

from strata_memory.ops import hygiene
from strata_memory.pipeline.digest import run_digest
from strata_memory.pipeline.export_json import export_memories
from tests.test_episode_dependencies import branch
from tests.test_forget_export import env as env
from tests.test_handoff_cli import intake as intake


def add(store, tenant, word):
    return store.insert_memory(
        tenant_id=tenant,
        user_id="person",
        session_id="",
        memory_type="factual_truth",
        fact_claim=f"The {word} deployment uses a local queue.",
        content_hash=word,
        confidence=0.95,
        layer="L2",
    )["id"]


def expire(store, *ids):
    with store._conn() as db:
        db.executemany(
            "update memories set last_accessed=NULL, expires_at='2020-01-01T00:00:00+00:00' where id=?",
            [(i,) for i in ids],
        )


@pytest.mark.parametrize("tenant", ["", "org"])
def test_digest_isolated(env, tenant):
    cfg, store, _ = env
    cfg.tenant_id = tenant
    a = add(store, tenant, "blue")
    b = add(store, "other", "green")
    expire(store, a, b)
    for dry_run in (True, False):
        result = run_digest(store, cfg, dry_run=dry_run)
        assert [x["id"] for x in result["actions_sample"]] == [a]
        assert store.get_by_id(a)["status"] == ("active" if dry_run else "archived")
        assert store.get_by_id(b)["status"] == "active"


def test_default_tenant_hygiene(env, monkeypatch):
    cfg, store, _ = env
    add(store, "other", "green")
    monkeypatch.setattr(hygiene, "SECRET_PATTERNS", [re.compile("green")])
    assert hygiene.strata_hygiene(config=cfg, store=store)["secret_hits"] == []
    assert len(hygiene.strata_hygiene(config=cfg, store=store, tenant_id="other")["secret_hits"]) == 1


def test_atomic_digest(env, monkeypatch):
    cfg, store, _ = env
    ids = [add(store, "", word) for word in ("blue", "green")]
    expire(store, *ids)

    def fail(*a, **kw):
        raise RuntimeError("audit error")

    monkeypatch.setattr(store, "audit", fail)
    with pytest.raises(RuntimeError):
        run_digest(store, cfg)
    assert all(store.get_by_id(mid)["status"] == "active" for mid in ids)


@pytest.mark.parametrize("hidden", ["deleted", "tag", "archive", "tombstone"])
def test_export_after_source_change(intake, hidden):
    _, svc, writer, _, mid, claim = intake
    token = writer.read_text()
    p, text = branch(svc, token, mid, claim, "checkout")
    child, _ = branch(svc, token, p, text, "billing")
    _, store, _ = svc._context(token, "get")
    kw = dict(tenant_id="org", user_id="person", include_archived=True)
    assert store.count_for_export(**kw) == 3
    expected = [add(store, "org", word) for word in ("red", "blue", "white")]
    if hidden == "deleted":
        svc.forget(token, dict(memory_id=mid))
    elif hidden == "archive":
        store.archive(mid)
    else:
        with store._conn() as db:
            if hidden == "tag":
                db.execute("update memories set context_tags='[]' where id=?", (p,))
            else:
                db.execute("insert into memory_tombstones values (?, 'binding','org','person','2026-01-01')", (mid,))
    if hidden in ("tag", "archive"):
        expected.append(mid)
    with store._conn() as db:
        db.execute("update memories set created_at='2020-01-01T00:00:00+00:00'")
    assert store.count_for_export(**kw) == len(expected)
    assert [r["id"] for r in store.list_for_export(**kw)] == sorted(expected)
    for offset, ref in enumerate(sorted(expected)):
        page = export_memories(store=store, limit=1, offset=offset, **kw)
        assert page["total"] == len(expected) and page["memories"][0]["id"] == ref
        assert page["next_offset"] == (offset + 1 if offset + 1 < len(expected) else None)
        assert child not in str(page) and p not in str(page)


def test_cli_page_and_private_file(env, monkeypatch, tmp_path, capsys):
    import json
    import os
    import sys

    from strata_memory.cli import cmd_export

    cfg, store, _ = env
    monkeypatch.setenv("STRATA_PALACE", cfg.palace_path)
    ids = [add(store, "", color) for color in ("green", "blue", "red")]
    with store._conn() as db:
        db.execute("update memories set created_at='2020-01-01T00:00:00+00:00'")
    out = tmp_path / "page.json"
    out.write_text("old")
    out.chmod(0o644)
    args = ["strata-memory-mcp", "export", "--user", "person", "--limit", "1", "--offset", "1", "--out"]
    monkeypatch.setattr(sys, "argv", [*args, str(out)])
    cmd_export()
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["next_offset"] == 2 and receipt["remaining"] == 1 and receipt["total"] == 3
    assert json.loads(out.read_bytes())["memories"][0]["id"] == sorted(ids)[1]
    assert out.stat().st_mode & 0o777 == 0o600
    old = out.read_bytes()
    symlink = tmp_path / "alias"
    symlink.symlink_to(out)
    for invalid in (args, args + [str(symlink)], args[:-3] + ["--offset", "-1"]):
        monkeypatch.setattr(sys, "argv", invalid)
        with pytest.raises(SystemExit):
            cmd_export()
        assert not capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", [*args, str(out)])

    def fail(*_):
        raise OSError

    before = set(tmp_path.iterdir())
    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(SystemExit):
        cmd_export()
    assert out.read_bytes() == old and set(tmp_path.iterdir()) == before
