"""commit_memory pipeline — bulletproof write path (2.0 + 3.0 Slice C).

Flow:
  1. Quality Kernel (+ typed TTL/status/validator_kind defaults)
  2. Deterministic document-pointer validation
  3. CBT middleware
  4. Exact hash dedup (pointer-aware for complete pointers)
  5. Near-dup FTS → supersede version chain (disabled for complete pointers)
  6. Insert SoT with partitioned provenance
  7. Optional embed (vector metadata carries pointer keys)
"""

from __future__ import annotations

from typing import Any, Optional

from ..config import Config
from ..embedder_stamp import identity_for, mismatch_fix, mismatch_message, write_compatibility, write_stamp
from ..embedding import EmbeddingProvider, e5
from ..governance import CBTMiddleware, QualityKernel, ToolError, success_payload
from ..governance.secrets import redact_secrets
from ..governance.source_pointer import (
    collect_provided_pointer_params,
    extract_pointer_fields,
    is_complete_pointer,
    partition_write_provenance,
    pointer_metadata,
    reject_free_provenance,
    row_provenance,
    validate_write_pointers,
)
from ..storage.sqlite_vectors import SqliteVectorStore
from ..storage.truth_store import TruthStore


async def commit_memory(
    *,
    config: Config,
    store: TruthStore,
    embed_provider: Optional[EmbeddingProvider],
    chroma: Optional[SqliteVectorStore],
    user_id: str,
    memory_type: str,
    fact_claim: str,
    confidence_score: float,
    tenant_id: str = "",
    session_id: str = "",
    room: str = "general",
    context_tags: Optional[list[str]] = None,
    is_scratch: bool = False,
    importance: Optional[float] = None,
    entity: str = "",
    authority: str = "",
    sensitivity: str = "",
    supersede: bool = True,
    provenance: Optional[dict] = None,
    source_repo: Optional[str] = None,
    source_path: Optional[str] = None,
    source_rev: Optional[str] = None,
    source_anchor: Optional[str] = None,
    source_kind: Optional[str] = None,
    source_logic_key: Optional[str] = None,
    confirm_supersede: bool = False,
    supersedes_id: Optional[str] = None,
) -> dict[str, Any]:
    if not user_id or not str(user_id).strip():
        raise ToolError(
            "MISSING_USER_ID",
            "user_id is required for scope isolation.",
            fix="Pass user_id (stable principal id). Example: user_id='user_001'.",
        )

    reject_free_provenance(provenance)

    tenant_id = tenant_id or config.tenant_id or ""
    # Secrets: mask them before anything is validated, hashed, stored, embedded or audited,
    # unless on_secret=reject, in which case the Quality Kernel refuses the write below.
    secrets_redacted: dict[str, int] = {}
    if getattr(config, "on_secret", "redact") == "redact":
        fact_claim, secrets_redacted = redact_secrets(fact_claim)
    kernel = QualityKernel(min_confidence=getattr(config, "min_confidence", 0.4))
    verdict = kernel.validate(
        memory_type=memory_type,
        fact_claim=fact_claim,
        confidence_score=confidence_score,
        is_scratch=is_scratch,
        importance=importance,
    )
    verdict.raise_if_rejected()
    meta = verdict.metadata or {}

    pointer = collect_provided_pointer_params(
        source_repo=source_repo,
        source_path=source_path,
        source_rev=source_rev,
        source_anchor=source_anchor,
        source_kind=source_kind,
        source_logic_key=source_logic_key,
    )
    pointer = validate_write_pointers(memory_type=verdict.memory_type, pointer=pointer)
    complete = is_complete_pointer(pointer)

    cbt = CBTMiddleware(
        enabled=config.cbt.enabled and config.cbt.detect_distortions,
        cooling_hours=config.cbt.cooling_hours,
    )
    assessment = cbt.assess(verdict.fact_claim)
    claim = assessment.redacted_text or verdict.fact_claim
    content_hash = QualityKernel.content_hash(claim)

    requested_supersedes_id = (supersedes_id or "").strip() or None
    confirm_supersede = bool(confirm_supersede)

    if confirm_supersede and not complete:
        raise ToolError(
            "CONFIRM_SUPERSEDE_REQUIRES_POINTER",
            "confirm_supersede is only valid for writes that carry a complete document pointer.",
            fix="Provide a complete source_repo/source_path/source_rev pointer, or omit confirm_supersede.",
        )

    # Exact dedup
    existing = store.find_by_hash(tenant_id, user_id, content_hash)
    if existing and not complete:
        store.touch(existing["id"])
        store.audit(
            "commit_memory_dedup",
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            target=existing["id"],
            summary="Duplicate fact_claim — bumped usage_count",
        )
        return success_payload(
            {
                "memory_id": existing["id"],
                "deduplicated": True,
                "superseded": False,
                "layer": existing["layer"],
                "is_scratch": bool(existing["is_scratch"]),
                "usage_count": existing["usage_count"] + 1,
                "validator_kind": meta.get("validator_kind"),
                "ttl_days": meta.get("ttl_days"),
                "secrets_redacted": secrets_redacted,
            },
            message="Duplicate memory — usage_count incremented, no new row.",
        )
    if existing and complete:
        if _same_complete_pointers(existing, pointer):
            store.touch(existing["id"])
            store.audit(
                "commit_memory_dedup",
                tenant_id=tenant_id,
                user_id=user_id,
                session_id=session_id,
                target=existing["id"],
                summary="Duplicate fact_claim and complete pointer — bumped usage_count",
            )
            return success_payload(
                {
                    "memory_id": existing["id"],
                    "deduplicated": True,
                    "superseded": False,
                    "layer": existing["layer"],
                    "is_scratch": bool(existing["is_scratch"]),
                    "usage_count": existing["usage_count"] + 1,
                    "validator_kind": meta.get("validator_kind"),
                    "ttl_days": (
                        None if (complete and verdict.memory_type == "decision_record") else meta.get("ttl_days")
                    ),
                    "secrets_redacted": secrets_redacted,
                },
                message="Duplicate memory — usage_count incremented, no new row.",
            )

    resolved_supersedes_id = None
    near: list[dict] = []
    used_scoped_supersede = False

    if complete:
        resolved_supersedes_id, used_scoped_supersede = _resolve_pointer_supersede(
            store=store,
            tenant_id=tenant_id,
            user_id=user_id,
            memory_type=verdict.memory_type,
            pointer=pointer,
            requested_supersedes_id=requested_supersedes_id,
            confirm_supersede=confirm_supersede,
        )
        if existing and resolved_supersedes_id is None:
            raise ToolError(
                "POINTER_VERSION_REQUIRES_SUPERSEDE",
                "Claim text matches an existing memory but the document pointer is not identical; "
                "refusing to drop the new source_rev or silently archive the old row.",
                fix=(
                    "Pass supersedes_id of the memory to replace, or set confirm_supersede=true "
                    "with a non-empty source_logic_key that uniquely matches one active row "
                    "at the same source_repo and source_path."
                ),
                fields={"existing_id": existing["id"]},
            )
    else:
        # Near-dup → supersede (version chain). Skip candidates that already have a complete pointer.
        if supersede and not verdict.is_scratch:
            near = store.find_near_duplicates(
                tenant_id,
                user_id,
                claim,
                memory_type=verdict.memory_type,
                limit=5,
                min_token_overlap=0.55,
            )
            for cand in near:
                if cand.get("content_hash") == content_hash:
                    continue
                if is_complete_pointer(row_provenance(cand)):
                    continue
                if float(cand.get("jaccard") or 0) >= 0.55:
                    resolved_supersedes_id = cand["id"]
                    break

    force_scratch = verdict.is_scratch
    layer = verdict.layer
    if assessment.is_negative_schema:
        force_scratch = True
        layer = "scratch"
        resolved_supersedes_id = None  # never supersede L0 via negative content
        used_scoped_supersede = False

    ttl_seconds = verdict.ttl_seconds
    ttl_days = meta.get("ttl_days")
    force_no_ttl = bool(complete and verdict.memory_type == "decision_record")
    if force_no_ttl:
        ttl_seconds = None
        ttl_days = None

    prov = partition_write_provenance(
        session_id=session_id or "",
        pipeline="commit_memory",
        pointer=pointer,
        supersede_of=resolved_supersedes_id,
        near_jaccard=(near[0].get("jaccard") if (not complete and resolved_supersedes_id and near) else None),
    )

    try:
        row = store.insert_memory(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id or "",
            memory_type=verdict.memory_type,
            fact_claim=claim,
            content_hash=content_hash,
            confidence=verdict.confidence,
            importance=verdict.importance,
            emotional_salience=0.0,
            summary=verdict.summary if claim == verdict.fact_claim else claim[:240],
            detail=claim,
            is_negative_schema=assessment.is_negative_schema,
            is_scratch=force_scratch,
            context_tags=context_tags,
            room=room or "general",
            ttl_seconds=ttl_seconds,
            ttl_days=ttl_days,
            layer=layer,
            source="commit_memory",
            supersedes_id=resolved_supersedes_id,
            authority=authority or meta.get("authority") or "agent",
            sensitivity=sensitivity or meta.get("sensitivity") or "normal",
            entity=entity or "",
            validator_kind=meta.get("validator_kind") or "quality_kernel",
            provenance=prov,
            status=meta.get("status") or "active",
            force_no_ttl=force_no_ttl,
            apply_supersede_archive=bool(resolved_supersedes_id),
            supersede_scope=(
                {"tenant_id": tenant_id, "user_id": user_id}
                if used_scoped_supersede and resolved_supersedes_id
                else None
            ),
        )
    except ValueError as exc:
        raise ToolError(
            "SUPERSEDE_TARGET_INVALID",
            str(exc),
            fix=(
                "Re-read supersedes_id: it must be active with no valid_to, and belong to the same "
                "tenant_id, user_id, and memory_type. A concurrent replacement may have invalidated it."
            ),
        ) from exc

    try:
        from .scoring import estimate_emotional_salience

        sal = estimate_emotional_salience(claim)
        if sal > 0:
            with store._conn() as conn:
                conn.execute(
                    "UPDATE memories SET emotional_salience=? WHERE id=?",
                    (sal, row["id"]),
                )
            row["emotional_salience"] = sal
    except Exception:
        pass

    indexed = False
    index_error = ""
    if not force_scratch and embed_provider is not None and chroma is not None and not assessment.is_negative_schema:
        try:
            text_embed = f"[{user_id}/{room}] {claim[:2000]}"
            vec = await embed_provider.embed(e5.document(ident_provider=embed_provider, claim=claim, legacy=text_embed))
            ident = identity_for(config.embedding, embed_provider)
            problem, needs_stamp = write_compatibility(chroma.persist_dir, ident, chroma.count)
            if problem:
                index_error = problem
                raise RuntimeError(f"{problem}: {mismatch_message(problem, ident)} {mismatch_fix()}")
            chroma.add(
                documents=[text_embed],
                metadatas=[_vector_metadata(row, tenant_id=tenant_id, session_id=session_id, provenance=prov)],
                ids=[row["id"]],
                embeddings=[vec],
            )
            indexed = True
            if needs_stamp:
                write_stamp(chroma.persist_dir, ident)
            # Drop superseded vector companion if present
            if resolved_supersedes_id:
                try:
                    chroma.delete_by_ids([resolved_supersedes_id])
                except Exception:
                    pass
        except Exception as e:
            store.audit(
                "index_warning",
                tenant_id=tenant_id,
                user_id=user_id,
                target=row["id"],
                summary=f"Vector index failed (SoT intact): {e}",
            )

    store.audit(
        "commit_memory",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        target=row["id"],
        summary=(
            f"type={verdict.memory_type} layer={layer} "
            f"scratch={force_scratch} supersedes={resolved_supersedes_id or '-'}"
        ),
        after=claim[:200],
    )

    msg = "Memory committed to Truth Store (SQLite)."
    if secrets_redacted:
        msg += f" Masked {sum(secrets_redacted.values())} secret(s) before storing."
    if resolved_supersedes_id:
        msg += f" Superseded prior memory {resolved_supersedes_id} (version chain)."
    if assessment.is_negative_schema:
        msg += " Held in cooling sandbox."
    elif force_scratch:
        msg += " Session scratch — call promote_session to make durable."

    return success_payload(
        {
            "memory_id": row["id"],
            "deduplicated": False,
            "superseded": bool(resolved_supersedes_id),
            "supersedes_id": resolved_supersedes_id,
            "memory_type": verdict.memory_type,
            "layer": layer,
            "is_scratch": force_scratch,
            "is_negative_schema": assessment.is_negative_schema,
            "cooling_hours": config.cbt.cooling_hours if assessment.is_negative_schema else 0,
            "ttl_seconds": None if force_no_ttl else verdict.ttl_seconds,
            "ttl_days": None if force_no_ttl else meta.get("ttl_days"),
            "secrets_redacted": secrets_redacted,
            "memory_status": meta.get("status", "active"),
            "validator_kind": meta.get("validator_kind"),
            "authority": authority or meta.get("authority"),
            "sensitivity": sensitivity or meta.get("sensitivity"),
            "entity": entity or None,
            "confidence": verdict.confidence,
            "indexed": indexed,
            "index_error": index_error or None,
            "summary": row.get("summary") or claim[:240],
            "cbt_hint": assessment.reframed_hint or None,
            "provenance": prov,
        },
        message=msg,
    )


