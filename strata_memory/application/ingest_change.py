"""Replace one supported user report under an explicit, fresh project review."""

import hashlib
import re

from ..governance.source_pointer import extract_pointer_fields, row_provenance
from ..storage import project_state
from .host_background import _eligible
from .host_experience import _link
from .ingest import _VERSION, _extract, _guard, _prepare, _require, _scope


def _original(store, binding, token, mid, digest, engineering_topic):
    old = store.get_by_id(mid)
    _require(
        old
        and old["user_id"] == binding["user_id"]
        and old["tenant_id"] == binding["tenant_id"]
        and old["sensitivity"] == "normal"
        and not old["is_scratch"]
        and not old["is_negative_schema"]
        and not any(extract_pointer_fields(row_provenance(old)).values())
        and hashlib.sha256(old["fact_claim"].encode()).hexdigest() == digest
    )
    note = project_state.annotations(store, mid)
    _require(note and note["source"] and note["source"]["kind"] == "conversation")
    match = re.fullmatch(r"([\w.-]+)/([\w.-]+)@(.{20}):user:0-[0-9]+:[0-9a-f]{64}", note["source"]["ref"], re.ASCII)
    _require(match)
    chat, msg, stamp = match.groups()
    # Rebuild the source digest and original governed request. A matching reason string alone is insufficient.
    transcript = dict(
        scope=_scope(binding),
        conversation_id=chat,
        messages=[dict(role="user", at=stamp, id=msg, text=old["fact_claim"])],
    )
    (item,) = _extract(transcript, binding, token, engineering_topic)
    key, payload, _, metadata = _prepare(item)
    prior = project_state.lookup_request(store, binding["binding_id"], key)
    _require(
        prior
        and prior["state"] == "committed"
        and prior["memory_id"] == mid
        and prior["payload_digest"] == payload
        and old["memory_type"] == item["memory_type"]
        and note == dict(source=metadata["source"], reason=metadata["reason"])
    )
    return old, item


def _review(store, binding, token, transcript, mid, digest, engineering_topic):
    _require(type(mid) is str and 0 < len(mid) <= 128 and type(digest) is str and re.fullmatch("[a-f0-9]{64}", digest))
    old, source = _original(store, binding, token, mid, digest, engineering_topic)
    (new,) = _extract(transcript, binding, token, engineering_topic)
    _require(
        len(transcript["messages"]) == 1
        and source["slot"] == new["slot"]
        and source["value"] != new["value"]
        and source["key"] != new["key"]
        and new["at"] > source["at"]
    )
    key, payload, _, _ = _prepare(new)
    prior = project_state.lookup_request(store, binding["binding_id"], key)
    if prior is None:
        _require(old["status"] == "active")
        expected = mid
        sha = digest
    else:
        expected = prior["memory_id"]
        _require(
            prior["state"] == "committed"
            and prior["payload_digest"] == payload
            and old["status"] == "archived"
            and old["superseded_by"] == expected
        )
        sha = hashlib.sha256(new["claim"].encode()).hexdigest()
        successor, actual = _original(store, binding, token, expected, sha, engineering_topic)
        _require(successor["supersedes_id"] == mid and actual == new)
    prefix = f"{_VERSION}:{source['slot']}:"
    with store._conn() as db:
        # Reject split-brain slot state, including a concurrent correction with another source.
        current = db.execute(
            """SELECT m.id FROM memories m JOIN memory_annotations a ON m.id=a.memory_id
            WHERE m.tenant_id=? AND m.user_id=? AND m.status='active' AND m.valid_to IS NULL
            AND substr(a.reason,1,?)=? LIMIT 2""",
            (binding["tenant_id"], binding["user_id"], len(prefix), prefix),
        ).fetchall()
        _require(len(current) == 1 and current[0][0] == expected)
        cfg = dict(items=dict(report=dict(id=expected, sha256=sha)))
        _require("report" in _eligible(db, cfg, tuple(_scope(binding).values())))
    review = dict(
        **new,
        previous_id=mid,
        previous_sha256=digest,
        previous_claim=source["claim"],
        previous_source=source["source"],
        previous_created_at=old["created_at"],
        status="recorded" if prior else "replacement",
    )
    return review, old


def preview_change(service, token, transcript, mid, digest, *, engineering_topic=None):
    with _guard(service, token, replacing=True) as (binding, store, _):
        return _review(store, binding, token, transcript, mid, digest, engineering_topic)[0]


async def confirm_change(service, token, transcript, review, *, approve, engineering_topic=None):
    _require(type(review) is dict and all(type(k) is str and type(v) in (str, int) for k, v in review.items()))
    original = review.copy()
    target = (original["previous_id"], original["previous_sha256"])
    current = preview_change(service, token, transcript, *target, engineering_topic=engineering_topic)
    if original["status"] == "replacement" and current["status"] == "recorded":
        original["status"] = "recorded"
    _require(current == original and approve(current.copy()) is True)
    with _guard(service, token, replacing=True, key=_prepare(original)[0]) as (binding, store, settings):
        fresh, old = _review(store, binding, token, transcript, *target, engineering_topic=engineering_topic)
        _require(fresh == original)
        saved = await service._remember_in_transaction(binding, store, settings, _prepare(fresh))
        _link(store, old, saved)
        # Check both directions and the current source while rollback remains possible.
        after, _ = _review(store, binding, token, transcript, *target, engineering_topic=engineering_topic)
        _require(after == dict(original, status="recorded"))
        return dict(saved, superseded=True, previous_id=old["id"])
