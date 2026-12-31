from concurrent.futures import ThreadPoolExecutor

import pytest

from strata_memory.pipeline import consolidate as c
from tests.test_duplicate_review import populate
from tests.test_forget_export import env as env
from tests.test_scoped_maintenance import expire


def run(env, **kwargs):
    return c.run(env[0], user_id="person", session_id="", **kwargs)


def test_no_chain_or_negation():
    rows = [dict(fact_claim=text, memory_type="t", room="a") for text in ("Enabled", "Started", "Ready", "Not enabled")]

    def score(i, j):
        return {(0, 1): 0.95, (1, 2): 0.96, (0, 2): 0.5}.get((i, j), 0.99)

    clusters, blocked = c._clusters(rows, score, 0.9)
    assert clusters == [((1, 2), 0.96)] and blocked == 3


def test_preserve_independent_sources_and_pagination(env):
    ids = populate(env, *(["same"] * 10), "alone")
    scan = run(env, limit=1)
    assert scan["total"] == 2 and scan["covered"] == 10 and scan["isolated"] == 1
    items = scan["groups"] + run(env, limit=1, offset=1)["groups"]
    assert items == run(env)["groups"]
    assert sorted(len(i["members"]) for i in items) == [2, 8]
    assert sorted(x["id"] for i in items for x in i["members"]) == sorted(ids[:-1])
    with env[1]._conn() as db:
        assert not db.execute("select 1 from sqlite_master where name='personal_bundles_v1'").fetchone()


def test_revoke_and_no_replay(env):
    ids = populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    with pytest.raises(ValueError):
        run(env, open_id=ticket)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: run(env, save=ticket)["duplicate"], range(4)))
    assert results.count(False) == 1 and results.count(True) == 3
    assert sorted(x["id"] for x in run(env, open_id=ticket)["members"]) == sorted(ids)
    with pytest.raises(ValueError):
        c.run(env[0], user_id="other", session_id="", open_id=ticket)
    assert run(env, withdraw=ticket)["withdrawn"]
    assert run(env, withdraw=ticket)["withdrawn"]
    for op in ("open_id", "save"):
        with pytest.raises(ValueError):
            run(env, **{op: ticket})
    assert run(env)["groups"][0]["id"] != ticket
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids)


