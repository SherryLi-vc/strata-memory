from dataclasses import replace
from hashlib import sha256

import pytest

from strata_memory.application import retrieval_replay as r
from strata_memory.application.prediction_ports import PredictionPorts
from strata_memory.intelligence.configuration import Settings
from strata_memory.intelligence.prediction import ShadowSupport
from strata_memory.intelligence.registry import ProviderRegistry
from tests.test_prediction_ports import ROUTE, Fake, setup


def h(value):
    return sha256(str(value).encode()).hexdigest()


def make(i):
    t = 2000000 * i
    scope = (h(i), h(i + 10))
    rows = tuple(r.Candidate(h(k), h(k + 100), t - 100 + k, 2) for k in range(2))
    log = (r.Feedback(scope, h(i + 99), h(1), h(101), t - 20, t - 8, True),)
    return r.Frame(scope, h(i + 20), h(i + 30), ("train", "calibration", "test")[i - 1], t - 1, t, 60, rows, log)


def outcome(row):
    return r.Outcome(row.scope, row.context, h(row.cut), row.cut + 60, row.cut + 61, ((h(1), h(101)),))


FRAMES = tuple(make(i) for i in (1, 2, 3))
OPTIONS = dict(source="synthetic-v1", version=h("data"), encoder=h("e"), meter=h("meter"), limit=2, budget=3)


def fake():
    obj = Fake(scores=(0.1, 0.9))
    obj.prediction_support = ShadowSupport(("retrieval",), h("e"), 64, 60)
    return obj


async def play(frames=FRAMES, provider=None, permit=lambda _: True, **opts):
    api = (
        PredictionPorts(Settings(prediction=ROUTE), setup(provider))
        if provider
        else PredictionPorts(Settings(), ProviderRegistry())
    )
    return await r.replay_synthetic(api, frames, permit=permit, **{**OPTIONS, **opts})


@pytest.mark.asyncio
async def test_predict():
    obj = fake()
    run = await play(tuple(reversed(FRAMES)), obj)
    assert len(obj.seen) == 3 and len({req["candidate_refs"] for req in obj.seen}) == 3
    for req in obj.seen:
        assert not {"split", "outcome", "user", "project", "family"}.intersection(req)
        assert h(1) not in req["candidate_refs"]
    assert (await play(provider=fake())).digest == run.digest
    result = r.score_synthetic(run, run.digest, tuple(map(outcome, FRAMES)))
    for report in result.values():
        assert report["measured"] == 1 and report["missing"] == 0
        assert report["baseline"]["recall"] == 0
        for arm in ("recent", "frequency", "prediction"):
            assert report[arm] == dict(recall=1, ndcg=1, irrelevant=0, tokens=2)
    assert (await play(provider=fake(), meter=h("new"))).digest != run.digest


@pytest.mark.asyncio
async def test_missing():
    run = await play()
    result = r.score_synthetic(run, run.digest, tuple(map(outcome, FRAMES)))["test"]
    assert result["missing"] == 1 and result["prediction"] == result["baseline"]
    changed = await play(provider=fake(), budget=4)
    result = r.score_synthetic(changed, changed.digest, tuple(map(outcome, FRAMES)))["test"]
    assert result["baseline"]["ndcg"] == pytest.approx(0.63092975)
    assert result["prediction"]["irrelevant"] == 0.5


@pytest.mark.asyncio
async def test_bad_input_before_factory():
    obj = fake()
    a, b, c = FRAMES
    f = c.history[0]
    for mutation in (
        dict(scope=(a.scope[0], c.scope[1])),
        dict(scope=(c.scope[0], b.scope[1])),
        dict(context=b.context),
        dict(family=b.family),
        dict(known=c.cut),
        dict(cut=b.cut + 60, known=b.cut + 40),
        dict(candidates=(replace(c.candidates[0], available=c.cut), c.candidates[1])),
        dict(candidates=(c.candidates[0],) * 2),
        dict(history=(f, f)),
        *(
            dict(history=(replace(f, **kw),))
            for kw in (dict(known=c.cut), dict(scope=a.scope), dict(used=1), dict(revision=h(888)))
        ),
    ):
        with pytest.raises(ValueError):
            await play((a, b, replace(c, **mutation)), obj)
    for args in (dict(source="real"), dict(limit=True), dict(budget=0)):
        with pytest.raises(ValueError):
            await play(provider=obj, **args)
    assert not obj.seen


@pytest.mark.asyncio
async def test_revoke():
    obj = fake()
    with pytest.raises(ValueError):
        await play(provider=obj, permit=lambda _: not obj.seen)
    assert len(obj.seen) == 1


@pytest.mark.asyncio
async def test_outcomes():
    run = await play()
    a, b, c = map(outcome, FRAMES)
    for rows in (
        (a, b),
        (a, b, b),
        (a, b, c, c),
        (replace(a, known=c.end), b, c),
        *(
            (a, b, replace(c, **kw))
            for kw in (
                dict(end=c.end + 1),
                dict(known=c.end - 1),
                dict(relevant=()),
                dict(relevant=c.relevant * 2),
                dict(relevant=((h(1), h(0)),)),
                dict(scope=b.scope),
                dict(evidence=a.evidence),
            )
        ),
    ):
        with pytest.raises(ValueError):
            r.score_synthetic(run, run.digest, rows)
    with pytest.raises(ValueError):
        r.score_synthetic(run, h("other"), (a, b, c))
    with pytest.raises(ValueError):
        r.score_synthetic(replace(run, budget=5), run.digest, (a, b, c))


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, None, RuntimeError()])
async def test_temporary_denial(fail):
    seen = []

    def permit(frame):
        seen.append(frame)
        if len(seen) == 2:
            if isinstance(fail, Exception):
                raise fail
            return fail
        return True

    with pytest.raises(ValueError, match="INVALID_REPLAY"):
        await play(provider=fake(), permit=permit)


@pytest.mark.asyncio
async def test_history_revision_and_daily_veto():
    a, b, c = FRAMES
    e = c.history[0]
    conflict = replace(e, event=h("negative"), used=False)
    changed = replace(c, history=(e, conflict))
    result = await play((a, b, changed))
    assert result.traces[-1].selections[2] == (0,)
    extra = replace(
        c,
        scope=b.scope,
        context=h("more"),
        family=h("extra"),
        cut=b.cut + 20,
        known=b.cut + 19,
        split=b.split,
        candidates=b.candidates,
        history=(replace(b.history[0], used=False),),
    )
    with pytest.raises(ValueError):
        await play((a, b, extra, c))
