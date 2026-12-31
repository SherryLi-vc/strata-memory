"""Progressive Recall Funnel (2.0 + 3.0 multi-signal rerank).

L0 used to be prepended with a hardcoded score of 1.0, ahead of the ranked
list, so ``limit`` only trimmed hybrid hits. Every active row now competes
on query relevance. ``limit`` is applied to that single list. ``include_l0``
drops the L0 layer from the candidate pool when false.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import sqlite3
import stat
from typing import Any, Optional

from ..config import Config, EmbeddingConfig, truth_db_path
from ..embedder_stamp import identity_for, incompatibility, mismatch_fix, mismatch_message, stamp_path
from ..embedding import EmbeddingProvider, e5
from ..embedding.local import LocalEmbeddingProvider, query_vector
from ..governance import CBTMiddleware, ToolError, success_payload
from ..governance.source_pointer import (
    COMPLETE_POINTER_WARNING,
    detect_pointer_staleness,
    extract_pointer_fields,
    is_complete_pointer,
    row_provenance,
    source_rev_short,
)
from ..ops.rebuild import strata_rebuild_index
from ..pipeline.lexical import fts_or_query, lexical_scores, squash_lexical
from ..pipeline.scoring_signals import _recall_rank_key, multi_signal_score
from ..storage.episode_dependencies import available
from ..storage.sqlite_vectors import SqliteVectorStore
from ..storage.truth_store import TruthStore

_CANDIDATE_LIMIT = 300

_RELEVANCE_FLOOR = 0.05


def _hybrid_relevance(lex_norm: float, vsim: Optional[float], config: Config) -> float:
    if lex_norm > 0 and vsim is not None:
        return config.fusion.lexical_weight * lex_norm + config.fusion.vector_weight * vsim
    if lex_norm > 0:
        return lex_norm
    if vsim is not None:
        return config.fusion.vector_weight * vsim
    return 0.0


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 3)


# Appended to a card summary that was cut short; expand_memory_detail returns the full text.
TRUNCATION_MARK = " …[truncated]"
_SUMMARY_FROM_CLAIM = 240
_SUMMARY_MAX = 400


def _card_summary(row: dict[str, Any], cbt: CBTMiddleware, config: Config) -> tuple[str, bool]:
    """Card summary and whether it was cut short."""
    claim = row.get("fact_claim") or ""
    stored = row.get("summary") or ""
    if stored:
        # The write path cuts long claims to 237 chars + "..." (or 240 chars after redaction).
        body = stored.removesuffix("...")
        truncated = stored != claim and len(claim) > len(body)
        summary = body if truncated else stored
    else:
        summary = claim[:_SUMMARY_FROM_CLAIM]
        truncated = len(claim) > _SUMMARY_FROM_CLAIM
    if row.get("is_negative_schema") and config.cbt.enabled and config.cbt.mode == "passive":
        summary = cbt.defusion_frame(summary)
    limit = _SUMMARY_MAX - len(TRUNCATION_MARK)
    if len(summary) > _SUMMARY_MAX:
        summary, truncated = summary[:limit], True
    if truncated:
        summary = summary.rstrip() + TRUNCATION_MARK
    return summary, truncated


def vector_notice(backend: str, skipped: str) -> str:
    if skipped or backend != "hashing":
        return ""
    return "Hash-based vectors are not semantic."


async def recall_context(
    *,
    config: Config,
    store: TruthStore,
    embed_provider: Optional[EmbeddingProvider],
    chroma: Optional[SqliteVectorStore],
    user_id: str,
    query: str,
    tenant_id: str = "",
    session_id: str = "",
    limit: int = 8,
    include_l0: bool = True,
    context_depth: str = "deep",
    current_turn_only: bool = False,
    verify_source: bool = True,
    _audit: dict | None = None,
) -> dict[str, Any]:
    if _audit is not None and (type(_audit) is not dict or _audit):
        raise ValueError("INVALID_AUDIT_TARGET")
    fts_state = vector_state = "not_requested" if context_depth == "shallow" else "unavailable"
    # Deep responses expose these weights even if no candidate survives.
    # Reject invalid configuration before retrieval/touch, rather than emitting NaN.
    if not all(math.isfinite(w) for w in (config.fusion.lexical_weight, config.fusion.vector_weight)):
        raise ToolError(
            "NONFINITE_RANKING_CONFIG",
            "Recall fusion weights must be finite.",
            fix="Set finite lexical_weight and vector_weight values.",
        )
    if not user_id or not str(user_id).strip():
        raise ToolError(
            "MISSING_USER_ID",
            "user_id is required.",
            fix="Pass user_id for principal isolation.",
        )
    if not query or not str(query).strip():
        raise ToolError(
            "MISSING_QUERY",
            "query is required for progressive recall.",
            fix="Pass a short intent query, e.g. 'coding IDE preferences'.",
        )

    tenant_id = tenant_id or config.tenant_id or ""
    limit = max(1, min(int(limit), 20))
    shallow = context_depth == "shallow"
    cbt = CBTMiddleware(
        enabled=config.cbt.enabled,
        cooling_hours=config.cbt.cooling_hours,
    )
    filter_log: list[dict[str, str]] = []

    rows = store.list_active(
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        include_scratch=bool(session_id),
        limit=_CANDIDATE_LIMIT,
    )
    # Only the newest _CANDIDATE_LIMIT active rows are scanned; say so when there may be more.
    scan_limit_reached = len(rows) >= _CANDIDATE_LIMIT
    by_id: dict[str, dict[str, Any]] = {row["id"]: row for row in rows}

    vector_ids: list[str] = []
    fts_ids: list[str] = []
    vector_sim: dict[str, float] = {}
    vector_skipped = ""
    warnings: list[str] = []

    if not shallow:
        or_query = fts_or_query(query)
        if or_query:
            try:
                fres = store.fts_search(
                    query,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    limit=max(limit * 4, 20),
                    fts_query=or_query,
                    **({"_strict": True} if _audit is not None else {}),
                )
                fts_ids = [row["id"] for row in fres]
                fts_state = "measured"
            except Exception:
                fts_ids = []

        if embed_provider and chroma:
            try:
                vector_count = chroma.count()
            except Exception:
                vector_count = 0
                vector_skipped = "VECTOR_COUNT_UNAVAILABLE"
                warnings.append("Vector index size unavailable. Results are lexical only.")
            probe = None
            if vector_count:
                ident = identity_for(config.embedding, embed_provider)
                problem = incompatibility(chroma.persist_dir, ident, vector_count=vector_count)
                # An installed library is only a prediction. A cold restart may
                # resolve to the same explicitly allowed fallback as the rebuild.
                if (
                    problem == "EMBEDDER_MISMATCH"
                    and ident["provider"] == "local"
                    and isinstance(embed_provider, LocalEmbeddingProvider)
                    and embed_provider.may_fall_back_to_hash
                    and incompatibility(chroma.persist_dir, {**ident, "backend": "hashing"}, vector_count=vector_count)
                    is None
                ):
                    await embed_provider.prepare_backend()
                    ident = identity_for(config.embedding, embed_provider)
                    problem = incompatibility(chroma.persist_dir, ident, vector_count=vector_count)
                if problem == "EMBEDDER_UNSTAMPED":
                    # Index from before stamps existed (upgrade from main). Its
                    # embedder is unknown, so do not mix vectors; keep recall
                    # working on the lexical path until a rebuild stamps it.
                    vector_skipped = problem
                    warnings.append(
                        "Vector recall skipped: the index has no embedder stamp (upgraded from an older "
                        "version). Results are lexical only. Run strata_rebuild_index(confirm=true) once "
                        "to restore semantic recall."
                    )
                elif problem:
                    raise ToolError(
                        problem,
                        mismatch_message(problem, ident),
                        fix=mismatch_fix(),
                        retry_safe=True,
                    )
                elif ident["backend"] not in e5.PROFILES.values():
                    probe = await embed_provider.embed(query)
            if not vector_skipped:
                try:
                    qvec = probe if probe is not None else await query_vector(embed_provider, query)
                    # Lazy model loading can change the backend during embed().
                    # A matching dimension alone cannot make two vector spaces compatible.
                    actual = identity_for(config.embedding, embed_provider)
                    if vector_count:
                        problem = incompatibility(chroma.persist_dir, actual, vector_count=vector_count)
                        if problem:
                            raise ToolError(
                                problem, mismatch_message(problem, actual), fix=mismatch_fix(), retry_safe=True
                            )
                    notice = vector_notice(actual["backend"], vector_skipped)
                    if notice:
                        warnings.append(notice)
                    # An empty tenant is the default tenant, not a wildcard (H2).
                    where: dict[str, Any] = {"$and": [{"user_id": user_id}, {"tenant_id": tenant_id}]}
                    metric = {"adjusted_dot": True} if actual["backend"] in e5.PROFILES.values() else {}
                    if actual["backend"] == "hashing" and not any(qvec):
                        # No supported tokens or complete signed-hash cancellation.
                        vector_skipped = "HASH_NO_SIGNAL"
                        warnings.append("Hash query has no usable features. Results are lexical only.")
                        vres = []
                    else:
                        vres = chroma.query(query_embedding=qvec, top_k=limit * 4, where=where, **metric)
                    for hit in vres:
                        mid = hit.get("id")
                        if type(mid) is not str or not mid.strip() or mid in vector_sim:
                            raise ValueError("INVALID_VECTOR_RESULT")
                        vector_ids.append(mid)
                        raw = hit.get("distance")
                        # Missing is not a perfect match. Keep non-finite rejection in the R2 gate.
                        distance = float(raw) if type(raw) in (int, float) else float("nan")
                        # Preserve invalid numeric provenance until candidate exclusion;
                        # min/max would otherwise turn NaN into a plausible similarity.
                        vector_sim[mid] = (
                            max(0.0, min(1.0, 1.0 - distance)) if math.isfinite(distance) else float("nan")
                        )
                    if not vector_skipped:
                        vector_state = "measured"
                except ToolError:
                    raise
                except Exception:
                    vector_ids = []
                    vector_sim.clear()
                    vector_skipped = "VECTOR_QUERY_UNAVAILABLE"
                    warnings.append("Vector query unavailable. Results are lexical only.")

    # A row may have expired or been withdrawn during embedding. Only
    # expand the pool from complete batches and a fresh scoped truth snapshot.
    by_id = store._current_recall_rows(
        [*by_id, *fts_ids, *vector_ids], tenant_id=tenant_id, user_id=user_id, session_id=session_id
    )
    return _finish_recall(
        config=config,
        store=store,
        user_id=user_id,
        query=query,
        tenant_id=tenant_id,
        session_id=session_id,
        limit=limit,
        include_l0=include_l0,
        current_turn_only=current_turn_only,
        verify_source=verify_source,
        shallow=shallow,
        cbt=cbt,
        filter_log=filter_log,
        by_id=by_id,
        vector_sim=vector_sim,
        vector_ids=vector_ids,
        fts_ids=fts_ids,
        vector_skipped=vector_skipped,
        warnings=warnings,
        scan_limit_reached=scan_limit_reached,
        audit=_audit,
        channels=(fts_state, vector_state),
        strong_terms_only=bool(vector_sim) and getattr(embed_provider, "backend", "") in e5.PROFILES.values(),
    )


def _finish_recall(
    *,
    config,
    store,
    user_id,
    query,
    tenant_id,
    session_id,
    limit,
    include_l0,
    current_turn_only,
    verify_source,
    shallow,
    cbt,
    filter_log,
    by_id,
    vector_sim,
    vector_ids,
    fts_ids,
    vector_skipped,
    warnings,
    scan_limit_reached,
    strong_terms_only=False,
    audit=None,
    channels=None,
    defer_touch=False,
):
    candidates: list[dict[str, Any]] = []
    for row in by_id.values():
        # SoT is authoritative for scope: lexical and vector paths both filter
        # tenant only when it is non-empty, so enforce an exact match here.
        if (row.get("tenant_id") or "") != tenant_id or row.get("user_id") != user_id:
            continue
        if row.get("status") != "active":
            continue
        if not include_l0 and row.get("layer") == "L0":
            filter_log.append({"id": row["id"], "reason": "include_l0_false"})
            continue
        if current_turn_only and row.get("layer") == "L0":
            filter_log.append({"id": row["id"], "reason": "current_turn_skips_l0"})
            continue
        if row.get("is_scratch") and row.get("session_id") != session_id:
            continue
        if current_turn_only and session_id:
            if row.get("session_id") and row.get("session_id") != session_id:
                filter_log.append({"id": row["id"], "reason": "not_current_session"})
                continue
        if shallow and row.get("layer") not in {"L0", "scratch"}:
            continue
        if row.get("is_negative_schema") and config.cbt.enabled and config.cbt.mode == "active":
            continue
        candidates.append(row)

    lexical = lexical_scores(
        query,
        [(row["id"], f"{row.get('fact_claim') or ''} {row.get('summary') or ''}") for row in candidates],
        **({"strong_terms_only": True} if strong_terms_only else {}),
    )

    audit_rows = [] if audit is not None else None
    ranked: list[tuple[tuple[float, float, str], dict[str, Any]]] = []
    for row in candidates:
        raw_lex = float(lexical.get(row["id"], 0.0))
        if not math.isfinite(raw_lex):
            filter_log.append({"id": row["id"], "reason": "nonfinite_score"})
            continue
        lex_norm = squash_lexical(raw_lex)
        vsim = vector_sim.get(row["id"])
        relevance = _hybrid_relevance(lex_norm, vsim, config)
        # Reject before the legacy scorer's clamp can conceal NaN/Infinity.
        if not math.isfinite(relevance):
            filter_log.append({"id": row["id"], "reason": "nonfinite_score"})
            continue
        if relevance < _RELEVANCE_FLOOR:
            filter_log.append({"id": row["id"], "reason": "below_relevance"})
            continue

        final, breakdown = multi_signal_score(row, rrf_score=raw_lex, relevance=relevance)
        if session_id and row.get("session_id") == session_id and not row.get("is_scratch"):
            final *= 1.15
            breakdown["session_boost"] = 1.15
        if not math.isfinite(final):
            filter_log.append({"id": row["id"], "reason": "nonfinite_score"})
            continue
        if audit_rows is not None:
            audit_rows.append((row["id"], float(relevance), float(final)))
        rank_key = _recall_rank_key(relevance, final, row["id"])
        breakdown["ranking_policy"] = "relevance_first_v1"
        breakdown["secondary_score"] = round(final, 4)
        breakdown["relevance"] = round(relevance, 4)
        breakdown["lexical"] = round(raw_lex, 4)
        breakdown["why"] = _why_selected(breakdown, row)
        breakdown["final"] = round(relevance, 4)
        summary, summary_truncated = _card_summary(row, cbt, config)
        card = {
            "id": row["id"],
            "summary": summary,
            "summary_truncated": summary_truncated,
            "memory_type": row["memory_type"],
            "layer": row["layer"],
            "score": round(relevance, 4),
            "score_breakdown": breakdown,
            "is_negative_schema": bool(row.get("is_negative_schema")),
            "entity": row.get("entity") or None,
            "supersedes_id": row.get("supersedes_id") or None,
        }
        card.update(_pointer_card_fields(row, verify_source=verify_source))
        ranked.append((rank_key, card))

    ranked.sort(key=lambda item: item[0])
    for _score, card in ranked[limit:]:
        filter_log.append({"id": card["id"], "reason": "below_top_k"})
    selected = [card for _score, card in ranked[:limit]]

    max_tokens = config.l0_token_budget if shallow else config.l0_token_budget + config.l2_token_budget
    trimmed: list[dict[str, Any]] = []
    used = 0
    waterline_dropped = 0
    for card in selected:
        cost = _estimate_tokens(card["summary"])
        if used + cost > max_tokens:
            filter_log.append({"id": card["id"], "reason": "token_waterline"})
            waterline_dropped += 1
            continue
        trimmed.append(card)
        used += cost

    if audit_rows is not None:
        from ..algorithms.fusion_audit import replay

        diagnostic = replay(
            candidates,
            lexical,
            fts_ids,
            vector_sim,
            channels,
            audit_rows,
            ranked,
            filter_log,
            limit,
            max_tokens,
            trimmed,
            used,
            _estimate_tokens,
        )
    if not defer_touch:
        for card in trimmed:
            store.touch(card["id"])

    store.audit(
        "recall_context",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        target=user_id,
        # Do not keep the query text: it is user content that forget cannot reach (N5).
        summary=f"q_len={len(query)} hits={len(trimmed)} tokens~{used}",
    )

    payload: dict[str, Any] = {
        "query": query,
        "hits": trimmed,
        "hit_count": len(trimmed),
        "token_estimate": used,
        "mode": "shallow" if shallow else "deep",
        "include_l0": bool(include_l0),
        "filtered": filter_log[:30],
        "note": (
            "Summaries only. Call expand_memory_detail(id) for full text."
            if shallow
            else "Progressive disclosure: id+summary+score+score_breakdown. Call expand_memory_detail for full detail."
        ),
    }
    truncation = {
        "scan_limit": _CANDIDATE_LIMIT,
        "scan_limit_reached": scan_limit_reached,
        "token_waterline_dropped": waterline_dropped,
        "summaries_truncated": sum(1 for card in trimmed if card["summary_truncated"]),
    }
    payload["truncated"] = bool(
        truncation["scan_limit_reached"] or truncation["token_waterline_dropped"] or truncation["summaries_truncated"]
    )
    payload["truncation"] = truncation
    if not shallow:
        # Diagnostics must not reveal stale, policy-hidden or out-of-scope IDs.
        visible = {row["id"] for row in candidates}
        payload["fusion"] = {
            "vector_hits": len(visible.intersection(vector_ids)),
            "fts_hits": len(visible.intersection(fts_ids)),
            "lexical_weight": config.fusion.lexical_weight,
            "vector_weight": config.fusion.vector_weight,
            "rerank": "relevance_first_v1",
        }
        if vector_skipped:
            payload["fusion"]["vector_skipped"] = vector_skipped
    if warnings:
        payload["warnings"] = warnings
    message = (
        f"Shallow recall: {len(trimmed)} cards."
        if shallow
        else f"Recall funnel returned {len(trimmed)} cards (~{used} tokens)."
    )
    result = success_payload(payload, message=message)
    if audit_rows is not None:
        audit.update(diagnostic)
    return result


def _why_selected(breakdown: dict[str, Any], row: dict[str, Any]) -> str:
    parts = []
    if breakdown.get("relevance", 0) >= 0.5:
        parts.append("high relevance")
    if breakdown.get("recency", 0) >= 0.7:
        parts.append("recent (secondary tie-break)")
    if breakdown.get("importance", 0) >= 0.7:
        parts.append("important (secondary tie-break)")
    if breakdown.get("usage_boost", 0) >= 0.3:
        parts.append("frequently accessed (secondary tie-break)")
    if row.get("layer") == "L0" and breakdown.get("relevance", 0) >= 0.5:
        parts.append("core layer")
    if not parts:
        parts.append("matched query")
    return ", ".join(parts)


def expand_memory_detail(
    *,
    store: TruthStore,
    memory_id: str,
    user_id: str,
    tenant_id: str = "",
    config: Optional[Config] = None,
    verify_source: bool = True,
) -> dict[str, Any]:
    if not memory_id:
        raise ToolError(
            "MISSING_MEMORY_ID",
            "memory_id is required.",
            fix="Pass an id from recall_context hits.",
        )
    row = store.get_by_id(memory_id)
    if not row or not available(store, row):
        raise ToolError(
            "MEMORY_NOT_FOUND",
            f"No memory with id={memory_id!r}.",
            fix="Re-run recall_context and use an id from hits.",
            retry_safe=True,
        )
    if row["user_id"] != user_id:
        raise ToolError(
            "SCOPE_VIOLATION",
            "Memory does not belong to this user_id.",
            fix="Use the same user_id that owns the memory.",
            retry_safe=False,
        )
    tid = tenant_id or (config.tenant_id if config else "") or ""
    if (row.get("tenant_id") or "") != (tid or ""):
        if row.get("tenant_id") or tid:
            raise ToolError(
                "SCOPE_VIOLATION",
                "Memory tenant_id does not match.",
                fix="Pass the correct tenant_id.",
                retry_safe=False,
            )

    store.touch(memory_id)
    detail = row.get("detail") or row.get("fact_claim") or ""
    MAX_DETAIL = 4000
    truncated = len(detail) > MAX_DETAIL
    if truncated:
        detail = detail[:MAX_DETAIL] + "\n\n[truncated at 4000 chars]"

    if row.get("is_negative_schema") and config and config.cbt.enabled:
        cbt = CBTMiddleware(enabled=True)
        detail = cbt.defusion_frame(detail)

    store.audit(
        "expand_memory_detail",
        tenant_id=tid,
        user_id=user_id,
        target=memory_id,
        summary=f"expanded chars={len(detail)}",
    )

    payload = {
        "memory_id": memory_id,
        "memory_type": row["memory_type"],
        "layer": row["layer"],
        "fact_claim": row["fact_claim"],
        "detail": detail,
        "summary": row.get("summary"),
        "confidence": row.get("confidence"),
        "importance": row.get("importance"),
        "is_negative_schema": bool(row.get("is_negative_schema")),
        "context_tags": row.get("context_tags"),
        "entity": row.get("entity"),
        "supersedes_id": row.get("supersedes_id"),
        "superseded_by": row.get("superseded_by"),
        "authority": row.get("authority"),
        "sensitivity": row.get("sensitivity"),
        "ttl_days": row.get("ttl_days"),
        "validator_kind": row.get("validator_kind"),
        "provenance": row.get("provenance"),
        "created_at": row.get("created_at"),
        "truncated": truncated,
        "tokens_approx": _estimate_tokens(detail),
    }
    payload.update(_pointer_expand_fields(row, verify_source=verify_source))
    return success_payload(
        payload,
        message="Full detail loaded under progressive disclosure.",
    )


def _pointer_card_fields(row: dict[str, Any], *, verify_source: bool = True) -> dict[str, Any]:
    fields = extract_pointer_fields(row_provenance(row))
    complete = is_complete_pointer(fields)
    warning = None
    if complete and verify_source:
        try:
            warning = detect_pointer_staleness(
                source_repo=fields.get("source_repo"),
                source_path=fields.get("source_path"),
                source_rev=fields.get("source_rev"),
            )
        except Exception:
            warning = None
        if warning and warning != COMPLETE_POINTER_WARNING:
            warning = None
    out: dict[str, Any] = {
        "source_path": fields.get("source_path"),
        "source_rev_short": source_rev_short(fields.get("source_rev")),
        "pointer_missing": not complete,
    }
    if warning:
        out["pointer_warning"] = warning
    return out


def _pointer_expand_fields(row: dict[str, Any], *, verify_source: bool = True) -> dict[str, Any]:
    fields = extract_pointer_fields(row_provenance(row))
    complete = is_complete_pointer(fields)
    out: dict[str, Any] = {
        "source_repo": fields.get("source_repo"),
        "source_path": fields.get("source_path"),
        "source_rev": fields.get("source_rev"),
        "source_anchor": fields.get("source_anchor"),
        "source_kind": fields.get("source_kind"),
        "source_logic_key": fields.get("source_logic_key"),
        "source_rev_short": source_rev_short(fields.get("source_rev")),
        "pointer_missing": not complete,
    }
    if complete and verify_source:
        try:
            warning = detect_pointer_staleness(
                source_repo=fields.get("source_repo"),
                source_path=fields.get("source_path"),
                source_rev=fields.get("source_rev"),
            )
        except Exception:
            warning = None
        if warning == COMPLETE_POINTER_WARNING:
            out["pointer_warning"] = warning
    return out


def _checked_scores(pairs: tuple, authorized_ids: set[str]) -> dict[str, float]:
    """Only scores for authorized rows may enter the final ranking."""
    invalid = "INVALID_INTERNAL_SEMANTIC_SCORES"
    if type(pairs) is not tuple:
        raise ValueError(invalid)
    result = {}
    for pair in pairs:
        if type(pair) is not tuple or len(pair) != 2:
            raise ValueError(invalid)
        mid, score = pair
        # Check the range before floating-point conversion, including huge ints.
        if (
            type(mid) is not str
            or not mid.strip()
            or mid not in authorized_ids
            or mid in result
            or type(score) not in (int, float)
            or not 0 <= score <= 1
        ):
            raise ValueError(invalid)
        result[mid] = score
    return result


def _project_fts(store, tenant_id, user_id, query, limit):
    expression = fts_or_query(query)
    if not expression:
        return "not_requested", []
    try:
        rows = store.fts_search(
            query,
            tenant_id=tenant_id,
            user_id=user_id,
            limit=max(limit * 4, 20),
            fts_query=expression,
            _strict=True,
        )
    except sqlite3.OperationalError:
        return "unavailable", []
    return "measured", rows


def _recall_from_authorized_rows(
    *,
    config,
    store,
    tenant_id,
    user_id,
    query,
    limit,
    rows,
    semantic_scores,
    verify_source=False,
    strong_terms_only=False,
    _audit=None,
    _fts=None,
    _defer_touch=False,
):
    """Synchronous core for a held delivery guard; no model or arbitrary ID fetch."""
    if not all(math.isfinite(w) for w in (config.fusion.lexical_weight, config.fusion.vector_weight)):
        raise ToolError(
            "NONFINITE_RANKING_CONFIG", "Recall weights must be finite.", fix="Configure finite fusion weights."
        )
    by_id = {row["id"]: row for row in rows}
    vector_sim = {} if semantic_scores is None else _checked_scores(semantic_scores, set(by_id))
    fts_state, matches = _fts if _fts is not None else _project_fts(store, tenant_id, user_id, query, limit)
    fts_ids = []
    for row in matches:
        # FTS can extend the vector scan under the same authorization guard.
        fts_ids.append(row["id"])
        by_id.setdefault(row["id"], row)
    return _finish_recall(
        config=config,
        store=store,
        user_id=user_id,
        query=query,
        tenant_id=tenant_id,
        session_id="",
        limit=limit,
        include_l0=True,
        current_turn_only=False,
        verify_source=verify_source,
        shallow=False,
        cbt=CBTMiddleware(enabled=config.cbt.enabled, cooling_hours=config.cbt.cooling_hours),
        filter_log=[],
        by_id=by_id,
        vector_sim=vector_sim,
        vector_ids=list(vector_sim),
        fts_ids=fts_ids,
        vector_skipped="",
        warnings=[],
        scan_limit_reached=len(rows) >= _CANDIDATE_LIMIT,
        strong_terms_only=strong_terms_only,
        audit=_audit,
        defer_touch=_defer_touch,
        channels=(fts_state, "measured" if semantic_scores is not None else "unavailable"),
    )


_OFFLINE_RECEIPT_NAME = "offline_freshness.json"
_OFFLINE_RECEIPT_VERSION = 1
_OFFLINE_METADATA_MAX_BYTES = 4096
# Normal recall touches these fields. They are deliberately not index inputs.
_OFFLINE_TOUCH_FIELDS = frozenset({"usage_count", "last_accessed", "updated_at"})


def _offline_reject() -> None:
    raise ValueError("OFFLINE_UNAVAILABLE")


def _offline_validate(config, store, chroma, user_id, mode, query, limit, rebuild, confirm) -> None:
    """Validate handles and flags before model loading or any companion write."""
    if type(config) is not Config or config.mode != "personal" or config.storage_backend != "sqlite":
        _offline_reject()
    if config.tenant_id != "" or type(config.palace_path) is not str:
        _offline_reject()
    palace = config.palace_path
    from pathlib import Path

    path = Path(palace)
    if not path.is_absolute() or type(store) is not TruthStore or type(chroma) is not SqliteVectorStore:
        _offline_reject()
    if store.db_path != truth_db_path(path) or chroma.persist_dir != path / "l2_vector":
        _offline_reject()
    if type(user_id) is not str or not user_id.strip():
        _offline_reject()
    if type(mode) is not str or mode not in {"lexical", "hash", "e5"}:
        _offline_reject()
    if query is not None and (type(query) is not str or not query.strip() or len(query) > 2000):
        _offline_reject()
    if type(limit) is not int or not 1 <= limit <= 20:
        _offline_reject()
    if type(rebuild) is not bool or type(confirm) is not bool:
        _offline_reject()
    # Confirmation is meaningful only for one explicit vector rebuild, never a
    # diagnosis/query and never a latent setting for a later invocation.
    if rebuild:
        if not confirm or query is not None or mode == "lexical":
            _offline_reject()
    elif confirm:
        _offline_reject()


def _offline_local(config: Config, mode: str) -> tuple[Config, LocalEmbeddingProvider]:
    """Per-call settings cannot mutate or resolve the caller's saved provider."""
    local = config.model_copy(deep=True)
    model = "hashing" if mode == "hash" else e5.SYMMETRIC
    local.embedding = EmbeddingConfig(
        provider="local", model=model, base_url="", api_key="", dimension=384, mode="local"
    )
    provider = LocalEmbeddingProvider(model=model, base_url="", api_key="", dimension=384)
    return local, provider