@pytest.mark.parametrize("change", ["expire", "edit", "delete", "archive", "source"])
def test_fail_whole_group(env, change):
    ids = populate(env, "same", "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    if change == "expire":
        expire(env[1], ids[0])
    elif change == "delete":
        env[1].delete_ids(ids[:1], user_id="person")
        with env[1]._conn() as db:
            assert not db.execute("SELECT 1 FROM personal_bundle_members_v1").fetchone()
    elif change == "archive":
        env[1].archive(ids[0])
    else:
        field = "source" if change == "source" else "fact_claim"
        with env[1]._conn() as db:
            db.execute(f"UPDATE memories SET {field}='changed' WHERE id=?", (ids[0],))
    with pytest.raises(ValueError):
        run(env, open_id=ticket)
    with pytest.raises(ValueError):
        run(env, save=ticket)
    assert run(env, withdraw=ticket)["withdrawn"]


def test_changed_while_scoring(env, monkeypatch):
    ids = populate(env, "same", "similar")

    def scores(*args):
        expire(env[1], ids[0])
        return "local", lambda i, j: 0.98

    monkeypatch.setattr(c, "_scores", scores)
    with pytest.raises(ValueError):
        run(env, model_dir="local", minimum=0.9)


def test_reverted_claim_does_not_reactivate_ticket(env):
    mid, other = populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    with env[1]._conn() as db:
        for text in ("changed", "same"):
            db.execute("UPDATE memories SET fact_claim=? WHERE id=?", (text, mid))
    with pytest.raises(ValueError):
        run(env, open_id=ticket)
    assert run(env)["groups"][0]["id"] != ticket


def test_route(monkeypatch):
    import sys

    from strata_memory import __main__

    monkeypatch.setattr(sys, "argv", ["strata-memory-mcp", "consolidate", "--help"])
    with pytest.raises(SystemExit) as done:
        __main__.main()
    assert done.value.code == 0


def test_bad_request(env):
    for options in (
        dict(open_id="bad"),
        dict(minimum=0.8),
        dict(model_dir="x"),
        dict(offset=True),
        dict(limit=50),
        dict(save="0" * 64, withdraw="0" * 64),
    ):
        with pytest.raises(ValueError):
            run(env, **options)
    env[0].mode = "company"
    with pytest.raises(ValueError):
        run(env)


def test_no_delivery_if_over_budget(env, monkeypatch):
    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    ticks = iter([10, 41, 42])

    class Clock:
        def monotonic(self):
            return next(ticks)

    monkeypatch.setattr(c, "time", Clock())
    with pytest.raises(ValueError):
        run(env, save=ticket)
    with pytest.raises(ValueError):
        run(env, open_id=ticket)


def test_abstract_reconstructs_originals(env, monkeypatch):
    texts = ["élan", "élan", "e\u0301lan", "Elan"]
    populate(env, *texts)
    monkeypatch.setattr(c, "_scores", lambda *_: ("local", lambda i, j: 0.97))
    args = dict(model_dir="local", minimum=0.8)
    ticket = run(env, **args)["groups"][0]["id"]
    with pytest.raises(ValueError):
        run(env, abstract=ticket)
    run(env, **args, save=ticket)
    original = run(env, open_id=ticket)
    result = run(env, abstract=ticket)
    assert result == run(env, abstract=ticket)
    assert result["authority"] == "reference_only" and result["relation"] == "unverified"
    assert len(result["quotes"]) == 3
    assert result["quotes"][0]["text"] == "élan"
    assert result["original_bytes"] - result["quote_bytes"] == len("élan".encode())
    restored = {}
    for q in result["quotes"]:
        for pos in q["sources"]:
            row = original["members"][pos]
            assert result["sources"][pos] == {k: row[k] for k in result["sources"][pos]}
            restored[row["id"]] = q["text"]
    assert restored == {r["id"]: r["fact_claim"] for r in original["members"]}


@pytest.mark.parametrize("change", ["edit", "expire", "withdraw", "delete"])
def test_abstract_requires_full_live_set(env, change):
    mid, _ = populate(env, "Do not retry for 15 minutes", "Do not retry for 15 minutes")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    for opts in (dict(withdraw=ticket), dict(save=ticket), dict(open_id=ticket), dict(model_dir="local", minimum=0.9)):
        with pytest.raises(ValueError):
            run(env, abstract=ticket, **opts)
    with pytest.raises(ValueError):
        c.run(env[0], user_id="other", session_id="", abstract=ticket)
    assert run(env, abstract=ticket)["quotes"] == [{"text": "Do not retry for 15 minutes", "sources": [0, 1]}]
    if change == "withdraw":
        run(env, withdraw=ticket)
        assert run(env)["groups"][0]["id"] != ticket
    elif change == "edit":
        with env[1]._conn() as db:
            db.execute("UPDATE memories SET fact_claim='retry' WHERE id=?", (mid,))
    elif change == "expire":
        expire(env[1], mid)
    else:
        env[1].delete_ids([mid], user_id="person")
    with pytest.raises(ValueError):
        run(env, abstract=ticket)


def test_audit_missing_direct_evidence(env, monkeypatch):
    populate(env, "alpha", "bravo", "charlie")
    calls = []

    def scores(directory, texts):
        calls.append(directory)
        return "pinned", lambda i, j: 0.95 if j == i + 1 else 0.2

    monkeypatch.setattr(c, "_scores", scores)
    a = run(env, compare=True, model_dir="local", minimum=0.9)
    assert calls == ["local"] and a["direct_pairs"] == 2
    assert a["exact"]["covered"] == 0
    assert a["complete"]["covered"] == 2
    assert a["connected"]["covered"] == 3
    assert a["connected"]["unsupported_pairs"] == 1
    assert a["complete"]["unsupported_pairs"] == 0
    assert "alpha" not in str(a)
    with env[1]._conn() as db:
        assert not c._installed(db)


def test_audit_limits(env):
    ids = populate(env, *(["same"] * 10), "alone")
    a = run(env, compare=True)
    assert a["connected"]["oversized"] == 1 and a["complete"]["largest"] == 8
    assert a["complete"]["quote_bytes_saved"] == 32
    assert a["exact"]["pairs"] == 29 and a["direct_pairs"] == 45
    assert a == run(env, compare=True)
    for kw in [dict(limit=1), dict(save="0" * 64), dict(offset=1)]:
        with pytest.raises(ValueError):
            run(env, compare=True, **kw)
    env[1].delete_ids(ids[:1], user_id="person")
    assert run(env, compare=True)["snapshot"] != a["snapshot"]


@pytest.mark.parametrize(
    "key,change", [("expires_at", "2000-01-01"), ("room", "other"), ("is_scratch", 1), ("valid_from", "2999-01-01")]
)
def test_withdraw_on_visibility_round_trip(env, key, change):
    mid, _ = populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    with env[1]._conn() as db:
        old = db.execute(f"SELECT {key} FROM memories WHERE id=?", (mid,)).fetchone()[0]
        for value in (change, old):
            db.execute(f"UPDATE memories SET {key}=? WHERE id=?", (value, mid))
    with pytest.raises(ValueError):
        run(env, abstract=ticket)
    fresh = run(env)["groups"][0]["id"]
    assert fresh != ticket and not run(env, save=fresh)["duplicate"]
    assert run(env, abstract=fresh)["id"] == fresh


def test_upgrade_existing_ticket_on_resave(env):
    populate(env, "text", "text")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    with env[1]._conn() as db:
        db.execute("DROP TRIGGER retire_visibility_bundle_v1")
    assert run(env, save=ticket)["duplicate"]
    with env[1]._conn() as db:
        db.execute("UPDATE memories SET is_scratch=1")
        db.execute("UPDATE memories SET is_scratch=0")
    with pytest.raises(ValueError):
        run(env, open_id=ticket)


def test_comparison_rechecks_source_after_inference(env, monkeypatch):
    ids = populate(env, "alpha", "beta")

    def scores(*args):
        expire(env[1], ids[1])
        return "pinned", lambda *_: 0.95

    monkeypatch.setattr(c, "_scores", scores)
    with pytest.raises(ValueError):
        run(env, compare=True, model_dir="local", minimum=0.9)


def test_plan_without_writes_and_concurrent_replay(env):
    ids = sorted(populate(env, "same", "same"))
    ticket = run(env)["groups"][0]["id"]
    plan = run(env, plan=ticket)
    assert plan["source_ids"] == ids
    assert plan["proposed_summary"] == [{"text": "same", "sources": [0, 1]}]
    assert plan["action"] == "link_references" and plan["authority"] == "reference_only"
    assert set(plan["expected_versions"]) == set(ids) == set(plan["usage"]) == set(plan["evidence_refs"])
    with env[1]._conn() as db:
        assert not c._installed(db)
    params = dict(plan=ticket, approve_plan=plan["plan_sha256"])
    with ThreadPoolExecutor(3) as pool:
        receipts = list(pool.map(lambda _: run(env, **params), range(3)))
    assert sum(not r["duplicate"] for r in receipts) == 1
    digest = run(env, abstract=ticket)
    assert digest["quotes"] == plan["proposed_summary"]
    assert all(r["abstract_sha256"] == digest["sha256"] for r in receipts)
    assert run(env, withdraw=ticket)["withdrawn"]
    with pytest.raises(ValueError):
        run(env, **params)
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids)


