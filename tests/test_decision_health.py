import asyncio
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from strata_memory.algorithms import budget_contracts as b
from strata_memory.algorithms import decision_contracts as d
from strata_memory.intelligence import local_route as route
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.registry import ProviderRegistry
from tests.test_local_budget import allow, bill, request
from tests.test_local_budget import db as db


def client(db, registry, name="local", permission=allow):
    async def call(key, revision="v1"):
        budget = request(key, "0.001")
        budget = replace(budget, binding=replace(budget.binding, model=b.BudgetModel(name, "example")))
        query = d.DecisionRequest(
            "strata.decision/1",
            key,
            "choice",
            "state",
            (d.NoulQuestion("q", "noul", "verify"),),
            d.RequestedModel(name, "example"),
            d.DecisionScope(**asdict(budget.binding.scope)),
            "snapshot",
            None,
        )
        return await route.decide_local(
            query,
            budget,
            CapabilityConfig(True, name, "example", revision),
            ledger=db,
            registry=registry,
            permit=permission,
            accountant=allow,
            observe=lambda row, out: bill(row),
            prove=allow,
            timeout_ms=2000,
        )

    return call


def ok(payload):
    req = d.DecisionRequest.from_mapping(payload)
    return d.DecisionResponse(
        "strata.decision/1",
        req.request_id,
        "ok",
        None,
        (d.NoulAnswer("q", "noul", Decimal(".5"), None),),
        d.ModelIdentity(req.model.gateway, "example", "example", "local", "v1", None),
        None,
        datetime.now(timezone.utc),
        req,
        "generic",
    )


def test_circuit_and_probe(db, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(route, "_clock", lambda: now[0])
    started = asyncio.Event()
    release = asyncio.Event()
    seen = []

    class Local:
        async def decide(self, payload):
            key = payload["request_id"]
            seen.append(key)
            if key == "probe":
                started.set()
                await release.wait()
            if key in ("b", "c"):
                raise OSError
            if key == "a":
                return object()
            return ok(payload)

    registry = ProviderRegistry()
    for name in ("local", "other"):
        registry.register("decision", name, lambda _: Local())
    call = client(db, registry)

    async def main():
        for key in "abc":
            assert (await call(key)).status == "unavailable"
        assert (await call("blocked", "v2")).reason_code == "CIRCUIT_OPEN"
        assert (await client(db, registry, "other")("independent")).status == "ok"
        assert (await client(db, registry, permission=lambda *_: False)("revoked")).reason_code == "ACCESS_DENIED"
        now[0] = 29.99
        assert (await call("early")).reason_code == "CIRCUIT_OPEN"
        now[0] = 30.0
        active = asyncio.create_task(call("probe"))
        await asyncio.wait_for(started.wait(), 1)
        assert (await call("blocked")).reason_code == "CIRCUIT_OPEN"
        release.set()
        assert (await active).status == "ok"
        assert (await call("blocked")).status == "ok"

    asyncio.run(main())
    assert seen == ["a", "b", "c", "independent", "probe", "blocked"]
    assert db.exposure(authorize=allow)["states"]["settled"] == 6


def test_busy_and_cancel(db):
    hold = asyncio.Event()

    class Local:
        async def decide(self, payload):
            if payload["request_id"] == "one":
                hold.set()
                await asyncio.Event().wait()
            return ok(payload)

    r = ProviderRegistry()
    r.register("decision", "local", lambda _: Local())
    call = client(db, r)

    async def main():
        task = asyncio.create_task(call("one"))
        await asyncio.wait_for(hold.wait(), 1)
        assert (await call("two")).reason_code == "PROVIDER_BUSY"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await call("two")).status == "ok"

    asyncio.run(main())


def test_limits():
    for bad in (0, True, 1.0, 33):
        with pytest.raises(ValueError):
            ProviderRegistry(decision_limit=bad)


def test_old_success_does_not_clear_new_open():
    gate = ProviderRegistry(decision_limit=2)._decision_health
    slow, _ = gate.enter("one", 0)
    for i in range(3):
        ticket, _ = gate.enter("one", i)
        gate.leave(ticket, False, i)
    gate.leave(slow, True, 3)
    assert gate.enter("one", 4) == (None, "CIRCUIT_OPEN")
    probe, _ = gate.enter("one", 32)
    gate.leave(probe, None, 33)
    retry, _ = gate.enter("one", 33)
    gate.leave(retry, False, 34)
    assert gate.enter("one", 63) == (None, "CIRCUIT_OPEN")
    probe, _ = gate.enter("one", 64)
    gate.leave(probe, True, 65)
    assert not gate._states


def test_initialization_failures_no_reservations(db):
    attempts = []

    def crash(*args):
        attempts.append(1)
        raise RuntimeError

    r = ProviderRegistry()
    r.register("decision", "local", crash)
    call = client(db, r)
    for i in range(3):
        assert asyncio.run(call(str(i))).reason_code == "INITIALIZATION_FAILED"
    assert asyncio.run(call("four")).reason_code == "CIRCUIT_OPEN"
    assert attempts == [1, 1, 1] and not any(db.exposure(authorize=allow)["states"].values())
