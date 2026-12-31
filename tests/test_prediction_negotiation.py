from dataclasses import replace

import pytest

from strata_memory.application.prediction_ports import PredictionPorts
from strata_memory.intelligence.configuration import Settings
from strata_memory.intelligence.prediction import ShadowSupport, local_probe, predict_shadow
from tests.test_prediction_ports import DOMAINS, REQUEST, ROUTE, Fake, setup

SUPPORT = ShadowSupport(("retrieval",), REQUEST["encoder_identity"], 2, 60)


def allow(*_):
    return True


def ports(fake, **kwargs):
    return PredictionPorts(Settings(prediction=ROUTE), setup(fake, **kwargs))


@pytest.mark.parametrize(
    "bad",
    [
        dict(domains=()),
        dict(domains=["decision"]),
        dict(domains=("bad",)),
        dict(domains=("decision",) * 2),
        dict(encoder_identity="Z" * 64),
        dict(max_candidates=True),
        dict(max_candidates=65),
        dict(max_horizon_seconds=0),
    ],
)
def test_limits(bad):
    with pytest.raises(ValueError):
        replace(SUPPORT, **bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", DOMAINS)
async def test_negotiation(domain):
    fake = Fake()
    fake.prediction_support = replace(SUPPORT, domains=(domain,))
    api = ports(fake)
    for name in DOMAINS:
        view = api.probe(name)
        result = await api.predict(name, REQUEST, permit=allow)
        if name == domain:
            assert view.status == "ready" and view.support == fake.prediction_support
            assert result.synthetic_only and result.scores == (0.7, 0.4)
        else:
            assert view.support is None and view.status == result.status == "unsupported"
            assert not result.items
    assert len(fake.seen) == 1 and fake.seen[0]["source_domain"] == domain


@pytest.mark.asyncio
async def test_legacy_and_invalid():
    fake = Fake()
    api = ports(fake)
    assert api.probe("decision").status == "unsupported"
    assert (await api.predict("decision", REQUEST, permit=allow)).status == "unsupported"
    fake.prediction_support = None
    assert local_probe("decision", ROUTE, api.registry)[0] == "unavailable"
    assert (await predict_shadow("decision", REQUEST, ROUTE, api.registry, permit=allow)).status == "unavailable"
    assert not fake.seen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes", [dict(max_candidates=1), dict(max_horizon_seconds=59), dict(encoder_identity="a" * 64)]
)
async def test_no_handoff(changes):
    fake = Fake()
    fake.prediction_support = replace(SUPPORT, **changes)
    api = ports(fake)
    for method in (
        api.predict("retrieval", REQUEST, permit=allow),
        predict_shadow("retrieval", REQUEST, ROUTE, api.registry, permit=allow),
    ):
        assert (await method).status == "unsupported"
    assert not fake.seen


@pytest.mark.asyncio
async def test_lost_capability():
    class Changed(Fake):
        prediction_support = SUPPORT

        async def predict(self, request):
            self.prediction_support = replace(SUPPORT, max_horizon_seconds=120)
            return await super().predict(request)

    result = await ports(Changed()).predict("retrieval", REQUEST, permit=allow)
    assert result.status == "unavailable" and not result.items


@pytest.mark.asyncio
async def test_never_construct():
    from strata_memory.intelligence.registry import ProviderRegistry

    reg = ProviderRegistry()
    calls = []
    reg.register("prediction", "fake", lambda _: calls.append(1))
    disabled = PredictionPorts(Settings(), reg)
    assert disabled.probe("retrieval").status == "disabled"
    assert (await disabled.predict("retrieval", object(), permit=allow)).status == "disabled"
    api = PredictionPorts(Settings(prediction=ROUTE), reg)
    assert (await api.predict("retrieval", REQUEST, permit=lambda *_: False)).status == "unavailable"
    assert not calls
    remote = ports(Fake(), external=True)
    assert remote.probe("retrieval").reason_code == "EGRESS_DENIED"
    assert (await remote.predict("retrieval", REQUEST, permit=allow)).reason_code == "EGRESS_DENIED"


@pytest.mark.parametrize(
    "args",
    [
        ["--prediction-profile", "../private"],
        ["--prediction-profile=private"],
        ["--prediction-profile", "lite", "extra"],
    ],
)
def test_bad_template(args, monkeypatch, capsys):
    import sys

    from strata_memory import cli

    monkeypatch.setattr(sys, "argv", ["strata-memory-mcp", "doctor", *args])
    monkeypatch.setattr(cli, "_inspection", lambda *_: pytest.fail("must not open user databases"))
    with pytest.raises(SystemExit) as err:
        cli.main()
    assert err.value.code == 1
    assert capsys.readouterr().out.strip() == '{"status": "unavailable"}'


@pytest.mark.asyncio
async def test_revoked_during_prediction():
    fake = Fake()
    fake.prediction_support = SUPPORT
    result = await ports(fake).predict("retrieval", REQUEST, permit=lambda *_: not fake.seen)
    assert len(fake.seen) == 1 and result.status == "unavailable" and not result.items


@pytest.mark.parametrize(
    "change", [dict(schema_version=True), dict(schema_version=2), dict(profile="future"), dict(config_revision=" ")]
)
def test_unknown_profile_never_opens_route(change):
    with pytest.raises(ValueError):
        PredictionPorts(Settings(prediction=ROUTE, **change), setup(Fake()))
