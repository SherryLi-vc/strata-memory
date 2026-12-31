import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from strata_memory.algorithms import decision_contracts as d
from strata_memory.application import assessment as a
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.registry import ProviderRegistry
from tests.test_duplicate_review import populate
from tests.test_forget_export import env as env
from tests.test_local_budget import allow, bill, request
from tests.test_local_budget import db as db
from tests.test_scoped_maintenance import expire
from tests.test_value_feedback import event, report, submit


def run(env, mid, **kw):
    return asyncio.run(a.assess(env[0], user_id="person", session_id="", memory_id=mid, **kw))


def test_salience_protection(env):
    mid, _ = populate(env, "saved phrase", "saved phrase")
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET importance=.05")
    assert run(env, mid)["rule"] == "skip"
    submit(env, event(next(x for x in report(env) if x["id"] == mid), "retain"))
    result = run(env, mid)
    assert result["rule"] == "retain" and result["provider"] == "disabled" and result["protected"]
    assert "saved phrase" not in json.dumps(result)
    assert env[1].get_by_id(mid)["usage_count"] == 0


@pytest.mark.parametrize(
    ("new", "expected"),
    [
        ("Use 15 seconds", "equivalent"),
        ("Use 15 minutes", "contradicts"),
        ("Use 30 seconds", "contradicts"),
        ("Do not use 15 seconds", "contradicts"),
        ("Cache all hosts", "unknown"),
    ],
)
def test_decisions(env, new, expected):
    old, mid = populate(env, "Use 15 seconds", new)
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET memory_type='decision_record'")
    result = run(env, mid, prior=old)
    assert result["rule"] == expected and result["approval"] == "unknown" and result["requires_review"]
    assert not env[1].get_by_id(mid)["supersedes_id"]
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET tenant_id='other' where id=?", (old,))
    with pytest.raises(ValueError):
        run(env, mid, prior=old)


@pytest.mark.parametrize("mode", ["success", "external", "forged", "revoke", "decision", "denied", "scope", "invalid"])
def test_private_route(env, db, mode):
    old, mid = populate(env, "Use 15 seconds", "Use 30 seconds")
    opts = {}
    if mode == "decision":
        with env[1]._conn() as conn:
            conn.execute("UPDATE memories SET memory_type='decision_record'")
        opts["prior"] = old
    calls = []

    class Local:
        async def decide(self, payload):
            req = d.DecisionRequest.from_mapping(payload)
            calls.append(req.request_id)
            assert req.reservation_id
            if mode == "invalid":
                return object()
            if mode == "revoke":
                expire(env[1], mid)
            choices = dict(
                kind="fact",
                importance="high",
                novelty="low",
                duplicate="yes",
                needs_review="yes",
                relation="supersedes",
            )
            return d.DecisionResponse(
                "strata.decision/1",
                req.request_id,
                "ok",
                None,
                tuple(d.ChoiceAnswer(q.id, "choice", choices[q.id], None, None) for q in req.questions),
                d.ModelIdentity("local", "example", "changed" if mode == "forged" else "example", "local", "v1", None),
                None,
                datetime.now(timezone.utc),
                req,
                "generic",
            )

    registry = ProviderRegistry()
    registry.register("decision", "local", lambda _: Local(), external=mode == "external")
    budget = request()
    scope = a.local_scope(env[0], "person", "")
    if mode != "scope":
        budget = replace(budget, binding=replace(budget.binding, scope=scope))
    route = a.LocalRoute(
        budget,
        CapabilityConfig(True, "local", "example", "v1"),
        registry,
        db,
        lambda *_: mode != "denied",
        allow,
        lambda row, _: bill(row),
        allow,
        3000,
    )
    if mode == "revoke":
        with pytest.raises(ValueError):
            run(env, mid, route=route)
        assert calls
        return
    result = run(env, mid, route=route, **opts)
    if mode in ("success", "decision"):
        assert result["provider"] == "local_shadow" and result["requires_review"]
        assert result["model_suggestion"] == ("supersedes" if mode == "decision" else "review")
        assert run(env, mid, route=route, **opts)["provider"] == "unavailable"
        assert len(calls) == 1
    else:
        assert result["provider"] == "unavailable" and result["model_suggestion"] is None
        if mode in ("denied", "external", "scope"):
            assert not calls
    assert env[1].get_by_id(mid)["status"] == "active"