def _same_complete_pointers(existing: dict, pointer: dict[str, str]) -> bool:
    old = extract_pointer_fields(row_provenance(existing))
    new = extract_pointer_fields(pointer)
    return all((old[key] or "") == (new[key] or "") for key in ("source_repo", "source_path", "source_rev"))


def _logic_key_conflict(old_row: dict, new_pointer: dict[str, str]) -> bool:
    old_key = extract_pointer_fields(row_provenance(old_row)).get("source_logic_key")
    new_key = new_pointer.get("source_logic_key")
    return bool(old_key and new_key and old_key != new_key)


def _resolve_pointer_supersede(
    *,
    store: TruthStore,
    tenant_id: str,
    user_id: str,
    memory_type: str,
    pointer: dict[str, str],
    requested_supersedes_id: Optional[str],
    confirm_supersede: bool,
) -> tuple[Optional[str], bool]:
    """Return (target_id, used_scoped_archive). Path (a) wins if both are set."""
    if requested_supersedes_id:
        target = _validate_supersede_target(
            store=store,
            target_id=requested_supersedes_id,
            tenant_id=tenant_id,
            user_id=user_id,
            memory_type=memory_type,
            pointer=pointer,
        )
        return target["id"], True

    if confirm_supersede:
        logic_key = pointer.get("source_logic_key") or ""
        if not logic_key:
            raise ToolError(
                "CONFIRM_SUPERSEDE_REQUIRES_LOGIC_KEY",
                "confirm_supersede=true requires a non-empty source_logic_key.",
                fix=(
                    "Pass source_logic_key for the same logical decision, or use supersedes_id. "
                    "entity, room, context_tags, and source_anchor are not logic keys."
                ),
            )
        matches = store.find_pointer_logic_matches(
            tenant_id=tenant_id,
            user_id=user_id,
            memory_type=memory_type,
            source_repo=pointer["source_repo"],
            source_path=pointer["source_path"],
            source_logic_key=logic_key,
        )
        if len(matches) == 1:
            return matches[0]["id"], True
        if len(matches) == 0:
            raise ToolError(
                "SUPERSEDE_LOGIC_NOT_FOUND",
                "No active memory matched the confirmed source_logic_key at this repo and path.",
                fix=("Omit confirm_supersede to write a new row, or pass supersedes_id for the memory to replace."),
            )
        raise ToolError(
            "SUPERSEDE_LOGIC_AMBIGUOUS",
            "Multiple active memories share this source_logic_key at the same repo and path.",
            fix="Pass an explicit supersedes_id; the write path will not pick one of the matches.",
            fields={"candidate_ids": [row["id"] for row in matches]},
        )
    return None, False


