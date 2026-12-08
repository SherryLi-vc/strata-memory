"""Request-local vector math only; no authorization, storage, or model calls."""

import math

DIMENSION = 1024


def unit_vector(values: list[float]) -> list[float]:
    """Scale before squaring: finite extreme inputs must not overflow/underflow."""
    if type(values) is not list or len(values) != DIMENSION:
        raise ValueError("EMBEDDING_INVALID")
    try:
        if any(type(x) not in (int, float) or not math.isfinite(x) for x in values):
            raise ValueError("EMBEDDING_INVALID")
        scale = max(abs(x) for x in values)
        if scale == 0:
            raise ValueError("EMBEDDING_INVALID")
        scaled = [x / scale for x in values]
        norm = math.sqrt(math.fsum(x * x for x in scaled))
        result = [x / norm for x in scaled]
        if not math.isfinite(norm) or any(not math.isfinite(x) for x in result):
            raise ValueError("EMBEDDING_INVALID")
        return result
    except (OverflowError, TypeError):
        raise ValueError("EMBEDDING_INVALID") from None


def rank_vectors(query: list[float], documents: list[tuple[str, list[float]]], limit: int) -> list[tuple[str, float]]:
    """Return up to limit*4 cosine scores, never interpreting IDs as authority."""
    if type(limit) is not int or not 1 <= limit <= 20 or type(documents) is not list or len(documents) > 31:
        raise ValueError("INPUT_LIMIT")
    normalized_query = unit_vector(query)
    seen = set()
    scored = []
    for identifier, vector in documents:
        if type(identifier) is not str or not identifier or identifier in seen:
            raise ValueError("INPUT_LIMIT")
        seen.add(identifier)
        normalized = unit_vector(vector)
        score = math.fsum(a * b for a, b in zip(normalized_query, normalized, strict=True))
        if not math.isfinite(score):
            raise ValueError("EMBEDDING_INVALID")
        scored.append((identifier, max(0.0, min(1.0, score))))
    return sorted(scored, key=lambda row: (-row[1], row[0]))[: limit * 4]