def test_sensitive(env):
    (mid,) = populate(env, "queue")
    with env[1]._conn() as db:
        db.execute("update memories set sensitivity='restricted'")
    with pytest.raises(ValueError):
        run(env, mid)


@pytest.mark.parametrize(
    ("left", "right", "expect"),
    [
        ("超时为15秒", "超时为20秒", "contradicts"),
        ("The retry timeout is 30 seconds.", "The retry timeout is 60 seconds.", "contradicts"),
        ("Wait for at least 15 seconds", "Wait for at least 25 seconds", "unknown"),
        ("Use 10.0 seconds", "Use 10 seconds", "unknown"),
        ("允许调用缓存", "不允许调用缓存", "contradicts"),
        ("Minimum size is 10 MB", "Minimum size is 20 MB", "unknown"),
    ],
)
def test_numeric_not_automatically_a_conflict(left, right, expect):
    def row(text):
        return {"fact_claim": text, "id": text, "supersedes_id": None}

    assert a._relation(row(left), row(right)) == expect


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("The timeout is 1 minutes", "The timeout is 60 seconds", "equivalent"),
        ("The timeout is 1 minute", "The timeout is 60 seconds", "equivalent"),
        ("超时为0.001秒", "超时为1毫秒", "equivalent"),
        ("超时为1小时", "超时为59分钟", "contradicts"),
        ("Use 15 seconds", "Use 15 MB", "unknown"),
        ("Use 1.00000001 seconds", "Use 1000 ms", "contradicts"),
        ("Wait at least 1 minute", "Wait at least 40 seconds", "unknown"),
        ("The timeout is 1 minute", "The retry is 1 minute", "unknown"),
    ],
)
def test_time_dimension(left, right, expected):
    def r(text):
        return dict(fact_claim=text, id=text, supersedes_id=None)

    assert a._relation(r(left), r(right)) == expected


def test_proposal_snapshot_salience_contract(env, monkeypatch):
    from dataclasses import asdict

    (mid,) = populate(env, "saved phrase")

    def no_provider(*args, **kwargs):
        raise AssertionError("proposal snapshots must not call a provider")

    monkeypatch.setattr(a, "decide_local", no_provider)
    scope, state, result = a._snapshot(env[0], "person", "", mid, None, "saved phrase")
    expected_ticket = a._digest(["proposal/1", asdict(scope), "person", "", mid, None, state, result])
    before = env[1].get_by_id(mid)
    proposal = a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid, query="saved phrase")
    after = env[1].get_by_id(mid)

    assert type(proposal) is dict
    assert list(proposal) == [
        "version",
        "domain",
        "rule",
        "revision",
        "prior_revision",
        "protected",
        "ticket",
    ]
    assert proposal == dict(
        version="proposal/1",
        domain="salience",
        rule=result["rule"],
        revision=result["revision"],
        prior_revision=None,
        protected=False,
        ticket=expected_ticket,
    )
    assert all(type(proposal[key]) is str for key in ("version", "domain", "rule", "revision", "ticket"))
    assert type(proposal["protected"]) is bool and proposal["prior_revision"] is None
    assert all(len(proposal[key]) == 64 and proposal[key] == proposal[key].lower() for key in ("revision", "ticket"))
    assert "saved phrase" not in json.dumps(proposal)
    assert after == before and after["usage_count"] == 0 and after["status"] == "active"


def test_proposal_snapshot_decision_contract(env):
    old, mid = populate(env, "Use 15 seconds", "Use 30 seconds")
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET memory_type='decision_record'")

    proposal = a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid, prior=old)

    assert proposal["version"] == "proposal/1" and proposal["domain"] == "decision"
    assert proposal["rule"] == "contradicts" and proposal["protected"] is False
    assert proposal["prior_revision"] is not None
    assert proposal["prior_revision"] != proposal["revision"]
    assert all(
        type(proposal[key]) is str and len(proposal[key]) == 64 and proposal[key] == proposal[key].lower()
        for key in ("revision", "prior_revision", "ticket")
    )
    assert old not in json.dumps(proposal) and mid not in json.dumps(proposal)
    assert proposal == a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid, prior=old)
    for prior in (mid, "missing"):
        with pytest.raises(ValueError) as failure:
            a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid, prior=prior)
        assert str(failure.value) == "PROPOSAL_UNAVAILABLE"