def _validate_supersede_target(
    *,
    store: TruthStore,
    target_id: str,
    tenant_id: str,
    user_id: str,
    memory_type: str,
    pointer: dict[str, str],
) -> dict:
    row = store.get_by_id(target_id)
    if not row:
        raise ToolError(
            "SUPERSEDE_TARGET_INVALID",
            f"supersedes_id={target_id!r} does not exist.",
            fix="Pass an active memory id that belongs to the same tenant_id and user_id.",
            fields={"supersedes_id": target_id},
        )
    if (row.get("tenant_id") or "") != (tenant_id or "") or row.get("user_id") != user_id:
        raise ToolError(
            "SUPERSEDE_TARGET_INVALID",
            "supersedes_id does not belong to the same tenant_id and user_id.",
            fix="Use a memory id owned by this tenant and user.",
            retry_safe=False,
            fields={"supersedes_id": target_id},
        )
    if row.get("status") != "active" or row.get("valid_to"):
        raise ToolError(
            "SUPERSEDE_TARGET_INVALID",
            f"supersedes_id={target_id!r} is not in a state that can be replaced.",
            fix="Only an active, not-yet-superseded memory can be replaced.",
            fields={"supersedes_id": target_id, "status": row.get("status")},
        )
    if row.get("memory_type") != memory_type:
        raise ToolError(
            "SUPERSEDE_TARGET_INVALID",
            "supersedes_id has a different memory_type than the new write.",
            fix="Replace a memory of the same memory_type, or pick another id.",
            fields={"expected": memory_type, "actual": row.get("memory_type")},
        )
    if _logic_key_conflict(row, pointer):
        raise ToolError(
            "SUPERSEDE_TARGET_INVALID",
            "supersedes_id has a different non-empty source_logic_key than the new write.",
            fix="Use a target with the same source_logic_key, or omit the new key.",
            fields={"supersedes_id": target_id},
        )
    return row


