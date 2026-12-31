from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from strata_memory.pipeline.digest import run_digest
from strata_memory.pipeline.scoring import promotion_decision
from tests.test_duplicate_review import populate
from tests.test_forget_export import env as env
from tests.test_scoped_maintenance import expire


def test_no_cooling_bypass():
    now = datetime.now(timezone.utc)
    for t in (now.isoformat(), (now + timedelta(days=2)).isoformat(), "invalid", None):
        assert promotion_decision(0.9, 8, False, 48, t)["action"] == "keep_l2"
    assert promotion_decision(0.9, 8, False, 48, (now - timedelta(days=3)).isoformat())["action"] == "promote_l0"


scope = dict(user_id="person", session_id="")


def report(env, **options):
    from strata_memory.pipeline.value import review

    return review(env[0], **scope, **options)["items"]


def event(row, action="used"):
    return dict(
        **scope,
        memory_id=row["id"],
        revision=row["revision"],
        watermark=row["watermark"],
        event_id=uuid4().hex,
        action=action,
    )


def submit(env, ev):
    from strata_memory.pipeline.value import feedback

    return feedback(env[0], **ev)


def test_missing_and_clicks(env):
    (mid,) = populate(env, "rabbit queue")
    (first,) = report(env)
    assert first["missing_features"] == ["N", "U", "E", "R"] and first["score"] == 0.5
    for _ in range(12):
        env[1].touch(mid)
    (second,) = report(env)
    assert first["revision"] == second["revision"] and second["score"] == 0.5
    populate(env, "rabbit queue", "other")
    result = report(env, query="rabbit")
    matches = [r for r in result if r["features"]["N"] == 0]
    assert len(matches) == 2
    for hit in matches:
        relevance = hit["features"]["R"]
        assert relevance > 0
        assert hit["score"] == pytest.approx((25 * 0.5 + 20 * relevance) / 60)
    assert result[0]["score"] >= result[1]["score"]
    assert sum(r["features"]["N"] for r in result) == 1


def test_event_fences(env):
    (mid,) = populate(env, "rabbit queue")
    op = event(report(env)[0])
    for change in (dict(user_id="other"), dict(session_id="x"), dict(action="verified"), dict(revision="a" * 64)):
        with pytest.raises(ValueError):
            submit(env, dict(op, **change))
    assert submit(env, op)["duplicate"] is False
    assert submit(env, op)["duplicate"] is True
    for change in (dict(action="retain"), dict(event_id=uuid4().hex)):
        with pytest.raises(ValueError):
            submit(env, dict(op, **change))
    (row,) = report(env)
    assert row["features"]["U"] == 1
    submit(env, event(row))
    (row2,) = report(env)
    assert row2["last_reinforced_at"] == row["last_reinforced_at"] and row2["effective_days"] == 1
    submit(env, event(row2, "ineffective"))
    (row3,) = report(env)
    assert row3["features"]["U"] == 0 and row3["last_reinforced_at"] is None
    with env[1]._conn() as db:
        db.execute("delete from memories where id=?", (mid,))
        assert db.execute("select count(*) from personal_value_v1").fetchone()[0] == 0
    with pytest.raises(ValueError):
        submit(env, op)


def test_conflicting_writers(env):
    populate(env, "queue")
    row = report(env)[0]

    def worker(ev):
        try:
            return submit(env, ev)["duplicate"]
        except ValueError:
            return None

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(worker, [event(row) for _ in range(6)]))
    assert results.count(False) == 1 and results.count(None) == 5


def test_retention(env):
    (mid,) = populate(env, "queue")
    with env[1]._conn() as db:
        db.execute("update memories set importance=.01,created_at='2024-01-01T00:00:00Z'")
    hold = event(report(env)[0], "retain")
    submit(env, hold)
    assert run_digest(env[1], env[0], dry_run=False)["kept"] == 1
    submit(env, event(report(env)[0], "release"))
    assert submit(env, hold)["duplicate"]
    assert run_digest(env[1], env[0], dry_run=True)["archived"] == 1
    submit(env, event(report(env)[0], "retain"))
    expire(env[1], mid)
    assert not report(env)
    assert run_digest(env[1], env[0], dry_run=False)["archived"] == 1


def test_decay_and_clock(env, monkeypatch):
    from strata_memory.pipeline import value

    (mid,) = populate(env, "queue")
    start = datetime.now(timezone.utc) + timedelta(seconds=1)
    monkeypatch.setattr(value, "_now", lambda: start)
    submit(env, event(report(env)[0]))
    monkeypatch.setattr(value, "_now", lambda: start + timedelta(days=30))
    env[1].touch(mid)
    assert report(env)[0]["retention"] == 0.5
    monkeypatch.setattr(value, "_now", lambda: start - timedelta(seconds=1))
    with pytest.raises(ValueError):
        report(env)


def test_cap_reserved_release_and_layer(env):
    (mid,) = populate(env, "queue")
    submit(env, event(report(env)[0], "retain"))
    for _ in range(14):
        submit(env, event(report(env)[0]))
    env[1].demote(mid, "L3")
    row = report(env)[0]
    assert row["retained"] and row["effective_days"] == 1
    with pytest.raises(ValueError):
        submit(env, event(row))
    submit(env, event(row, "release"))
    assert not report(env)[0]["retained"]


def test_digest_rejects_passive_reinforcement(env):
    (mid,) = populate(env, "queue")
    with env[1]._conn() as db:
        db.execute("UPDATE memories SET created_at='2023-01-01T00:00:00+00:00'")
    submit(env, event(report(env)[0], "ineffective"))
    for _ in range(15):
        env[1].touch(mid)
    assert run_digest(env[1], env[0], dry_run=True)["archived"] == 1
    assert report(env)[0]["last_reinforced_at"] is None


def test_reject_stale_content_and_tampered_chain(env):
    populate(env, "queue")
    row = report(env)[0]
    submit(env, event(row))
    with env[1]._conn() as db:
        db.execute("UPDATE personal_value_v1 SET previous='invalid'")
    with pytest.raises(ValueError):
        report(env)
    with env[1]._conn() as db:
        db.execute("UPDATE memories SET fact_claim='new'")
    assert report(env)[0]["effective_days"] == 0
    with pytest.raises(ValueError):
        submit(env, event(row))