def test_proposal_snapshot_input_validation(env):
    (mid,) = populate(env, "queue")

    class Text(str):
        pass

    base = dict(user_id="person", session_id="", memory_id=mid)
    invalid = [
        dict(user_id=None),
        dict(user_id=""),
        dict(user_id=" person "),
        dict(user_id=Text("person")),
        dict(session_id=None),
        dict(session_id=Text("")),
        dict(memory_id=""),
        dict(memory_id=" "),
        dict(memory_id=Text(mid)),
        dict(prior=""),
        dict(prior=" "),
        dict(prior=Text("old")),
        dict(query=""),
        dict(query=" "),
        dict(query="x" * 2001),
        dict(query=True),
        dict(query=Text("queue")),
        dict(query="api_key=abcdef"),
    ]
    for change in invalid:
        with pytest.raises(ValueError) as failure:
            a.proposal_snapshot(env[0], **{**base, **change})
        assert str(failure.value) == "PROPOSAL_UNAVAILABLE"
        assert failure.value.__cause__ is None and failure.value.__suppress_context__


def test_proposal_snapshot_feedback_query_and_edit_invalidation(env):
    mid, _ = populate(env, "saved phrase", "saved phrase")
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET importance=.05")

    initial = a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid)
    assert initial["rule"] == "skip" and initial["protected"] is False
    submit(env, event(next(x for x in report(env) if x["id"] == mid), "retain"))
    retained = a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid)
    assert retained["rule"] == "retain" and retained["protected"] is True
    assert retained["revision"] == initial["revision"] and retained["ticket"] != initial["ticket"]

    queried = a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid, query="saved phrase")
    assert queried["revision"] == retained["revision"] and queried["ticket"] != retained["ticket"]
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET fact_claim='edited phrase' WHERE id=?", (mid,))
    edited = a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid, query="saved phrase")
    assert edited["revision"] != queried["revision"] and edited["ticket"] != queried["ticket"]


def test_proposal_snapshot_scope_and_deletion(env):
    (mid,) = populate(env, "queue")
    other_tenant = env[0].model_copy(update={"tenant_id": "other"})
    for config, user in ((env[0], "other"), (other_tenant, "person")):
        with pytest.raises(ValueError) as failure:
            a.proposal_snapshot(config, user_id=user, session_id="", memory_id=mid)
        assert str(failure.value) == "PROPOSAL_UNAVAILABLE"

    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET session_id='other' WHERE id=?", (mid,))
    with pytest.raises(ValueError) as scoped:
        a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid)
    assert str(scoped.value) == "PROPOSAL_UNAVAILABLE"

    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET session_id='' WHERE id=?", (mid,))
    assert a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid)["domain"] == "salience"
    with env[1]._conn() as conn:
        conn.execute("DELETE FROM memories WHERE id=?", (mid,))
    with pytest.raises(ValueError) as deleted:
        a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid)
    assert str(deleted.value) == "PROPOSAL_UNAVAILABLE"


def test_proposal_snapshot_rejects_interleaved_mutation(env, monkeypatch):
    (mid,) = populate(env, "queue")
    original = a._snapshot
    calls = 0

    def changing_snapshot(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            with env[1]._conn() as conn:
                conn.execute("UPDATE memories SET fact_claim='changed' WHERE id=?", (mid,))
        return original(*args)

    monkeypatch.setattr(a, "_snapshot", changing_snapshot)
    with pytest.raises(ValueError) as failure:
        a.proposal_snapshot(env[0], user_id="person", session_id="", memory_id=mid)
    assert calls == 2 and str(failure.value) == "PROPOSAL_UNAVAILABLE"
    assert failure.value.__cause__ is None and failure.value.__suppress_context__
