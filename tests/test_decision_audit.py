import json
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from strata_memory.algorithms import contracts, graph
from strata_memory.application import decision_audit as audit
from tests.test_duplicate_review import populate
from tests.test_forget_export import env as env
from tests.test_scoped_maintenance import expire


def run(env, cases):
    data = dict(provider="TypeSafe", revision="v1", calibration="c1", cases=cases)
    return audit.audit(env[0], "person", "", json.dumps(data).encode())


def decision(env):
    prior, mid = populate(env, "Use 15 seconds", "Use 30 seconds")
    with env[1]._conn() as c:
        c.execute("UPDATE memories SET memory_type='decision_record'")
    return dict(memory=mid, prior=prior, expected={"relation": "contradicts"})


def answer(binding, choices, revision="v1"):
    return dict(
        binding=binding,
        payload=json.dumps(
            dict(
                model="typesafe/jev-1.14",
                provider="TypeSafe",
                model_revision=revision,
                calibration_revision="c1",
                usage=dict(input_tokens=10, output_tokens=0, cost=0.001),
                answers={q: dict(type="choice", choice=v) for q, v in choices.items()},
            )
        ),
    )


def test_metrics(env):
    a = decision(env)
    p = run(env, [a])
    assert p["normal"]["missing"] == 1 and p["rules"]["correct"] == 1
    assert "Use 15" not in str(p) and a["memory"] not in str(p)
    b = p["bindings"][0]
    a["normal"] = answer(b["normal"], a["expected"])
    data = json.loads(a["normal"]["payload"])
    labels = "equivalent extends contradicts supersedes depends_on unrelated unknown".split()
    data["answers"]["relation"]["probabilities"] = {
        x: 0.75 if x == "contradicts" else 0.25 if x == "equivalent" else 0 for x in labels
    }
    a["normal"]["payload"] = json.dumps(data)
    a["reverse"] = answer(b["reverse"], dict(relation="extends"))
    result = run(env, [a])
    q = result["questions"]["relation"]
    assert q["brier"] == 0.125 and q["ece"] == 0.25 and q["probability_rows"] == 1
    assert q["paired"] == 1 and q["agreement"] == 0
    assert q["risk"]["0.5"] == dict(coverage=1, risk=0)
    assert q["risk"]["0.9"] == dict(coverage=0, risk=None)
    assert result["normal"]["correct"] == 1 and result["reverse"]["correct"] == 0
    assert result["bindings"] == [b]


def test_protection(env):
    (mid,) = populate(env, "Keep records")
    with env[1]._conn() as c:
        c.execute("UPDATE memories SET memory_type='procedure_rule'")
    labels = dict(kind="rule", importance="low", novelty="low", duplicate="yes", needs_review="no")
    case = dict(memory=mid, prior=None, expected=dict(labels, policy="retain"))
    case["normal"] = answer(run(env, [case])["bindings"][0]["normal"], labels)
    result = run(env, [case])
    assert result["normal"]["correct"] == 1 and result["rules"]["correct"] == 1
    assert result["questions"]["kind"]["brier"] is None


def test_reject_and_count(env):
    a = decision(env)
    b = run(env, [a])["bindings"][0]
    with pytest.raises(ValueError):
        run(env, [a, a])
    with pytest.raises(ValueError):
        run(env, [dict(a, normal=answer(b["reverse"], a["expected"]))])
    with pytest.raises(ValueError):
        run(env, [dict(a, expected=dict(relation="approve"))])
    a["normal"] = answer(b["normal"], a["expected"], "other")
    a["reverse"] = dict(binding=b["reverse"], payload='{"answers":{},"answers":{}}')
    r = run(env, [a])
    assert r["normal"]["invalid"] == r["reverse"]["invalid"] == 1
    assert r["questions"]["relation"]["agreement"] is None
    with env[1]._conn() as c:
        c.execute("UPDATE memories SET fact_claim='edited'")
    with pytest.raises(ValueError):
        run(env, [a])


def test_changed_during_replay(env, monkeypatch):
    a = decision(env)
    b = run(env, [a])["bindings"][0]
    a["normal"] = answer(b["normal"], a["expected"])
    parse = audit.parse_jev_response

    def changed(*args, **kwargs):
        expire(env[1], a["prior"])
        return parse(*args, **kwargs)

    monkeypatch.setattr(audit, "parse_jev_response", changed)
    with pytest.raises(ValueError):
        run(env, [a])


def test_subthreshold_and_abstention(env):
    a = decision(env)
    b = run(env, [a])["bindings"][0]
    a["normal"] = answer(b["normal"], a["expected"])
    data = json.loads(a["normal"]["payload"])
    labels = "equivalent extends contradicts supersedes depends_on unrelated unknown".split()
    data["answers"]["relation"]["probabilities"] = {
        k: 0.9 if k == "contradicts" else 0.1 if k == "unknown" else 0 for k in labels
    }
    a["normal"]["payload"] = json.dumps(data).replace("0.9", "0.89999999999999999999999")
    assert run(env, [a])["questions"]["relation"]["risk"]["0.9"]["coverage"] == 0
    data["answers"]["relation"].update(choice="unknown", probabilities={k: int(k == "unknown") for k in labels})
    a["normal"]["payload"] = json.dumps(data)
    q = run(env, [a])["questions"]["relation"]
    assert q["risk"]["0.0"]["coverage"] == 0 and q["brier"] == 2


def test_duplicate_fields_and_data_limits(env):
    for payload in [b'{"cases":[],"cases":[]}', b"\xff", b"x" * 4194305]:
        with pytest.raises(ValueError, match="AUDIT_UNAVAILABLE"):
            audit.audit(env[0], "person", "", payload)


# UX-TIMELINE-25: local advisory timeline over the decision graph engine (solo).

AS_OF = datetime(2026, 12, 30, tzinfo=timezone.utc)
KNOWN_AT = datetime(2026, 12, 31, 1, 2, 3, 4, tzinfo=timezone.utc)
READY_PATH = (("b", 1), ("a", 2))


class StrSubclass(str):
    pass


class DtSubclass(datetime):
    pass


class ScopeSubclass(contracts.Scope):
    pass


class DbGuard:
    """Any attribute access on the supplied db inside timeline() fails the test."""

    def __getattr__(self, name):
        raise AssertionError(f"timeline touched db attribute {name}")


def scope():
    return contracts.Scope("tenant", "person", "binding", "project", "space")


def ready(epoch, path, as_of=AS_OF, known_at=KNOWN_AT):
    return dict(
        status="ready",
        coverage="snapshot_only",
        epoch=epoch,
        as_of=as_of.isoformat(),
        known_at=known_at.isoformat(),
        path=[dict(id=n, revision=r) for n, r in path],
        advisory=True,
    )


def incomplete(status):
    return dict(status=status, coverage="incomplete", path=[], advisory=True)


def fake_engine(monkeypatch, reply=None, error=None):
    calls = []

    def engine(db, *, scope, root, as_of, known_at, max_nodes):
        calls.append(dict(db=db, scope=scope, root=root, as_of=as_of, known_at=known_at, max_nodes=max_nodes))
        if error is not None:
            raise error
        return reply

    # The upstream attribute is absent until merge, so install it without raising.
    monkeypatch.setattr(graph, "decision_path", engine, raising=False)
    return calls


