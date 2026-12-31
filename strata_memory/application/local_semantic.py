"""Explicit offline recall on freshly authorized project rows."""

import asyncio
import time

from ..embedding.e5 import MODEL
from ..embedding.e5 import LocalProjectEncoder as LocalProjectEncoder
from ..governance.remote_recall import row_digest
from ..pipeline.recall import _checked_scores, _project_fts, _recall_from_authorized_rows


def _snapshot(store, scope):
    rows = store.list_active(tenant_id=scope[3], user_id=scope[4], limit=300)
    return rows, (scope, {r["id"]: row_digest(r) for r in rows})


def _fts_digest(fts):
    state, rows = fts
    return state, {row["id"]: row_digest(row) for row in rows}


async def local_recall(
    registry, encoder, token, store, config, query, limit, *, _binding=None, _delivery=None, _audit=None
):
    from .project_memory import _annotate_source_claims

    def guard():
        return registry.delivery_guard(token, store, None, None, lock_deadline=time.monotonic() + 0.2)

    with guard() as view:
        rows, before = _snapshot(store, view.scope)
        passages = [(r["id"], r["fact_claim"]) for r in rows]
    reason = "NO_CANDIDATES"
    diagnostic = {} if _audit is not None else None
    scores = None
    if passages:
        try:
            pairs = await asyncio.to_thread(encoder.scores, query, passages)
            reason = "LOCAL_BUSY"
            if pairs is not None:
                checked = _checked_scores(pairs, set(before[1]))
                if checked.keys() != before[1].keys():
                    raise ValueError("INCOMPLETE_SCORES")
                ordered = sorted(checked.items(), key=lambda p: (-p[1], p[0]))
                scores = tuple(ordered[: limit * 4])
                reason = None
        except Exception:
            reason = "LOCAL_UNAVAILABLE"

    # Never send stale IDs or scores into the ranker after an intervening write.
    with guard() as view:
        rows, current = _snapshot(store, view.scope)
        if current != before:
            scores, reason = None, "SNAPSHOT_CHANGED"
        binding = dict(tenant_id=view.scope[3], user_id=view.scope[4])
        fts = _project_fts(store, view.scope[3], view.scope[4], query, limit)
        result = _recall_from_authorized_rows(
            _fts=fts,
            _defer_touch=_delivery is not None,
            _audit=diagnostic,
            config=config,
            store=store,
            **binding,
            query=query,
            limit=limit,
            rows=rows,
            semantic_scores=scores,
            strong_terms_only=scores is not None,
            verify_source=False,
        )
        _annotate_source_claims(store, binding, result)
        result["source_verification"] = "not_checked"
        result["semantic"] = dict(
            state="used" if scores else "fallback",
            reason=reason,
            provider="local_onnx",
            model="multilingual-e5-small@761b726d" if encoder.model == MODEL else encoder.model,
            dimension=384,
            sent_requests=0,
        )
        if _delivery is not None:
            _delivery.capture(_binding, store, result, candidates=(current, query, limit, _fts_digest(fts)))
    # Keep even the diagnostic private until the exit credential check succeeds.
    if diagnostic is not None:
        ranks = {mid: n for n, (mid, _) in enumerate(ordered, 1)} if scores else {}
        for mid, entry in diagnostic["rows"].items():
            rank = ranks.get(mid)
            entry["vector_rank"] = rank
            if rank is not None and rank > limit * 4:
                entry["vector"] = "below_vector_limit"
            elif rank is None and scores:
                entry["vector"] = "outside_scan"
        diagnostic["semantic_reason"] = reason
        _audit.update(diagnostic)
    return result