def test_no_score_from_missing_and_boundaries():
    from strata_memory.pipeline.value import _score

    assert _score(dict.fromkeys("NIUER")) == (None, "unknown")
    for grade, band in ((0.8, "high"), (0.6, "ordinary"), (0.4, "watch"), (0.39, "low")):
        score, actual = _score(dict.fromkeys("NIUER", grade))
        assert score == pytest.approx(grade) and actual == band


# --- UX-LIFE-35: scoped reference card and explicit undo (SOLO, upstream snapshot faked) ---


TICKET = "a" * 64


def snapshot(ticket=TICKET, half_life=30, kind="variant", wordings=2, sources=2, members=None):
    """Plain upstream snapshot shape: exact wording indices, no normalization."""
    if members is None:
        members = [
            dict(id="m1", wording=1, source=1, band="ordinary", retained=False, effective_days=0, retention=1.0),
            dict(id="m2", wording=2, source=2, band="watch", retained=True, effective_days=1, retention=0.5),
        ]
    return dict(ticket=ticket, half_life=half_life, kind=kind, wordings=wordings, sources=sources, members=members)


def fake_lookup(monkeypatch, result, calls):
    """Realistic stand-in for the absent upstream lifecycle_snapshot."""
    from strata_memory.pipeline import consolidate

    def lookup(config, *, user_id, session_id, ticket, half_life):
        calls.append((config, user_id, session_id, ticket, half_life))
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            return result(config, user_id=user_id, session_id=session_id, ticket=ticket, half_life=half_life)
        return result

    monkeypatch.setattr(consolidate, "lifecycle_snapshot", lookup, raising=False)


def card(env, **options):
    from strata_memory.pipeline.bundle_abstract import lifecycle_card

    kwargs = dict(scope, ticket=TICKET)
    kwargs.update(options)
    return lifecycle_card(env[0], **kwargs)


def undo(env, **options):
    from strata_memory.pipeline.bundle_abstract import undo_bundle

    # confirm defaults to the exact ticket unless a case overrides it.
    kwargs = dict(scope, ticket=TICKET)
    kwargs.update(options)
    kwargs.setdefault("confirm", kwargs["ticket"])
    return undo_bundle(env[0], **kwargs)


def live_snapshot(env):
    """Build the upstream shape from the real saved bundle and the real value review (no vectors)."""

    def build(config, *, user_id, session_id, ticket, half_life):
        from strata_memory.pipeline import consolidate as c

        opened = c.run(config, user_id=user_id, session_id=session_id, open_id=ticket)
        rows = {r["id"]: r for r in report(env, half_life=half_life)}
        wordings, sources, members = {}, {}, []
        for r in opened["members"]:
            row = rows[r["id"]]
            members.append(
                dict(
                    id=r["id"],
                    wording=wordings.setdefault(r["fact_claim"], len(wordings) + 1),
                    source=sources.setdefault(r["source_ref"], len(sources) + 1),
                    band=row["band"],
                    retained=row["retained"],
                    effective_days=row["effective_days"],
                    retention=row["retention"],
                )
            )
        return dict(
            ticket=ticket,
            half_life=half_life,
            kind="exact" if len(wordings) == 1 else "variant",
            wordings=len(wordings),
            sources=len(sources),
            members=members,
        )

    return build


def test_lifecycle_card_exact_from_single_lookup_without_identifiers(env, monkeypatch):
    calls = []
    twin = [
        dict(id="m1", wording=1, source=1, band="high", retained=False, effective_days=2, retention=1.0),
        dict(id="m2", wording=1, source=1, band="high", retained=True, effective_days=0, retention=0.0),
    ]
    fake_lookup(
        monkeypatch,
        lambda config, **kw: snapshot(
            **{k: kw[k] for k in ("ticket", "half_life")}, kind="exact", wordings=1, sources=1, members=twin
        ),
        calls,
    )
    from strata_memory.pipeline import consolidate as c

    def forbidden(*args, **kwargs):
        raise AssertionError("lifecycle_card must not touch consolidate.run")

    monkeypatch.setattr(c, "run", forbidden)
    first = card(env)
    assert first == dict(
        state="reference_only",
        comparison="exact",
        wordings=1,
        sources=1,
        items=[
            dict(
                position=1,
                wording=1,
                source=1,
                band="high",
                protection="reference_only",
                reinforced=True,
                retention_percent=100,
            ),
            dict(
                position=2,
                wording=1,
                source=1,
                band="high",
                protection="retained",
                reinforced=False,
                retention_percent=0,
            ),
        ],
        undo="withdraw_bundle",
    )
    assert card(env) == first and card(env) == first
    assert len(calls) == 3 and calls[0] == (env[0], "person", "", TICKET, 30)
    assert all(type(first["wordings"]) is int and type(i["position"]) is int for i in first["items"])
    half = card(env, half_life=7, ticket="b" * 64)
    assert calls[-1] == (env[0], "person", "", "b" * 64, 7) and half["wordings"] == 1
    assert set(card(env, half_life=7, ticket="b" * 64)) == {
        "state",
        "comparison",
        "wordings",
        "sources",
        "items",
        "undo",
    }


