"""strata_rebuild_index — destroy & rebuild vector companion from SQLite SoT."""

from __future__ import annotations

from typing import Any

from ..config import Config
from ..embedder_stamp import identity_for, incompatibility, read_stamp, stamp_path, write_stamp
from ..embedding import EmbeddingProvider, e5
from ..embedding.local import LocalEmbeddingProvider
from ..governance.source_pointer import pointer_metadata, row_provenance
from ..storage.sqlite_vectors import SqliteVectorStore
from ..storage.truth_store import TruthStore

# The vector store and embedding providers both accept lists; cap each request to keep
# memory use bounded during large rebuilds. This also equals the guard's row limit.
REBUILD_BATCH_SIZE = 128


def _index_guard():
    """Late import of the source guard contract (storage.index_guard) and visibility."""
    from ..storage.episode_dependencies import visible
    from ..storage.index_guard import SourceChanged, current_rows

    return current_rows, SourceChanged, visible


def _rebuild_item(row: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    claim = row["fact_claim"]
    text = f"[{row['user_id']}/{row.get('room', 'general')}] {claim[:2000]}"
    metadata = {
        "memory_id": row["id"],
        "tenant_id": row.get("tenant_id") or "",
        "user_id": row["user_id"],
        "session_id": row.get("session_id") or "",
        "memory_type": row["memory_type"],
        "layer": row["layer"],
        "room": row.get("room") or "general",
        "wing": f"users/{row['user_id']}",
        "category": {
            "factual_truth": "fact",
            "user_preference": "preference",
            "procedure_rule": "procedure",
            "episodic_event": "event",
        }.get(row["memory_type"], "fact"),
        "date": (row.get("created_at") or "")[:10],
        "is_negative_schema": False,
        "context_tags": "",
        "confidence": row.get("confidence") or 0.5,
        "importance": row.get("importance") or 0.5,
    }
    metadata.update(pointer_metadata(row_provenance(row)))
    return text, metadata, row["id"]


def _check_space(config, embed_provider, ident, vectors, expected):
    # The companion store packs float32. Reject overflow, booleans and NaNs
    # before touching a batch, including single-record retries.
    if type(vectors) is not list or len(vectors) != expected:
        raise ValueError("INVALID_EMBEDDING_BATCH")
    for vector in vectors:
        if type(vector) is not list or len(vector) != ident["dimension"]:
            raise ValueError("INVALID_EMBEDDING_DIMENSION")
        if any(type(n) not in (int, float) or not -3.4028234663852886e38 <= n <= 3.4028234663852886e38 for n in vector):
            raise ValueError("INVALID_EMBEDDING_COORDINATE")
    if identity_for(config.embedding, embed_provider) != ident:
        raise ValueError("EMBEDDER_MISMATCH")


def _publish(row, item, vector, store, chroma, config, embed_provider, ident, guard) -> bool:
    """Write one already embedded row. False when its SoT row is no longer current.

    The guard holds the SoT write lock only around the synchronous vector add;
    nothing is awaited and nothing is re-embedded here.
    """
    current_rows, SourceChanged, visible = guard
    _check_space(config, embed_provider, ident, [vector], 1)
    try:
        with current_rows(store, [row], visible=visible):
            chroma.add(documents=[item[0]], metadatas=[item[1]], ids=[item[2]], embeddings=[vector])
    except SourceChanged:
        return False
    return True


async def _write_row(row, store, embed_provider, chroma, config, ident, guard) -> bool:
    """Re-embed one row individually. False when its SoT row is stale (never published)."""
    current_rows, SourceChanged, visible = guard
    try:
        # Eligibility is checked under the guard and released before the await, so
        # content of a deleted or changed claim is not resent to the embedder.
        with current_rows(store, [row], visible=visible):
            pass
    except SourceChanged:
        return False
    item = _rebuild_item(row)
    vector = await embed_provider.embed(
        e5.document(ident_provider=embed_provider, claim=row["fact_claim"], legacy=item[0])
    )
    return _publish(row, item, vector, store, chroma, config, embed_provider, ident, guard)


async def strata_rebuild_index(
    *,
    config: Config,
    store: TruthStore,
    embed_provider: EmbeddingProvider,
    chroma: SqliteVectorStore,
    confirm: bool = False,
    tenant_id: str = "",
) -> dict[str, Any]:
    """
    Re-embed active durable memories from SoT into the chroma.

    Without a tenant: replace the whole collection. With a tenant (argument or
    config): delete and re-add only that tenant's vectors, keeping the rest.
    If the existing index is unstamped or stamped by another embedder, a
    tenant-scoped request is escalated to a full rebuild (``scope="all"``).

    Requires confirm=true as a confirmation gate (destructive to index only;
    SQLite SoT is never touched).

    Every vector write happens under the index guard against the SoT row that
    was embedded; a row deleted or changed meanwhile is never published and is
    counted as ``stale``. Before the stamp is written the eligible SoT set is
    compared once more under the SoT write lock; the audit and the stamp are
    written inside that same transaction. Any change, or a failed stamp write,
    yields ``REBUILD_INCOMPLETE`` without the stamp.
    """
    if not confirm:
        return {
            "status": "error",
            "error_code": "CONFIRMATION_REQUIRED",
            "message": "Rebuild is destructive to the chroma.",
            "how_to_fix": "Re-call with confirm=true. SQLite Truth Store is NOT deleted.",
            "retry_safe": True,
        }

    requested_tenant = tenant_id or config.tenant_id or ""
    persist = chroma.persist_dir
    stamp = stamp_path(persist)
    # Do not clear the old index until any local fallback has settled.
    if isinstance(embed_provider, LocalEmbeddingProvider):
        await embed_provider.prepare_backend()
    ident = identity_for(config.embedding, embed_provider)

    # A tenant-scoped rebuild may only touch that tenant's vectors. It is only
    # safe when every other vector was built by the current embedder (matching
    # stamp, or an empty index). Otherwise the other tenants' vectors are
    # unusable anyway, so rebuild everything instead of silently dropping them.
    scope = "all"
    escalated_from = ""
    if requested_tenant:
        try:
            total_before = chroma.count()
        except Exception:
            return {
                "status": "error",
                "error_code": "REBUILD_INCOMPLETE",
                "message": "Cannot verify vector count before tenant rebuild. No vectors were changed.",
                "retry_safe": True,
            }
        if total_before == 0 or (
            read_stamp(persist) is not None and incompatibility(persist, ident, vector_count=total_before) is None
        ):
            scope = "tenant"
        else:
            escalated_from = requested_tenant

    index_tenant = requested_tenant if scope == "tenant" else ""
    rows = store.iter_for_index(tenant_id=index_tenant)
    others_before: int | None = None

    try:
        if scope == "tenant":
            # Keep the stamp: the vectors that stay were built by this embedder.
            chroma.delete_where({"tenant_id": requested_tenant})
            # Legacy vectors may lack tenant metadata; drop this tenant's ids too.
            row_ids = [row["id"] for row in rows]
            if row_ids:
                chroma.delete_by_ids(row_ids)
            others_before = chroma.count()
        else:
            # Invalidate the old identity before replacing vectors. Keep the persistent
            # client alive and replace its collection instead of deleting its open DB.
            stamp.unlink(missing_ok=True)
            chroma.reset()
    except Exception as e:
        return {
            "status": "error",
            "error_code": "RESET_FAILED",
            "message": str(e),
            "how_to_fix": "Ensure no other process is writing to the chroma, then retry.",
            "retry_safe": True,
        }

    ok = 0
    failed = 0
    stale = 0
    errors: list[str] = []
    guard = _index_guard()
    current_rows, SourceChanged, visible = guard

    eligible_rows = [row for row in rows if not row.get("is_negative_schema")]
    for start in range(0, len(eligible_rows), REBUILD_BATCH_SIZE):
        chunk = eligible_rows[start : start + REBUILD_BATCH_SIZE]
        try:
            items = [_rebuild_item(row) for row in chunk]
            texts = [item[0] for item in items]
            metadatas = [item[1] for item in items]
            ids = [item[2] for item in items]
            inputs = [
                e5.document(ident_provider=embed_provider, claim=row["fact_claim"], legacy=text)
                for row, text in zip(chunk, texts, strict=True)
            ]
            embeddings = await embed_provider.embed_batch(inputs)
            _check_space(config, embed_provider, ident, embeddings, len(texts))
        except Exception:
            # Retry only the affected chunk individually so one bad record does
            # not prevent healthy records elsewhere from using the batch path.
            for row in chunk:
                try:
                    if await _write_row(row, store, embed_provider, chroma, config, ident, guard):
                        ok += 1
                    else:
                        stale += 1
                except Exception as e:
                    failed += 1
                    if len(errors) < 5:
                        # Exception text may echo claim content; keep the type only.
                        errors.append(f"{row['id']}: {type(e).__name__}")
            continue
        try:
            # Batch fast path: every row of the chunk is rechecked under one guard.
            # No await while the SoT write lock is held.
            with current_rows(store, chunk, visible=visible):
                chroma.add(
                    documents=texts,
                    metadatas=metadatas,
                    ids=ids,
                    embeddings=embeddings,
                )
            ok += len(chunk)
            continue
        except SourceChanged:
            pass
        except Exception:
            pass
        # The batch was not published as a whole: publish healthy rows one by one
        # with the embeddings already computed. A stale row is never re-embedded.
        for row, item, vector in zip(chunk, items, embeddings, strict=True):
            try:
                if _publish(row, item, vector, store, chroma, config, embed_provider, ident, guard):
                    ok += 1
                else:
                    stale += 1
            except Exception as e:
                failed += 1
                if len(errors) < 5:
                    errors.append(f"{row['id']}: {type(e).__name__}")

    expected = len(eligible_rows)
    original = {(row["id"], row["content_hash"]) for row in eligible_rows}
    # Others must be untouched; this tenant's vectors must equal its SoT rows.
    if scope == "tenant":
        expected_total = None if others_before is None else others_before + expected
    else:
        expected_total = expected
    scope_info: dict[str, Any] = {"scope": scope, "tenant_id": requested_tenant}
    if escalated_from:
        scope_info["escalated_from_tenant"] = escalated_from
        scope_info["escalation_reason"] = (
            "Vectors of other tenants were missing a matching embedder stamp, so all tenants were rebuilt."
        )
    summary = f"rebuilt scope={scope} ok={ok} failed={failed} stale={stale} source_rows={len(rows)}"

    vector_count: int | None = None
    source_changed = True
    stamped = False
    try:
        # Final gate: under the SoT write lock (BEGIN IMMEDIATE), re-read the same
        # active durable scope and compare its eligible identity/content set with
        # the one that was embedded. Any delete, change or insert refuses the stamp.
        # The audit and the success-only stamp are written inside this very
        # transaction after every validation and count check, with no await, so
        # no other writer can slip in between validation and publication.
        with store.transaction():
            current = {
                (row["id"], row["content_hash"])
                for row in store.iter_for_index(tenant_id=index_tenant)
                if not row.get("is_negative_schema")
            }
            source_changed = current != original
            vector_count = chroma.count()
            store.audit("strata_rebuild_index", tenant_id=requested_tenant, summary=summary)
            if not (failed or stale or source_changed or ok != expected or vector_count != expected_total):
                write_stamp(persist, ident)
                stamped = True
    except Exception:
        # Any gate failure, including a failed stamp write or commit, publishes
        # nothing. A full rebuild owns its stamp, so drop one left behind.
        source_changed = True
        stamped = False
        if scope != "tenant":
            try:
                stamp.unlink(missing_ok=True)
            except Exception:
                pass

    if not stamped:
        return {
            "status": "error",
            "error_code": "REBUILD_INCOMPLETE",
            "message": f"Vector index rebuild incomplete: {ok} indexed, {failed} failed (expected {expected}).",
            "source_rows": len(rows),
            "indexed": ok,
            "failed": failed,
            "stale": stale,
            "errors_sample": errors,
            "vector_count": vector_count,
            "embedder": ident,
            "persist_dir": str(persist),
            "retry_safe": True,
            **scope_info,
        }

    return {
        "status": "ok",
        "message": f"Vector index rebuilt from SQLite SoT: {ok} indexed, {failed} failed.",
        "source_rows": len(rows),
        "indexed": ok,
        "failed": failed,
        "stale": stale,
        "errors_sample": errors,
        "vector_count": vector_count,
        "embedder": ident,
        "persist_dir": str(persist),
        **scope_info,
    }