def test_plan_requires_fresh_feedback_and_exact_approval(env):
    from strata_memory.pipeline.value import feedback

    mid, _ = populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    plan = run(env, plan=ticket)
    feedback(
        env[0],
        user_id="person",
        session_id="",
        memory_id=mid,
        revision=plan["expected_versions"][mid],
        watermark=plan["usage"][mid]["watermark"],
        action="retain",
        event_id="f" * 32,
    )
    current = run(env, plan=ticket)
    assert current["usage"][mid]["retained"] is True
    assert current["plan_sha256"] != plan["plan_sha256"]
    for invalid in [
        dict(approve_plan=current["plan_sha256"]),
        dict(save=ticket, approve_plan=current["plan_sha256"]),
        dict(plan=ticket, approve_plan=plan["plan_sha256"]),
        dict(plan=ticket, approve_plan=""),
        dict(plan=ticket, compare=True),
    ]:
        with pytest.raises(ValueError):
            run(env, **invalid)
    with env[1]._conn() as db:
        assert not c._installed(db)
    env[1].delete_ids([mid], user_id="person")
    with pytest.raises(ValueError):
        run(env, plan=ticket, approve_plan=current["plan_sha256"])


def test_plan_rollback_if_final_snapshot_changes(env, monkeypatch):
    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    plan = run(env, plan=ticket)
    original = c._saved

    def tamper(*args):
        result = original(*args)
        result["members"][0]["fact_claim"] = "swapped"
        return result

    monkeypatch.setattr(c, "_saved", tamper)
    with pytest.raises(ValueError):
        run(env, plan=ticket, approve_plan=plan["plan_sha256"])
    with env[1]._conn() as db:
        assert not c._installed(db)


