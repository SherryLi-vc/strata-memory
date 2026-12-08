import math

import pytest

from strata_memory.intelligence.providers.remote_semantic import rank_vectors, unit_vector


def vector(x):
    return [x] + [0.0] * 1023


@pytest.mark.parametrize("value", [1.0, 1e308, 1e-320])
def test_normalization_extremes(value):
    normalized = unit_vector([value] * 1024)
    assert all(math.isfinite(x) for x in normalized)
    assert math.fsum(x * x for x in normalized) == pytest.approx(1)
    assert rank_vectors(vector(value), [("b", vector(value)), ("a", vector(value))], 1) == [("a", 1.0), ("b", 1.0)]


@pytest.mark.parametrize("value", [True, "1", float("nan"), float("inf"), 0.0])
def test_invalid_vector(value):
    with pytest.raises(ValueError):
        unit_vector([value] * 1024)


def test_rank_clip_and_input_boundaries():
    assert rank_vectors(vector(1), [("x", vector(-1))], 1) == [("x", 0.0)]
    for docs, limit in [
        ([("x", vector(1))] * 2, 1),
        ([], True),
        ([], 21),
        ([(str(i), vector(1)) for i in range(32)], 1),
    ]:
        with pytest.raises(ValueError):
            rank_vectors(vector(1), docs, limit)
    with pytest.raises(ValueError):
        unit_vector([1.0])


def test_topk_and_snapshot_local_ids():
    docs = [(str(i), vector(1)) for i in range(10)]
    assert [item[0] for item in rank_vectors(vector(1), docs, 1)] == ["0", "1", "2", "3"]
    assert rank_vectors(vector(1), [], 1) == []