def test_lifecycle_card_real_bundle_feedback_and_decay_without_propagation(env, monkeypatch):
    import json

    from strata_memory.pipeline import consolidate as c
    from strata_memory.pipeline import value

    texts = ["élan", "élan", "Elan"]
    ids = populate(env, *texts)
    monkeypatch.setattr(c, "_scores", lambda *_: ("local", lambda i, j: 0.97))
    args = dict(model_dir="local", minimum=0.8)
    ticket = c.run(env[0], **scope, **args)["groups"][0]["id"]
    assert c.run(env[0], **scope, **args, save=ticket)["duplicate"] is False
    (held, used, plain) = c.run(env[0], **scope, open_id=ticket)["members"]
    order = [m["id"] for m in (held, used, plain)]
    start = datetime.now(timezone.utc) + timedelta(seconds=1)
    monkeypatch.setattr(value, "_now", lambda: start)
    submit(env, event(next(r for r in report(env) if r["id"] == held["id"]), "retain"))
    submit(env, event(next(r for r in report(env) if r["id"] == used["id"])))
    calls = []
    fake_lookup(monkeypatch, live_snapshot(env), calls)
    result = card(env, ticket=ticket)
    assert result["state"] == "reference_only" and result["comparison"] == "variant"
    assert result["wordings"] == 3 and result["sources"] == len(
        {held["source_ref"], used["source_ref"], plain["source_ref"]}
    )
    assert [i["position"] for i in result["items"]] == [1, 2, 3]
    assert [i["wording"] for i in result["items"]] == [1, 2, 3]
    by_position = dict(zip(order, result["items"], strict=True))
    # Feedback binds to the exact member only; no hold or reinforcement spreads to neighbours.
    assert by_position[held["id"]]["protection"] == "retained" and not by_position[held["id"]]["reinforced"]
    assert by_position[used["id"]]["protection"] == "reference_only" and by_position[used["id"]]["reinforced"]
    assert by_position[plain["id"]]["protection"] == "reference_only" and not by_position[plain["id"]]["reinforced"]
    assert all(i["band"] in ("high", "ordinary", "watch", "low", "unknown") for i in result["items"])
    # The clock is 1s past creation, so fresh retention truncates to 99 or 100 percent.
    assert all(99 <= i["retention_percent"] <= 100 for i in result["items"])
    # Half-life changes the decayed reference only, never a score or a hold.
    monkeypatch.setattr(value, "_now", lambda: start + timedelta(days=29.5))
    decayed = card(env, ticket=ticket, half_life=30)
    shorter = card(env, ticket=ticket, half_life=7)
    longer = card(env, ticket=ticket, half_life=60)
    assert {i["retention_percent"] for i in decayed["items"]} == {50}
    assert {i["retention_percent"] for i in shorter["items"]} == {5}
    assert {i["retention_percent"] for i in longer["items"]} == {71}
    assert [(i["protection"], i["reinforced"]) for i in decayed["items"]] == [
        (i["protection"], i["reinforced"]) for i in result["items"]
    ]
    assert len(calls) == 4 and all(call[0] is env[0] and call[3] == ticket for call in calls)
    leaked = json.dumps([result, decayed, shorter, longer])
    secrets = [*ids, held["source_ref"], used["source_ref"], plain["source_ref"], *texts, "élan", "score", "fact_claim"]
    for secret in [*secrets, env[0].palace_path]:
        assert secret not in leaked
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids)
    assert len(report(env)) == 3
    with env[1]._conn() as db:
        assert db.execute("select count(*) from personal_bundles_v1 where withdrawn is null").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_value_v1").fetchone()[0] == 2


def _member(mid, wording=1, source=1):
    return dict(id=mid, wording=wording, source=source, band="low", retained=False, effective_days=0, retention=0.25)


def _nine_members():
    return [_member(f"m{i}", 1 + i % 3, 1 + i % 2) for i in range(9)]


def _one_member():
    return [_member("m1")]


def _three_dense():
    return [_member("m1"), _member("m2", 2, 1), _member("m3", 1, 2)]


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.pop("sources"),
        lambda s: s.update(score=0.9),
        lambda s: s.update(ticket="b" * 64),
        lambda s: s.update(ticket=None),
        lambda s: s.update(half_life=31),
        lambda s: s.update(half_life=True),
        lambda s: s.update(kind="similar"),
        lambda s: s.update(kind="exact"),
        lambda s: s.update(wordings=1),
        lambda s: s.update(wordings=3),
        lambda s: s.update(wordings=True),
        lambda s: s.update(sources=3),
        lambda s: s.update(sources=0),
        lambda s: s.update(members=tuple(s["members"])),
        lambda s: s["members"].pop(),
        lambda s: s["members"].append(
            dict(id="m3", wording=3, source=3, band="low", retained=False, effective_days=0, retention=0.25)
        ),
        lambda s: s.update(members=_one_member(), wordings=1, sources=1, kind="exact"),
        lambda s: s.update(members=_nine_members(), wordings=3, sources=2),
        lambda s: s["members"][1].update(id="m1"),
        lambda s: s["members"][0].update(id=""),
        lambda s: s["members"][0].update(id=1),
        lambda s: s["members"][0].update(wording=2),
        lambda s: s["members"][0].update(source=2),
        lambda s: s["members"][0].update(wording=True),
        lambda s: s["members"][0].update(source=0),
        lambda s: s.update(members=_three_dense(), wordings=3, sources=2),
        lambda s: s["members"][0].update(band="medium"),
        lambda s: s["members"][0].update(band=None),
        lambda s: s["members"][0].update(retained=1),
        lambda s: s["members"][0].update(effective_days=-1),
        lambda s: s["members"][0].update(effective_days=True),
        lambda s: s["members"][0].update(retention=float("nan")),
        lambda s: s["members"][0].update(retention=float("inf")),
        lambda s: s["members"][0].update(retention=-0.1),
        lambda s: s["members"][0].update(retention=1.5),
        lambda s: s["members"][0].update(retention=1),
        lambda s: s["members"][0].update(retention=True),
        lambda s: s["members"][0].pop("retained"),
        lambda s: s["members"][0].update(score=0.5),
    ],
)
def test_lifecycle_card_unavailable_on_malformed_snapshot(env, monkeypatch, change):
    payload = snapshot()
    change(payload)
    calls = []
    fake_lookup(monkeypatch, payload, calls)
    assert card(env) == {"state": "unavailable"}
    assert len(calls) == 1


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "exact",
        {"withdrawn": True},
        ValueError("LIFECYCLE_UNAVAILABLE"),
        RuntimeError("x"),
        TypeError(),
        OSError(),
    ],
)
def test_lifecycle_card_unavailable_on_lookup_failure(env, monkeypatch, payload):
    calls = []
    fake_lookup(monkeypatch, payload, calls)
    assert card(env) == {"state": "unavailable"}
    assert len(calls) == 1


@pytest.mark.parametrize(
    "options",
    [
        dict(ticket="A" * 64),
        dict(ticket="a" * 63),
        dict(ticket="a" * 65),
        dict(ticket="g" * 64),
        dict(ticket=TICKET + "\n"),
        dict(ticket=" " + TICKET),
        dict(ticket=None),
        dict(ticket=b"a" * 64),
        dict(user_id=""),
        dict(user_id="   "),
        dict(user_id=None),
        dict(user_id=1),
        dict(session_id=None),
        dict(session_id=1),
        dict(half_life=True),
        dict(half_life=30.0),
        dict(half_life=0),
        dict(half_life=-1),
        dict(half_life=36501),
        dict(half_life="30"),
        dict(half_life=None),
    ],
)
def test_lifecycle_card_unavailable_on_bad_request_without_lookup(env, monkeypatch, options):
    calls = []
    fake_lookup(monkeypatch, snapshot(), calls)
    assert card(env, **options) == {"state": "unavailable"}
    assert calls == []


