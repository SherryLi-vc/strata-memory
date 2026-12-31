import asyncio
import hashlib

import pytest

from strata_memory.governance.errors import ToolError
from strata_memory.remote.delivery import ReadDelivery
from strata_memory.storage.episode_dependencies import metadata
from tests.test_handoff_cli import intake as intake


def branch(service, token, mid, claim, word):
    text = f"The {word} handler trims whitespace in the payment client."
    data = metadata("f" * 64, {"base": dict(id=mid, sha256=hashlib.sha256(claim.encode()).hexdigest())})
    response = asyncio.run(
        service.remember(
            token,
            dict(idempotency_key=word, memory_type="episodic_event", fact_claim=text, confidence_score=0.95, **data),
        )
    )
    return response["memory_id"], text


def test_transitive_revoke_and_delivery(intake):
    _, service, writer, _, mid, claim = intake
    token = writer.read_text()
    parent, text = branch(service, token, mid, claim, "checkout")
    child, _ = branch(service, token, parent, text, "billing")
    binding, store, _ = service._context(token, "get")
    scope = dict(tenant_id="org", user_id="person")

    def ids():
        result = asyncio.run(service.recall(token, {"query": "whitespace"}))
        return {hit["id"] for hit in result["hits"]}

    assert ids() == {parent, child}
    receipt = ReadDelivery("get", 1)
    detail = service.get(token, dict(memory_id=child), _delivery=receipt)
    assert detail["reason"].startswith("operator-report:") and parent not in str(detail)
    assert len(store.fts_search("whitespace", **scope)) == 2
    service.forget(token, dict(memory_id=mid))
    assert not ids()
    assert not store.fts_search("whitespace", **scope)
    assert not store.iter_for_index(**scope)
    with pytest.raises(ValueError):
        receipt._snapshot(binding)
    for target in (parent, child):
        with pytest.raises(ToolError, match="not found|unavailable|No memory"):
            service.get(token, dict(memory_id=target))
        assert service.forget(token, dict(memory_id=target))["deleted_count"] == 1


@pytest.mark.parametrize("change", ["alter", "archived", "expired", "annotation", "missing", "tag"])
def test_dependency_invalid(intake, change):
    _, service, writer, _, mid, claim = intake
    token = writer.read_text()
    parent, _ = branch(service, token, mid, claim, "checkout")
    _, store, _ = service._context(token, "get")
    with store._conn() as db:
        if change == "alter":
            db.execute("UPDATE memories SET fact_claim='changed' WHERE id=?", (mid,))
        elif change == "archived":
            db.execute("UPDATE memories SET status='archived' WHERE id=?", (mid,))
        elif change == "expired":
            db.execute("UPDATE memories SET expires_at='2020-01-01T00:00:00+00:00' WHERE id=?", (mid,))
        elif change == "tag":
            db.execute("UPDATE memories SET context_tags='[]' WHERE id=?", (parent,))
        elif change == "annotation":
            db.execute("UPDATE memory_annotations SET reason='changed' WHERE memory_id=?", (parent,))
        else:
            db.execute("DELETE FROM memory_annotations WHERE memory_id=?", (parent,))
    with pytest.raises(ToolError):
        service.get(token, dict(memory_id=parent))


def test_cycle_denied_even_with_matching_claim_hashes(intake):
    import json

    _, service, writer, _, mid, claim = intake
    token = writer.read_text()
    parent, text = branch(service, token, mid, claim, "checkout")
    child, next_text = branch(service, token, parent, text, "billing")
    _, store, _ = service._context(token, "get")
    frame = metadata("e" * 64, {"back": dict(id=child, sha256=hashlib.sha256(next_text.encode()).hexdigest())})
    with store.transaction(), store._conn() as db:
        db.execute("UPDATE memory_annotations SET reason=? WHERE memory_id=?", (frame["reason"], parent))
        db.execute("UPDATE memories SET context_tags=? WHERE id=?", (json.dumps(frame["context_tags"]), parent))
    for target in (parent, child):
        with pytest.raises(ToolError):
            service.get(token, dict(memory_id=target))
