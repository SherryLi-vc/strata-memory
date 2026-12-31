"""Project-bound local service, ready for a separately secured remote facade.

Reuse core governance; no embedding/network calls while holding a transaction.
The old trusted-local stdio surface is deliberately not an authentication boundary.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import MappingProxyType

from ..config import Config, truth_db_path
from ..governance import ToolError
from ..governance.project_access import ProjectAccessRegistry
from ..governance.secrets import contains_secret
from ..governance.source_pointer import ALL_POINTER_KEYS, extract_pointer_fields, is_complete_pointer, row_provenance
from ..pipeline.commit import commit_memory
from ..pipeline.forget import forget_memories
from ..pipeline.recall import expand_memory_detail, recall_context
from ..storage import episode_dependencies, project_state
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
        if not episode_dependencies.available(store, row):
            raise _missing()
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
    def __init__(
        self,
        registry: ProjectAccessRegistry,
        *,
        remote_semantic=None,
        local_semantic=None,
        recovery_writer=None,
        module_scope=None,
    ):
        self._module_scope = None
        if module_scope is not None:
            from ..algorithms.contracts import Scope, validate_fields

            if type(module_scope) is not Scope:
                raise ValueError("INVALID_MODULE_SCOPE")
            validate_fields(module_scope)
            if module_scope.module_id != module_scope.binding_id:
                raise ValueError("INVALID_MODULE_SCOPE")
            if remote_semantic is not None or local_semantic is not None:
                raise ValueError("MODULE_SEMANTIC_UNSUPPORTED")
            # Detach the immutable pin from the caller's DTO before any model use.
            self._module_scope = MappingProxyType(
                {field: getattr(module_scope, field) for field in project_state.IDENTITY_FIELDS}
            )
        if recovery_writer is not None:
            from ..ops.source_loss import RecoveryWriter

            if type(recovery_writer) is not RecoveryWriter:
                raise ValueError("INVALID_RECOVERY_WRITER")
        self._recovery_writer = recovery_writer
        if local_semantic is not None:
            from .local_semantic import LocalProjectEncoder

            if type(local_semantic) is not LocalProjectEncoder or remote_semantic is not None:
                raise ValueError("INVALID_LOCAL_ENCODER")
        self.local_semantic = local_semantic
        if remote_semantic is not None:
            from .remote_semantic import OfflineRemoteRecallController

            if type(remote_semantic) is not OfflineRemoteRecallController or remote_semantic.registry is not registry:
                raise ValueError("OFFLINE_CONTROLLER_REQUIRED")
        self.registry = registry
        self.remote_semantic = remote_semantic

    def _context(self, token, operation):
        binding = self.registry.authorize(token, operation)
        if self._module_scope is not None and any(
            binding[field] != self._module_scope[field] for field in project_state.IDENTITY_FIELDS
        ):
            # A pin restricts an existing authorization; it never substitutes for one.
            raise _missing()
        path = truth_db_path(Path(binding["palace"]))
        if self._recovery_writer is not None:
            self._recovery_writer.check(binding, path)
        store = TruthStore(path)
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

    def _protect(self, binding, store, *, key=None, forget=None):
        if self._recovery_writer is None:
            return nullcontext()
        return self._recovery_writer.protect(binding, store, key=key, forget=forget)

    @contextmanager
    def _direct_writer(self, token, binding, store, **operation):
        if self._recovery_writer is None:
            yield
            return
        right = "forget" if "forget" in operation else "remember"
        with self.registry._conn() as auth:
            auth.execute("BEGIN IMMEDIATE")

            def verify():
                live = self.registry._credential(auth, token)
                if any(live[k] != binding[k] for k in (*project_state.IDENTITY_FIELDS, "palace")) or right not in set(
                    json.loads(live["allowed_ops"])
                ) & set(json.loads(live["credential_ops"])):
                    raise _missing()

            verify()
            with self._protect(binding, store, **operation):
                verify()
                yield

    async def remember(self, token, payload):
        binding, store, config = self._context(token, "remember")
        args = _remember_args(payload)
        with self._direct_writer(token, binding, store, key=args[0]), store.transaction():
            return await self._remember_in_transaction(binding, store, config, args)

    async def _remember_in_transaction(self, binding, store, config, prepared):
        """Caller owns the canonical transaction. Keep this path local and embedding-free."""
        key_digest, digest, args, metadata = prepared
        prior = project_state.lookup_request(store, binding["binding_id"], key_digest)
        if prior:
            if prior["payload_digest"] != digest:
                # Only the two representations of logically absent annotations are
                # replay-compatible. Copy the canonical mapping so neither the
                # caller's payload nor the prepared write arguments are mutated.
                alternate = None
                empty_metadata = {"reason": None, "source": None, "context_tags": []}
                if metadata is None or metadata == empty_metadata:
                    canonical = dict(args)
                    if metadata is None:
                        canonical.update(empty_metadata)
                    else:
                        for field in empty_metadata:
                            canonical.pop(field, None)
                    serialized = json.dumps(
                        canonical, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
                    )
                    alternate = hashlib.sha256(serialized.encode()).hexdigest()
                if prior["payload_digest"] != alternate:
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

    async def recall(self, token, payload, *, _delivery=None, _audit=None):
        binding, store, config = self._context(token, "recall")
        _object(payload, ("query",), ("limit",))
        query = _text(payload["query"], 2000)
        limit = payload.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise _invalid()
        if _audit is not None and (
            type(_audit) is not dict or _audit or _delivery is not None or self.local_semantic is None
        ):
            raise ValueError("INVALID_AUDIT_TARGET")
        if _delivery is not None and self.remote_semantic is not None:
            raise ValueError("UNSUPPORTED_DELIVERY_MODE")
        if self.local_semantic is not None:
            from .local_semantic import local_recall

            return await local_recall(
                self.registry,
                self.local_semantic,
                token,
                store,
                config,
                query,
                limit,
                _binding=binding,
                _audit=_audit,
                _delivery=_delivery,
            )
        if self.remote_semantic is not None:
            return await self.remote_semantic.recall(token, store, config, query=query, limit=limit)
        delivery = _delivery
        if delivery is None:
            from ..remote.delivery import ReadDelivery

            delivery = ReadDelivery("recall", None)
        with store.transaction():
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
            delivery.capture(binding, store, result)
        if _delivery is None:
            try:
                delivery.release_local(self.registry, token)
            except (ToolError, PermissionError, ValueError):
                raise _missing() from None
        return result

    def get(self, token, payload, *, _delivery=None):
        binding, store, config = self._context(token, "get")
        _object(payload, ("memory_id",))
        memory_id = _text(payload["memory_id"], 128)
        delivery = _delivery
        if delivery is None:
            from ..remote.delivery import ReadDelivery

            delivery = ReadDelivery("get", None)
        with store.transaction():
            result = self._detail(binding, store, config, memory_id)
            delivery.capture(binding, store, result)
        if _delivery is None:
            try:
                delivery.release_local(self.registry, token)
            except (ToolError, PermissionError, ValueError):
                raise _missing() from None
        return result

    @staticmethod
    def _detail(binding, store, config, memory_id):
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
            if episode_dependencies.marked(row):
                if not episode_dependencies.available(store, row):
                    raise _missing()
                result["reason"] = "operator-report:" + result["reason"].split(":")[1]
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
        with self._direct_writer(token, binding, store, forget=memory_id):
            return self._forget(binding, store, memory_id)

    @staticmethod
    def _forget(binding, store, memory_id):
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
