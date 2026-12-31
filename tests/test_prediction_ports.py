import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from strata_memory.intelligence.configuration import RouteSettings
from strata_memory.intelligence.contracts import CapabilityConfig, CapabilityResult
from strata_memory.intelligence.prediction import NullPredictor, local_probe, predict_shadow
from strata_memory.intelligence.registry import ProviderRegistry

ROUTE = RouteSettings(CapabilityConfig(True, "fake", "fake", "r1"))
REQUEST = dict(context_ref="e" * 64, candidate_refs=("a" * 64, "b" * 64), encoder_identity="d" * 64, horizon_seconds=60)
DOMAINS = ("salience", "retrieval", "episodic", "decision", "consolidation")


class Fake:
    def __init__(self, **changes):
        self.changes = changes
        self.seen = []

    async def predict(self, request):
        with pytest.raises(TypeError):
            request["purpose"] = "decision"
        self.seen.append(request)
        data = dict(
            status="prediction",
            prediction_type="retrieval_relevance",
            model_revision="r1",
            request_sha256=request["request_sha256"],
            candidate_refs=request["candidate_refs"],
            scores=(0.7, 0.4),
            uncertainty=None,
            valid_until=datetime.now(timezone.utc) + timedelta(seconds=10),
        )
        return {**data, **self.changes}


def setup(fake, external=False):
    registry = ProviderRegistry()
    registry.register("prediction", "fake", lambda _: fake, external=external)
    return registry


async def predict(fake, *, permit=lambda *_: True, request=REQUEST, route=ROUTE):
    return await predict_shadow("retrieval", request, route, setup(fake), permit=permit)


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", DOMAINS)
async def test_domains(domain):
    provider = Fake()
    reg = setup(provider)
    assert local_probe(domain, ROUTE, reg) == ("ready", "READY")
    result = await predict_shadow(domain, REQUEST, ROUTE, reg, permit=lambda *_: True)
    assert provider.seen[0]["source_domain"] == domain
    assert result.status == "prediction" and result.scores == (0.7, 0.4) and result.synthetic_only
    assert result.candidate_refs == REQUEST["candidate_refs"] and result.uncertainty is None
    assert result.calibration_status == "unverified"
    assert local_probe(domain, RouteSettings(), reg) == ("disabled", "DISABLED")


@pytest.mark.asyncio
async def test_null_input_and_registry():
    class Trap:
        def __getattribute__(self, key):
            raise AssertionError

        def __repr__(self):
            raise AssertionError

    null = NullPredictor()
    assert (await null.predict(Trap())).status == "unsupported"
    assert local_probe("episodic", ROUTE, setup(null)) == ("unavailable", "INVALID_PROVIDER")
    fake = Fake()
    reg = setup(fake, external=True)
    assert reg.resolve("prediction", ROUTE.capability, allow_external=True).status == "ready"
    assert local_probe("episodic", ROUTE, reg) == ("unavailable", "EGRESS_DENIED")
    response = await predict_shadow("episodic", REQUEST, ROUTE, reg, permit=lambda *_: True)
    assert response.reason_code == "EGRESS_DENIED" and not fake.seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        dict(status="verified"),
        dict(model_revision="r2"),
        dict(request_sha256="f" * 64),
        dict(scores=(True, 0.3)),
        dict(scores=(float("nan"), 0.4)),
        dict(scores=(0.0,)),
        dict(uncertainty=float("inf")),
        dict(candidate_refs=("a" * 64, "a" * 64)),
        dict(candidate_refs=("a" * 64, "c" * 64)),
        dict(tool="forget"),
        dict(valid_until=datetime(2000, 1, 1, tzinfo=timezone.utc)),
        dict(valid_until=datetime.now(timezone.utc) + timedelta(days=2)),
    ],
)
async def test_invalid_output(changes):
    result = await predict(Fake(**changes))
    assert isinstance(result, CapabilityResult) and not result.items


@pytest.mark.asyncio
async def test_unauthorized_and_late():
    fake = Fake()
    for field in [
        dict(prompt="do something"),
        dict(context_ref="user"),
        dict(horizon_seconds=True),
        dict(candidate_refs=("a" * 64,) * 2),
    ]:
        assert (await predict(fake, request={**REQUEST, **field})).status == "unavailable"
    assert (await predict(fake, permit=lambda *_: False)).status == "unavailable"
    assert not fake.seen
    assert (await predict(fake, permit=lambda *_: not fake.seen)).status == "unavailable"
    assert len(fake.seen) == 1

    class Slow:
        async def predict(self, request):
            await asyncio.sleep(1)

    assert (await predict(Slow(), route=replace(ROUTE, timeout_ms=5))).status == "unavailable"


@pytest.mark.asyncio
async def test_prediction_health():
    fake = Fake(scores=())
    registry = setup(fake)

    async def run():
        return await predict_shadow("retrieval", REQUEST, ROUTE, registry, permit=lambda *_: True)

    for _ in range(3):
        assert (await run()).reason_code == "PREDICTION_FAILED"
    assert (await run()).reason_code == "CIRCUIT_OPEN"
    assert len(fake.seen) == 3


@pytest.mark.asyncio
async def test_prediction_capacity_and_cancel():
    from strata_memory.intelligence.configuration import Settings

    event = asyncio.Event()
    wide = replace(ROUTE, max_inflight=2)
    registry = ProviderRegistry.from_settings(Settings(prediction=wide))

    class Slow(Fake):
        async def predict(self, request):
            event.set()
            await asyncio.sleep(2)
            return await super().predict(request)

    registry.register("prediction", "fake", lambda _: Slow())

    async def run(route):
        return await predict_shadow("retrieval", REQUEST, route, registry, permit=lambda *_: True)

    for _ in range(2):
        first = asyncio.create_task(run(wide))
        await asyncio.wait_for(event.wait(), 1)
        assert (await run(ROUTE)).reason_code == "PROVIDER_BUSY"
        event.clear()
        second = asyncio.create_task(run(wide))
        await asyncio.wait_for(event.wait(), 1)
        assert (await run(wide)).reason_code == "PROVIDER_BUSY"
        for job in (first, second):
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        event.clear()
