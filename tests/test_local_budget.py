import asyncio
import multiprocessing
import os
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from strata_memory.algorithms import budget_contracts as b
from strata_memory.algorithms import decision_contracts as d
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.local_budget import LocalBudget
from strata_memory.intelligence.local_route import decide_local
from strata_memory.intelligence.registry import ProviderRegistry


def allow(*args):
    return True


def request(key="one", amount="0.10", phase="test", batch="day"):
    scope = b.BudgetScope("", "user", "bind", "project", "memory", None)
    binding = b.BudgetBinding(key, batch, phase, scope, "principal", 1, 1, b.BudgetModel("local", "example"))
    return b.ReservationRequest("strata.budget/1", binding, amount)


def apply(db, cmd):
    return db.apply(cmd, authorize=allow, prove=allow)


def ids(row):
    return row.reservation_id, row.ledger_instance_id, row.binding.request_id, row.ledger_revision


def bill(row, cost="0", kind="provider_usage"):
    return b.Settlement(
        row.reservation_id,
        row.binding.request_id,
        cost,
        b.UsageSource("receipt", kind, "example", "local", "v1"),
        "cost_confirmed",
    )


@pytest.fixture
def db(tmp_path):
    return LocalBudget.create(tmp_path / "budget.sqlite", "0.10", {"test": "0.10"}, {"day": "0.10"})


def test_limits(tmp_path):
    db = LocalBudget.create(
        tmp_path / "local", "0.3000000009", {"a": "0.1", "b": "0.3"}, {"day": "0.2", "extra": "0.3"}
    )
    for key, phase, batch, ok in [
        ("1", "a", "day", True),
        ("2", "a", "extra", False),
        ("3", "b", "day", True),
        ("4", "b", "day", False),
        ("5", "b", "extra", True),
        ("6", "b", "extra", False),
    ]:
        assert (apply(db, request(key, phase=phase, batch=batch)).status == "ok") == ok
    assert apply(db, request("7", "0.00000000000000000001", "b", "extra")).status == "rejected"


def test_replay(db):
    held = apply(db, request()).reservation
    cancel = b.CancelUnsentCommand(*ids(held), "unsent")
    assert db.apply(cancel, authorize=allow).reason == "UNSENT_UNPROVEN"
    sent = apply(db, b.DispatchCommand(*ids(held), "dispatch")).reservation
    assert apply(db, cancel).reason == "STALE_REVISION"
    assert apply(db, replace(cancel, expected_revision=2)).reason == "BUDGET_STATE_CONFLICT"
    assert apply(db, replace(cancel, ledger_instance_id="other")).reason == "INSTANCE_MISMATCH"
    settle = b.SettleCommand(*ids(sent), bill(sent))
    assert db.apply(settle, authorize=allow).reason == "USAGE_UNVERIFIED"
    done = apply(db, settle)
    assert done.reservation.state == "settled"
    assert apply(db, request()).reservation == done.reservation
    assert apply(db, replace(settle, expected_revision=1)).replay
    assert db.apply(settle, authorize=lambda _: False).reservation is None
    assert apply(db, request(amount="0.1")).reason == "IDEMPOTENCY_CONFLICT"
    assert apply(db, replace(settle, settlement=bill(sent, "0.0"))).reason == "IDEMPOTENCY_CONFLICT"
    assert apply(db, request("two")).reason == "LEDGER_FROZEN"


def test_unknown_and_reconcile(db):
    held = apply(db, request()).reservation
    sent = apply(db, b.DispatchCommand(*ids(held), "sent")).reservation
    unknown = apply(db, b.MarkUncertainCommand(*ids(sent), "timeout")).reservation
    assert unknown.state == "uncertain"
    assert apply(db, b.SettleCommand(*ids(unknown), bill(sent))).reason == "USAGE_UNVERIFIED"
    receipt = b.SettleCommand(*ids(unknown), bill(sent, "0", "reconciliation"))
    assert apply(db, receipt).reservation.state == "settled"
    assert apply(db, request("two")).reason == "LEDGER_FROZEN"


@pytest.mark.parametrize("amount", ["0.1000000000000000000000000000001", "9" * 128])
def test_overrun(db, amount):
    held = apply(db, request()).reservation
    sent = apply(db, b.DispatchCommand(*ids(held), "sent")).reservation
    cmd = b.SettleCommand(*ids(sent), bill(sent, amount))
    assert apply(db, cmd).reason == "BUDGET_OVERRUN"
    assert apply(db, cmd).reservation.settlement.actual_cost_usd == amount
    assert apply(db, request("two")).reason == "LEDGER_FROZEN"