async def _offline_prepare(local: Config, provider: LocalEmbeddingProvider, mode: str) -> dict | None:
    expected_backend = "hashing" if mode == "hash" else e5.PROFILES[e5.SYMMETRIC]
    expected = {
        "provider": "local",
        "model": "hashing" if mode == "hash" else e5.SYMMETRIC,
        "dimension": 384,
        "backend": expected_backend,
    }
    try:
        # In particular this resolves env-forced hashing before a destructive E5
        # rebuild. Only the pinned local directory loader can satisfy E5.
        await provider.prepare_backend()
        ident = identity_for(local.embedding, provider)
    except asyncio.CancelledError:
        raise
    except Exception:
        return None
    return ident if ident == expected else None


def _offline_rows(store: TruthStore, user_id: str, *, single_owner: bool) -> list[dict[str, Any]]:
    rows = store.iter_for_index(user_id=None if single_owner else user_id)
    if type(rows) is not list:
        _offline_reject()
    for row in rows:
        if type(row) is not dict or (row.get("tenant_id") or "") != "" or row.get("user_id") != user_id:
            # A full personal rebuild would otherwise destroy another owner's rows.
            _offline_reject()
    eligible = [row for row in rows if not row.get("is_negative_schema")]
    if any(type(row.get("id")) is not str or not row["id"] for row in eligible):
        _offline_reject()
    return sorted(eligible, key=lambda row: row["id"])