def test_timeline_ready_is_exact_json_advisory(monkeypatch):
    calls = fake_engine(monkeypatch, reply=(3, READY_PATH))
    db = sqlite3.connect(":memory:")
    try:
        result = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
    finally:
        db.close()
    assert result == ready(3, READY_PATH)
    assert type(result) is dict and type(result["path"]) is list and type(result["path"][0]) is dict
    assert list(result) == ["status", "coverage", "epoch", "as_of", "known_at", "path", "advisory"]
    assert result["advisory"] is True and result["coverage"] == "snapshot_only"
    assert json.loads(json.dumps(result)) == result
    assert calls == [dict(db=db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT, max_nodes=64)]
    # Limits pass through unchanged, and the db is handed over without inspection.
    guard = DbGuard()
    big = tuple((f"n{i:03}", i + 1) for i in range(255)) + (("a", 256),)
    calls = fake_engine(monkeypatch, reply=(7, big))
    result = audit.timeline(guard, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT, max_nodes=256)
    assert result["path"][-1] == dict(id="a", revision=256) and len(result["path"]) == 256
    assert calls[-1]["max_nodes"] == 256 and calls[-1]["db"] is guard
    # The same reply exceeds a smaller limit, so it is a malformed reply, not a budget code.
    assert audit.timeline(guard, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT, max_nodes=255) == incomplete(
        "unavailable"
    )


def test_timeline_maps_only_gap_and_budget(monkeypatch):
    db = DbGuard()
    for code, status in (("DECISION_GAP", "gap"), ("DECISION_BUDGET", "budget")):
        fake_engine(monkeypatch, error=ValueError(code))
        result = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
        assert result == incomplete(status) and list(result) == ["status", "coverage", "path", "advisory"]
    secrets = (
        ValueError("DECISION_CONFLICT"),
        ValueError("DECISION_UNAVAILABLE"),
        ValueError("DECISION_GAP: node secret-node"),
        ValueError("GAP"),
        ValueError("secret /tmp/sidecar.db is locked"),
        contracts.ContractError("INVALID_SHAPE", "user_id"),
        sqlite3.OperationalError("database disk image is malformed: secret.db"),
        TypeError("secret"),
        KeyError("secret"),
        StopIteration,
    )
    for error in secrets:
        fake_engine(monkeypatch, error=error)
        result = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
        assert result == incomplete("unavailable")
        assert "secret" not in json.dumps(result)


def test_timeline_absent_engine_is_unavailable(monkeypatch):
    db = DbGuard()
    monkeypatch.delattr(graph, "decision_path", raising=False)
    assert audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT) == incomplete("unavailable")
    for broken in (None, "decision_path", 3, ("a", 1)):
        monkeypatch.setattr(graph, "decision_path", broken, raising=False)
        assert audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT) == incomplete("unavailable")
    monkeypatch.setattr(graph, "decision_path", lambda db, **kw: (1, (("a", 1),)), raising=False)
    assert audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT) == ready(1, (("a", 1),))


def test_timeline_invalid_inputs_never_reach_engine(monkeypatch):
    calls = fake_engine(monkeypatch, reply=(1, (("a", 1),)))
    db = DbGuard()
    tampered = scope()
    object.__setattr__(tampered, "user_id", " person")
    bad_scopes = (
        None,
        "x",
        dict(tenant_id="t"),
        contracts.TimeBound("unknown"),
        ScopeSubclass("t", "u", "b", "p", "s"),
        tampered,
    )
    bad_roots = ("", "a/b", "中", "x" * 65, "A B", 1, None, ("a",), StrSubclass("a"))
    bad_times = (
        datetime(2026, 12, 30),
        # timezone(timedelta(0)) is the utc singleton itself, so it is a valid cutoff.
        datetime(2026, 12, 30, tzinfo=timezone(timedelta(0), "Z")),
        datetime(2026, 12, 30, tzinfo=timezone(timedelta(microseconds=1))),
        datetime(2026, 12, 30, tzinfo=timezone(timedelta(hours=8))),
        "2026-12-30T00:00:00+00:00",
        0,
        None,
        DtSubclass(2026, 12, 30, tzinfo=timezone.utc),
    )
    bad_limits = (True, False, 0, -1, 257, 64.0, "64", None, (64,))
    variants = [dict(scope=s) for s in bad_scopes] + [dict(root=r) for r in bad_roots]
    variants += [dict(as_of=t) for t in bad_times] + [dict(known_at=t) for t in bad_times]
    variants += [dict(max_nodes=m) for m in bad_limits]
    assert len(variants) >= 30
    for changed in variants:
        args = dict(scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT, max_nodes=64)
        args.update(changed)
        assert audit.timeline(db, **args) == incomplete("unavailable"), changed
    assert calls == []
    # Boundaries that are valid still reach the engine.
    assert audit.timeline(db, scope=scope(), root="x" * 64, as_of=AS_OF, known_at=KNOWN_AT, max_nodes=1) == incomplete(
        "unavailable"
    )
    assert len(calls) == 1 and calls[0]["max_nodes"] == 1 and calls[0]["root"] == "x" * 64


def test_timeline_malformed_engine_replies_are_unavailable(monkeypatch):
    db = DbGuard()
    one = (("a", 1),)
    replies = [None, "x", [1, one], (1, one, one), (1,)]
    replies += [(epoch, one) for epoch in (0, -1, True, 2**63, 1.0, "1", None)]
    replies += [
        reply
        for reply in (
            (1, []),
            (1, ()),
            (1, one * 65),
            (1, (["a", 1],)),
            (1, (("a", 1, 1),)),
            (1, (("a",),)),
            (1, ()),
            (1, (("a/b", 1),)),
            (1, (("中", 1),)),
            (1, (("", 1),)),
            (1, ((StrSubclass("a"), 1),)),
            (1, ((1, 1),)),
            (1, ((None, 1),)),
            (1, (("a", 0),)),
            (1, (("a", -1),)),
            (1, (("a", True),)),
            (1, (("a", 2**63),)),
            (1, (("a", 1.0),)),
            (1, (("a", "1"),)),
            (1, (("a", 1), ("a", 2))),
            (1, (("b", 1),)),
            (1, (("a", 1), ("b", 2))),
            (1, (("b", 1), ("c", 2))),
        )
    ]
    for reply in replies:
        fake_engine(monkeypatch, reply=reply)
        result = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
        assert result == incomplete("unavailable"), reply
    # Exact size and revision boundaries are accepted.
    fake_engine(monkeypatch, reply=(2**63 - 1, (("a", 2**63 - 1),)))
    assert audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT) == ready(
        2**63 - 1, (("a", 2**63 - 1),)
    )
    full = tuple((f"n{i:03}", i + 1) for i in range(255)) + (("a", 256),)
    fake_engine(monkeypatch, reply=(1, full))
    assert audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT, max_nodes=256)["path"][
        -1
    ] == dict(id="a", revision=256)
    too_small = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT, max_nodes=255)
    assert too_small == incomplete("unavailable")


def test_timeline_has_no_io_or_state(monkeypatch):
    reply = (3, READY_PATH)
    fake_engine(monkeypatch, reply=reply)
    db = DbGuard()
    with (
        patch("builtins.open", side_effect=AssertionError("file")),
        patch("os.open", side_effect=AssertionError("file")),
        patch("socket.socket", side_effect=AssertionError("network")),
        patch("time.time", side_effect=AssertionError("implicit time")),
    ):
        first = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
        second = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
        fake_engine(monkeypatch, error=ValueError("DECISION_GAP"))
        third = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
        fake_engine(monkeypatch, reply=reply)
        fourth = audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)
    assert first == second == fourth == ready(3, READY_PATH) and third == incomplete("gap")
    assert reply == (3, READY_PATH) and first["path"][0] is not reply[0]
    assert audit.timeline(db, scope=scope(), root="a", as_of=AS_OF, known_at=KNOWN_AT)["path"] == [
        dict(id="b", revision=1),
        dict(id="a", revision=2),
    ]


# JOIN-25: real timeline over the real engine and one dedicated SQLite sidecar file.