def test_plan_rejects_cloned_database(env, tmp_path):
    import sqlite3
    from contextlib import closing

    from strata_memory.config import truth_db_path

    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    plan = run(env, plan=ticket)
    root = tmp_path / "duplicate"
    root.mkdir()
    database = truth_db_path(root)
    database.parent.mkdir(parents=True, exist_ok=True)
    with env[1]._conn() as db, closing(sqlite3.connect(database)) as copy:
        db.backup(copy)
    cfg = env[0].model_copy(update={"palace_path": str(root)})
    with pytest.raises(ValueError):
        c.run(cfg, user_id="person", session_id="", plan=ticket, approve_plan=plan["plan_sha256"])


def test_plan_rejects_redirected_palace(env, tmp_path):
    from pathlib import Path

    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    link = tmp_path / "redirect"
    link.symlink_to(Path(env[0].palace_path), target_is_directory=True)
    copied = env[0].model_copy(update={"palace_path": str(link)})
    with pytest.raises(ValueError):
        c.run(copied, user_id="person", session_id="", plan=ticket)


def test_lifecycle_snapshot_exact_and_nfc_variant_without_mutation(env, monkeypatch):
    ids = populate(env, "élan", "élan", "élan", "élan")
    with env[1]._conn() as db:
        db.executemany("UPDATE memories SET room='exact' WHERE id=?", [(mid,) for mid in ids[:2]])
        db.executemany("UPDATE memories SET room='variant' WHERE id=?", [(mid,) for mid in ids[2:]])
        db.execute("UPDATE memories SET source='source-a' WHERE id=?", (ids[0],))
        db.execute("UPDATE memories SET source='source-b' WHERE id=?", (ids[1],))
    groups = run(env)["groups"]
    assert len(groups) == 2
    tickets = {}
    for group in groups:
        member_ids = {member["id"] for member in group["members"]}
        key = "exact" if member_ids == set(ids[:2]) else "variant"
        assert member_ids == (set(ids[:2]) if key == "exact" else set(ids[2:]))
        ticket = group["id"]
        run(env, save=ticket)
        tickets[key] = ticket
    with env[1]._conn() as db:
        before = [tuple(row) for row in db.execute("SELECT * FROM memories ORDER BY id")]
        schema = [tuple(row) for row in db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")]

    fixed_now = c.value._now()
    monkeypatch.setattr(c.value, "_now", lambda: fixed_now)
    exact = c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=tickets["exact"])
    assert exact == c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=tickets["exact"])
    assert set(exact) == {"ticket", "half_life", "kind", "wordings", "sources", "members"}
    assert exact["kind"] == "exact" and exact["wordings"] == 1 and exact["sources"] == 2
    assert exact["half_life"] == 30 and len(exact["members"]) == 2
    saved = run(env, open_id=tickets["exact"])["members"]
    source_indices = {}
    for member, original in zip(exact["members"], saved, strict=True):
        assert set(member) == {"id", "wording", "source", "band", "retained", "effective_days", "retention"}
        assert member["id"] == original["id"] and member["wording"] == 1
        expected = source_indices.setdefault(original["source_ref"], len(source_indices) + 1)
        assert member["source"] == expected
        assert type(member["retained"]) is bool and not member["retained"]
        assert type(member["effective_days"]) is int and member["effective_days"] == 0
        assert type(member["retention"]) is float and 0 <= member["retention"] <= 1
    assert len({member["id"] for member in exact["members"]}) == 2

    variant = c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=tickets["variant"])
    assert variant["kind"] == "variant" and variant["wordings"] == 2 and variant["sources"] == 1
    assert [member["wording"] for member in variant["members"]] == [1, 2]
    assert [member["source"] for member in variant["members"]] == [1, 1]
    assert "élan" not in repr(variant) and "élan" not in repr(variant)
    assert "source-a" not in repr(exact) and "commit_memory" not in repr(exact)
    with env[1]._conn() as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM memories ORDER BY id")] == before
        assert [
            tuple(row) for row in db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")
        ] == schema
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='personal_value_v1'").fetchone()
    assert all(env[1].get_by_id(mid)["status"] == "active" for mid in ids)


