import asyncio
from dataclasses import asdict, replace

import pytest

from strata_memory.algorithms import decision_contracts as d
from strata_memory.application.ingest import preview
from strata_memory.intelligence.contracts import CapabilityConfig
from strata_memory.intelligence.local_route import decide_local
from strata_memory.intelligence.prediction import predict_shadow
from strata_memory.intelligence.registry import ProviderRegistry
from tests.test_ingest import env as env
from tests.test_local_budget import allow, apply, request
from tests.test_local_budget import db as db
from tests.test_prediction_ports import REQUEST, ROUTE
from tests.test_selector_gate import FIRST, SECOND, selector, transcript


class Late:
    def __init__(self):
        self.started = asyncio.Event()
        self.stopping = asyncio.Event()
        self.exit = asyncio.Event()
        self.calls = 0

    async def predict(self, data):
        self.calls += 1
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.stopping.set()
            await self.exit.wait()
            raise ValueError("private provider details") from None

    decide = predict
    generate_structured = predict


async def drain(provider, task):
    provider.exit.set()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["prediction", "llm", "decision", "cancel"])
async def test_late_exit_keeps_capacity(db, env, kind):
    reg = ProviderRegistry()
    late = Late()
    svc, key, _ = env
    data = transcript(FIRST)
    reg.register("decision" if kind == "cancel" else kind, "fake" if kind == "prediction" else "local", lambda _: late)
    cfg = CapabilityConfig(True, "local", "example", "v1")

    async def call(name):
        if kind == "prediction":
            return await predict_shadow("retrieval", REQUEST, replace(ROUTE, timeout_ms=100), reg, permit=allow)
        if kind == "llm":
            return await preview(svc, key, data, registry=reg, config=cfg, timeout_ms=100)
        budget = request(name)
        req = d.DecisionRequest(
            "strata.decision/1",
            name,
            "choice",
            "state",
            (d.NoulQuestion("q", "noul", "verify"),),
            d.RequestedModel("local", "example"),
            d.DecisionScope(**asdict(budget.binding.scope)),
            "snapshot",
            None,
        )
        return await decide_local(
            req,
            budget,
            cfg,
            registry=reg,
            ledger=db,
            permit=allow,
            accountant=allow,
            observe=lambda *_: None,
            prove=allow,
            timeout_ms=2000 if kind == "cancel" else 100,
        )

    task = asyncio.create_task(call("one"))
    try:
        await asyncio.wait_for(late.started.wait(), 1)
        if kind == "cancel":
            task.cancel()
        await asyncio.wait_for(late.stopping.wait(), 1)
        done, _ = await asyncio.wait({task}, timeout=0.5)
        assert task in done
        if kind == "llm":
            with pytest.raises(ValueError, match="SELECTION_UNAVAILABLE"):
                await task
            with pytest.raises(ValueError):
                await call("two")
            assert (await preview(svc, key, data))[0]["status"] == "pending"
        else:
            if kind == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert (await task).status == "unavailable"
            assert (await call("two")).reason_code == "PROVIDER_BUSY"
        assert late.calls == 1
    finally:
        await drain(late, task)
    gate = getattr(reg, "_" + ("decision" if kind == "cancel" else kind) + "_health")
    ticket, reason = gate.enter("fake" if kind == "prediction" else "local", 0)
    assert reason is None
    gate.leave(ticket, None, 0)
    if kind in ("decision", "cancel"):
        assert apply(db, request("one")).reservation.state == "uncertain"
        assert (await call("one")).reason_code == "NO_NEW_RESERVATION"
        assert late.calls == 1


@pytest.mark.asyncio
async def test_change_before_actual_send(env):
    svc, key, _ = env
    data = transcript(FIRST)
    calls = []
    loop = asyncio.get_running_loop()

    def setup():
        loop.call_soon(data["messages"][0].update, {"text": SECOND})

    with pytest.raises(ValueError):
        await preview(svc, key, data, **selector(calls, setup))
    assert calls == ["init"]


@pytest.mark.asyncio
async def test_shadow_revoke_before_actual_send():
    reg = ProviderRegistry()
    allowed = [True]
    seen = []

    class Local:
        async def predict(self, req):
            seen.append(req)

    def build(cfg):
        asyncio.get_running_loop().call_soon(allowed.clear)
        return Local()

    reg.register("prediction", "fake", build)
    result = await predict_shadow("decision", REQUEST, ROUTE, reg, permit=lambda *_: bool(allowed))
    assert result.status == "unavailable"
    assert not seen