def _offline_digest(rows: list[dict[str, Any]], *, mode: str, ident: dict, user_id: str) -> str:
    # IDs and text occur only inside this one-way digest, never in the receipt.
    # Include all source/filter fields except the three normal touch mutations;
    # this also covers future relevant metadata without enumerating text fields.
    sources = [{key: value for key, value in row.items() if key not in _OFFLINE_TOUCH_FIELDS} for row in rows]
    bound = {
        "version": _OFFLINE_RECEIPT_VERSION,
        "mode": mode,
        "identity": ident,
        "user_id": user_id,
        "sources": sources,
    }
    encoded = json.dumps(bound, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _offline_receipt_path(chroma: SqliteVectorStore):
    return chroma.persist_dir / _OFFLINE_RECEIPT_NAME


def _offline_unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """JSON objects with duplicate members are ambiguous, even when values agree."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("OFFLINE_DUPLICATE_JSON_KEY")
        result[key] = value
    return result


def _offline_read_json(path) -> Any | None:
    """Read one bounded regular metadata file without following a symbolic link."""
    fd = None
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _OFFLINE_METADATA_MAX_BYTES:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            fd = None
            opened = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or opened.st_size > _OFFLINE_METADATA_MAX_BYTES
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
            ):
                return None
            raw = stream.read(_OFFLINE_METADATA_MAX_BYTES + 1)
            if len(raw) > _OFFLINE_METADATA_MAX_BYTES:
                return None
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_offline_unique_object)
    except (OSError, UnicodeError, ValueError, TypeError):
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _offline_read_stamp(persist_dir, ident: dict) -> dict | None:
    """The controlled SDK requires exact stamp fields, JSON types and values."""
    data = _offline_read_json(stamp_path(persist_dir))
    if type(data) is not dict or set(data) != {"provider", "model", "dimension", "backend"}:
        return None
    if any(type(data[key]) is not str for key in ("provider", "model", "backend")):
        return None
    if type(data["dimension"]) is not int:
        return None
    return data if data == ident else None


def _offline_read_receipt(path) -> dict | None:
    data = _offline_read_json(path)
    if type(data) is not dict or set(data) != {"version", "digest"}:
        return None
    if type(data["version"]) is not int or data["version"] != _OFFLINE_RECEIPT_VERSION:
        return None
    digest = data["digest"]
    if type(digest) is not str or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return None
    return data


def _offline_write_receipt(path, digest: str) -> None:
    """Publish one small regular file atomically; never expose source material."""
    temporary = path.with_name(path.name + ".tmp")
    fd = None
    try:
        temporary.unlink(missing_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temporary, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = None
            json.dump({"version": _OFFLINE_RECEIPT_VERSION, "digest": digest}, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if fd is not None:
            os.close(fd)
        temporary.unlink(missing_ok=True)


def _offline_fresh(config, store, chroma, *, user_id: str, mode: str, ident: dict) -> bool:
    """A receipt is usable only with the exact stamp, count and current source."""
    del config  # The explicit handle checks have already bound config to both stores.
    try:
        rows = _offline_rows(store, user_id, single_owner=False)
        digest = _offline_digest(rows, mode=mode, ident=ident, user_id=user_id)
        receipt = _offline_read_receipt(_offline_receipt_path(chroma))
        if receipt is None or not hmac.compare_digest(receipt["digest"], digest):
            return False
        count = chroma.count()
        if type(count) is not int or count != len(rows) or _offline_read_stamp(chroma.persist_dir, ident) is None:
            return False
        return incompatibility(chroma.persist_dir, ident, vector_count=count) is None
    except Exception:
        # Missing, malformed and unreadable companions are stale, not semantic.
        return False


async def _offline_recall(config, store, chroma, provider, *, user_id, query, limit):
    return await recall_context(
        config=config,
        store=store,
        embed_provider=provider,
        chroma=chroma,
        user_id=user_id,
        tenant_id="",
        session_id="",
        query=query,
        limit=limit,
        include_l0=False,
        context_depth="deep",
        verify_source=False,
    )


async def _offline_lexical(config, store, *, user_id, query, limit):
    # None for both vector arguments is intentional: fallbacks never read old vectors.
    return await _offline_recall(config, store, None, None, user_id=user_id, query=query, limit=limit)


async def _offline_rebuild(local, store, chroma, provider, *, user_id, mode, ident) -> bool:
    rows = _offline_rows(store, user_id, single_owner=True)
    before = _offline_digest(rows, mode=mode, ident=ident, user_id=user_id)
    receipt = _offline_receipt_path(chroma)
    # Assets and ownership have been checked. Invalidate before reset/stamp removal.
    receipt.unlink(missing_ok=True)
    result = await strata_rebuild_index(
        config=local, store=store, embed_provider=provider, chroma=chroma, confirm=True, tenant_id=""
    )
    if type(result) is not dict or result.get("status") != "ok":
        return False
    expected = len(rows)
    if (
        result.get("scope") != "all"
        or (result.get("tenant_id") or "") != ""
        or result.get("indexed") != expected
        or result.get("failed") != 0
        or result.get("vector_count") != expected
        or result.get("embedder") != ident
    ):
        return False
    try:
        after_rows = _offline_rows(store, user_id, single_owner=True)
        after = _offline_digest(after_rows, mode=mode, ident=ident, user_id=user_id)
        count = chroma.count()
        if (
            after != before
            or len(after_rows) != expected
            or count != expected
            or _offline_read_stamp(chroma.persist_dir, ident) is None
            or incompatibility(chroma.persist_dir, ident, vector_count=count) is not None
        ):
            return False
        _offline_write_receipt(receipt, after)
    except asyncio.CancelledError:
        raise
    except Exception:
        return False
    # Publication itself is checked before reporting a usable rebuild.
    return _offline_fresh(local, store, chroma, user_id=user_id, mode=mode, ident=ident)


async def offline_index(
    *,
    config: Config,
    store: TruthStore,
    chroma: SqliteVectorStore,
    user_id: str,
    mode: str,
    query: str | None = None,
    limit: int = 5,
    rebuild: bool = False,
    confirm: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Use an explicitly selected offline index for a private personal palace.

    ``rebuild=True`` is destructive only to ``l2_vector`` and additionally
    requires ``confirm=True``, no query, and hash/e5 mode. The caller must have
    exclusive personal use of the already-open canonical handles. Hash and E5
    are different vector spaces; selecting one never changes another client's
    persisted or in-memory configuration.
    """
    try:
        _offline_validate(config, store, chroma, user_id, mode, query, limit, rebuild, confirm)
        if mode == "lexical":
            if query is None:
                return "ready", None
            return "lexical", await _offline_lexical(config, store, user_id=user_id, query=query, limit=limit)

        local, provider = _offline_local(config, mode)
        ident = await _offline_prepare(local, provider, mode)
        if ident is None:
            if query is not None:
                return "fallback_assets", await _offline_lexical(
                    local, store, user_id=user_id, query=query, limit=limit
                )
            return "assets_unavailable", None

        if rebuild:
            rebuilt = await _offline_rebuild(local, store, chroma, provider, user_id=user_id, mode=mode, ident=ident)
            return ("rebuilt", None) if rebuilt else ("rebuild_required", None)

        if not _offline_fresh(local, store, chroma, user_id=user_id, mode=mode, ident=ident):
            if query is not None:
                return "fallback_index", await _offline_lexical(local, store, user_id=user_id, query=query, limit=limit)
            return "rebuild_required", None
        if query is None:
            return "ready", None
        if chroma.count() == 0:
            return "fallback_vector", await _offline_lexical(local, store, user_id=user_id, query=query, limit=limit)

        try:
            payload = await _offline_recall(local, store, chroma, provider, user_id=user_id, query=query, limit=limit)
        except ToolError as exc:
            if exc.code not in {"EMBEDDER_MISMATCH", "EMBEDDER_UNSTAMPED"}:
                raise
            return "fallback_index", await _offline_lexical(local, store, user_id=user_id, query=query, limit=limit)
        if type(payload) is not dict:
            _offline_reject()
        fusion = payload.get("fusion")
        if type(fusion) is not dict or fusion.get("vector_skipped"):
            # A skipped/zero-signal vector query is not a semantic result, even
            # if lexical ranking happened to return useful cards.
            return "fallback_vector", await _offline_lexical(local, store, user_id=user_id, query=query, limit=limit)
        # Touch changes are excluded by _offline_digest; every other source or
        # companion drift fails closed rather than returning the vector payload.
        if identity_for(local.embedding, provider) != ident or not _offline_fresh(
            local, store, chroma, user_id=user_id, mode=mode, ident=ident
        ):
            return "fallback_index", await _offline_lexical(local, store, user_id=user_id, query=query, limit=limit)
        return mode, payload
    except asyncio.CancelledError:
        raise
    except Exception:
        raise ValueError("OFFLINE_UNAVAILABLE") from None