def test_lifecycle_snapshot_semantic_variant_uses_offline_double_only(env, monkeypatch):
    populate(env, "Enable the local cache", "Start the local cache")
    calls = []

    def offline_scores(directory, texts):
        calls.append((directory, list(texts)))
        # Fixed local test vectors stand in for inference; no encoder is loaded.
        vectors = ([1.0, 0.0], [0.0, 1.0])
        assert len(vectors) == len(texts)
        return "offline-test", lambda i, j: 0.97 if i != j else 1.0

    monkeypatch.setattr(c, "_scores", offline_scores)
    options = dict(model_dir="offline", minimum=0.9)
    ticket = run(env, **options)["groups"][0]["id"]
    run(env, **options, save=ticket)
    call_count = len(calls)
    snapshot = c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket)
    assert len(calls) == call_count == 2
    assert snapshot["kind"] == "variant" and snapshot["wordings"] == 2
    assert snapshot["sources"] == 1
    assert [member["wording"] for member in snapshot["members"]] == [1, 2]
    assert all(member["effective_days"] == 0 and not member["retained"] for member in snapshot["members"])


def test_lifecycle_snapshot_feedback_and_protection_do_not_propagate(env, monkeypatch):
    from strata_memory.pipeline.value import feedback, review

    ids = populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    before = c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket)
    held_id = before["members"][0]["id"]
    other_id = before["members"][1]["id"]
    assert held_id != other_id

    def item(mid):
        return next(row for row in review(env[0], user_id="person", session_id="")["items"] if row["id"] == mid)

    row = item(held_id)
    feedback(
        env[0],
        user_id="person",
        session_id="",
        memory_id=held_id,
        revision=row["revision"],
        watermark=row["watermark"],
        action="retain",
        event_id="a" * 32,
    )
    row = item(held_id)
    feedback(
        env[0],
        user_id="person",
        session_id="",
        memory_id=held_id,
        revision=row["revision"],
        watermark=row["watermark"],
        action="used",
        event_id="b" * 32,
    )
    fixed_now = c.value._now()
    monkeypatch.setattr(c.value, "_now", lambda: fixed_now)
    after = c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket)
    held, other = after["members"]
    assert held["id"] == held_id and held["retained"] is True and held["effective_days"] == 1
    assert other["id"] == other_id and other["retained"] is False and other["effective_days"] == 0
    assert held["band"] == item(held_id)["band"] and other["band"] == item(other_id)["band"]
    assert other["band"] == before["members"][1]["band"]
    assert c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket) == after
    with env[1]._conn() as db:
        events = db.execute("SELECT mid,action FROM personal_value_v1 ORDER BY seq").fetchall()
        assert [(row[0], row[1]) for row in events] == [(held_id, "retain"), (held_id, "used")]
    assert all(env[1].get_by_id(mid)["status"] == "active" for mid in ids)