def test_undo_bundle_requires_exact_ticket_confirmation(env, monkeypatch):
    from strata_memory.pipeline import consolidate as c

    ids = populate(env, "same", "same")
    ticket = c.run(env[0], **scope)["groups"][0]["id"]
    c.run(env[0], **scope, save=ticket)
    original, seen = c.run, []

    def counted(config, **kwargs):
        seen.append((config, kwargs))
        return original(config, **kwargs)

    monkeypatch.setattr(c, "run", counted)

    def forbidden(*args, **kwargs):
        raise AssertionError("undo_bundle must not read a lifecycle snapshot")

    monkeypatch.setattr(c, "lifecycle_snapshot", forbidden, raising=False)
    for options in (
        dict(confirm=None),
        dict(confirm=ticket.upper()),
        dict(confirm="0" * 64),
        dict(confirm=ticket[:-1]),
        dict(confirm=ticket + " "),
        dict(confirm=" " + ticket),
        dict(confirm=123),
        dict(ticket=ticket.upper()),
        dict(ticket=None),
        dict(user_id=""),
        dict(user_id="  "),
        dict(user_id=None),
        dict(session_id=None),
        dict(user_id="other"),
        dict(user_id="other", confirm=ticket),
    ):
        opts = dict(options)
        opts.setdefault("confirm", opts.get("ticket", ticket))
        opts.setdefault("ticket", ticket)
        assert undo(env, **opts) == {"state": "unavailable"}
    # Only the cross-scope attempts reached the existing run, which refused them.
    assert seen == [(env[0], dict(user_id="other", session_id="", withdraw=ticket))] * 2
    assert c.run(env[0], **scope, open_id=ticket)["id"] == ticket
    seen.clear()
    assert undo(env, ticket=ticket) == {"state": "withdrawn"}
    assert seen == [(env[0], dict(user_id="person", session_id="", withdraw=ticket))]
    with pytest.raises(ValueError):
        c.run(env[0], **scope, open_id=ticket)
    # Repeat is the same explicit withdrawal; nothing broader happens.
    assert undo(env, ticket=ticket) == {"state": "withdrawn"}
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids) and len(report(env)) == 2
    assert undo(env, ticket=ticket, session_id="x") == {"state": "unavailable"}
    with env[1]._conn() as db:
        assert db.execute("select count(*) from personal_bundles_v1 where withdrawn is not null").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_bundles_v1").fetchone()[0] == 1


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        True,
        {},
        {"withdrawn": 1},
        {"withdrawn": "True"},
        {"withdrawn": True, "extra": 1},
        ValueError("BUNDLE_UNAVAILABLE"),
        OSError(),
    ],
)
def test_undo_bundle_unavailable_on_malformed_receipt(env, monkeypatch, payload):
    from strata_memory.pipeline import consolidate as c

    seen = []

    def fake(config, **kwargs):
        seen.append((config, kwargs))
        if isinstance(payload, BaseException):
            raise payload
        return payload

    monkeypatch.setattr(c, "run", fake)
    assert undo(env) == {"state": "unavailable"}
    assert seen == [(env[0], dict(user_id="person", session_id="", withdraw=TICKET))]


def test_undo_bundle_accepts_only_exact_receipt(env, monkeypatch):
    from strata_memory.pipeline import consolidate as c

    seen = []

    def fake(config, **kwargs):
        seen.append(kwargs)
        return dict(withdrawn=True)

    monkeypatch.setattr(c, "run", fake)
    assert undo(env) == {"state": "withdrawn"} and undo(env, session_id="x") == {"state": "withdrawn"}
    assert seen == [
        dict(user_id="person", session_id="", withdraw=TICKET),
        dict(user_id="person", session_id="x", withdraw=TICKET),
    ]

    class Receipt(dict):
        pass

    monkeypatch.setattr(c, "run", lambda *a, **k: Receipt(withdrawn=True))
    assert undo(env) == {"state": "unavailable"}


# --- JOIN-35: Kimi's lifecycle_snapshot behind the SDK card and undo, real DB, no doubles ---


