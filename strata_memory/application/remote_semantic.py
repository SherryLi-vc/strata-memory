"""Offline-only RS1 controller: explicit MockTransport and synthetic secrets.

Dispatch commit authorizes an attempt. A later revocation does not promise
zero socket activity in the commit-to-send gap. This slice never uses sockets:
only a trusted synthetic MockTransport is permitted, not production grants.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import zlib
from dataclasses import dataclass, replace
from uuid import uuid4

import httpx

from ..embedding.siliconflow_semantic import SemanticEmbeddingError, SiliconFlowSemanticProvider
from ..governance.remote_recall import (
    RS1Error,
    Snapshot,
    SnapshotRow,
    check_cancelled,
    current_grant,
    offline_registry_transaction,
    row_digest,
    scope_of,
)
from ..governance.secrets import contains_secret
from ..intelligence.providers.remote_semantic import rank_vectors


@dataclass(frozen=True)
class SemanticOutcome:
    state: str = "disabled"
    reason: str | None = None
    provider: str | None = None
    model: str | None = None
    dimension: int | None = None
    sent_requests: int = 0
    scores: tuple = ()
    usage: tuple = ()
    billing: str = "unknown"

    def public(self):
        return {
            key: getattr(self, key) for key in ("state", "reason", "provider", "model", "dimension", "sent_requests")
        }


async def _bounded_body(response, cap):
    try:
        if response.is_stream_consumed:
            if len(response.content) > cap:
                raise SemanticEmbeddingError("EMBEDDING_INVALID")
            return response.content
        encoding = response.headers.get("content-encoding", "identity").lower()
        if encoding not in ("identity", "gzip"):
            raise SemanticEmbeddingError("EMBEDDING_INVALID")
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
        body = bytearray()
        async for chunk in response.aiter_raw():
            if inflater:
                chunk = inflater.decompress(chunk, cap + 1 - len(body))
            body.extend(chunk)
            if len(body) > cap or (inflater and (inflater.unused_data or inflater.unconsumed_tail)):
                raise SemanticEmbeddingError("EMBEDDING_INVALID")
        if inflater and not inflater.eof:
            raise SemanticEmbeddingError("EMBEDDING_INVALID")
        return bytes(body)
    except zlib.error:
        raise SemanticEmbeddingError("EMBEDDING_INVALID") from None
    finally:
        await response.aclose()


class OfflineRemoteRecallController:
    def __init__(self, registry, *, transport, secret_values):
        if type(transport) is not httpx.MockTransport or type(secret_values) is not dict:
            raise ValueError("OFFLINE_TRANSPORT_REQUIRED")
        if any(type(k) is not str for k in secret_values):
            raise ValueError("SYNTHETIC_SECRET_REQUIRED")
        if any(type(v) is not str or not v.startswith("synthetic-") for v in secret_values.values()):
            raise ValueError("SYNTHETIC_SECRET_REQUIRED")
        self.registry = registry
        self._transport = transport
        self._secrets = secret_values.copy()

    @classmethod
    def open(cls, registry, *, transport, secret_values):
        return cls(registry, transport=transport, secret_values=secret_values)

    def capture(self, token, store, config, *, query):
        """Current authorized bounded snapshot; no secret resolution or IO sends."""
        deadline = time.monotonic() + 0.2
        with offline_registry_transaction(self.registry.path, lock_deadline=deadline) as conn:
            import sqlite3

            conn.row_factory = sqlite3.Row
            with store.transaction(lock_deadline=deadline):
                binding = self.registry._recall_binding(conn, token, store)
                found = conn.execute(
                    "SELECT grant_id FROM remote_recall_grants WHERE binding_id=? AND revoked=0 "
                    "AND expires_at_ms>? LIMIT 2",
                    (binding["binding_id"], time.time_ns() // 1000000),
                ).fetchall()
                if len(found) != 1:
                    raise RS1Error("EGRESS_DENIED")
                grant_id = found[0][0]
                data = current_grant(conn, grant_id, binding)
                rows = store.list_active(tenant_id=binding["tenant_id"], user_id=binding["user_id"], limit=300)
                if config.cbt.enabled and config.cbt.mode == "active":
                    rows = [row for row in rows if not row.get("is_negative_schema")]
                if len(rows) > data["limits"]["max_documents"]:
                    raise RS1Error("INPUT_LIMIT")
                rows = sorted(rows, key=lambda row: row["id"])
                version = conn.execute(
                    "SELECT version FROM remote_recall_grants WHERE grant_id=?", (grant_id,)
                ).fetchone()[0]
                snapshot = Snapshot(
                    scope_of(binding),
                    grant_id,
                    version,
                    time.time_ns() // 1000000,
                    hashlib.sha256(query.encode()).hexdigest(),
                    tuple(SnapshotRow(row["id"], row["fact_claim"], row_digest(row)) for row in rows),
                )
                self.registry._recall_binding(conn, token, store)
                check_cancelled()
                return snapshot

    async def prepare(self, token, store, snapshot, *, query):
        outcome = SemanticOutcome(state="fallback", reason="EGRESS_DENIED")
        sent = 0
        usage = []
        vectors = []
        try:
            async with asyncio.timeout(10):
                # Re-read current grant at the real registry connection, no cached DTO authority.
                with offline_registry_transaction(self.registry.path, lock_deadline=time.monotonic() + 0.2) as conn:
                    import sqlite3

                    conn.row_factory = sqlite3.Row
                    binding = dict(self.registry._credential(conn, token))
                    data = current_grant(conn, snapshot.grant_id, binding, snapshot)
                outcome = replace(outcome, provider="siliconflow", model="BAAI/bge-m3")
                texts = [query] + [row.fact_claim for row in snapshot.rows]
                limits = data["limits"]
                if (
                    len(texts) > 32
                    or any(type(t) is not str or not 1 <= len(t) <= limits["max_text_codepoints"] for t in texts)
                    or sum(len(t.encode()) for t in texts) > limits["max_text_utf8_bytes"]
                ):
                    raise RS1Error("INPUT_LIMIT")
                if any(contains_secret(t) for t in texts):
                    raise RS1Error("SECRET_DETECTED")
                batches = [tuple(texts[i : i + 16]) for i in range(0, len(texts), 16)]
                wires = [
                    json.dumps(
                        dict(model="BAAI/bge-m3", input=batch, encoding_format="float"),
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode()
                    for batch in batches
                ]
                if len(batches) > limits["max_requests"] or any(
                    len(wire) > limits["max_request_bytes"] for wire in wires
                ):
                    raise RS1Error("INPUT_LIMIT")
                secret = self._secrets.get(data["secret_ref"])
                if secret is None:
                    raise RS1Error("SECRET_UNAVAILABLE")
                request_id = str(uuid4())
                for batch_index, (batch, wire) in enumerate(zip(batches, wires, strict=True)):
                    await asyncio.sleep(0)
                    decision = self.registry.dispatch_guard(
                        token,
                        store,
                        snapshot,
                        snapshot.grant_id,
                        request_id=request_id,
                        batch_index=batch_index,
                        request_bytes=wire,
                        input_count=len(batch),
                        lock_deadline=time.monotonic() + 0.2,
                    )
                    if decision.permit is None:
                        raise RS1Error("EGRESS_DENIED")

                    async def guarded_transport(request, *, permit=decision.permit, expected=wire):
                        if (
                            type(self._transport) is not httpx.MockTransport
                            or request.content != expected
                            or str(request.url) != "https://api.siliconflow.cn/v1/embeddings"
                            or request.method != "POST"
                        ):
                            self.registry.consume_dispatch_permit(permit, request_bytes=b"")
                            raise SemanticEmbeddingError("EMBEDDING_INVALID")
                        if not self.registry.consume_dispatch_permit(permit, request_bytes=request.content):
                            raise SemanticEmbeddingError("EMBEDDING_INVALID")
                        response = await self._transport.handle_async_request(request)
                        if response.status_code != 200:
                            status = response.status_code
                            await response.aclose()
                            return httpx.Response(status, content=b"")
                        raw = await _bounded_body(response, limits["max_response_bytes"])
                        return httpx.Response(200, content=raw)

                    provider = SiliconFlowSemanticProvider(
                        lambda: secret, transport=httpx.MockTransport(guarded_transport)
                    )
                    sent += 1
                    try:
                        result = await provider.embed_batch_observed(list(batch))
                        vectors.extend(result.vectors)
                        usage.extend(result.usage)
                    except SemanticEmbeddingError as exc:
                        usage.extend(exc.usage)
                        raise
                    finally:
                        # Cancellation before the transport consumes still burns the permit.
                        self.registry.consume_dispatch_permit(decision.permit, request_bytes=b"")
                scores = rank_vectors(
                    vectors[0], [(row.memory_id, v) for row, v in zip(snapshot.rows, vectors[1:], strict=True)], 20
                )
                return replace(
                    outcome,
                    state="used",
                    reason=None,
                    dimension=1024,
                    sent_requests=sent,
                    scores=tuple(scores),
                    usage=tuple(usage),
                )
        except SemanticEmbeddingError as exc:
            return replace(outcome, reason=exc.code, sent_requests=sent, usage=tuple(usage))
        except RS1Error as exc:
            code = str(exc)
            if code == "RECALL_BUSY":
                raise
            reason = (
                code
                if code in ("INPUT_LIMIT", "SECRET_DETECTED", "SECRET_UNAVAILABLE", "SNAPSHOT_CHANGED")
                else "EGRESS_DENIED"
            )
            return replace(outcome, reason=reason, sent_requests=sent, usage=tuple(usage))
        except TimeoutError:
            return replace(outcome, reason="EMBEDDING_TIMEOUT", sent_requests=sent, usage=tuple(usage))

    async def recall(self, token, store, config, *, query, limit):
        from ..pipeline.recall import _recall_from_authorized_rows
        from .project_memory import _annotate_source_claims

        snapshot = None
        try:
            snapshot = self.capture(token, store, config, query=query)
            outcome = await self.prepare(token, store, snapshot, query=query)
        except RS1Error as exc:
            if str(exc) == "RECALL_BUSY":
                raise
            reason = (
                str(exc) if str(exc) in ("INPUT_LIMIT", "SECRET_DETECTED", "SECRET_UNAVAILABLE") else "EGRESS_DENIED"
            )
            outcome = SemanticOutcome(state="fallback", reason=reason)
        await asyncio.sleep(0)
        with self.registry.delivery_guard(
            token, store, snapshot, snapshot.grant_id if snapshot else None, lock_deadline=time.monotonic() + 0.2
        ) as view:
            if outcome.state == "used" and not view.semantic_valid:
                outcome = replace(outcome, state="fallback", reason=view.fallback_reason or "EGRESS_DENIED", scores=())
            rows = store.list_active(tenant_id=view.scope[3], user_id=view.scope[4], limit=300)
            result = _recall_from_authorized_rows(
                config=config,
                store=store,
                tenant_id=view.scope[3],
                user_id=view.scope[4],
                query=query,
                limit=limit,
                rows=rows,
                semantic_scores=outcome.scores[: limit * 4] if outcome.state == "used" else None,
                verify_source=False,
            )
            _annotate_source_claims(
                store, {"tenant_id": view.scope[3], "user_id": view.scope[4]}, result
            )
            result["semantic"] = outcome.public()
            result["source_verification"] = "not_checked"
        return result