def _vector_metadata(row: dict, *, tenant_id: str, session_id: str, provenance: dict) -> dict:
    meta = {
        "memory_id": row["id"],
        "tenant_id": tenant_id,
        "user_id": row.get("user_id") or "",
        "session_id": session_id or "",
        "memory_type": row["memory_type"],
        "layer": row["layer"],
        "room": row.get("room") or "general",
        "confidence": row.get("confidence") or 0.5,
        "importance": row.get("importance") or 0.5,
        "is_negative_schema": False,
        "context_tags": (
            ",".join(row.get("context_tags") or [])
            if isinstance(row.get("context_tags"), list)
            else (row.get("context_tags") or "")
        ),
        "entity": row.get("entity") or "",
        "wing": f"users/{row.get('user_id') or ''}",
        "category": _type_to_legacy_category(row["memory_type"]),
        "date": (row.get("created_at") or "")[:10],
    }
    meta.update(pointer_metadata(provenance))
    return meta


def _type_to_legacy_category(memory_type: str) -> str:
    return {
        "factual_truth": "fact",
        "user_preference": "preference",
        "procedure_rule": "procedure",
        "episodic_event": "event",
        "decision_record": "goal",
    }.get(memory_type, "fact")


async def promote_session(
    *,
    store: TruthStore,
    config: Config,
    embed_provider: Optional[EmbeddingProvider],
    chroma: Optional[SqliteVectorStore],
    user_id: str,
    session_id: str,
    tenant_id: str = "",
) -> dict[str, Any]:
    """Promote validated scratch memories for a session into durable layers."""
    if not session_id:
        raise ToolError(
            "MISSING_SESSION_ID",
            "session_id is required to promote scratch buffer.",
            fix="Pass the same session_id used when committing scratch memories.",
        )
    tenant_id = tenant_id or config.tenant_id or ""
    ids = store.promote_scratch(tenant_id, user_id, session_id)

    indexed = 0
    if embed_provider and chroma:
        for mid in ids:
            row = store.get_by_id(mid)
            if not row or row.get("is_negative_schema"):
                continue
            try:
                claim = row["fact_claim"]
                text = f"[{user_id}/{row.get('room', 'general')}] {claim[:2000]}"
                vec = await embed_provider.embed(e5.document(ident_provider=embed_provider, claim=claim, legacy=text))
                ident = identity_for(config.embedding, embed_provider)
                problem, needs_stamp = write_compatibility(chroma.persist_dir, ident, chroma.count)
                if problem:
                    continue
                chroma.add(
                    documents=[text],
                    metadatas=[
                        _vector_metadata(
                            row,
                            tenant_id=tenant_id,
                            session_id=row.get("session_id") or "",
                            provenance=row_provenance(row),
                        )
                    ],
                    ids=[mid],
                    embeddings=[vec],
                )
                if needs_stamp:
                    write_stamp(chroma.persist_dir, ident)
                indexed += 1
            except Exception:
                continue

    store.audit(
        "promote_session",
        tenant_id=tenant_id,
        user_id=user_id,
        session_id=session_id,
        target=session_id,
        summary=f"promoted={len(ids)} indexed={indexed}",
    )
    return success_payload(
        {"promoted_ids": ids, "count": len(ids), "indexed": indexed},
        message=f"Promoted {len(ids)} scratch memories to durable store.",
    )