def test_join35_lifecycle(env):
    import json

    from strata_memory.pipeline import consolidate as c
    from strata_memory.pipeline.bundle_abstract import lifecycle_card, undo_bundle

    # Two identical raw claims form one exact bundle; no vectors or model are involved.
    ids = populate(env, "same", "same")
    ticket = c.run(env[0], **scope)["groups"][0]["id"]
    assert c.run(env[0], **scope, save=ticket) == dict(id=ticket, duplicate=False)
    opened = c.run(env[0], **scope, open_id=ticket)
    (held, plain) = opened["members"]
    assert [m["fact_claim"] for m in opened["members"]] == ["same", "same"]
    sources = len({held["source_ref"], plain["source_ref"]})
    # One explicit retain on exactly one member; the neighbour stays a plain reference.
    submit(env, event(next(r for r in report(env) if r["id"] == held["id"]), "retain"))
    rows = {r["id"]: r for r in report(env)}
    assert rows[held["id"]]["retained"] and not rows[plain["id"]]["retained"]

    card = lifecycle_card(env[0], **scope, ticket=ticket)
    assert card["state"] == "reference_only"
    expected = dict(
        state="reference_only",
        comparison="exact",
        wordings=1,
        sources=sources,
        items=[
            dict(
                position=1,
                wording=1,
                source=1,
                band=rows[held["id"]]["band"],
                protection="retained",
                reinforced=False,
                retention_percent=int(rows[held["id"]]["retention"] * 100),
            ),
            dict(
                position=2,
                wording=1,
                source=2,
                band=rows[plain["id"]]["band"],
                protection="reference_only",
                reinforced=False,
                retention_percent=int(rows[plain["id"]]["retention"] * 100),
            ),
        ],
        undo="withdraw_bundle",
    )
    if sources == 1:
        expected["items"][1]["source"] = 1
    assert card == expected
    # Fresh records: the truncated decay is 99 or 100 percent, identical for both members.
    assert {i["retention_percent"] for i in card["items"]} <= {99, 100}
    assert sum(i["protection"] == "retained" for i in card["items"]) == 1
    assert all(type(i[k]) is int for i in card["items"] for k in ("position", "wording", "source", "retention_percent"))
    # Nothing raw leaves the SDK: no claims, ids, sources, ticket, path, feedback or score.
    leaked = json.dumps(card)
    for secret in [
        *ids,
        held["source_ref"],
        plain["source_ref"],
        "same",
        "queue",
        ticket,
        env[0].palace_path,
        "score",
        "revision",
    ]:
        assert secret not in leaked
    # Identical wording is never approval: repeated reads are the same plain reference.
    assert lifecycle_card(env[0], **scope, ticket=ticket) == card

    # A wrong confirmation is refused and changes nothing at all.
    for confirm in (ticket.upper(), ticket[:-1], " " + ticket, None, 1):
        assert undo_bundle(env[0], **scope, ticket=ticket, confirm=confirm) == {"state": "unavailable"}
    assert undo_bundle(env[0], **scope, ticket=ticket.upper(), confirm=ticket.upper()) == {"state": "unavailable"}
    assert undo_bundle(env[0], **dict(scope, user_id="other"), ticket=ticket, confirm=ticket) == {
        "state": "unavailable"
    }
    assert lifecycle_card(env[0], **scope, ticket=ticket) == card
    assert c.run(env[0], **scope, open_id=ticket)["id"] == ticket
    with env[1]._conn() as db:
        assert db.execute("select count(*) from personal_bundles_v1 where withdrawn is null").fetchone()[0] == 1
        assert (
            db.execute("select count(*) from personal_bundle_members_v1 where ticket=?", (ticket,)).fetchone()[0] == 2
        )

    # Explicit undo goes through the existing withdraw; the repeat is the same receipt.
    assert undo_bundle(env[0], **scope, ticket=ticket, confirm=ticket) == {"state": "withdrawn"}
    assert undo_bundle(env[0], **scope, ticket=ticket, confirm=ticket) == {"state": "withdrawn"}
    assert lifecycle_card(env[0], **scope, ticket=ticket) == {"state": "unavailable"}
    # The originals and their value history are untouched by both card and undo.
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids)
    assert {r["id"]: r["retained"] for r in report(env)} == {held["id"]: True, plain["id"]: False}
    with env[1]._conn() as db:
        assert db.execute("select count(*) from personal_bundles_v1").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_bundles_v1 where withdrawn is not null").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_bundle_members_v1").fetchone()[0] == 0
        assert db.execute("select count(*) from personal_value_v1").fetchone()[0] == 1


# --- UX-ABSTRACT-51: identifier-free abstract card over the saved quotes (SOLO, upstream snapshot faked) ---


def abstract_payload(ticket=TICKET, sha256="c" * 64, groups=((1, 2), (3,)), members=None):
    """Agreed upstream shape: render quote order, 1-based positions, saved member order.

    Positions 1 and 2 share source_ref "e"*64: shared provenance, distinct entries.
    """
    if members is None:
        members = (("d" * 64, "e" * 64), ("f" * 64, "e" * 64), ("0" * 64, "1" * 64))
    return dict(version="abstract-view/1", ticket=ticket, sha256=sha256, groups=groups, members=members)


def _nine_abstract_members():
    return tuple((f"{i:064x}", f"{i + 10:064x}") for i in range(9))


class _AbstractDict(dict):
    pass


class _AbstractTuple(tuple):
    pass


def fake_abstract(monkeypatch, result, calls):
    """Realistic stand-in for the absent upstream abstract_snapshot."""
    from strata_memory.pipeline import consolidate

    def lookup(config, *, user_id, session_id, ticket, expected=None):
        calls.append((config, user_id, session_id, ticket, expected))
        if isinstance(result, BaseException):
            raise result
        if callable(result):
            return result(config, user_id=user_id, session_id=session_id, ticket=ticket, expected=expected)
        return result

    monkeypatch.setattr(consolidate, "abstract_snapshot", lookup, raising=False)


def acard(env, **options):
    from strata_memory.pipeline.bundle_abstract import abstract_card

    kwargs = dict(scope, ticket=TICKET)
    kwargs.update(options)
    return abstract_card(env[0], **kwargs)


def abstract_view(env):
    """Build the upstream shape from the real saved bundle and the real render; no model."""

    def build(config, *, user_id, session_id, ticket, expected=None):
        from strata_memory.pipeline import consolidate as c
        from strata_memory.pipeline.bundle_abstract import render

        opened = c.run(config, user_id=user_id, session_id=session_id, open_id=ticket)
        abstract = render(opened)
        if expected is not None and expected != abstract["sha256"]:
            raise ValueError("ABSTRACT_UNAVAILABLE")
        # render quotes carry zero-based positions; the snapshot is one-based.
        return dict(
            version="abstract-view/1",
            ticket=ticket,
            sha256=abstract["sha256"],
            groups=tuple(tuple(p + 1 for p in q["sources"]) for q in abstract["quotes"]),
            members=tuple((m["revision"], m["source_ref"]) for m in opened["members"]),
        )

    return build