def test_lifecycle_snapshot_half_life_is_per_member(env, monkeypatch):
    from datetime import datetime, timezone

    from strata_memory.pipeline import value

    populate(env, "same", "same")
    with env[1]._conn() as db:
        db.execute("UPDATE memories SET created_at='2024-01-01T00:00:00+00:00'")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    monkeypatch.setattr(value, "_now", lambda: datetime(2024, 1, 31, tzinfo=timezone.utc))
    thirty = c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket, half_life=30)
    sixty = c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket, half_life=60)
    assert thirty["half_life"] == 30 and sixty["half_life"] == 60
    assert [member["retention"] for member in thirty["members"]] == [0.5, 0.5]
    assert [member["retention"] for member in sixty["members"]] == [pytest.approx(2**-0.5)] * 2
    assert all(member["effective_days"] == 0 for member in thirty["members"] + sixty["members"])


@pytest.mark.parametrize("change", ["expire", "revision", "delete", "withdraw"])
def test_lifecycle_snapshot_scope_and_unavailable_after_change(env, change):
    ids = populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    assert c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket)["ticket"] == ticket
    for options in (
        dict(user_id="other", session_id=""),
        dict(user_id="person", session_id="other"),
    ):
        with pytest.raises(ValueError, match="^LIFECYCLE_UNAVAILABLE$") as failure:
            c.lifecycle_snapshot(env[0], ticket=ticket, **options)
        assert failure.value.__cause__ is None
    other_tenant = env[0].model_copy(update={"tenant_id": "other"})
    with pytest.raises(ValueError, match="^LIFECYCLE_UNAVAILABLE$"):
        c.lifecycle_snapshot(other_tenant, user_id="person", session_id="", ticket=ticket)

    if change == "expire":
        expire(env[1], ids[0])
    elif change == "revision":
        with env[1]._conn() as db:
            db.execute("UPDATE memories SET fact_claim='changed' WHERE id=?", (ids[0],))
    elif change == "delete":
        env[1].delete_ids(ids[:1], user_id="person")
    else:
        assert run(env, withdraw=ticket) == {"withdrawn": True}
    with pytest.raises(ValueError, match="^LIFECYCLE_UNAVAILABLE$") as failure:
        c.lifecycle_snapshot(env[0], user_id="person", session_id="", ticket=ticket)
    assert str(failure.value) == "LIFECYCLE_UNAVAILABLE" and failure.value.__cause__ is None


