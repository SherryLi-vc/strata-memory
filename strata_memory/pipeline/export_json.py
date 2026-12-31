"""JSON export of memories inside one tenant/user scope."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ..governance import ToolError, success_payload
from ..governance.source_pointer import extract_pointer_fields, parse_provenance
from ..storage.truth_store import TruthStore

EXPORT_FORMAT = "strata-memory-export-v1"

_COLUMNS = (
    "id",
    "tenant_id",
    "user_id",
    "session_id",
    "memory_type",
    "fact_claim",
    "summary",
    "detail",
    "layer",
    "status",
    "confidence",
    "importance",
    "is_scratch",
    "entity",
    "supersedes_id",
    "superseded_by",
    "authority",
    "context_tags",
    "provenance",
    "created_at",
    "updated_at",
    "valid_from",
    "valid_to",
)


def _export_memory(row: dict[str, Any]) -> dict[str, Any]:
    item = {key: _cell(row, key) for key in _COLUMNS}
    fields = extract_pointer_fields(parse_provenance(item.get("provenance")))
    for key in (
        "source_repo",
        "source_path",
        "source_rev",
        "source_anchor",
        "source_kind",
        "source_logic_key",
    ):
        item[key] = fields.get(key)
    return item


def _cell(row: dict[str, Any], key: str) -> Any:
    value = row.get(key)
    if key in {"context_tags", "provenance"} and isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    if key == "is_scratch":
        return bool(value)
    return value


def export_memories(
    *,
    store: TruthStore,
    user_id: str,
    tenant_id: str = "",
    session_id: str = "",
    include_archived: bool = False,
    limit: int = 500,
    offset: int = 0,
) -> dict[str, Any]:
    if not user_id or not str(user_id).strip():
        raise ToolError(
            "MISSING_USER_ID",
            "user_id is required.",
            fix="Pass the user_id whose memories should be exported.",
        )
    # Scope identity is exact from here to export_page, audit and the payload.
    # 'alice' and ' alice ' are distinct principals: never strip one into the
    # other, otherwise one principal's rows could be exported under the other's
    # scope. Only a blank-only user_id is rejected above (MISSING_USER_ID).
    user_id = str(user_id)
    tenant_id = tenant_id or ""
    page = max(1, min(int(limit or 500), 2000))
    start = max(0, int(offset or 0))
    # Session: '' (the default) means "no session filter". Any other supplied
    # literal, including a whitespace-only one such as ' ' or a padded ' a ',
    # is an exact session id and must not be stripped into a different session
    # or broadened to all sessions.
    session_id = session_id or ""
    scope = {
        "user_id": user_id,
        "tenant_id": tenant_id,
        "session_id": session_id,
        "include_archived": include_archived,
    }
    total, rows = store.export_page(**scope, limit=page, offset=start)
    memories = [_export_memory(row) for row in rows]
    remaining = max(0, total - start - len(memories))
    store.audit(
        "export_memories",
        tenant_id=scope["tenant_id"],
        user_id=scope["user_id"],
        session_id=scope["session_id"],
        target=scope["user_id"],
        summary=f"exported={len(memories)}",
    )
    return success_payload(
        {
            "format": EXPORT_FORMAT,
            "exported_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "scope": {
                "tenant_id": scope["tenant_id"],
                "user_id": scope["user_id"],
                "session_id": scope["session_id"],
                "include_archived": scope["include_archived"],
            },
            "count": len(memories),
            "total": total,
            "offset": start,
            "limit": page,
            "remaining": remaining,
            "next_offset": (start + len(memories)) if remaining else None,
            "memories": memories,
        },
        message=f"Exported {len(memories)} of {total} memories.",
    )