def test_abstract_card_exact_from_single_lookup_without_identifiers(env, monkeypatch):
    calls = []
    sha256 = "c" * 64
    fake_abstract(monkeypatch, abstract_payload(), calls)
    from strata_memory.pipeline import consolidate as c

    def forbidden(*args, **kwargs):
        raise AssertionError("abstract_card must not touch consolidate.run or lifecycle_snapshot")

    monkeypatch.setattr(c, "run", forbidden)
    monkeypatch.setattr(c, "lifecycle_snapshot", forbidden, raising=False)
    first = acard(env)
    assert first == dict(
        state="reference_only",
        sha256=sha256,
        groups=[
            dict(
                quote=1,
                sources=[
                    dict(position=1, revision="d" * 64, source_ref="e" * 64),
                    dict(position=2, revision="f" * 64, source_ref="e" * 64),
                ],
            ),
            dict(quote=2, sources=[dict(position=3, revision="0" * 64, source_ref="1" * 64)]),
        ],
        undo="withdraw_bundle",
    )
    assert acard(env) == first and acard(env) == first
    assert calls == [(env[0], "person", "", TICKET, None)] * 3
    assert set(first) == {"state", "sha256", "groups", "undo"}
    assert type(first["groups"]) is list and all(
        type(g) is dict and set(g) == {"quote", "sources"} for g in first["groups"]
    )
    assert all(
        type(g["sources"]) is list and type(s) is dict and set(s) == {"position", "revision", "source_ref"}
        for g in first["groups"]
        for s in g["sources"]
    )
    assert all(type(first["sha256"]) is str and type(g["quote"]) is int for g in first["groups"])
    assert all(type(s["position"]) is int for g in first["groups"] for s in g["sources"])
    # A shared source_ref keeps distinct entries bound to their own revisions.
    entries = [s for g in first["groups"] for s in g["sources"]]
    assert [s["position"] for s in entries] == [1, 2, 3]
    assert len({s["source_ref"] for s in entries}) == 2 and len({s["revision"] for s in entries}) == 3
    # The expected digest the caller already saw passes through unchanged.
    assert acard(env, expected=sha256) == first and calls[-1] == (env[0], "person", "", TICKET, sha256)
    # A scoped session and another ticket reach the lookup as given.
    other = "b" * 64
    calls.clear()
    fake_abstract(monkeypatch, lambda config, **kw: abstract_payload(ticket=kw["ticket"], sha256="9" * 64), calls)
    scoped = acard(env, ticket=other, session_id="s", expected="9" * 64)
    assert scoped == dict(first, sha256="9" * 64) and calls == [(env[0], "person", "s", other, "9" * 64)]
    # Reading created nothing: no bundle or value table, no undo.
    with env[1]._conn() as db:
        for table in ("personal_bundles_v1", "personal_bundle_members_v1", "personal_value_v1"):
            assert db.execute("select count(*) from sqlite_master where name=?", (table,)).fetchone()[0] == 0
    assert report(env) == []


def test_abstract_card_real_bundle_follows_render_order_without_writes(env, monkeypatch):
    import json

    from strata_memory.pipeline import consolidate as c
    from strata_memory.pipeline.bundle_abstract import render

    texts = ["same", "alpha", "same", "beta"]
    ids = populate(env, *texts)
    monkeypatch.setattr(c, "_scores", lambda *_: ("local", lambda i, j: 0.97))
    args = dict(model_dir="local", minimum=0.8)
    ticket = c.run(env[0], **scope, **args)["groups"][0]["id"]
    assert c.run(env[0], **scope, **args, save=ticket)["duplicate"] is False
    opened = c.run(env[0], **scope, open_id=ticket)
    abstract = render(opened)
    # Saved order is the database order, not the insertion order of the texts.
    order = [dict(zip(ids, texts))[m["id"]] for m in opened["members"]]
    assert sorted(order) == sorted(texts) and order.count("same") == 2
    # The larger quote leads; equal singletons follow their first position.
    expected_quotes = [[i for i, t in enumerate(order) if t == "same"]]
    expected_quotes += [[i] for i, t in enumerate(order) if t != "same"]
    assert [q["sources"] for q in abstract["quotes"]] == expected_quotes
    # All members share one source_ref here; provenance is shared, entries are not.
    assert len({m["source_ref"] for m in opened["members"]}) == 1
    original, seen = c.run, []

    def counted(config, **kwargs):
        seen.append(kwargs)
        return original(config, **kwargs)

    monkeypatch.setattr(c, "run", counted)

    def forbidden(*args, **kwargs):
        raise AssertionError("abstract_card must not read a lifecycle snapshot")

    monkeypatch.setattr(c, "lifecycle_snapshot", forbidden, raising=False)
    calls = []
    fake_abstract(monkeypatch, abstract_view(env), calls)
    seen.clear()
    card = acard(env, ticket=ticket)
    # Each entry is the saved member at its own 1-based position, nothing merged.
    expected_groups = [
        dict(
            quote=n,
            sources=[
                dict(
                    position=p + 1,
                    revision=opened["members"][p]["revision"],
                    source_ref=opened["members"][p]["source_ref"],
                )
                for p in q
            ],
        )
        for n, q in enumerate(expected_quotes, 1)
    ]
    assert card == dict(
        state="reference_only", sha256=abstract["sha256"], groups=expected_groups, undo="withdraw_bundle"
    )
    assert [g["quote"] for g in card["groups"]] == [1, 2, 3]
    assert [len(g["sources"]) for g in card["groups"]] == [2, 1, 1]
    assert len({s["revision"] for g in card["groups"] for s in g["sources"]}) == 4
    assert calls == [(env[0], "person", "", ticket, None)]
    # The only run() call was the fake's own open; the card itself never ran anything.
    assert seen == [dict(user_id="person", session_id="", open_id=ticket)]
    assert acard(env, ticket=ticket, expected=abstract["sha256"]) == card
    assert acard(env, ticket=ticket, expected="0" * 64) == {"state": "unavailable"}
    assert calls[-1] == (env[0], "person", "", ticket, "0" * 64)
    # Nothing raw leaves: no claims, ids, ticket or path. Digests are the only identifiers.
    leaked = json.dumps(card)
    for secret in [*ids, *texts, "fact_claim", ticket, env[0].palace_path, "score"]:
        assert secret not in leaked
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids) and len(report(env)) == 4
    with env[1]._conn() as db:
        assert db.execute("select count(*) from personal_bundles_v1").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_bundles_v1 where withdrawn is null").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_bundle_members_v1").fetchone()[0] == 4
        assert db.execute("select count(*) from sqlite_master where name='personal_value_v1'").fetchone()[0] == 0
    # Existing local operators keep their own explicit inspect; no automatic undo.
    assert c.run(env[0], **scope, abstract=ticket)["sha256"] == card["sha256"]
    assert c.run(env[0], **scope, open_id=ticket)["id"] == ticket


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.pop("members") and None,
        lambda s: s.pop("sha256") and None,
        lambda s: s.update(extra=1),
        lambda s: s.update(version="abstract-view/2"),
        lambda s: s.update(version=None),
        lambda s: s.update(ticket="b" * 64),
        lambda s: s.update(ticket=None),
        lambda s: s.update(sha256="C" * 64),
        lambda s: s.update(sha256="c" * 63),
        lambda s: s.update(sha256="c" * 65),
        lambda s: s.update(sha256=None),
        lambda s: s.update(sha256=b"c" * 64),
        lambda s: s.update(sha256=True),
        lambda s: s.update(groups=[(1, 2), (3,)]),
        lambda s: s.update(groups=((1, 2), [3])),
        lambda s: s.update(groups=[[1, 2], (3,)]),
        lambda s: s.update(groups=()),
        lambda s: s.update(groups=((1, 2), (3,), ())),
        lambda s: s.update(groups=((1, 2), (3,), (2,))),
        lambda s: s.update(groups=((1, 2, 2), (3,))),
        lambda s: s.update(groups=((2, 1), (3,))),
        lambda s: s.update(groups=((1, 2),)),
        lambda s: s.update(groups=((1, 2), (3, 4))),
        lambda s: s.update(groups=((1, 2), (0,))),
        lambda s: s.update(groups=((1, 2), (True,))),
        lambda s: s.update(groups=((1, 2), (3.0,))),
        lambda s: s.update(groups=((1, 2), ("3",))),
        lambda s: s.update(groups=((1, 2), (None,))),
        lambda s: s.update(groups=((3,), (1, 2))),
        lambda s: s.update(groups=((3,), (1,), (2,))),
        lambda s: s.update(groups=((2,), (1,), (3,))),
        lambda s: s.update(groups=((1, 2), (3,)), members=[m for m in s["members"]]),
        lambda s: s.update(groups=((1, 2), (3,)), members=(["d" * 64, "e" * 64], s["members"][1], s["members"][2])),
        lambda s: s.update(
            groups=((1, 2), (3,)), members=(("d" * 64, "e" * 64, "x"), s["members"][1], s["members"][2])
        ),
        lambda s: s.update(groups=((1, 2), (3,)), members=(("d" * 64,), s["members"][1], s["members"][2])),
        lambda s: s.update(groups=((1, 2), (3,)), members=(("D" * 64, "e" * 64), s["members"][1], s["members"][2])),
        lambda s: s.update(groups=((1, 2), (3,)), members=(("d" * 64, "E" * 64), s["members"][1], s["members"][2])),
        lambda s: s.update(groups=((1, 2), (3,)), members=((None, "e" * 64), s["members"][1], s["members"][2])),
        lambda s: s.update(groups=((1, 2), (3,)), members=((True, "e" * 64), s["members"][1], s["members"][2])),
        lambda s: s.update(groups=((1, 2), (3,)), members=((b"d" * 64, "e" * 64), s["members"][1], s["members"][2])),
        lambda s: s.update(
            groups=((1, 2), (3,)), members=((s["members"][0], "e" * 64), s["members"][1], s["members"][2])
        ),
        lambda s: s.update(groups=((1,),), members=s["members"][:1]),
        lambda s: s.update(groups=tuple((i + 1,) for i in range(9)), members=_nine_abstract_members()),
        lambda s: s.update(groups=((1, 2), (3,)), members=()),
        lambda s: s.update(groups=((1, 2), (3,)), members=None),
        lambda s: s.update(groups=None, members=None),
    ],
)
def test_abstract_card_unavailable_on_malformed_snapshot(env, monkeypatch, change):
    payload = abstract_payload()
    assert change(payload) is None
    calls = []
    fake_abstract(monkeypatch, payload, calls)
    assert acard(env) == {"state": "unavailable"}
    assert len(calls) == 1


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "abstract-view/1",
        True,
        {"withdrawn": True},
        {"state": "reference_only"},
        ValueError("ABSTRACT_UNAVAILABLE"),
        RuntimeError("x"),
        TypeError(),
        OSError(),
    ],
)
def test_abstract_card_unavailable_on_lookup_failure(env, monkeypatch, payload):
    calls = []
    fake_abstract(monkeypatch, payload, calls)
    assert acard(env) == {"state": "unavailable"}
    assert len(calls) == 1


