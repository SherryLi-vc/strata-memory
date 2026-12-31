from fractions import Fraction as F
from itertools import combinations
from random import Random

import pytest

from strata_memory.algorithms.fusion_reference import mmr, rrf


def test_ranks():
    channels = (("text", 1, ("b", "b", "a")), ("embed", 1, ("a", "b")), ("third", 2, ("c",)))
    assert (
        rrf(channels, k=60)
        == rrf(channels[::-1], k=60)
        == (
            ("c", F(2, 61), (None, None, 1)),
            ("a", F(1, 61) + F(1, 62), (1, 2, None)),
            ("b", F(1, 61) + F(1, 62), (2, 1, None)),
        )
    )
    assert rrf((("a", 0, ()),), k=0) == ()
    assert rrf((("a", 0, ("b", "a")),), k=0) == (("a", 0, (2,)), ("b", 0, (1,)))


@pytest.mark.parametrize("bad", [-1, True, float("inf"), float("nan"), "1", 1 << 200])
def test_invalid(bad):
    with pytest.raises(ValueError):
        rrf((("a", bad, ("a",)),), k=0)
    with pytest.raises(ValueError):
        rrf((("a", 1, ("a",)),), k=bad)
    with pytest.raises(ValueError):
        mmr({"a": 1}, {}, required=(), limit=1, weight=bad, scale="unit")


def test_protect():
    relevance = {"a": 1, "b": 0.95, "c": 0.8}
    sim = {("a", "b"): 1, ("a", "c"): 0, ("b", "c"): 0}
    opts = dict(limit=2, weight=0.5, scale="text")
    assert mmr(relevance, sim, required=(), **opts) == (("a", F(1, 2)), ("c", F(2, 5)))
    assert mmr(relevance, sim, required=("b", "a"), **opts) == (("b", None), ("a", None))
    for required in (("b", "c", "a"), ("x",), ("a", "a")):
        with pytest.raises(ValueError):
            mmr(relevance, sim, required=required, **opts)
    for invalid in ({}, {**sim, ("a", "b"): 2}, {**sim, ("c", "c"): 0}, {**sim, ("b", "a"): 0}):
        with pytest.raises(ValueError):
            mmr(relevance, invalid, required=(), **opts)
    with pytest.raises(ValueError):
        rrf((("a", 1, ()), ("a", 1, ())), k=1)


def test_against_recomputed_maxima():
    rng = Random(141)
    for n in range(1, 10):
        keys = list(map(str, range(n)))
        for _ in range(20):
            rel = {k: rng.randrange(5) / 4 for k in reversed(keys)}
            sim = {p: rng.randrange(5) / 4 for p in combinations(keys, 2)}
            selected = rng.sample(keys, rng.randint(0, n))
            limit = rng.randint(len(selected), n)
            weight = rng.randrange(5) / 4
            actual = mmr(rel, sim, required=tuple(selected), limit=limit, weight=weight, scale="unit")
            expected = [(k, None) for k in selected]
            while len(selected) < limit:
                choices = []
                for k in keys:
                    if k not in selected:
                        penalty = max((sim[tuple(sorted((k, j)))] for j in selected), default=0)
                        choices.append(((1 - weight) * penalty - weight * rel[k], k))
                loss, best = min(choices)
                selected.append(best)
                expected.append((best, -loss))
            assert actual == tuple(expected)