def test_lifecycle_snapshot_validation_and_final_rechecks(env, monkeypatch):
    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    base = dict(user_id="person", session_id="", ticket=ticket)

    class Text(str):
        pass

    invalid = [
        dict(user_id=None),
        dict(user_id=Text("person")),
        dict(user_id=" "),
        dict(session_id=None),
        dict(ticket=None),
        dict(ticket=Text(ticket)),
        dict(ticket="A" * 64),
        dict(ticket="0" * 63),
        dict(ticket="0" * 64),
        dict(half_life=True),
        dict(half_life=0),
        dict(half_life=36501),
        dict(half_life=30.0),
        dict(half_life="30"),
    ]
    for options in invalid:
        with pytest.raises(ValueError, match="^LIFECYCLE_UNAVAILABLE$") as failure:
            c.lifecycle_snapshot(env[0], **dict(base, **options))
        assert failure.value.__cause__ is None

    original_eligible = c._eligible
    eligible_calls = 0

    def eligibility_drift(*args):
        nonlocal eligible_calls
        eligible_calls += 1
        rows = original_eligible(*args)
        return rows[:-1] if eligible_calls == 3 else rows

    monkeypatch.setattr(c, "_eligible", eligibility_drift)
    with pytest.raises(ValueError, match="^LIFECYCLE_UNAVAILABLE$"):
        c.lifecycle_snapshot(env[0], **base)
    assert eligible_calls == 3
    monkeypatch.setattr(c, "_eligible", original_eligible)

    original_saved = c._saved
    saved_calls = 0

    def saved_drift(*args):
        nonlocal saved_calls
        saved_calls += 1
        result = original_saved(*args)
        if saved_calls == 2:
            result["members"][0]["fact_claim"] = "changed after reading"
        return result

    monkeypatch.setattr(c, "_saved", saved_drift)
    with pytest.raises(ValueError, match="^LIFECYCLE_UNAVAILABLE$") as failure:
        c.lifecycle_snapshot(env[0], **base)
    assert saved_calls == 2 and failure.value.__cause__ is None
    env[0].mode = "company"
    with pytest.raises(ValueError, match="^LIFECYCLE_UNAVAILABLE$"):
        c.lifecycle_snapshot(env[0], **base)


def test_abstract_snapshot_projects_render_positions_and_shared_provenance(env, monkeypatch):
    texts = ["élan", "élan", "élan", "Elan"]
    ids = populate(env, *texts)
    monkeypatch.setattr(c, "_scores", lambda *_: ("offline-test", lambda i, j: 0.97))
    options = dict(model_dir="offline", minimum=0.8)
    ticket = run(env, **options)["groups"][0]["id"]
    run(env, **options, save=ticket)
    saved = run(env, open_id=ticket)
    abstract = run(env, abstract=ticket)
    with env[1]._conn() as db:
        before = [tuple(row) for row in db.execute("SELECT * FROM memories ORDER BY id")]
        schema = [tuple(row) for row in db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")]

    snapshot = c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket, expected=abstract["sha256"])
    assert snapshot == c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket)
    assert set(snapshot) == {"version", "ticket", "sha256", "groups", "members"}
    assert snapshot["version"] == "abstract-view/1"
    assert snapshot["ticket"] == ticket and snapshot["sha256"] == abstract["sha256"]
    assert snapshot["groups"] == tuple(
        tuple(position + 1 for position in quote["sources"]) for quote in abstract["quotes"]
    )
    assert tuple(map(len, snapshot["groups"])) == (2, 1, 1)
    assert snapshot["members"] == tuple((member["revision"], member["source_ref"]) for member in saved["members"])
    assert all(type(group) is tuple for group in snapshot["groups"])
    assert all(type(member) is tuple and len(member) == 2 for member in snapshot["members"])
    assert sorted(position for group in snapshot["groups"] for position in group) == [1, 2, 3, 4]
    # Shared provenance never collapses distinct saved member revisions.
    assert len({source_ref for _, source_ref in snapshot["members"]}) == 1
    assert len(set(snapshot["members"])) == len(ids) == 4
    assert all(text not in repr(snapshot) for text in texts)
    assert all(mid not in repr(snapshot) for mid in ids)
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$") as failure:
        c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket, expected="0" * 64)
    assert failure.value.__cause__ is None
    with env[1]._conn() as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM memories ORDER BY id")] == before
        assert [
            tuple(row) for row in db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name")
        ] == schema
    assert all(env[1].get_by_id(mid)["status"] == "active" for mid in ids)


@pytest.mark.parametrize("change", ["edit", "expire", "delete", "withdraw"])
def test_abstract_snapshot_real_sqlite_staleness_and_withdrawal(env, change):
    ids = populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    assert c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket)["ticket"] == ticket
    if change == "edit":
        with env[1]._conn() as db:
            db.execute("UPDATE memories SET fact_claim='changed' WHERE id=?", (ids[0],))
    elif change == "expire":
        expire(env[1], ids[0])
    elif change == "delete":
        env[1].delete_ids(ids[:1], user_id="person")
    else:
        assert run(env, withdraw=ticket) == {"withdrawn": True}
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$") as failure:
        c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket)
    assert str(failure.value) == "ABSTRACT_UNAVAILABLE" and failure.value.__cause__ is None


