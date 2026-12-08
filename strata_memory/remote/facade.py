"""Three tools, whitelisted output and constant error messages."""

import json
import math
import sqlite3
from uuid import uuid4

from mcp.types import CallToolResult, TextContent

from ..governance import ToolError
from .contracts import VALIDATORS

ERRORS = {
    "INVALID_ARGUMENT": "Arguments do not match the tool contract.",
    "QUALITY_REJECTED": "Memory does not satisfy the quality or source requirements.",
    "SECRET_DETECTED": "Remove credentials from the proposed memory.",
    "NOT_FOUND_OR_FORBIDDEN": "Memory is unavailable in this project.",
    "IDEMPOTENCY_CONFLICT": "The operation key already identifies a different payload.",
    "MEMORY_DELETED": "The original memory was deleted; replay cannot restore it.",
    "CONFLICT_REQUIRES_REVIEW": "Existing memory metadata differs; review the fact before replacing it.",
    "FORBIDDEN": "This credential does not permit the operation.",
    "UNAUTHENTICATED": "An active project credential is required.",
    "UNSUPPORTED_CAPABILITY": "Historical recall is not available on this interface.",
    "PROJECT_BINDING_INVALID": "Project storage identity is unavailable.",
    "STORE_BUSY": "Storage is busy; retry the same operation key.",
    "TEMPORARY_UNAVAILABLE": "The service could not complete this operation.",
    "RATE_LIMITED": "Request limit reached; retry later.",
}
RETRYABLE = {"STORE_BUSY", "TEMPORARY_UNAVAILABLE", "RATE_LIMITED"}


def _source_trust(raw):
    """Presence of a caller declaration is not verification or authority."""
    claimed = raw.get("_source_claim_present") is True or raw.get("source") or raw.get("source_repo")
    return "caller_asserted" if claimed else "unknown"


def result(data, request_id, *, error=False):
    value = {"schema_version": "1.0", "request_id": request_id, **data}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(value, ensure_ascii=False))],
        structuredContent=value,
        isError=error,
    )


def failure(code, request_id):
    return result(
        {"status": "error", "error": {"code": code, "message": ERRORS[code], "retry_safe": code in RETRYABLE}},
        request_id,
        error=True,
    )


class MemoryFacade:
    def __init__(self, service):
        self.service = service

    async def call(self, token, name, arguments, *, request_id=None):
        request_id = request_id or str(uuid4())
        try:
            validator = VALIDATORS.get(name)
            if not validator or not validator.is_valid(arguments):
                return failure("INVALID_ARGUMENT", request_id)
            if name == "strata_remember":
                args = {"reason": None, "source": None, "context_tags": [], **arguments}
                # NaN is a Python float, but never a valid public JSON number.
                if not math.isfinite(args["confidence_score"]):
                    return failure("INVALID_ARGUMENT", request_id)
                data = await self.service.remember(token, args)
            elif name == "strata_recall":
                if arguments.get("include_history"):
                    return failure("UNSUPPORTED_CAPABILITY", request_id)
                raw = await self.service.recall(token, {k: v for k, v in arguments.items() if k != "include_history"})
                cards = []
                for hit in raw["hits"]:
                    breakdown = hit.get("score_breakdown")
                    if not isinstance(breakdown, dict) or breakdown.get("ranking_policy") != "relevance_first_v1":
                        return failure("TEMPORARY_UNAVAILABLE", request_id)
                    # Validate provenance; never label an old/unknown score with the new policy.
                    secondary = breakdown.get("secondary_score")
                    score = hit.get("score")
                    if not all(type(value) in (int, float) and math.isfinite(value) for value in (score, secondary)):
                        return failure("TEMPORARY_UNAVAILABLE", request_id)
                    card = {
                        "memory_id": hit["id"],
                        "summary": hit["summary"],
                        "memory_type": hit["memory_type"],
                        "validity": "current",
                        "score": score,
                        "score_breakdown": {
                            "ranking_policy": breakdown["ranking_policy"],
                            "secondary_score": secondary,
                        },
                        "source_trust": _source_trust(hit),
                    }
                    if len(json.dumps([*cards, card], ensure_ascii=False)) > 6000:
                        break
                    cards.append(card)
                dropped = len(raw["hits"]) - len(cards)
                data = {
                    "status": "ok",
                    "memories": cards,
                    "hit_count": len(cards),
                    "retrieval_mode": "lexical_bm25",
                    "indexed": False,
                    "source_verification": "not_checked",
                    "vector_unavailable": True,
                    "truncated": bool(raw.get("truncated") or dropped),
                    "truncation": {**raw.get("truncation", {}), "facade_budget_dropped": dropped},
                }
            else:
                raw = self.service.get(token, arguments)
                data = {
                    key: raw.get(key)
                    for key in (
                        "memory_id",
                        "memory_type",
                        "reason",
                        "source",
                        "context_tags",
                        "status",
                        "created_at",
                        "updated_at",
                        "supersedes_id",
                        "superseded_by",
                        "source_verification",
                    )
                }
                data.update(
                    fact_claim=raw["fact_claim"][:4000],
                    truncated=len(raw["fact_claim"]) > 4000,
                    source_trust=_source_trust(raw),
                )
            return result(data, request_id)
        except ToolError as exc:
            return failure(exc.code if exc.code in ERRORS else "QUALITY_REJECTED", request_id)
        except sqlite3.OperationalError as exc:
            code = "STORE_BUSY" if getattr(exc, "sqlite_errorcode", None) in (5, 6) else "TEMPORARY_UNAVAILABLE"
            return failure(code, request_id)
        except Exception:
            # Never expose core exceptions, private paths, schema values or credentials.
            return failure("TEMPORARY_UNAVAILABLE", request_id)