def test_join25_timeline(tmp_path):
    import sqlite3
    from datetime import datetime, timezone

    import pytest

    from strata_memory.algorithms import contracts, graph
    from strata_memory.application import decision_audit

    def at(day, hour=0):
        return datetime(2026, 12, day, hour, tzinfo=timezone.utc)

    def expected(epoch, path, as_of, known_at):
        return dict(
            status="ready",
            coverage="snapshot_only",
            epoch=epoch,
            as_of=as_of.isoformat(),
            known_at=known_at.isoformat(),
            path=[dict(id=node, revision=revision) for node, revision in path],
            advisory=True,
        )

    incomplete = dict(coverage="incomplete", path=[], advisory=True)
    scope = contracts.Scope("tenant", "person", "binding", "project", "space")
    filename = tmp_path / "decisions.sqlite"
    now = at(25)
    # After B, C, A and the late D2 became effective, but before D1 did.
    early = at(4, 12)
    current = (("D", 1), ("B", 1), ("C", 1), ("A", 1))

    def look(db, root, *, as_of, known_at, max_nodes=64):
        return decision_audit.timeline(
            db,
            scope=scope,
            root=root,
            as_of=as_of,
            known_at=known_at,
            max_nodes=max_nodes,
        )

    append = getattr(graph, "append_decisions", None)
    epoch = 0
    # First open: diamond A -> B, C -> D plus an unrelated node U. D1 is recorded
    # first but effective late (12-05), after its dependents B, C (12-03) and A (12-04).
    db = sqlite3.connect(filename)
    try:
        if callable(append):
            epoch = append(
                db,
                scope=scope,
                expected_epoch=0,
                recorded_at=at(10),
                changes=(
                    ("D", 0, at(5), ()),
                    ("U", 0, at(5), ()),
                ),
            )
            epoch = append(
                db,
                scope=scope,
                expected_epoch=epoch,
                recorded_at=at(11),
                changes=(
                    ("B", 0, at(3), ("D",)),
                    ("C", 0, at(3), ("D",)),
                ),
            )
            epoch = append(
                db, scope=scope, expected_epoch=epoch, recorded_at=at(12), changes=(("A", 0, at(4), ("B", "C")),)
            )
    finally:
        db.close()

    # Second open: D2 is recorded last, yet effective before the whole diamond.
    db = sqlite3.connect(filename)
    try:
        if callable(append):
            epoch = append(db, scope=scope, expected_epoch=epoch, recorded_at=at(20), changes=(("D", 1, at(1), ()),))
        result = look(db, "A", as_of=now, known_at=now)
        assert result["status"] == "ready"
        assert epoch == 4
        # The late older D2 cannot regress the current D1; U is not dragged in.
        assert result == expected(4, current, now, now)
        assert [item["id"] for item in result["path"]] == ["D", "B", "C", "A"]
        # An earlier valid cutoff selects D2, because D1 is not effective yet.
        assert look(db, "A", as_of=early, known_at=now) == expected(
            4,
            (("D", 2), ("B", 1), ("C", 1), ("A", 1)),
            early,
            now,
        )
        # Before D2 was recorded, that cutoff has no D at all: a gap, never a prefix.
        assert look(db, "A", as_of=early, known_at=at(15)) == dict(status="gap", **incomplete)
        # While the late arrival is still unknown, the current view stays on D1.
        assert look(db, "A", as_of=now, known_at=at(15)) == expected(4, current, now, at(15))
        # The closure needs four nodes: three is a budget, four is exactly enough.
        assert look(db, "A", as_of=now, known_at=now, max_nodes=3) == dict(status="budget", **incomplete)
        assert look(db, "A", as_of=now, known_at=now, max_nodes=4) == expected(4, current, now, now)
        assert look(db, "U", as_of=now, known_at=now) == expected(4, (("U", 1),), now, now)
    finally:
        db.close()

    # Third open: cyclic batches are refused whole, leaving the successful state intact.
    db = sqlite3.connect(filename)
    try:
        if callable(append):
            for changes in (
                # Two new edges between two new nodes are cyclic on their own.
                (("E", 0, at(4), ("F",)), ("F", 0, at(4), ("E",))),
                # One new edge from D back to A closes the historical diamond.
                (("D", 2, at(4), ("A",)),),
            ):
                with pytest.raises(ValueError) as caught:
                    append(db, scope=scope, expected_epoch=epoch, recorded_at=at(26), changes=changes)
                assert str(caught.value) == "DECISION_CONFLICT"
                assert db.in_transaction is False
            assert look(db, "A", as_of=now, known_at=now) == expected(4, current, now, now)
            assert look(db, "E", as_of=now, known_at=now) == dict(status="gap", **incomplete)
            # Epoch 4 is still the head, so a correct writer is accepted and advances to 5.
            assert (
                append(db, scope=scope, expected_epoch=epoch, recorded_at=at(27), changes=(("U", 1, at(4), ()),)) == 5
            )
        assert look(db, "A", as_of=now, known_at=now) == expected(5, current, now, now)
    finally:
        db.close()


# UX-ADVICE-50: local advisory proposal review over the assessment snapshot (solo).

REV = "a" * 64
OLD = "b" * 64
TICKET = "c" * 64
PROPOSAL_KEYS = ("version", "domain", "rule", "revision", "prior_revision", "protected", "ticket")


class EqKey(str):
    # Any comparison is a test failure: exact key types must be checked first.
    def __eq__(self, other):
        raise AssertionError("key compared")

    __hash__ = str.__hash__


class EqStr(str):
    # Claims equality with everything; exact value types must be checked first.
    def __eq__(self, other):
        return True

    __hash__ = str.__hash__


class DictSubclass(dict):
    pass


def proposal(domain="salience", rule="review", **changes):
    snapshot = dict(
        version="proposal/1",
        domain=domain,
        rule=rule,
        revision=REV,
        prior_revision=OLD if domain == "decision" else None,
        protected=False,
        ticket=TICKET,
    )
    snapshot.update(changes)
    return snapshot


def required(snapshot, next_action="review_sources"):
    return dict(
        state="review_required",
        authority="advisory",
        domain=snapshot["domain"],
        rule=snapshot["rule"],
        ticket=snapshot["ticket"],
        next_action=next_action,
    )


def fake_snapshot(monkeypatch, reply=None, error=None):
    from strata_memory.application import assessment

    calls = []

    def helper(config, **kwargs):
        calls.append(dict(config=config, **kwargs))
        if error is not None:
            raise error
        return reply

    # The upstream helper is absent until merge, so install it without raising.
    monkeypatch.setattr(assessment, "proposal_snapshot", helper, raising=False)
    return calls


def test_review_proposal_absent_or_failing_helper_is_unavailable(monkeypatch):
    from strata_memory.application import assessment

    args = dict(user_id="person", session_id="", memory_id="m")
    monkeypatch.delattr(assessment, "proposal_snapshot", raising=False)
    assert audit.review_proposal(object(), **args) == {"state": "unavailable"}
    for broken in (None, "proposal_snapshot", 3, ("a", 1)):
        monkeypatch.setattr(assessment, "proposal_snapshot", broken, raising=False)
        assert audit.review_proposal(object(), **args) == {"state": "unavailable"}
    secrets = (
        ValueError("PROPOSAL_UNAVAILABLE"),
        ValueError("secret /tmp/sidecar.db is locked"),
        TypeError("secret"),
        KeyError("secret"),
        StopIteration,
        AssertionError("secret"),
        OSError("secret"),
    )
    for error in secrets:
        fake_snapshot(monkeypatch, error=error)
        result = audit.review_proposal(object(), **args)
        assert result == {"state": "unavailable"} and list(result) == ["state"]
        assert "secret" not in json.dumps(result)
    # Odd replies that are not a proposal are unavailable, never an exception.
    for reply in (None, "x", [], proposal, (proposal(),)):
        fake_snapshot(monkeypatch, reply=reply)
        assert audit.review_proposal(object(), **args) == {"state": "unavailable"}
    # A helper returning nothing is unavailable too; nothing is cached across calls.
    fake_snapshot(monkeypatch, reply=None)
    assert audit.review_proposal(object(), **args) == {"state": "unavailable"}
    fake_snapshot(monkeypatch, reply=proposal())
    assert audit.review_proposal(object(), **args) == required(proposal())


