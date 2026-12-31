"""Independent offline comparisons for already screened IDs. Never a recall policy."""

import math
from fractions import Fraction


def _require(condition):
    if not condition:
        raise ValueError("INVALID_COMPARISON")


def _identifier(value):
    _require(type(value) is str and 1 <= len(value) <= 256 and value.isprintable() and value == value.strip())
    return value


def _number(value, *, unit=True):
    _require(type(value) in (float, int) and 0 <= value < 2**63 and math.isfinite(value))
    _require(not unit or value <= 1)
    # Use the decimal representation so equivalent decimal ties are stable.
    return Fraction(str(value))


def rrf(channels: tuple, *, k: int) -> tuple:
    """Return (ID, exact score, one-based ranks in channel-name order) per document.

    Each channel supplies its own stable best-first order. Missing ranks are None.
    No cross-channel calibration or conversion to probabilities.
    """
    _require(type(k) is int and 0 <= k < 2**63 and type(channels) is tuple and 1 <= len(channels) <= 16)
    ranks = {}
    scores = {}
    for row in channels:
        _require(type(row) is tuple and len(row) == 3)
        name, weight, items = row
        _require(_identifier(name) not in ranks and type(items) is tuple and len(items) <= 1000)
        factor = _number(weight, unit=False)
        index = {}
        for item in items:
            if _identifier(item) in index:
                continue
            rank = len(index) + 1
            index[item] = rank
            scores[item] = scores.get(item, 0) + factor / (k + rank)
        ranks[name] = index
    order = sorted(ranks)
    return tuple(
        (item, scores[item], tuple(ranks[name].get(item) for name in order))
        for item in sorted(scores, key=lambda i: (-scores[i], i))
    )


def mmr(relevance: dict, similarity: dict, *, required: tuple, limit: int, weight: float, scale: str) -> tuple:
    """Select optional IDs after an externally supplied ordered mandatory closure.

    Caller supplies comparable unit scores from a single named scale. The name
    documents the experiment and cannot prove calibration. No imputed pairs.
    """
    _identifier(scale)
    _require(type(relevance) is dict and len(relevance) <= 256 and type(similarity) is dict)
    _require(type(required) is tuple and type(limit) is int and len(required) <= limit <= 256)
    factor = _number(weight)
    rel = {_identifier(key): _number(value) for key, value in relevance.items()}
    size = len(rel)
    _require(len(similarity) == size * (size - 1) // 2)
    sim = {}
    for key, value in similarity.items():
        _require(type(key) is tuple and len(key) == 2)
        a, b = key
        _require(_identifier(a) in rel and _identifier(b) in rel and a < b)
        sim[key] = _number(value)
    remaining = dict.fromkeys(rel, Fraction(0))
    result = []

    def take(item, score):
        _require(_identifier(item) in remaining)
        result.append((item, score))
        del remaining[item]
        # Only the latest choice can increase the previous maximum.
        for other in remaining:
            pair = (item, other) if item < other else (other, item)
            remaining[other] = max(remaining[other], sim[pair])

    for item in required:
        take(item, None)
    while remaining and len(result) < limit:
        loss, item = min(((1 - factor) * penalty - factor * rel[key], key) for key, penalty in remaining.items())
        take(item, -loss)
    return tuple(result)