def test_storage(db):
    with pytest.raises(FileExistsError):
        LocalBudget.create(db.path, "1", {"test": "1"}, {"day": "1"})
    db.path.rename(db.path.with_suffix(".old"))
    assert apply(db, request()).reason == "LEDGER_UNAVAILABLE" and not db.path.exists()
    LocalBudget.create(db.path, "1", {"test": "1"}, {"day": "1"})
    assert apply(db, request()).reason == "INSTANCE_MISMATCH"


def race(db, cmd, barrier):
    barrier.wait(timeout=30)
    result = apply(db, cmd)
    os._exit(0 if result.status == "ok" else 3 if result.reason in ("STALE_REVISION", "BUDGET_DENIED") else 4)


def contend(db, commands):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(len(commands))
    jobs = [ctx.Process(target=race, args=(db, cmd, barrier)) for cmd in commands]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(40)
    assert sorted(job.exitcode for job in jobs) == [0] + [3] * (len(jobs) - 1)
    return commands[next(i for i, p in enumerate(jobs) if p.exitcode == 0)]


def test_crash_after_commit_and_concurrent_cas(db):
    winner = contend(db, [request(str(i)) for i in range(5)])
    replay = apply(db, winner)
    assert replay.replay
    row = replay.reservation
    winner = contend(db, [b.DispatchCommand(*ids(row), "sent"), b.CancelUnsentCommand(*ids(row), "unsent")])
    replay = apply(db, winner)
    assert replay.replay and replay.reservation.ledger_revision == 2
    assert (apply(db, request("next")).status == "ok") == (replay.reservation.state == "cancelled")


@pytest.mark.parametrize(
    "mode",
    ["success", "late", "late_settlement", "timeout", "revoked", "bad", "external", "cancel", "unknown", "wrong_scope"],
)
def test_registry(db, mode, monkeypatch):
    if mode == "late_settlement":
        from strata_memory.intelligence import local_route

        clock = [0.0]
        monkeypatch.setattr(local_route, "_clock", lambda: clock[0], raising=False)

    def usage(row, out):
        if mode == "late_settlement":
            clock[0] = 1.0
        return None if mode in ("unknown", "timeout", "cancel") else bill(row)

    budget = request()
    calls = []
    registry = ProviderRegistry()
    model = d.RequestedModel("local", "example")
    query = d.DecisionRequest(
        "strata.decision/1",
        "one",
        "choice",
        "state",
        (d.NoulQuestion("q", "noul", "verify"),),
        model,
        d.DecisionScope(**asdict(budget.binding.scope)),
        "snapshot",
        None,
    )
    if mode == "wrong_scope":
        query = replace(query, scope=replace(query.scope, project_id="other"))

    class Local:
        async def decide(self, payload):
            calls.append(payload["reservation_id"])
            if mode == "late":
                try:
                    await asyncio.sleep(1)
                except asyncio.CancelledError:
                    pass
            if mode == "timeout":
                await asyncio.sleep(1)
            if mode == "cancel":
                raise asyncio.CancelledError
            if mode == "bad":
                return object()
            return d.DecisionResponse(
                "strata.decision/1",
                "one",
                "ok",
                None,
                (d.NoulAnswer("q", "noul", Decimal("0.75"), None),),
                d.ModelIdentity("local", "example", "example", "local", "v1", None),
                None,
                datetime.now(timezone.utc),
                d.DecisionRequest.from_mapping(payload),
                "generic",
            )

    registry.register("decision", "local", lambda cfg: Local(), external=mode == "external")

    def run():
        return asyncio.run(
            decide_local(
                query,
                budget,
                CapabilityConfig(True, "local", "example"),
                ledger=db,
                registry=registry,
                permit=lambda *_: not (mode == "revoked" and calls),
                accountant=allow,
                observe=usage,
                prove=allow,
                timeout_ms=50,
            )
        )

    if mode == "cancel":
        with pytest.raises(asyncio.CancelledError):
            run()
    else:
        result = run()
        assert result.status == ("ok" if mode == "success" else "unavailable")
    if mode in ("external", "wrong_scope"):
        assert calls == [] and not apply(db, budget).replay
        return
    assert len(calls) == 1 and calls[0]
    row = apply(db, budget).reservation
    assert row.state == ("uncertain" if mode in ("unknown", "timeout", "cancel") else "settled")
    assert run().status == "unavailable" and len(calls) == 1


