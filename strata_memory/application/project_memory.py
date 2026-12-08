"""Project-bound local service, ready for a separately secured remote facade.

Reuse core governance; no embedding/network calls while holding a transaction.
The old trusted-local stdio surface is deliberately not an authentication boundary.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..config import Config, truth_db_path
from ..governance import ToolError
from ..governance.project_access import ProjectAccessRegistry
from ..governance.secrets import contains_secret
from ..governance.source_pointer import ALL_POINTER_KEYS, extract_pointer_fields, is_complete_pointer, row_provenance
from ..pipeline.commit import commit_memory
from ..pipeline.forget import forget_memories
from ..pipeline.recall import expand_memory_detail, recall_context
from ..storage import project_state
from ..storage.truth_store import TruthStore


def _invalid():
    return ToolError(
        "INVALID_ARGUMENT",
        "Payload fields or values are invalid.",
        fix="Use only the documented fields and bounded values.",
        retry_safe=False,
    )


def _object(payload, required, optional=()):
    if (
        type(payload) is not dict
        or any(type(key) is not str for key in payload)
        or not set(required) <= payload.keys()
        or not payload.keys() <= set(required) | set(optional)
    ):
        raise _invalid()


def _text(value, limit):
    if type(value) is not str or not value.strip() or len(value) > limit:
        raise _invalid()
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise _invalid() from None
    return value


def _missing():
    return ToolError(
        "NOT_FOUND_OR_FORBIDDEN",
        "Memory is unavailable in this project scope.",
        fix="Use an accessible memory ID from this project.",
        retry_safe=False,
    )


def _owned(store, binding, memory_id):
    row = store.get_by_id(memory_id)
    if not row or row["tenant_id"] != binding["tenant_id"] or row["user_id"] != binding["user_id"]:
        raise _missing()
    return row


def _annotate_source_claims(store, binding, result):
    for hit in result["hits"]:
        # Recall cards omit source_repo and annotations. Carry presence only,
        # using the same source-or-repository criterion as detail's facade.
        row = _owned(store, binding, hit["id"])
        metadata = project_state.annotations(store, hit["id"]) or {}
        hit["_source_claim_present"] = bool(
            metadata.get("source") or extract_pointer_fields(row_provenance(row)).get("source_repo")
        )


def _remember_args(payload):
    _object(
        payload,
        ("idempotency_key", "memory_type", "fact_claim", "confidence_score"),
        (*ALL_POINTER_KEYS, "supersedes_id", "reason", "source", "context_tags"),
    )
    key = _text(payload["idempotency_key"], 128)
    memory_type = _text(payload["memory_type"], 64)
    if memory_type not in {"factual_truth", "user_preference", "procedure_rule", "episodic_event", "decision_record"}:
        raise _invalid()
    confidence = payload["confidence_score"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)) or not 0 <= confidence <= 1:
        raise _invalid()
    args = dict(
        memory_type=memory_type, fact_claim=_text(payload["fact_claim"], 4000), confidence_score=float(confidence)
    )
    for field in (*ALL_POINTER_KEYS, "supersedes_id"):
        limit = 128 if field in {"source_rev", "supersedes_id"} else 512
        args[field] = _text(payload[field], limit) if field in payload else None
    if any(contains_secret(args[field]) for field in ALL_POINTER_KEYS if args[field]):
        raise ToolError(
            "SECRET_DETECTED",
            "Source metadata appears to contain a secret.",
            fix="Remove credentials from source metadata before retrying.",
            retry_safe=False,
        )
    if args["supersedes_id"] and not is_complete_pointer(args):
        raise _invalid()
    metadata = None
    canonical = dict(args)
    if {"reason", "source", "context_tags"} & payload.keys():
        reason = payload.get("reason")
        if reason is not None:
            reason = _text(reason, 4000)
        source = payload.get("source")
        if source is not None:
            _object(source, ("kind", "ref"))
            if source["kind"] not in {"document", "issue_comment", "manual", "conversation", "other"}:
                raise _invalid()
            source = {"kind": source["kind"], "ref": _text(source["ref"], 512)}
        tags = payload.get("context_tags", [])
        if not isinstance(tags, list) or len(tags) > 10:
            raise _invalid()
        tags = [_text(tag, 64) for tag in tags]
        metadata = dict(reason=reason, source=source, context_tags=tags)
        if any(contains_secret(value) for value in [reason or "", source["ref"] if source else "", *tags]):
            raise ToolError(
                "SECRET_DETECTED",
                "Metadata appears to contain a secret.",
                fix="Remove credentials before retrying.",
                retry_safe=False,
            )
        canonical.update(metadata)
        args["context_tags"] = tags
    serialized = json.dumps(canonical, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(key.encode()).hexdigest(), hashlib.sha256(serialized.encode()).hexdigest(), args, metadata


class ProjectMemoryService:
    def __init__(self, registry: ProjectAccessRegistry, *, remote_semantic=None):
        if remote_semantic is not None:
            from .remote_semantic import OfflineRemoteRecallController

            if type(remote_semantic) is not OfflineRemoteRecallController or remote_semantic.registry is not registry:
                raise ValueError("OFFLINE_CONTROLLER_REQUIRED")
        self.registry = registry
        self.remote_semantic = remote_semantic

    def _context(self, token, operation):
        binding = self.registry.authorize(token, operation)
        store = TruthStore(truth_db_path(Path(binding["palace"])))
        try:
            project_state.verify_identity(store, binding)
        except ValueError as exc:
            raise ToolError(
                "PROJECT_BINDING_INVALID",
                "Project storage identity does not match its binding.",
                fix="Ask the administrator to repair the binding; do not auto-adopt another palace.",
                retry_safe=False,
            ) from exc
        config = Config(palace_path=binding["palace"], tenant_id=binding["tenant_id"], on_secret="reject")
        return binding, store, config

    async def remember(self, token, payload):
        binding, store, config = self._context(token, "remember")
        key_digest, digest, args, metadata = _remember_args(payload)
        with store.transaction():
            prior = project_state.lookup_request(store, binding["binding_id"], key_digest)
            if prior:
                if prior["payload_digest"] != digest:
                    raise ToolError(
                        "IDEMPOTENCY_CONFLICT",
                        "This request key was used with a different payload.",
                        fix="Use the original payload, or an explicit new operation key.",
                        retry_safe=False,
                    )
                if prior["state"] == "deleted" or store.get_by_id(prior["memory_id"]) is None:
                    raise ToolError(
                        "MEMORY_DELETED",
                        "The original operation refers to a deleted memory.",
                        fix="Do not replay it. An intentional new memory requires a new operation key.",
                        retry_safe=False,
                    )
                return json.loads(prior["response_json"])
            # Only a new operation depends on the old target still existing.
            if args["supersedes_id"]:
                _owned(store, binding, args["supersedes_id"])
            result = await commit_memory(
                config=config,
                store=store,
                embed_provider=None,
                chroma=None,
                tenant_id=binding["tenant_id"],
                user_id=binding["user_id"],
                supersede=False,
                **args,
            )
            stored = _owned(store, binding, result["memory_id"])
            if metadata is not None:
                if result.get("deduplicated"):
                    previous = project_state.annotations(store, result["memory_id"])
                    tags = stored.get("context_tags") or []
                    if isinstance(tags, str):
                        tags = json.loads(tags)
                    if previous != {k: metadata[k] for k in ("reason", "source")} or tags != metadata["context_tags"]:
                        raise ToolError(
                            "CONFLICT_REQUIRES_REVIEW",
                            "Existing memory metadata differs.",
                            fix="Review the existing fact before proposing a new version.",
                            retry_safe=False,
                        )
                else:
                    project_state.record_annotations(store, result["memory_id"], metadata)
            response = {
                "status": "ok",
                "memory_id": result["memory_id"],
                "memory_type": stored["memory_type"],
                "layer": result["layer"],
                "indexed": False,
                "deduplicated": bool(result.get("deduplicated")),
                "superseded": bool(result.get("superseded")),
            }
            project_state.record_request(store, binding["binding_id"], key_digest, digest, response)
        return response

    async def recall(self, token, payload):
        binding, store, config = self._context(token, "recall")
        _object(payload, ("query",), ("limit",))
        query = _text(payload["query"], 2000)
        limit = payload.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise _invalid()
        if self.remote_semantic is not None:
            return await self.remote_semantic.recall(token, store, config, query=query, limit=limit)
        result = await recall_context(
            config=config,
            store=store,
            embed_provider=None,
            chroma=None,
            tenant_id=binding["tenant_id"],
            user_id=binding["user_id"],
            query=query,
            limit=limit,
            verify_source=False,
        )
        result["source_verification"] = "not_checked"
        _annotate_source_claims(store, binding, result)
        result["semantic"] = dict(
            state="disabled", reason=None, provider=None, model=None, dimension=None, sent_requests=0
        )
        return result

    def get(self, token, payload):
        binding, store, config = self._context(token, "get")
        _object(payload, ("memory_id",))
        memory_id = _text(payload["memory_id"], 128)
        row = _owned(store, binding, memory_id)
        try:
            result = expand_memory_detail(
                store=store,
                memory_id=memory_id,
                tenant_id=binding["tenant_id"],
                user_id=binding["user_id"],
                config=config,
                verify_source=False,
            )
            result["source_verification"] = "not_checked"
            result.update(project_state.annotations(store, memory_id) or {"reason": None, "source": None})
            result.update(status=row["status"], updated_at=row["updated_at"])
            tags = row.get("context_tags") or []
            result["context_tags"] = json.loads(tags) if isinstance(tags, str) else tags
            for field in ("supersedes_id", "superseded_by"):
                if result.get(field):
                    try:
                        _owned(store, binding, result[field])
                    except ToolError:
                        result[field] = None
            return result
        except ToolError as exc:
            if exc.code in {"MEMORY_NOT_FOUND", "SCOPE_VIOLATION"}:
                raise _missing() from exc
            raise

    def forget(self, token, payload):
        binding, store, _ = self._context(token, "forget")
        _object(payload, ("memory_id",))
        memory_id = _text(payload["memory_id"], 128)
        if project_state.tombstone(store, memory_id, binding):
            return {
                "status": "ok",
                "deleted_count": 0,
                "already_deleted": True,
                "cleanup_complete": False,
                "message": "Deletion was already recorded; derived-data cleanup was not retried.",
            }
        _owned(store, binding, memory_id)
        try:
            return forget_memories(
                store=store, tenant_id=binding["tenant_id"], user_id=binding["user_id"], memory_id=memory_id
            )
        except ToolError as exc:
            if exc.code in {"MEMORY_NOT_FOUND", "SCOPE_VIOLATION"}:
                raise _missing() from exc
            raise
