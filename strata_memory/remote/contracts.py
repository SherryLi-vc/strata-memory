"""Bounded public contracts. Never return validator exceptions to callers."""

from jsonschema import Draft202012Validator
from mcp.types import Tool, ToolAnnotations

from ..governance.source_pointer import ALL_POINTER_KEYS


def text(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


def obj(properties, required):
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


REMEMBER = obj(
    {
        "idempotency_key": text(128),
        "memory_type": {
            "enum": ["factual_truth", "user_preference", "procedure_rule", "episodic_event", "decision_record"]
        },
        "fact_claim": text(4000),
        "confidence_score": {"type": "number", "minimum": 0, "maximum": 1},
        **{key: text(128 if key == "source_rev" else 512) for key in ALL_POINTER_KEYS},
        "supersedes_id": text(128),
        "reason": text(4000),
        "source": obj(
            {"kind": {"enum": ["document", "issue_comment", "manual", "conversation", "other"]}, "ref": text(512)},
            ["kind", "ref"],
        ),
        "context_tags": {"type": "array", "maxItems": 10, "items": text(64)},
    },
    ["idempotency_key", "memory_type", "fact_claim", "confidence_score"],
)
REMEMBER["allOf"] = [
    {"if": {"properties": {"memory_type": {"const": "decision_record"}}}, "then": {"required": ["reason"]}}
]
SCHEMAS = {
    "strata_remember": REMEMBER,
    "strata_recall": obj(
        {
            "query": text(2000),
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            "include_history": {"type": "boolean"},
        },
        ["query"],
    ),
    "strata_get": obj({"memory_id": text(128)}, ["memory_id"]),
}
VALIDATORS = {name: Draft202012Validator(schema) for name, schema in SCHEMAS.items()}


def tools():
    return [
        Tool(
            name=name,
            description={
                "strata_remember": "Remember a fact with a stable key; decisions require reason and source pointer.",
                "strata_recall": "Recall bounded current project memory cards using lexical retrieval.",
                "strata_get": "Read a project memory and rationale; sources are unverified.",
            }[name],
            inputSchema=schema,
            annotations=ToolAnnotations(
                readOnlyHint=name != "strata_remember",
                destructiveHint=name == "strata_remember",
                idempotentHint=True,
                openWorldHint=False,
            ),
        )
        for name, schema in SCHEMAS.items()
    ]