def abort_mid_commit(db):
    # A hard exit after writes, before sqlite's context manager can commit.
    class Interrupted(LocalBudget):
        def _apply(self, *args):
            result = super()._apply(*args)
            os._exit(42 if result.status == "ok" else 1)

    apply(Interrupted(db.path, db.instance), request())


def test_before_commit(db):
    child = multiprocessing.get_context("spawn").Process(target=abort_mid_commit, args=(db,))
    child.start()
    child.join(35)
    assert child.exitcode == 42
    held = apply(db, request())
    assert held.status == "ok" and not held.replay and held.reservation.ledger_revision == 1


def test_already_reserved_cannot_dispatch_after_unknown(db):
    first = apply(db, request("a", "0.04")).reservation
    second = apply(db, request("b", "0.06")).reservation
    sent = apply(db, b.DispatchCommand(*ids(second), "dispatch")).reservation
    assert apply(db, b.MarkUncertainCommand(*ids(sent), "process_recovery")).status == "ok"
    assert apply(db, b.DispatchCommand(*ids(first), "dispatch")).reason == "LEDGER_FROZEN"
    assert apply(db, b.CancelUnsentCommand(*ids(first), "proof")).reservation.state == "cancelled"


def test_revocation_on_dispatch_and_no_second_charge(db):
    row = apply(db, request()).reservation
    cmd = b.DispatchCommand(*ids(row), "send")
    assert db.apply(cmd, authorize=lambda _: False).reason == "BUDGET_DENIED"
    assert apply(db, request()).reservation == row
    assert not apply(db, cmd).replay
    assert apply(db, cmd).replay
    assert apply(db, replace(cmd, dispatch_ref="other")).reason == "IDEMPOTENCY_CONFLICT"
    assert db.apply(cmd, authorize=lambda _: False).reservation is None


@pytest.mark.parametrize("mode", ["init", "held", "revoked", "unproven", "taken"])
def test_before_send_deadline_and_revocation(db, mode, monkeypatch):
    from strata_memory.intelligence import local_route

    clock = [0.0]
    monkeypatch.setattr(local_route, "_clock", lambda: clock[0], raising=False)
    budget = request()
    query = d.DecisionRequest(
        "strata.decision/1",
        "one",
        "choice",
        "state",
        (d.NoulQuestion("q", "noul", "verify"),),
        d.RequestedModel("local", "example"),
        d.DecisionScope(**asdict(budget.binding.scope)),
        "snapshot",
        None,
    )
    registry = ProviderRegistry()
    calls = []
    held = []

    class Local:
        async def decide(self, payload):
            calls.append(payload)

    def build(cfg):
        if mode == "init":
            clock[0] = 1.0
        return Local()

    registry.register("decision", "local", build)
    original = db.apply

    def apply_step(command, **kw):
        result = original(command, **kw)
        if command == budget and result.status == "ok" and not result.replay:
            held.append(result.reservation)
            if mode == "taken":
                assert original(b.DispatchCommand(*ids(result.reservation), "other"), authorize=allow).status == "ok"
            if mode in ("held", "taken"):
                clock[0] = 1.0
        return result

    monkeypatch.setattr(LocalBudget, "apply", lambda self, *a, **kw: apply_step(*a, **kw))

    def submit():
        return asyncio.run(
            decide_local(
                query,
                budget,
                CapabilityConfig(True, "local", "example"),
                ledger=db,
                registry=registry,
                permit=lambda *_: not held or mode not in ("revoked", "unproven"),
                accountant=allow,
                observe=lambda row, out: None,
                prove=lambda *_: mode != "unproven",
                timeout_ms=100,
            )
        )

    result = submit()
    assert result.status == "unavailable" and not calls
    if mode == "init":
        assert not held and result.reason_code == "TIMEOUT"
        return
    assert len(held) == 1
    row = original(budget, authorize=allow).reservation
    assert row.state == {"unproven": "reserved", "taken": "dispatched"}.get(mode, "cancelled")
    assert (original(request("other"), authorize=allow).status == "ok") == (row.state == "cancelled")
    assert submit().status == "unavailable" and not calls
