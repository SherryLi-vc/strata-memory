from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from strata_memory.algorithms import budget_contracts as b
from tests.test_budget_reconciliation import damage, send
from tests.test_local_budget import allow, apply, bill, ids, request
from tests.test_local_budget import db as db


@pytest.mark.parametrize("mode", ["cancel", "settle", "excess"])
def test_revoke_during_proof(db, mode):
    if mode == "cancel":
        row = apply(db, request()).reservation
        cmd = b.CancelUnsentCommand(*ids(row), "proof")
    else:
        row = send(db)
        cmd = b.SettleCommand(*ids(row), bill(row, "0.11" if mode == "excess" else "0.01"))
    before = db.exposure(authorize=allow)
    active = True

    def proof(*_):
        nonlocal active
        active = False
        return True

    result = db.apply(cmd, authorize=lambda _: active, prove=proof)
    assert result.reason == "BUDGET_DENIED" and result.reservation is None
    assert db.exposure(authorize=allow) == before


def recover(db, req, stop=allow, auth=allow):
    return db.recover(req, authorize=auth, stopped=stop)


def test_readback_never_reserves_or_releases(db):
    req = request()
    assert recover(db, req).status == "rejected"
    assert db.exposure(authorize=allow)["total"]["held"] == 0
    row = apply(db, req).reservation

    def fail(*_):
        pytest.fail()

    result = recover(db, req, fail)
    assert result.replay and result.reservation == row
    wrong = replace(req, binding=replace(req.binding, scope=replace(req.binding.scope, project_id="foreign")))
    for other in (wrong, request("missing"), request(amount="0.1")):
        assert recover(db, other, fail).reason == "BUDGET_DENIED"
    assert recover(db, req, fail, lambda _: False).reservation is None
    assert db.exposure(authorize=allow)["total"]["held"] == 100000000
    cancelled = apply(db, b.CancelUnsentCommand(*ids(row), "proof"))
    assert recover(db, req, fail).reservation == cancelled.reservation


def test_dispatched_only_after_confirmed_exit(db):
    req = request(amount="0.03")
    sent = send(db)
    for bad in (False, 1, None):
        assert recover(db, req, lambda _: bad).status == "rejected"
    assert recover(db, req, lambda _: 1 / 0).reservation is None
    assert not db.exposure(authorize=allow)["frozen"]
    result = recover(db, req)
    assert not result.replay and result.reservation.state == "uncertain"
    assert recover(db, req).replay and apply(db, req).replay
    assert result.reservation.dispatch_ref == sent.dispatch_ref
    assert db.exposure(authorize=allow)["total"]["held"] == 30000000
    assert apply(db, request("another", "0.01")).reason == "LEDGER_FROZEN"
    state = result.reservation
    assert apply(db, b.SettleCommand(*ids(state), bill(state))).reason == "USAGE_UNVERIFIED"
    cmd = b.SettleCommand(*ids(state), bill(state, "0.02", "reconciliation"))
    final = apply(db, cmd)
    assert final.status == "ok" and apply(db, cmd).replay
    assert recover(db, req).reservation == final.reservation
    assert db.exposure(authorize=allow)["total"]["settled"] == 20000000


def test_evidence_loss_or_damage(db):
    req = request(amount="0.03")
    send(db)
    active = True

    def proof(_):
        nonlocal active
        active = False
        return True

    assert recover(db, req, proof, lambda _: active).reason == "BUDGET_DENIED"
    assert not db.exposure(authorize=allow)["frozen"]
    damage(db, "DELETE FROM operations WHERE kind='dispatch'")
    assert recover(db, req).reason == "LEDGER_UNAVAILABLE"


def test_racing_reconciliation(db):
    req = request(amount="0.03")
    sent = send(db)
    gate = Barrier(3)

    def race(i):
        gate.wait(timeout=10)
        if i:
            return recover(db, req)
        return apply(db, b.SettleCommand(*ids(sent), bill(sent, "0.01")))

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(race, range(3)))
    assert sum(r.status == "ok" and not r.replay for r in results) == 1
    report = db.exposure(authorize=allow)
    if report["frozen"]:
        assert report["total"]["held"] == 30000000 and results[0].reason == "STALE_REVISION"
    else:
        assert report["total"]["settled"] == 10000000 and results[0].status == "ok"


def test_proof_mutation(db):
    sent = send(db)
    cmd = b.SettleCommand(*ids(sent), bill(sent, "0.02"))

    def change(_row, proposal):
        object.__setattr__(proposal.settlement, "actual_cost_usd", "0")
        return True

    assert db.apply(cmd, authorize=allow, prove=change).reason == "USAGE_UNVERIFIED"
    assert cmd.settlement.actual_cost_usd == "0.02"

    def other(candidate):
        object.__setattr__(candidate, "dispatch_ref", "another")
        return True

    assert recover(db, request(amount="0.03"), other).reason == "BUDGET_DENIED"
    assert not db.exposure(authorize=allow)["frozen"]


def test_overrun_retains_alert(db):
    sent = send(db)
    apply(db, b.SettleCommand(*ids(sent), bill(sent, "0.11")))
    result = recover(db, request(amount="0.03"))
    assert result.status == "applied_with_alert" and result.replay and result.reason == "BUDGET_OVERRUN"
