"""Revocation constraints for reviewed episodes. Never an authorization source."""

import hashlib
import json
import re
from datetime import datetime, timezone

from .project_state import IDENTITY_FIELDS

PREFIX = "experience-v2:"
TAG = "case-v2:"
_HEX = re.compile("[a-f0-9]{64}")


def _tag(reason):
    return TAG + hashlib.sha256(reason.encode()).hexdigest()[:48]


def metadata(proof, items):
    pairs = sorted((v["id"], v["sha256"]) for v in items.values())
    if not (
        1 <= len(pairs) <= 32
        and _HEX.fullmatch(proof)
        and len({mid for mid, _ in pairs}) == len(pairs)
        and all(re.fullmatch("[a-f0-9]{16}", mid) and _HEX.fullmatch(digest) for mid, digest in pairs)
    ):
        raise ValueError("INVALID_DEPENDENCIES")
    reason = PREFIX + proof + ":" + json.dumps(pairs, separators=(",", ":"))
    return dict(reason=reason, context_tags=[_tag(reason)])


def marked(row):
    tags = row.get("context_tags") if isinstance(row, dict) else row["context_tags"]
    return TAG in tags if isinstance(tags, str) else any(isinstance(t, str) and t.startswith(TAG) for t in (tags or ()))


def _declared(db, mid):
    return (
        db.execute(
            "SELECT 1 FROM memory_annotations WHERE memory_id=? AND reason GLOB 'experience-v2:*'", (mid,)
        ).fetchone()
        is not None
    )


def filter_rows(db, rows):
    # A lost tag must not orphan a still-present dependency manifest.
    # Batch the extra check for unmarked episodes on normal recall paths.
    ids = [r["id"] for r in rows if r["memory_type"] == "episodic_event" and not marked(r)]
    incomplete = set()
    for i in range(0, len(ids), 400):
        batch = ids[i : i + 400]
        marks = ",".join("?" for _ in batch)
        incomplete.update(
            r[0]
            for r in db.execute(
                f"SELECT memory_id FROM memory_annotations WHERE memory_id IN ({marks}) "
                "AND reason GLOB 'experience-v2:*'",
                batch,
            )
        )
    return [dict(row) for row in rows if row["id"] not in incomplete and (not marked(row) or visible(db, row))]


def _check(db, row, identity, now, ancestors, budget):
    if not marked(row):
        return row["memory_type"] != "episodic_event" or not _declared(db, row["id"])
    mid = row["id"]
    if len(ancestors) >= 8 or mid in ancestors:
        return False
    annotation = db.execute("SELECT reason FROM memory_annotations WHERE memory_id=?", (mid,)).fetchone()
    if not annotation or not isinstance(annotation[0], str) or not annotation[0].startswith(PREFIX):
        return False
    reason = annotation[0]
    tags = row.get("context_tags") if isinstance(row, dict) else row["context_tags"]
    if (json.loads(tags) if isinstance(tags, str) else tags) != [_tag(reason)] or len(reason) > 4000:
        return False
    proof, raw = reason[len(PREFIX) :].split(":", 1)
    pairs = json.loads(raw)
    if type(pairs) is not list or not 1 <= len(pairs) <= 32 or not _HEX.fullmatch(proof):
        return False
    budget[0] -= len(pairs)
    if budget[0] < 0:
        return False
    binding, _, _, tenant, user = identity
    stamp = now.isoformat()
    for parent, digest in pairs:
        if not re.fullmatch("[a-f0-9]{16}", parent) or not _HEX.fullmatch(digest):
            return False
        source = db.execute(
            "SELECT id,memory_type,context_tags,created_at,expires_at,valid_from,fact_claim "
            "FROM memories WHERE id=? AND " + VISIBLE,
            (parent, tenant, user, stamp, stamp, binding),
        ).fetchone()
        if (
            not source
            or datetime.fromisoformat(source["created_at"]) > now
            or (source["valid_from"] is not None and datetime.fromisoformat(source["valid_from"]) > now)
            or (source["expires_at"] is not None and datetime.fromisoformat(source["expires_at"]) <= now)
            or hashlib.sha256(source["fact_claim"].encode()).hexdigest() != digest
            or not _check(db, source, identity, now, ancestors | {mid}, budget)
        ):
            return False
    return True


def visible(db, row):
    if not marked(row):
        return row["memory_type"] != "episodic_event" or not _declared(db, row["id"])
    scope = db.execute("SELECT * FROM project_identity WHERE singleton=1").fetchone()
    if not scope or row["tenant_id"] != scope["tenant_id"] or row["user_id"] != scope["user_id"]:
        return False
    try:
        return _check(
            db,
            row,
            tuple(scope[k] for k in IDENTITY_FIELDS),
            datetime.now(timezone.utc).replace(microsecond=0),
            set(),
            [128],
        )
    except (ValueError, TypeError, RecursionError, OverflowError, AttributeError):
        return False


def available(store, row):
    if not row or (not marked(row) and row.get("memory_type") != "episodic_event"):
        return bool(row)
    with store._conn() as db:
        return visible(db, row)


VISIBLE = """tenant_id=? AND user_id=? AND status='active' AND valid_to IS NULL
            AND (valid_from IS NULL OR valid_from<=?) AND (expires_at IS NULL OR expires_at>?)
            AND superseded_by IS NULL AND is_scratch=0 AND is_negative_schema=0 AND sensitivity='normal'
            AND memory_type IN ('episodic_event','user_preference') AND length(CAST(fact_claim AS BLOB))<=1024
            AND NOT EXISTS(SELECT 1 FROM memory_tombstones WHERE memory_id=memories.id)
            AND EXISTS(SELECT 1 FROM idempotency_ledger WHERE binding_id=? AND memory_id=memories.id
                       AND operation='remember' AND state='committed')"""