def test_review_proposal_ready_is_exact_advisory(monkeypatch):
    config = object()
    cases = [
        (proposal("salience", "retain"), "review_sources"),
        (proposal("salience", "retain", protected=True), "review_sources"),
        (proposal("salience", "review"), "review_sources"),
        (proposal("salience", "skip"), "review_sources"),
        (proposal("decision", "contradicts"), "inspect_conflict"),
        (proposal("decision", "supersedes"), "verify_replacement"),
        (proposal("decision", "equivalent"), "review_sources"),
        (proposal("decision", "unknown"), "review_sources"),
    ]
    for snapshot, action in cases:
        prior = "prior" if snapshot["domain"] == "decision" else None
        before = dict(snapshot)
        calls = fake_snapshot(monkeypatch, reply=snapshot)
        result = audit.review_proposal(
            config, user_id="person", session_id="", memory_id="m", prior=prior, query="Use 15 seconds"
        )
        assert result == required(snapshot, action)
        assert list(result) == ["state", "authority", "domain", "rule", "ticket", "next_action"]
        assert type(result) is dict and json.loads(json.dumps(result)) == result
        assert calls == [
            dict(config=config, user_id="person", session_id="", memory_id="m", prior=prior, query="Use 15 seconds")
        ]
        assert snapshot == before
        dumped = json.dumps(result)
        for raw in ("person", "memory", "prior", "Use 15 seconds", REV, OLD, "assessment", "palace"):
            assert raw not in dumped
    # Key order in the snapshot is irrelevant; only the exact key set and values matter.
    shuffled = dict(reversed(list(proposal("decision", "supersedes").items())))
    fake_snapshot(monkeypatch, reply=shuffled)
    assert audit.review_proposal(config, user_id="person", session_id="s1", memory_id="m", prior="p") == required(
        shuffled, "verify_replacement"
    )
    # The same call with no I/O, no clock and no provider behaves identically.
    fake_snapshot(monkeypatch, reply=proposal())
    with (
        patch("builtins.open", side_effect=AssertionError("file")),
        patch("os.open", side_effect=AssertionError("file")),
        patch("socket.socket", side_effect=AssertionError("network")),
        patch("time.time", side_effect=AssertionError("implicit time")),
    ):
        first = audit.review_proposal(config, user_id="person", session_id="", memory_id="m", query=None)
        second = audit.review_proposal(config, user_id="person", session_id="", memory_id="m", query=None)
    assert first == second == required(proposal())


def test_review_proposal_dismissed_matches_current_ticket_only(monkeypatch):
    snapshot = proposal()
    args = dict(user_id="person", session_id="", memory_id="m")
    fake_snapshot(monkeypatch, reply=snapshot)
    assert audit.review_proposal(None, dismissed=TICKET, **args) == {"state": "dismissed"}
    assert list(audit.review_proposal(None, dismissed=TICKET, **args)) == ["state"]
    # A distinct digest is a new version eligible for review; nothing is remembered.
    for old in (None, REV, OLD, "0" * 64):
        assert audit.review_proposal(None, dismissed=old, **args) == required(snapshot)
    assert audit.review_proposal(None, **args) == required(snapshot)
    # A dismissed decision proposal is still only a dismissal, with no domain or ticket.
    fake_snapshot(monkeypatch, reply=proposal("decision", "contradicts"))
    assert audit.review_proposal(None, dismissed=TICKET, prior="p", **args) == {"state": "dismissed"}
    # Caller history must be exact 64 lower hex; anything else never reaches the helper.
    calls = fake_snapshot(monkeypatch, reply=snapshot)
    for bad in ("", "C" * 64, "c" * 63, "c" * 65, "g" * 64, "c" * 64 + " ", 5, True, ("c" * 64,), StrSubclass(TICKET)):
        assert audit.review_proposal(None, dismissed=bad, **args) == {"state": "unavailable"}, bad
    assert calls == []


def test_review_proposal_malformed_snapshots_are_unavailable(monkeypatch):
    good = proposal()
    dec = proposal("decision", "contradicts")
    bad_hex = ("A" * 64, "a" * 63, "a" * 65, "g" * 64, "", None, 1, REV + " ", StrSubclass(REV), EqStr(REV))
    replies = [None, "x", 3, [good], (good,), DictSubclass(good), {}]
    replies.append({k: good[k] for k in PROPOSAL_KEYS[:-1]})
    replies.append({**good, "extra": 1})
    replies.append({**{k: good[k] for k in PROPOSAL_KEYS[1:]}, EqKey("version"): "proposal/1"})
    replies.append({**{k: good[k] for k in PROPOSAL_KEYS[1:]}, 7: "proposal/1"})
    replies.append({**{k: good[k] for k in PROPOSAL_KEYS[1:]}, StrSubclass("version"): "proposal/1"})
    replies += [
        {**good, "version": v}
        for v in (
            "proposal/2",
            "assessment/1",
            "proposal/1 ",
            "",
            None,
            1,
            StrSubclass("proposal/1"),
            EqStr("proposal/1"),
        )
    ]
    replies += [{**good, "domain": v} for v in ("policy", "", None, 1, StrSubclass("salience"), EqStr("salience"))]
    replies += [
        {**good, "rule": v}
        for v in (
            "approve",
            "",
            None,
            1,
            StrSubclass("review"),
            EqStr("retain"),
            "contradicts",
            "supersedes",
            "equivalent",
            "unknown",
        )
    ]
    replies += [
        {**dec, "rule": v} for v in ("retain", "review", "skip", StrSubclass("contradicts"), EqStr("contradicts"))
    ]
    replies += [{**good, "revision": v} for v in bad_hex]
    replies += [{**good, "ticket": v} for v in bad_hex]
    replies += [{**good, "prior_revision": v} for v in (OLD, "", 1, StrSubclass(OLD))]
    replies += [{**dec, "prior_revision": v} for v in (None, "A" * 64, "b" * 63, 1, StrSubclass(OLD), EqStr(OLD))]
    replies.append({**dec, "revision": OLD})
    replies += [{**good, "protected": v} for v in (1, 0, None, "False", "true", EqStr("x"))]
    replies.append({**dec, "protected": True})
    replies += [{**good, "rule": r, "protected": True} for r in ("review", "skip")]
    # Every reply above is malformed under either prior; a valid reply with the wrong prior is too.
    cases = [(reply, None) for reply in replies] + [(reply, "p") for reply in replies]
    cases += [
        (good, "p"),
        (proposal("salience", "retain", protected=True), "p"),
        (dec, None),
        (proposal("decision", "unknown"), None),
    ]
    assert len(cases) >= 120
    for reply, prior in cases:
        fake_snapshot(monkeypatch, reply=reply)
        result = audit.review_proposal(
            None, user_id="person", session_id="", memory_id="m", prior=prior, dismissed=TICKET
        )
        assert result == {"state": "unavailable"}, (reply, prior)
    # Every exact boundary shape is reviewed; unrelated key order does not matter.
    for reply, prior in ((good, None), (dec, "p"), (dict(reversed(list(good.items()))), None)):
        fake_snapshot(monkeypatch, reply=reply)
        expected = required(reply, "inspect_conflict" if reply is dec else "review_sources")
        assert audit.review_proposal(None, user_id="person", session_id="", memory_id="m", prior=prior) == expected


