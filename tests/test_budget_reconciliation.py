import sqlite3
from contextlib import closing

import pytest

from strata_memory.algorithms import budget_contracts as b
from tests.test_local_budget import allow, apply, bill, ids, request
from tests.test_local_budget import db as db


def send(db, key="one", amount="0.03"):
    reserved = apply(db, request(key, amount)).reservation
    return apply(db, b.DispatchCommand(*ids(reserved), "send" + key)).reservation


def damage(db, sql):
    with closing(sqlite3.connect(db.path)) as conn, conn:
        conn.execute(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM reservations WHERE request='one'",
        "DELETE FROM operations WHERE request='one' AND kind='dispatch'",
        "UPDATE reservations SET id='other' WHERE request='one'",
        "UPDATE reservations SET data=replace(data,'0.03','0.01') WHERE request='one'",
        "UPDATE operations SET alert=1 WHERE kind='dispatch'",
        "UPDATE operations SET payload='{}' WHERE kind='reserve'",
        "UPDATE reservations SET data=replace(data,'revision\":2','revision\":4') WHERE request='one'",
        "UPDATE meta SET frozen=2",
    ],
)
def test_partial_loss_blocks_new_and_existing_dispatch(db, sql):
    send(db)
    pending = apply(db, request("pending", "0.02")).reservation
    damage(db, sql)
    for cmd in (request("other", "0.01"), b.DispatchCommand(*ids(pending), "another"), request("pending", "0.02")):
        assert apply(db, cmd).reason == "LEDGER_UNAVAILABLE"
    with pytest.raises(ValueError, match="LEDGER_UNAVAILABLE"):
        db.exposure(authorize=allow)


def test_summary(db):
    sent = send(db)
    apply(db, b.SettleCommand(*ids(sent), bill(sent, "0.0100000001")))
    apply(db, request("pending", "0.0200000001"))
    cancelled = apply(db, request("cancel", "0.01")).reservation
    apply(db, b.CancelUnsentCommand(*ids(cancelled), "proof"))
    expected = dict(limit=100000000, settled=10000001, held=20000001, available=69999998)
    report = db.exposure(authorize=allow)
    assert report["total"] == report["phases"]["test"] == report["batches"]["day"] == expected
    assert report["states"] == dict(reserved=1, dispatched=0, settled=1, cancelled=1, uncertain=0)
    assert "pending" not in str(report) and sent.reservation_id not in str(report)
    approvals = iter((True, False))
    with pytest.raises(ValueError):
        db.exposure(authorize=lambda _: next(approvals))


def test_frozen_and_reconciled(db):
    s = send(db)
    u = apply(db, b.MarkUncertainCommand(*ids(s), "timeout")).reservation
    assert db.exposure(authorize=allow)["total"]["held"] == 30000000
    assert apply(db, b.SettleCommand(*ids(u), bill(u, "0", "reconciliation"))).status == "ok"
    report = db.exposure(authorize=allow)
    assert report["frozen"] and report["total"]["available"] == report["total"]["held"] == 0
    damage(db, "UPDATE meta SET frozen=0")
    assert apply(db, request("another")).reason == "LEDGER_UNAVAILABLE"


def test_excess_must_remain_frozen(db):
    s = send(db)
    cmd = b.SettleCommand(*ids(s), bill(s, "0.031"))
    assert apply(db, cmd).status == "applied_with_alert"
    assert apply(db, cmd).replay
    assert db.exposure(authorize=allow)["total"]["available"] == 0
    damage(db, "UPDATE operations SET alert=0 WHERE kind='settle'")
    assert apply(db, cmd).reason == "LEDGER_UNAVAILABLE"


@pytest.mark.parametrize("mode", ["replay", "reserve", "dispatch"])
def test_permission_lost_during_audit(db, monkeypatch, mode):
    from strata_memory.intelligence import local_budget

    held = apply(db, request("old", "0.01")).reservation
    audit = local_budget._summary
    allowed = [True]

    def changed(*args):
        result = audit(*args)
        allowed[0] = False
        return result

    monkeypatch.setattr(local_budget, "_summary", changed)
    cmd = {
        "replay": request("old", "0.01"),
        "reserve": request("new", "0.01"),
        "dispatch": b.DispatchCommand(*ids(held), "send"),
    }[mode]
    result = db.apply(cmd, authorize=lambda _: allowed[0])
    assert result.reason == "BUDGET_DENIED" and result.reservation is None
    assert db.exposure(authorize=allow)["states"]["reserved"] == 1