def test_abstract_snapshot_scope_and_exact_request_validation(env):
    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    digest = run(env, abstract=ticket)["sha256"]
    base = dict(user_id="person", session_id="", ticket=ticket)

    class Text(str):
        pass

    invalid = [
        dict(user_id=None),
        dict(user_id=Text("person")),
        dict(user_id=" "),
        dict(session_id=None),
        dict(session_id=Text("")),
        dict(ticket=None),
        dict(ticket=Text(ticket)),
        dict(ticket="A" * 64),
        dict(ticket="0" * 63),
        dict(ticket="0" * 64),
        dict(expected=True),
        dict(expected=Text(digest)),
        dict(expected=digest.upper()),
        dict(expected="0" * 63),
    ]
    for options in invalid:
        with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$") as failure:
            c.abstract_snapshot(env[0], **dict(base, **options))
        assert failure.value.__cause__ is None
    for options in (dict(user_id="other", session_id=""), dict(user_id="person", session_id="other")):
        with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$"):
            c.abstract_snapshot(env[0], ticket=ticket, **options)
    other_tenant = env[0].model_copy(update={"tenant_id": "other"})
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$"):
        c.abstract_snapshot(other_tenant, user_id="person", session_id="", ticket=ticket)
    env[0].mode = "company"
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$"):
        c.abstract_snapshot(env[0], **base)


def test_abstract_snapshot_checks_raw_spelling_sources_and_positions(env, monkeypatch):
    from strata_memory.pipeline import bundle_abstract

    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    original = bundle_abstract.render

    def changed_spelling(bundle):
        result = original(bundle)
        result["quotes"][0]["text"] = "changed"
        return result

    monkeypatch.setattr(bundle_abstract, "render", changed_spelling)
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$"):
        c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket)

    def changed_source(bundle):
        result = original(bundle)
        result["sources"][0]["revision"] = "0" * 64
        return result

    monkeypatch.setattr(bundle_abstract, "render", changed_source)
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$"):
        c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket)

    def reversed_positions(bundle):
        result = original(bundle)
        result["quotes"][0]["sources"].reverse()
        return result

    monkeypatch.setattr(bundle_abstract, "render", reversed_positions)
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$"):
        c.abstract_snapshot(env[0], user_id="person", session_id="", ticket=ticket)


def test_abstract_snapshot_final_eligibility_and_saved_rechecks(env, monkeypatch):
    populate(env, "same", "same")
    ticket = run(env)["groups"][0]["id"]
    run(env, save=ticket)
    base = dict(user_id="person", session_id="", ticket=ticket)
    original_eligible = c._eligible
    eligible_calls = 0

    def eligibility_drift(*args):
        nonlocal eligible_calls
        eligible_calls += 1
        rows = original_eligible(*args)
        return rows[:-1] if eligible_calls == 3 else rows

    monkeypatch.setattr(c, "_eligible", eligibility_drift)
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$"):
        c.abstract_snapshot(env[0], **base)
    assert eligible_calls == 3
    monkeypatch.setattr(c, "_eligible", original_eligible)

    original_saved = c._saved
    saved_calls = 0

    def saved_drift(*args):
        nonlocal saved_calls
        saved_calls += 1
        result = original_saved(*args)
        if saved_calls == 2:
            result["members"][0]["fact_claim"] = "changed after reading"
        return result

    monkeypatch.setattr(c, "_saved", saved_drift)
    with pytest.raises(ValueError, match="^ABSTRACT_UNAVAILABLE$") as failure:
        c.abstract_snapshot(env[0], **base)
    assert saved_calls == 2 and failure.value.__cause__ is None