def test_review_proposal_invalid_callers_never_reach_helper(monkeypatch):
    calls = fake_snapshot(monkeypatch, reply=proposal())
    base = dict(user_id="person", session_id="", memory_id="m", prior=None, query=None)
    variants = [dict(user_id=u) for u in ("", " ", 1, None, b"person", StrSubclass("person"))]
    variants += [dict(session_id=s) for s in (None, 1, b"", StrSubclass(""))]
    variants += [dict(memory_id=m) for m in ("", " ", 1, None, StrSubclass("m"))]
    variants += [dict(prior=p) for p in ("", " ", 1, StrSubclass("p"))]
    variants += [dict(query=q) for q in (1, b"x", (), StrSubclass("q"))]
    for changed in variants:
        args = dict(base)
        args.update(changed)
        assert audit.review_proposal(None, **args) == {"state": "unavailable"}, changed
    assert calls == []
    # Valid boundaries still reach the helper unchanged: the empty session, a prior, a query.
    assert audit.review_proposal(None, **base) == required(proposal())
    assert audit.review_proposal(None, **dict(base, session_id="s", query="Use 15 seconds")) == required(proposal())
    fake_snapshot(monkeypatch, reply=proposal("decision", "supersedes"))
    assert audit.review_proposal(None, **dict(base, prior="p")) == required(
        proposal("decision", "supersedes"), "verify_replacement"
    )
    assert calls == [dict(config=None, **base), dict(config=None, **dict(base, session_id="s", query="Use 15 seconds"))]


# JOIN-50: the real assessment.proposal_snapshot behind decision_audit.review_proposal.