def test_abstract_card_unavailable_on_subclasses_and_stale_expected(env, monkeypatch):
    payload = abstract_payload()
    calls = []
    # Keys are validated before membership: no dict, tuple or str subclass passes.
    for replacement in (
        _AbstractDict(payload),
        dict(payload, groups=_AbstractTuple(payload["groups"])),
        dict(payload, groups=(_AbstractTuple((1, 2)), (3,))),
        dict(payload, members=_AbstractTuple(payload["members"])),
        dict(payload, members=(_AbstractTuple(payload["members"][0]), payload["members"][1], payload["members"][2])),
    ):
        calls.clear()
        fake_abstract(monkeypatch, replacement, calls)
        assert acard(env) == {"state": "unavailable"} and len(calls) == 1
    # The helper returned its digest, but the caller asked for a different one.
    calls.clear()
    fake_abstract(monkeypatch, payload, calls)
    assert acard(env, expected="0" * 64) == {"state": "unavailable"}
    assert calls == [(env[0], "person", "", TICKET, "0" * 64)]
    assert acard(env, expected="c" * 64)["sha256"] == "c" * 64
    assert acard(env)["sha256"] == "c" * 64


@pytest.mark.parametrize(
    "options",
    [
        dict(ticket="A" * 64),
        dict(ticket="a" * 63),
        dict(ticket="a" * 65),
        dict(ticket="g" * 64),
        dict(ticket=TICKET + "\n"),
        dict(ticket=" " + TICKET),
        dict(ticket=None),
        dict(ticket=b"a" * 64),
        dict(user_id=""),
        dict(user_id="   "),
        dict(user_id=None),
        dict(user_id=1),
        dict(session_id=None),
        dict(session_id=1),
        dict(expected="A" * 64),
        dict(expected="a" * 63),
        dict(expected="a" * 65),
        dict(expected="g" * 64),
        dict(expected=" " + "a" * 64),
        dict(expected="a" * 64 + "\n"),
        dict(expected=1),
        dict(expected=True),
        dict(expected=b"a" * 64),
    ],
)
def test_abstract_card_unavailable_on_bad_request_without_lookup(env, monkeypatch, options):
    calls = []
    fake_abstract(monkeypatch, abstract_payload(), calls)
    assert acard(env, **options) == {"state": "unavailable"}
    assert calls == []


