"""Deterministic historical problem retrieval. Inputs must already be authorized."""

import math
import unicodedata
from itertools import combinations

from ..pipeline.duplicates import _flags
from .fusion_reference import mmr, rrf


def _grams(text):
    return {text[i : i + 2] for i in range(max(1, len(text) - 1))}


def _order(scores):
    return tuple(sorted(scores, key=lambda k: (-scores[k], k)))


def rank(query, docs, lexical, dense, links, minimum):
    if set(lexical) != set(docs) or len(docs) > 256 or not set(links) <= set(docs):
        raise ValueError("INVALID_INPUT")
    if any(type(x) not in (int, float) or not math.isfinite(x) or x < 0 for x in lexical.values()):
        raise ValueError("INVALID_SCORE")
    if dense is not None and (
        set(dense) != set(docs)
        or type(minimum) not in (int, float)
        or not 0 <= minimum <= 1
        or any(type(x) is not float or not math.isfinite(x) or not 0 <= x <= 1 for x in dense.values())
    ):
        raise ValueError("INVALID_VECTOR")
    exact = tuple(sorted(k for k, v in docs.items() if v == query))
    word = {k: v for k, v in lexical.items() if v > 0 or k in exact}
    semantic = {}
    risks = {}
    blocked = 0
    for k, text in docs.items():
        risks[k] = _flags(query, text)
        if dense and dense[k] >= minimum:
            if risks[k] and k not in word:
                blocked += 1
            else:
                semantic[k] = dense[k]
    # A shared source alone is not evidence that the two problems are related.
    linked = set(links) & (word.keys() | semantic.keys())
    channels = (
        ("lexical", 1, _order(word)),
        ("semantic", 1, _order(semantic)),
        ("dependency", 1, tuple(sorted(linked))),
    )
    fused = rrf(channels, k=60)
    scale = 61 / sum(bool(items) for _, _, items in channels) if fused else 1
    relevance = {mid: min(1.0, float(score) * scale) for mid, score, _ in fused}
    # Preserve exact reports, but do not spend the remaining slots on
    # repeated wording until each distinct problem has competed once.
    required = exact[:3]
    seen = {unicodedata.normalize("NFC", query)}
    pool = list(required)
    deferred = []
    for k in relevance:
        if k in exact:
            continue
        text = unicodedata.normalize("NFC", docs[k])
        if text in seen:
            deferred.append(k)
        else:
            pool.append(k)
            seen.add(text)

    def select(ids, fixed):
        grams = {mid: _grams(docs[mid]) for mid in ids}
        pairs = {(a, b): len(grams[a] & grams[b]) / len(grams[a] | grams[b]) for a, b in combinations(sorted(grams), 2)}
        return mmr(
            {k: relevance[k] for k in ids}, pairs, required=fixed, limit=min(len(ids), 3), weight=0.75, scale="case-v1"
        )

    selected = select(pool, required)
    if len(selected) < 3 and deferred:
        # Fill spare slots without displacing any distinct representative.
        extra = select(pool + deferred, tuple(k for k, _ in selected))
        selected += extra[len(selected) :]
    details = {
        mid: (float(score), dict(zip(("dependency", "lexical", "semantic"), ranks, strict=True)))
        for mid, score, ranks in fused
    }
    result = {}
    for mid, margin in selected:
        score, ranks = details[mid]
        result[mid] = dict(
            ranks=ranks,
            rrf=score,
            mmr=None if margin is None else float(margin),
            semantic_score=dense[mid] if dense is not None else None,
            review_flags=risks[mid],
        )
    return result, dict(
        version="case-v1",
        scanned=len(docs),
        eligible=len(fused),
        selected=len(selected),
        risk_filtered=blocked,
        deferred=len(deferred),
        lexical=len(word),
        semantic=len(semantic),
        dependency=len(linked),
        exact=len(exact),
    )


def encode(directory, query, docs):
    from ..embedding.e5 import SYMMETRIC, LocalProjectEncoder

    pairs = LocalProjectEncoder(directory, model=SYMMETRIC).scores(query, sorted(docs.items()))
    if (
        pairs is None
        or len(pairs) != len(docs)
        or set(dict(pairs)) != set(docs)
        or any(type(v) is not float or not math.isfinite(v) or not 0 <= v <= 1 for _, v in pairs)
    ):
        raise ValueError("INVALID_VECTOR")
    return SYMMETRIC, dict(pairs)