def test_join50_review(env):
    import json

    from strata_memory.application import assessment, decision_audit

    config = env[0]
    # Real prior and current decision records in the personal empty-session scope.
    case = decision(env)
    prior, mid = case["prior"], case["memory"]
    args = dict(user_id="person", session_id="", memory_id=mid, prior=prior)

    def tables():
        with env[1]._conn() as conn:
            names = [name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            return {name: [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}"')] for name in names}

    # The helper exists after merge, so the late lookup finds the real snapshot and reviews.
    before = tables()
    card = decision_audit.review_proposal(config, **args)
    assert card["state"] == "review_required"
    snapshot = assessment.proposal_snapshot(config, **args)
    assert snapshot["version"] == "proposal/1" and snapshot["domain"] == "decision"
    assert snapshot["rule"] == "contradicts" and snapshot["protected"] is False
    assert card == dict(
        state="review_required",
        authority="advisory",
        domain="decision",
        rule="contradicts",
        ticket=snapshot["ticket"],
        next_action="inspect_conflict",
    )
    assert list(card) == ["state", "authority", "domain", "rule", "ticket", "next_action"]
    # No identifier, text, path or snapshot field travels with the card.
    dumped = json.dumps(card)
    for raw in (mid, prior, "Use 15", "Use 30", config.palace_path, snapshot["revision"], snapshot["prior_revision"]):
        assert raw not in dumped
    # The same ticket is suppressed; a distinct digest or none is a new version eligible for review.
    assert decision_audit.review_proposal(config, dismissed=snapshot["ticket"], **args) == {"state": "dismissed"}
    assert decision_audit.review_proposal(config, dismissed="0" * 64, **args) == card
    assert decision_audit.review_proposal(config, **args) == card
    # Reviewing, dismissing and repeating never write anything.
    assert tables() == before

    # Editing the current record invalidates the earlier ticket; the old one no longer suppresses it.
    # (The store's own FTS mirror follows these edits; later reviews must not touch the rows.)
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET fact_claim='Use 45 seconds' WHERE id=?", (mid,))
    mark = tables()["memories"]
    edited = decision_audit.review_proposal(config, **args)
    assert edited["state"] == "review_required" and edited["ticket"] != card["ticket"]
    assert edited["next_action"] == "inspect_conflict"
    assert decision_audit.review_proposal(config, dismissed=card["ticket"], **args) == edited
    assert decision_audit.review_proposal(config, dismissed=edited["ticket"], **args) == {"state": "dismissed"}
    fresh = assessment.proposal_snapshot(config, **args)
    assert fresh["revision"] != snapshot["revision"] and fresh["ticket"] == edited["ticket"]
    assert tables()["memories"] == mark
    # Editing only the prior changes the ticket while the current revision stays the same.
    with env[1]._conn() as conn:
        conn.execute("UPDATE memories SET fact_claim='Use 60 seconds' WHERE id=?", (prior,))
    mark = tables()["memories"]
    replaced = decision_audit.review_proposal(config, **args)
    assert replaced["state"] == "review_required" and replaced["ticket"] != edited["ticket"]
    assert decision_audit.review_proposal(config, dismissed=edited["ticket"], **args) == replaced
    assert assessment.proposal_snapshot(config, **args)["revision"] == fresh["revision"]
    assert tables()["memories"] == mark

    # An expired prior or a deleted current leaves nothing to review, whatever history is supplied.
    expire(env[1], prior)
    assert decision_audit.review_proposal(config, dismissed=replaced["ticket"], **args) == {"state": "unavailable"}
    with env[1]._conn() as conn:
        conn.execute("DELETE FROM memories WHERE id=?", (mid,))
    mark = tables()["memories"]
    assert decision_audit.review_proposal(config, dismissed=card["ticket"], **args) == {"state": "unavailable"}
    assert decision_audit.review_proposal(config, **args) == {"state": "unavailable"}
    assert tables()["memories"] == mark
    # Nothing was archived, tombstoned or fed back by any review; the expired prior is still active.
    assert env[1].get_by_id(prior)["status"] == "active"
    assert set(tables()) == set(before)


# UX-HISTORY-25: local advisory node history over the graph and window engines (solo).

HISTORY_MODULE = "strata_memory.algorithms.decision_windows"


def at(day, hour=0):
    return datetime(2026, 12, day, hour, tzinfo=timezone.utc)


# One node, four revisions in append order: a tie on 12-05 and a late older 12-01.
HISTORY_ROWS = ((1, at(3), at(10)), (2, at(5), at(11)), (3, at(1), at(20)), (4, at(5), at(21)))
# Windows for as_of 12-04: [12-01, 12-03) past, [12-03, 12-05) active, tie shadowed, [12-05, None) future.
HISTORY_VIEW = ((1, "active", at(5)), (2, "shadowed", None), (3, "past", at(3)), (4, "future", None))


def history_ready(rows, view, as_of, known_at, root="a"):
    revisions = [
        dict(
            revision=revision,
            previous_revision=revision - 1 or None,
            effective_from=effective_from.isoformat(),
            recorded_at=recorded_at.isoformat(),
            status=status,
            valid_to=None if valid_to is None else valid_to.isoformat(),
        )
        for (revision, effective_from, recorded_at), (_, status, valid_to) in zip(rows, view)
    ]
    return dict(
        status="ready",
        coverage="node_history_only",
        advisory=True,
        root=root,
        as_of=as_of.isoformat(),
        known_at=known_at.isoformat(),
        revisions=revisions,
    )


def history_incomplete(status):
    return dict(status=status, coverage="incomplete", advisory=True, revisions=[])


def chain(count):
    """Consecutive revisions with distinct effective starts; the last one is open."""
    rows = tuple((i, at(1) + timedelta(hours=i), at(10) + timedelta(minutes=i)) for i in range(1, count + 1))
    view = tuple((i, "past", at(1) + timedelta(hours=i + 1)) for i in range(1, count))
    return rows, view + ((count, "active", None),)


def fake_history(monkeypatch, rows=HISTORY_ROWS, view=HISTORY_VIEW, engine_error=None, window_error=None):
    import sys
    import types

    calls = dict(engine=[], windows=[])

    def engine(db, *, scope, root, known_at, max_versions):
        calls["engine"].append(dict(db=db, scope=scope, root=root, known_at=known_at, max_versions=max_versions))
        if engine_error is not None:
            raise engine_error
        return rows

    def windows(rows, *, as_of, known_at):
        calls["windows"].append(dict(rows=rows, as_of=as_of, known_at=known_at))
        if window_error is not None:
            raise window_error
        return view

    # The upstream engine and module are absent until merge, so install them without raising.
    monkeypatch.setattr(graph, "decision_revisions", engine, raising=False)
    module = types.ModuleType(HISTORY_MODULE)
    module.revision_windows = windows
    monkeypatch.setitem(sys.modules, HISTORY_MODULE, module)
    return calls


def look(db, **changes):
    args = dict(scope=scope(), root="a", as_of=at(4), known_at=at(25))
    args.update(changes)
    return audit.history(db, **args)


def test_history_ready_is_exact_json_advisory(monkeypatch):
    calls = fake_history(monkeypatch)
    db = sqlite3.connect(":memory:")
    try:
        result = look(db)
    finally:
        db.close()
    assert result == history_ready(HISTORY_ROWS, HISTORY_VIEW, at(4), at(25))
    assert list(result) == ["status", "coverage", "advisory", "root", "as_of", "known_at", "revisions"]
    assert list(result["revisions"][0]) == [
        "revision",
        "previous_revision",
        "effective_from",
        "recorded_at",
        "status",
        "valid_to",
    ]
    assert type(result) is dict and type(result["revisions"]) is list
    assert all(type(item) is dict for item in result["revisions"])
    assert result["advisory"] is True and result["coverage"] == "node_history_only"
    assert json.loads(json.dumps(result)) == result
    assert [item["previous_revision"] for item in result["revisions"]] == [None, 1, 2, 3]
    assert result["revisions"][1] == dict(
        revision=2,
        previous_revision=1,
        effective_from=at(5).isoformat(),
        recorded_at=at(11).isoformat(),
        status="shadowed",
        valid_to=None,
    )
    # Both engines see the same cutoffs; only the graph engine receives the db, scope, root and limit.
    assert calls["engine"] == [dict(db=db, scope=scope(), root="a", known_at=at(25), max_versions=64)]
    assert calls["windows"] == [dict(rows=HISTORY_ROWS, as_of=at(4), known_at=at(25))]
    # The db is handed over without inspection, the limit passes through, and 256 is exactly enough.
    guard = DbGuard()
    big_rows, big_view = chain(256)
    calls = fake_history(monkeypatch, rows=big_rows, view=big_view)
    result = look(guard, as_of=at(30), max_versions=256)
    assert result == history_ready(big_rows, big_view, at(30), at(25))
    assert len(result["revisions"]) == 256 and result["revisions"][-1]["revision"] == 256
    assert result["revisions"][-1]["previous_revision"] == 255 and result["revisions"][-1]["status"] == "active"
    assert result["revisions"][0]["valid_to"] == (at(1) + timedelta(hours=2)).isoformat()
    assert calls["engine"][-1]["db"] is guard and calls["engine"][-1]["max_versions"] == 256
    assert calls["windows"][-1] == dict(rows=big_rows, as_of=at(30), known_at=at(25))
    # The same reply exceeds a smaller limit, so it is a malformed reply, not a budget code.
    assert look(guard, as_of=at(30), max_versions=255) == history_incomplete("unavailable")
    # A single revision with no end is the smallest valid history.
    calls = fake_history(monkeypatch, rows=chain(1)[0], view=chain(1)[1])
    assert look(guard, as_of=at(30), root="x" * 64) == history_ready(chain(1)[0], chain(1)[1], at(30), at(25), "x" * 64)
    assert calls["engine"][-1]["root"] == "x" * 64 and calls["engine"][-1]["max_versions"] == 64


def test_history_boundaries_ties_and_late_arrivals(monkeypatch):
    db = DbGuard()
    fake_history(monkeypatch)
    # as_of exactly on a start opens that window; exactly on an end makes it past.
    before = at(1) - timedelta(hours=12)
    edges = (
        (before, ((1, "future", at(5)), (2, "shadowed", None), (3, "future", at(3)), (4, "future", None))),
        (at(3), ((1, "active", at(5)), (2, "shadowed", None), (3, "past", at(3)), (4, "future", None))),
        (at(4), HISTORY_VIEW),
        (at(5), ((1, "past", at(5)), (2, "shadowed", None), (3, "past", at(3)), (4, "active", None))),
        (at(30), ((1, "past", at(5)), (2, "shadowed", None), (3, "past", at(3)), (4, "active", None))),
    )
    for as_of, view in edges:
        fake_history(monkeypatch, view=view)
        assert look(db, as_of=as_of) == history_ready(HISTORY_ROWS, view, as_of, at(25)), as_of
    # An earlier cutoff selects the earlier winner; the late older revision is not known yet.
    early = HISTORY_ROWS[:2]
    fake_history(monkeypatch, rows=early, view=((1, "active", at(5)), (2, "future", None)))
    assert look(db, known_at=at(15)) == history_ready(early, ((1, "active", at(5)), (2, "future", None)), at(4), at(15))
    # Without the tie, revision 2 is the open window and nothing is shadowed.
    fake_history(monkeypatch, rows=early, view=((1, "past", at(5)), (2, "active", None)))
    assert look(db, as_of=at(7), known_at=at(15)) == history_ready(
        early, ((1, "past", at(5)), (2, "active", None)), at(7), at(15)
    )
    # recorded_at exactly at the cutoff is known, so the last revision joins the history.
    fake_history(monkeypatch)
    assert look(db, known_at=at(21)) == history_ready(HISTORY_ROWS, HISTORY_VIEW, at(4), at(21))


def test_history_maps_only_gap_and_budget(monkeypatch):
    db = DbGuard()
    for code, status in (("DECISION_GAP", "gap"), ("DECISION_BUDGET", "budget")):
        fake_history(monkeypatch, engine_error=ValueError(code))
        result = look(db)
        assert result == history_incomplete(status) and list(result) == ["status", "coverage", "advisory", "revisions"]
    secrets = (
        ValueError("DECISION_CONFLICT"),
        ValueError("DECISION_UNAVAILABLE"),
        ValueError("DECISION_GAP: node secret-node"),
        ValueError("GAP"),
        ValueError("secret /tmp/sidecar.db is locked"),
        contracts.ContractError("INVALID_SHAPE", "user_id"),
        sqlite3.OperationalError("database disk image is malformed: secret.db"),
        TypeError("secret"),
        KeyError("secret"),
        StopIteration,
    )
    for error in secrets:
        calls = fake_history(monkeypatch, engine_error=error)
        result = look(db)
        assert result == history_incomplete("unavailable")
        assert "secret" not in json.dumps(result) and calls["windows"] == []

    # Only an exact ValueError with one exact str argument carries a code; subclasses,
    # shaped __str__, extra or non-str arguments, and non-ValueError objects never do.
    class GapSubclass(ValueError):
        pass

    class ShapedError(ValueError):
        def __str__(self):
            return "DECISION_GAP"

    class CodeLike(Exception):
        def __str__(self):
            return "DECISION_GAP"

    for error in (
        GapSubclass("DECISION_GAP"),
        ShapedError("secret"),
        CodeLike("DECISION_GAP"),
        ValueError("DECISION_GAP", "x"),
        ValueError(),
        ValueError("DECISION_GAP", "DECISION_BUDGET"),
        ValueError(("DECISION_GAP",)),
        ValueError(None),
        ValueError(1),
    ):
        calls = fake_history(monkeypatch, engine_error=error)
        result = look(db)
        assert result == history_incomplete("unavailable"), error
        assert "secret" not in json.dumps(result) and calls["windows"] == []
    # An exact ValueError with an exact str argument still projects its code.
    for code, status in (("DECISION_GAP", "gap"), ("DECISION_BUDGET", "budget")):
        fake_history(monkeypatch, engine_error=ValueError(code))
        assert look(db) == history_incomplete(status)
    # The window engine's codes are never projected: only the graph engine's two fixed codes count.
    for error in secrets[:6] + (ValueError("DECISION_BUDGET"), StopIteration):
        calls = fake_history(monkeypatch, window_error=error)
        result = look(db)
        assert result == history_incomplete("unavailable")
        assert "secret" not in json.dumps(result) and len(calls["engine"]) == 1 and len(calls["windows"]) == 1


def test_history_absent_engines_are_unavailable(monkeypatch):
    import sys

    db = DbGuard()
    calls = fake_history(monkeypatch)
    # The window module may be missing, halted, or lack a callable engine.
    # A missing import is simulated explicitly: deleting the sys.modules entry
    # would let the real installed module be imported from disk instead.
    real_import = audit.importlib.import_module

    def no_module(name, package=None):
        if name == HISTORY_MODULE:
            raise ModuleNotFoundError("No module named " + HISTORY_MODULE)
        return real_import(name, package)

    monkeypatch.setattr(audit.importlib, "import_module", no_module)
    assert look(db) == history_incomplete("unavailable")
    monkeypatch.setattr(audit.importlib, "import_module", real_import)
    monkeypatch.setitem(sys.modules, HISTORY_MODULE, None)
    assert look(db) == history_incomplete("unavailable")
    fake_history(monkeypatch)
    module = sys.modules[HISTORY_MODULE]
    for broken in (None, "revision_windows", 3, ("a", 1)):
        monkeypatch.setattr(module, "revision_windows", broken)
        assert look(db) == history_incomplete("unavailable"), broken
    assert calls["engine"] == [] and calls["windows"] == []
    # The graph engine absent: nothing is called either.
    monkeypatch.delattr(graph, "decision_revisions", raising=False)
    assert look(db) == history_incomplete("unavailable")
    for broken in (None, "decision_revisions", 3, ("a", 1)):
        monkeypatch.setattr(graph, "decision_revisions", broken, raising=False)
        assert look(db) == history_incomplete("unavailable"), broken
    assert calls["engine"] == [] and calls["windows"] == []
    # Restored engines project again; nothing is cached across calls.
    calls = fake_history(monkeypatch)
    assert look(db) == history_ready(HISTORY_ROWS, HISTORY_VIEW, at(4), at(25))
    assert len(calls["engine"]) == 1 and len(calls["windows"]) == 1


def test_history_invalid_inputs_never_reach_engines(monkeypatch):
    calls = fake_history(monkeypatch)
    db = DbGuard()
    tampered = scope()
    object.__setattr__(tampered, "user_id", " person")
    bad_scopes = (
        None,
        "x",
        dict(tenant_id="t"),
        contracts.TimeBound("unknown"),
        ScopeSubclass("t", "u", "b", "p", "s"),
        tampered,
    )
    bad_roots = ("", "a/b", "中", "x" * 65, "A B", 1, None, ("a",), StrSubclass("a"))
    bad_times = (
        datetime(2026, 12, 30),
        datetime(2026, 12, 30, tzinfo=timezone(timedelta(microseconds=1))),
        datetime(2026, 12, 30, tzinfo=timezone(timedelta(hours=8))),
        "2026-12-30T00:00:00+00:00",
        0,
        None,
        DtSubclass(2026, 12, 30, tzinfo=timezone.utc),
    )
    bad_limits = (True, False, 0, -1, 257, 64.0, "64", None, (64,))
    variants = [dict(scope=s) for s in bad_scopes] + [dict(root=r) for r in bad_roots]
    variants += [dict(as_of=t) for t in bad_times] + [dict(known_at=t) for t in bad_times]
    variants += [dict(max_versions=m) for m in bad_limits]
    assert len(variants) >= 30
    for changed in variants:
        args = dict(scope=scope(), root="a", as_of=at(4), known_at=at(25), max_versions=64)
        args.update(changed)
        assert audit.history(db, **args) == history_incomplete("unavailable"), changed
    assert calls == dict(engine=[], windows=[])
    # Boundaries that are valid still reach the engine unchanged.
    assert look(db, max_versions=1) == history_incomplete("unavailable")
    assert calls["engine"] == [dict(db=db, scope=scope(), root="a", known_at=at(25), max_versions=1)]
    assert calls["windows"] == []  # four rows against a limit of one is a malformed reply


def test_history_malformed_rows_are_unavailable(monkeypatch):
    db = DbGuard()
    one = ((1, at(3), at(10)),)
    two = one + ((2, at(5), at(11)),)
    naive = datetime(2026, 12, 3)
    offset = datetime(2026, 12, 3, tzinfo=timezone(timedelta(hours=8)))
    replies = [None, "x", 3, [one], [(1, at(3), at(10))], (), ((),), ((1,),), (None,), ("x",)]
    replies += [(1, at(3), at(10))]  # a bare row where a tuple of rows is required
    replies += [((1, at(3)),), ((1, at(3), at(10), 1),), ([1, at(3), at(10)],), ((1, at(3), at(10)), (2, at(5)))]
    replies += [((r, at(3), at(10)),) for r in (0, -1, 2, True, False, 1.0, "1", None)]
    replies += [two + ((4, at(1), at(12)),), ((2, at(5), at(10)), (1, at(3), at(11)))]
    replies += [
        ((1, e, at(10)),)
        for e in (naive, offset, "2026-12-03T00:00:00+00:00", 0, None, DtSubclass(2026, 12, 3, tzinfo=timezone.utc))
    ]
    replies += [((1, at(3), r),) for r in (naive, offset, "x", 5, None, DtSubclass(2026, 12, 10, tzinfo=timezone.utc))]
    # Recorded after the cutoff, or not strictly increasing in append order.
    replies += [((1, at(3), at(26)),), two[:-1] + ((2, at(5), at(10)),), two[:-1] + ((2, at(5), at(9)),)]
    # Over the absolute cap and over the requested limit: malformed, never a budget code.
    too_many = tuple((i, at(1) + timedelta(hours=i), at(10) + timedelta(minutes=i)) for i in range(1, 258))
    replies += [too_many, too_many[:65]]
    assert len(replies) >= 40
    for rows in replies:
        calls = fake_history(monkeypatch, rows=rows, view=())
        assert look(db) == history_incomplete("unavailable"), rows
        assert len(calls["engine"]) == 1 and calls["windows"] == []
    # Sixty-four rows satisfy the default limit and reach the window engine.
    fake_history(monkeypatch, rows=too_many[:64], view=chain(64)[1])
    assert look(db, as_of=at(30)) == history_ready(too_many[:64], chain(64)[1], at(30), at(25))


def test_history_malformed_windows_are_unavailable(monkeypatch):
    db = DbGuard()
    v1, v2, v3, v4 = HISTORY_VIEW
    naive = datetime(2026, 12, 5)
    offset = datetime(2026, 12, 5, tzinfo=timezone(timedelta(hours=8)))
    replies = [None, "x", 3, [HISTORY_VIEW], (), HISTORY_VIEW[:3], HISTORY_VIEW + ((5, "future", None),)]
    replies += [
        (list(v1), v2, v3, v4),
        ((1, "active"), v2, v3, v4),
        ((1, "active", at(5), 1), v2, v3, v4),
        (None, v2, v3, v4),
        ("x", v2, v3, v4),
    ]
    replies += [((r, "active", at(5)), v2, v3, v4) for r in (0, 2, True, 1.0, "1", None)]
    replies += [((1, s, at(5)), v2, v3, v4) for s in ("ACTIVE", "current", "", None, 1, StrSubclass("active"), ("a",))]
    replies += [
        ((1, "active", e), v2, v3, v4) for e in (naive, offset, "x", 5, 0, DtSubclass(2026, 12, 5, tzinfo=timezone.utc))
    ]
    replies += [(v1, (2, "shadowed", at(5)), v3, v4), (v1, (2, "shadowed", 0), v3, v4)]
    # Winner mismatch: the latest revision of a tie must win exactly once.
    replies += [
        (v1, (2, "active", None), v3, (4, "shadowed", None)),
        (v1, v2, v3, (4, "shadowed", None)),
        (v1, v2, v3, (4, "future", at(9))),
        ((1, "shadowed", None), v2, v3, v4),
        ((1, "active", at(5)), (2, "past", at(5)), v3, v4),
    ]
    # Half-open ends: each winner ends at the next distinct start, the last one is open.
    replies += [
        ((1, "active", at(1)), v2, v3, v4),
        ((1, "active", None), v2, v3, v4),
        (v1, v2, (3, "past", None), v4),
        (v1, v2, (3, "past", at(5)), v4),
        (v1, v2, v3, (4, "future", at(9))),
        ((1, "active", at(3)), v2, v3, v4),
    ]
    # Statuses against as_of 12-04: start 12-03 is active until 12-05, 12-01 is past, 12-05 is future.
    replies += [
        ((1, "future", at(5)), v2, v3, v4),
        ((1, "past", at(5)), v2, v3, v4),
        (v1, v2, (3, "active", at(3)), v4),
        (v1, v2, (3, "future", at(3)), v4),
        (v1, v2, v3, (4, "active", None)),
        (v1, v2, v3, (4, "past", None)),
        ((1, "active", at(5)), v2, (3, "active", at(3)), v4),
    ]
    assert len(replies) >= 45
    for view in replies:
        calls = fake_history(monkeypatch, view=view)
        assert look(db) == history_incomplete("unavailable"), view
        assert len(calls["engine"]) == 1 and len(calls["windows"]) == 1
    # A single revision is either open (active or future); past needs a finite end.
    for rows, view, as_of in (
        (((1, at(3), at(10)),), ((1, "past", None),), at(4)),
        (((1, at(3), at(10)),), ((1, "past", at(5)),), at(4)),
        (((1, at(3), at(10)),), ((1, "active", None),), at(2)),
        (((1, at(3), at(10)),), ((1, "future", None),), at(4)),
        (((1, at(3), at(10)),), ((1, "shadowed", None),), at(4)),
    ):
        fake_history(monkeypatch, rows=rows, view=view)
        assert look(db, as_of=as_of) == history_incomplete("unavailable"), (rows, view, as_of)
    for rows, view, as_of in (
        (((1, at(3), at(10)),), ((1, "active", None),), at(3)),
        (((1, at(3), at(10)),), ((1, "active", None),), at(4)),
        (((1, at(3), at(10)),), ((1, "future", None),), at(2)),
    ):
        fake_history(monkeypatch, rows=rows, view=view)
        assert look(db, as_of=as_of) == history_ready(rows, view, as_of, at(25))


def test_history_has_no_io_or_state(monkeypatch):
    calls = fake_history(monkeypatch)
    db = DbGuard()
    with (
        patch("builtins.open", side_effect=AssertionError("file")),
        patch("os.open", side_effect=AssertionError("file")),
        patch("socket.socket", side_effect=AssertionError("network")),
        patch("time.time", side_effect=AssertionError("implicit time")),
    ):
        first = look(db)
        second = look(db)
        fake_history(monkeypatch, engine_error=ValueError("DECISION_GAP"))
        third = look(db)
        fake_history(monkeypatch)
        fourth = look(db)
    expected = history_ready(HISTORY_ROWS, HISTORY_VIEW, at(4), at(25))
    assert first == second == fourth == expected and third == history_incomplete("gap")
    assert HISTORY_ROWS[2][2] == at(20) and HISTORY_VIEW == (
        (1, "active", at(5)),
        (2, "shadowed", None),
        (3, "past", at(3)),
        (4, "future", None),
    )
    assert calls["windows"][0]["rows"] is HISTORY_ROWS and calls["windows"][1]["rows"] is HISTORY_ROWS
    fresh = look(db)
    assert fresh == expected and fresh["revisions"][0] is not first["revisions"][0]


# JOIN-25H: real history over the real graph and window engines and one dedicated SQLite sidecar file.


def test_join25_history(tmp_path):
    import importlib

    engine = getattr(graph, "decision_revisions", None)
    try:
        projector = getattr(importlib.import_module(HISTORY_MODULE), "revision_windows", None)
    except ImportError:
        projector = None
    if not callable(engine) or not callable(projector):
        pytest.skip("solo branch: the graph and window engines arrive at merge")

    sidecar = contracts.Scope("tenant", "person", "binding", "project", "space")
    filename = tmp_path / "decisions.sqlite"
    now = at(30)

    def look_at(db, root, *, as_of, known_at, max_versions=64):
        return audit.history(db, scope=sidecar, root=root, as_of=as_of, known_at=known_at, max_versions=max_versions)

    append = getattr(graph, "append_decisions", None)
    assert callable(append)
    epoch = 0
    # First open: A1 and A2 in separate batches, plus an unrelated U.
    db = sqlite3.connect(filename)
    try:
        epoch = append(
            db,
            scope=sidecar,
            expected_epoch=0,
            recorded_at=at(10),
            changes=(
                ("A", 0, at(3), ()),
                ("U", 0, at(3), ()),
            ),
        )
        epoch = append(db, scope=sidecar, expected_epoch=epoch, recorded_at=at(11), changes=(("A", 1, at(5), ()),))
    finally:
        db.close()

    # Second open: the late A3 is effective before both, and A4 ties A2's effective time.
    db = sqlite3.connect(filename)
    try:
        epoch = append(db, scope=sidecar, expected_epoch=epoch, recorded_at=at(20), changes=(("A", 2, at(1), ()),))
        epoch = append(db, scope=sidecar, expected_epoch=epoch, recorded_at=at(21), changes=(("A", 3, at(5), ()),))
        assert epoch == 4
        rows = ((1, at(3), at(10)), (2, at(5), at(11)), (3, at(1), at(20)), (4, at(5), at(21)))
        # At 12-04, A1 is active, A3 past, A2 shadowed by the tie A4, A4 future.
        view = ((1, "active", at(5)), (2, "shadowed", None), (3, "past", at(3)), (4, "future", None))
        assert look_at(db, "A", as_of=at(4), known_at=now) == history_ready(rows, view, at(4), now, "A")
        # After the last start the latest revision is active, everything earlier is past.
        late = ((1, "past", at(5)), (2, "shadowed", None), (3, "past", at(3)), (4, "active", None))
        assert look_at(db, "A", as_of=now, known_at=now) == history_ready(rows, late, now, now, "A")
        # The late older A3 never regresses the current winner: at 12-04 the active one is still A1.
        result = look_at(db, "A", as_of=at(4), known_at=now)
        assert [item["revision"] for item in result["revisions"] if item["status"] == "active"] == [1]
        # Before A3 and A4 were recorded, only A1 and A2 are known; U never appears.
        early = rows[:2]
        assert look_at(db, "A", as_of=at(4), known_at=at(15)) == history_ready(
            early,
            ((1, "active", at(5)), (2, "future", None)),
            at(4),
            at(15),
            "A",
        )
        # Before A1 was recorded there is no history at all: a gap, never a prefix.
        assert look_at(db, "A", as_of=at(4), known_at=at(9)) == history_incomplete("gap")
        assert look_at(db, "V", as_of=at(4), known_at=now) == history_incomplete("gap")
        assert look_at(db, "U", as_of=at(4), known_at=at(15)) == history_ready(
            ((1, at(3), at(10)),),
            ((1, "active", None),),
            at(4),
            at(15),
            "U",
        )
        # Four known revisions against a limit of three is a budget; four is exactly enough.
        assert look_at(db, "A", as_of=at(4), known_at=now, max_versions=3) == history_incomplete("budget")
        assert look_at(db, "A", as_of=at(4), known_at=now, max_versions=4) == history_ready(rows, view, at(4), now, "A")
        # Two known revisions fit a limit of two.
        assert look_at(db, "A", as_of=at(4), known_at=at(15), max_versions=2) == history_ready(
            early,
            ((1, "active", at(5)), (2, "future", None)),
            at(4),
            at(15),
            "A",
        )
    finally:
        db.close()

    # Third open: a cyclic batch is refused whole and the history is unchanged.
    db = sqlite3.connect(filename)
    try:
        with pytest.raises(ValueError) as caught:
            append(
                db,
                scope=sidecar,
                expected_epoch=epoch,
                recorded_at=at(26),
                changes=(
                    ("A", 4, at(4), ("U",)),
                    ("U", 1, at(4), ("A",)),
                ),
            )
        assert str(caught.value) == "DECISION_CONFLICT" and db.in_transaction is False
        assert look_at(db, "A", as_of=at(4), known_at=now) == history_ready(rows, view, at(4), now, "A")
    finally:
        db.close()