def test_abstract_card_unavailable_without_helper(env, monkeypatch):
    from strata_memory.pipeline import consolidate as c

    monkeypatch.delattr(c, "abstract_snapshot", raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("abstract_card must not fall back to run or lifecycle_snapshot")

    monkeypatch.setattr(c, "run", forbidden)
    monkeypatch.setattr(c, "lifecycle_snapshot", forbidden, raising=False)
    assert acard(env) == {"state": "unavailable"}
    assert acard(env, expected="c" * 64) == {"state": "unavailable"}
    assert report(env) == []
    with env[1]._conn() as db:
        assert db.execute("select count(*) from sqlite_master where name='personal_bundles_v1'").fetchone()[0] == 0


# --- JOIN-51: real saved abstract projected through the card (no fakes, no helper import) ---


def test_join51_abstract(env):
    import json

    from strata_memory.pipeline import consolidate as c
    from strata_memory.pipeline.bundle_abstract import abstract_card, undo_bundle

    # Same exact pair as the lifecycle join: no vectors or model are involved.
    ids = populate(env, "same", "same")
    ticket = c.run(env[0], **scope)["groups"][0]["id"]
    assert c.run(env[0], **scope, save=ticket) == dict(id=ticket, duplicate=False)

    # First exercise the card. An old core without the helper yields unavailable here.
    card = abstract_card(env[0], **scope, ticket=ticket)
    assert card["state"] == "reference_only"

    # The existing local operators remain the only way to inspect raw data.
    opened = c.run(env[0], **scope, open_id=ticket)
    actual = c.run(env[0], **scope, abstract=ticket)
    assert opened["id"] == ticket == actual["id"]
    assert [m["fact_claim"] for m in opened["members"]] == ["same", "same"]
    assert [q["sources"] for q in actual["quotes"]] == [[0, 1]]

    # Fresh card equals the actual render's digest and members in saved order.
    # render positions are zero-based; the card keeps one-based positions.
    expected = dict(
        state="reference_only",
        sha256=actual["sha256"],
        groups=[
            dict(
                quote=n,
                sources=[
                    dict(
                        position=p + 1,
                        revision=opened["members"][p]["revision"],
                        source_ref=opened["members"][p]["source_ref"],
                    )
                    for p in q["sources"]
                ],
            )
            for n, q in enumerate(actual["quotes"], 1)
        ],
        undo="withdraw_bundle",
    )
    assert card == expected
    assert abstract_card(env[0], **scope, ticket=ticket) == card
    assert abstract_card(env[0], **scope, ticket=ticket, expected=actual["sha256"]) == card
    # Both source positions stay distinct entries, even when source_ref is shared.
    entries = [s for g in card["groups"] for s in g["sources"]]
    assert [s["position"] for s in entries] == [1, 2]
    assert len({s["revision"] for s in entries}) == 2
    assert [s["source_ref"] for s in entries] == [m["source_ref"] for m in opened["members"]]
    assert len({s["source_ref"] for s in entries}) == len({m["source_ref"] for m in opened["members"]})
    assert all(type(s["position"]) is int for g in card["groups"] for s in g["sources"])

    # Wrong digest and cross-scope are denied; nothing raw leaves the card.
    assert abstract_card(env[0], **scope, ticket=ticket, expected="0" * 64) == {"state": "unavailable"}
    assert abstract_card(env[0], **dict(scope, user_id="other"), ticket=ticket) == {"state": "unavailable"}
    assert abstract_card(env[0], **dict(scope, session_id="elsewhere"), ticket=ticket) == {"state": "unavailable"}
    # Member ids, raw claims, raw sources, provenance and paths never leave; digests do.
    leaked = json.dumps(card)
    raw = [*ids, *[m["id"] for m in opened["members"]], *[m["source"] for m in opened["members"]]]
    raw += [m["provenance"] for m in opened["members"] if m["provenance"]]
    for secret in [*raw, "same", "queue", "fact_claim", "members", ticket, env[0].palace_path, "score"]:
        assert secret not in leaked

    # Confirmed undo through the existing API invalidates the card; originals remain.
    assert undo_bundle(env[0], **scope, ticket=ticket, confirm=ticket.upper()) == {"state": "unavailable"}
    assert abstract_card(env[0], **scope, ticket=ticket) == card
    assert undo_bundle(env[0], **scope, ticket=ticket, confirm=ticket) == {"state": "withdrawn"}
    assert abstract_card(env[0], **scope, ticket=ticket) == {"state": "unavailable"}
    assert abstract_card(env[0], **scope, ticket=ticket, expected=actual["sha256"]) == {"state": "unavailable"}
    assert all(env[1].get_by_id(i)["status"] == "active" for i in ids)
    assert len(report(env)) == 2
    with env[1]._conn() as db:
        assert db.execute("select count(*) from personal_bundles_v1").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_bundles_v1 where withdrawn is not null").fetchone()[0] == 1
        assert db.execute("select count(*) from personal_bundle_members_v1").fetchone()[0] == 0


# --- UX-ABSTRACT-51 return: exact key types rejected before any set/equality/membership (D51) ---


class _EqualVersion(str):
    """str subclass with the exact value of an agreed key: equal and same hash, still not plain."""


class _TrapVersion:
    """Non-str key that hashes and compares equal to "version" and logs every hook call."""

    def __init__(self, log):
        self._log = log

    def __hash__(self):
        self._log.append("hash")
        return hash("version")

    def __eq__(self, other):
        self._log.append("eq")
        return other == "version"


def test_abstract_card_rejects_non_exact_keys_before_comparing_them(env, monkeypatch):
    payload = abstract_payload()
    calls = []
    # The plain snapshot still passes unchanged.
    fake_abstract(monkeypatch, dict(payload), calls)
    assert acard(env)["state"] == "reference_only" and len(calls) == 1
    # Equal str-subclass key: set comparison and lookup treat it as "version".
    subclassed = dict(payload)
    subclassed[_EqualVersion("version")] = subclassed.pop("version")
    assert set(subclassed) == set(payload) and subclassed["version"] == payload["version"]
    calls.clear()
    fake_abstract(monkeypatch, subclassed, calls)
    assert acard(env) == {"state": "unavailable"} and len(calls) == 1
    # Equality trap key: construction is paid for above the line; validation must call no hook.
    log = []
    trapped = dict(payload)
    trapped[_TrapVersion(log)] = trapped.pop("version")
    assert set(trapped) == set(payload) and trapped["version"] == payload["version"]
    del log[:]
    calls.clear()
    fake_abstract(monkeypatch, trapped, calls)
    assert acard(env) == {"state": "unavailable"} and len(calls) == 1
    assert log == []
    # Nothing was read from or written to storage for any of the three cards.
    assert report(env) == []
    with env[1]._conn() as db:
        assert db.execute("select count(*) from sqlite_master where name='personal_bundles_v1'").fetchone()[0] == 0
