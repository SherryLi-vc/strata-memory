"""Local R2 diagnostics for already-visible candidates only. Not an eligibility gate."""

import math


def audit_selection(rows: tuple, limit: int, budget: int) -> tuple:
    def fail():
        raise ValueError("invalid selection")

    if type(rows) is not tuple or len(rows) > 500 or type(limit) is not int or not 1 <= limit <= 20:
        fail()
    if type(budget) is not int or budget < 0:
        fail()
    keys = set()
    for row in rows:
        if type(row) is not tuple or len(row) != 4:
            fail()
        key, relevance, secondary, cost = row
        if (
            type(key) is not str
            or not key
            or len(key) > 128
            or not key.isascii()
            or any(c.isspace() for c in key)
            or key in keys
        ):
            fail()
        if (
            type(relevance) is not float
            or not math.isfinite(relevance)
            or type(secondary) is not float
            or not math.isfinite(secondary)
        ):
            fail()
        if type(cost) is not int or cost < 0:
            fail()
        keys.add(key)
    ordered = sorted(rows, key=lambda r: (-r[1], -r[2], r[0]))
    result, remaining = [], budget
    for rank, row in enumerate(ordered, 1):
        key, cost = row[0], row[3]
        if rank > limit:
            reason = "below_top_k"
        elif cost <= remaining:
            remaining -= cost
            reason = "returned"
        else:
            reason = "token_waterline"
        result.append((key, rank, reason))
    return tuple(result)


def replay(
    candidates, lexical, fts_ids, vector, channels, scores, ranked, filtered, limit, budget, trimmed, used, estimate
):
    """Reconstruct selection from the pre-key values, not rounded public scores."""
    fts_state, vector_state = channels
    costs = {c["id"]: estimate(c["summary"]) for _, c in ranked}
    expected = audit_selection(tuple((*r, costs[r[0]]) for r in scores), limit, budget)
    actual = [c["id"] for c in trimmed]
    reasons = {v["id"]: v["reason"] for v in filtered}
    reasons.update(dict.fromkeys(actual, "returned"))
    if (
        [(mid, reason) for mid, _, reason in expected] != [(c["id"], reasons[c["id"]]) for _, c in ranked]
        or any(key[2] != card["id"] for key, card in ranked)
        or [mid for mid, _, reason in expected if reason == "returned"] != actual
        or sum(costs[k] for k in actual) != used
    ):
        raise ValueError("SELECTION_MISMATCH")
    order = {mid: rank for mid, rank, _ in expected}
    rows = {}
    fts = set(fts_ids)

    def signal(state, present):
        return state if state != "measured" else "hit" if present else "miss"

    for row in candidates:
        k = row["id"]
        weight = lexical.get(k, 0.0)
        rows[k] = dict(
            lexical=signal("measured", weight > 0) if math.isfinite(weight) else "invalid",
            fts=signal(fts_state, k in fts),
            vector="invalid" if k in vector and not math.isfinite(vector[k]) else signal(vector_state, k in vector),
            rank=order.get(k),
            reason=reasons[k],
            cost=costs.get(k),
        )
    return dict(
        policy="relevance_first_v1",
        rows=rows,
        returned=actual,
        budget=budget,
        used=used,
        fts=fts_state,
        vector=vector_state,
    )
