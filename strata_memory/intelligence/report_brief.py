"""Bounded, extractive suggestions. No model text is promoted to evidence."""

TASK = "summarize_reports_v1"
KINDS = ("preference", "observation", "constraint", "other")
LIMIT = 3


def schema(ids):
    return dict(
        type="object",
        required=["highlights"],
        additionalProperties=False,
        properties=dict(
            highlights=dict(
                type="array",
                maxItems=min(LIMIT, len(ids)),
                uniqueItems=True,
                items=dict(
                    type="object",
                    required=["id", "kind"],
                    additionalProperties=False,
                    properties=dict(id=dict(type="string", enum=ids), kind=dict(type="string", enum=KINDS)),
                ),
            )
        ),
    )


def _shape(data, keys):
    if type(data) is not dict or not all(type(k) is str for k in data) or data.keys() != keys:
        raise ValueError("INVALID_BRIEF")


def validate(data, ids):
    _shape(data, {"highlights"})
    rows = data["highlights"]
    if type(rows) is not list or len(rows) > LIMIT:
        raise ValueError("INVALID_BRIEF")
    picks = {}
    for row in rows:
        _shape(row, {"id", "kind"})
        key, kind = row["id"], row["kind"]
        if type(key) is not str or key not in ids or key in picks or type(kind) is not str or kind not in KINDS:
            raise ValueError("INVALID_BRIEF")
        picks[key] = kind
    return picks


def render(rows, picks=None):
    def quote(row):
        return {
            k: row[k]
            for k in ("claim", "message_id", "source", "role", "at", "start", "end", "evidence", "scope_digest")
        }

    pending = [r for r in rows if r["status"] == "pending"]
    method = "rules" if picks is None else "local_selector"
    index = {f"s{i}": row for i, row in enumerate(pending)}
    if picks is None:
        picks = dict.fromkeys(list(index)[:LIMIT])
    return dict(
        status="candidate",
        method=method,
        highlights=[dict(quote(index[key]), kind_hint=kind) for key, kind in picks.items()],
        omitted=[row["message_id"] for key, row in index.items() if key not in picks],
        conflicts=[quote(r) for r in rows if r["status"] == "conflict"],
        next_action="review_original_transcript",
    )
