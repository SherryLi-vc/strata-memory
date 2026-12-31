"""Existing caller-asserted source semantics must agree across get and recall."""

import json
import time

import httpx
import pytest

from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.application.remote_semantic import OfflineRemoteRecallController
from strata_memory.remote.facade import MemoryFacade
from tests.test_project_memory import env as env
from tests.test_project_memory import payload


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("source,pointer", [(False, False), (True, False), (False, True), (True, True)])
async def test_source_presence_get_recall_consistency(env, source, pointer, offline):
    service, _, tokens, _ = env
    if offline:

        def no_send(request):
            raise AssertionError("No grant: transport must not run")

        controller = OfflineRemoteRecallController.open(
            service.registry, transport=httpx.MockTransport(no_send), secret_values={}
        )
        service = ProjectMemoryService(service.registry, remote_semantic=controller)
    facade = MemoryFacade(service)
    fields = {}
    if source:
        fields["source"] = {"kind": "document", "ref": "synthetic-nonexistent-source"}
    if pointer:
        fields.update(source_repo="/synthetic-nonexistent-repo", source_path="invented.md", source_rev="a" * 40)
    remembered = await facade.call(tokens["a"], "strata_remember", payload(**fields))
    assert not remembered.isError
    mid = remembered.structuredContent["memory_id"]
    detail = await facade.call(tokens["a"], "strata_get", {"memory_id": mid})
    recalled = await facade.call(tokens["a"], "strata_recall", {"query": "amber"})
    assert not detail.isError and not recalled.isError
    card = recalled.structuredContent["memories"][0]
    expected = "caller_asserted" if source or pointer else "unknown"
    assert card["memory_id"] == mid
    assert detail.structuredContent["source_trust"] == card["source_trust"] == expected
    assert (
        detail.structuredContent["source_verification"]
        == recalled.structuredContent["source_verification"]
        == "not_checked"
    )
    assert set(card["score_breakdown"]) == {"ranking_policy", "secondary_score"}
    assert card["score_breakdown"]["ranking_policy"] == "relevance_first_v1"
    for response in (detail, recalled):
        assert json.loads(response.content[0].text) == response.structuredContent
    serialized = recalled.content[0].text
    assert "synthetic-nonexistent" not in serialized
    assert "invented.md" not in serialized
    assert "_source_claim_present" not in serialized
    assert '"trusted"' not in serialized
    assert not (await facade.call(tokens["b"], "strata_recall", {"query": "amber"})).structuredContent["memories"]


@pytest.mark.parametrize(
    "fields",
    [
        {"source_trust": "trusted"},
        {"source": {"kind": "document", "ref": "fake", "trusted": True}},
    ],
)
async def test_source_forgery_still_rejected(env, fields):
    service, _, tokens, _ = env
    response = await MemoryFacade(service).call(tokens["a"], "strata_remember", payload(**fields))
    assert response.isError
    assert response.structuredContent["error"]["code"] == "INVALID_ARGUMENT"


# UX-ORIGIN-23: bounded version attribution on strata_get only. All values are synthetic.
REPO = "/synthetic-nonexistent-repo-ux23"
PATH = "invented-ux23.md"
REV = "0123456789abcdef0123456789abcdef01234567"
GET_CARD_KEYS = {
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
    "fact_claim",
    "truncated",
    "source_verification",
    "source_trust",
    "source_revision",
}
RECALL_CARD_KEYS = {"memory_id", "summary", "memory_type", "validity", "score", "score_breakdown", "source_trust"}
RECALL_KEYS = {
    "status",
    "memories",
    "hit_count",
    "retrieval_mode",
    "indexed",
    "source_verification",
    "vector_unavailable",
    "truncated",
    "truncation",
}


@pytest.mark.parametrize(
    "fields,expected,trust",
    [
        ({"source_repo": REPO, "source_path": PATH, "source_rev": REV}, REV, "caller_asserted"),
        ({"source_repo": REPO, "source_path": PATH, "source_rev": REV.upper()}, REV, "caller_asserted"),
        ({"source_repo": REPO, "source_path": PATH, "source_rev": "tag:v1.0"}, None, "caller_asserted"),
        ({"source": {"kind": "document", "ref": "synthetic-nonexistent-source"}}, None, "caller_asserted"),
        ({}, None, "unknown"),
    ],
)
async def test_get_source_revision_real_pointer(env, fields, expected, trust):
    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    remembered = await facade.call(tokens["a"], "strata_remember", payload("ux23-real", **fields))
    assert not remembered.isError
    mid = remembered.structuredContent["memory_id"]
    detail = await facade.call(tokens["a"], "strata_get", {"memory_id": mid})
    assert not detail.isError
    data = detail.structuredContent
    assert json.loads(detail.content[0].text) == data
    assert set(data) == {"schema_version", "request_id", *GET_CARD_KEYS}
    assert data["source_revision"] == expected
    assert data["source_verification"] == "not_checked"
    assert data["source_trust"] == trust
    assert data["source"] == fields.get("source")
    assert data["reason"] is None
    serialized = detail.content[0].text
    # Repo, path and tags are never echoed by get.
    for hidden in (REPO, PATH, "tag:v1.0"):
        assert hidden not in serialized
    if expected is None:
        # No partial version either.
        for hidden in (REV, REV[:7]):
            assert hidden not in serialized


class _Detail:
    """Core-shaped detail dict; the facade must project only whitelisted fields."""

    def __init__(self, **overrides):
        self.raw = {
            "memory_id": "ux23-stub",
            "memory_type": "factual_truth",
            "fact_claim": "synthetic claim",
            "reason": None,
            "source": None,
            "context_tags": [],
            "status": "active",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "supersedes_id": None,
            "superseded_by": None,
            "source_verification": "verified",
            "authority": "admin",
            "approval": {"approved": True},
            "prediction": "confident",
            "source_trust": "trusted",
            "source_repo": REPO,
            "source_path": PATH,
            "source_rev": REV,
            **overrides,
        }

    def get(self, token, payload, **_):
        return dict(self.raw)


@pytest.mark.parametrize(
    "overrides,expected,trust",
    [
        ({"source_rev": "B" * 64}, "b" * 64, "caller_asserted"),
        ({"source_rev": "F" * 40}, "f" * 40, "caller_asserted"),
        ({"source_rev": REV[:7]}, None, "caller_asserted"),
        ({"source_rev": "tag:v9"}, None, "caller_asserted"),
        ({"source_rev": "g" * 40}, None, "caller_asserted"),
        ({"source_rev": REV + "0"}, None, "caller_asserted"),
        ({"source_rev": " "}, None, "caller_asserted"),
        ({"source_rev": None}, None, "caller_asserted"),
        ({"source_rev": 123}, None, "caller_asserted"),
        ({"source_repo": None}, None, "unknown"),
        # Presence of a repo alone is still a caller claim for trust, but never a version.
        ({"source_path": ""}, None, "caller_asserted"),
        ({"source_repo": None, "source_path": None, "source_rev": None}, None, "unknown"),
    ],
)
async def test_get_source_revision_projection_bounds(overrides, expected, trust):
    response = await MemoryFacade(_Detail(**overrides)).call(
        "synthetic-token", "strata_get", {"memory_id": "ux23-stub"}
    )
    assert not response.isError
    data = response.structuredContent
    assert set(data) == {"schema_version", "request_id", *GET_CARD_KEYS}
    assert data["source_revision"] == expected
    # Forged core labels cannot upgrade verification or trust.
    assert data["source_verification"] == "not_checked"
    assert data["source_trust"] == trust
    serialized = response.content[0].text
    for hidden in ("verified", "admin", "approved", "confident", REPO, PATH, "tag:v9", "gggggggg", REV[:7]):
        assert hidden not in serialized


async def test_get_source_revision_refused_reads_leak_nothing(env):
    service, registry, tokens, _ = env
    facade = MemoryFacade(service)
    remembered = await facade.call(
        tokens["a"],
        "strata_remember",
        payload("ux23-refused", source_repo=REPO, source_path=PATH, source_rev=REV),
    )
    assert not remembered.isError
    mid = remembered.structuredContent["memory_id"]
    reader = registry.issue_credential("a", allowed_ops=["get", "recall"], expires_at=time.time() + 3600)
    expected_error_keys = {"schema_version", "request_id", "status", "error"}

    async def refused(token, code):
        response = await facade.call(token, "strata_get", {"memory_id": mid})
        assert response.isError
        data = response.structuredContent
        assert set(data) == expected_error_keys
        assert data["error"]["code"] == code
        assert data["error"]["retry_safe"] is False
        serialized = response.content[0].text
        assert "source_revision" not in serialized
        for hidden in (REV, REV[:7], REPO, PATH, mid, "hit_count", "fact_claim"):
            assert hidden not in serialized

    await refused(tokens["b"], "NOT_FOUND_OR_FORBIDDEN")  # other project
    forgotten = service.forget(tokens["a"], {"memory_id": mid})  # no facade forget tool exists
    assert forgotten["status"] == "ok"
    await refused(reader, "NOT_FOUND_OR_FORBIDDEN")  # deleted
    remembered = await facade.call(
        tokens["a"],
        "strata_remember",
        payload("ux23-refused-2", source_repo=REPO, source_path=PATH, source_rev=REV),
    )
    mid = remembered.structuredContent["memory_id"]
    registry.set_policy("a", allowed_ops=["recall"], expires_at=time.time() + 3600)
    await refused(reader, "FORBIDDEN")  # policy shrink
    registry.revoke(reader)
    await refused(reader, "UNAUTHENTICATED")  # revoked


async def test_recall_shape_unchanged_by_source_revision(env):
    service, _, tokens, _ = env
    facade = MemoryFacade(service)
    remembered = await facade.call(
        tokens["a"],
        "strata_remember",
        payload("ux23-recall", source_repo=REPO, source_path=PATH, source_rev=REV),
    )
    assert not remembered.isError
    recalled = await facade.call(tokens["a"], "strata_recall", {"query": "amber"})
    assert not recalled.isError
    data = recalled.structuredContent
    assert set(data) == {"schema_version", "request_id", *RECALL_KEYS}
    assert data["source_verification"] == "not_checked"
    cards = data["memories"]
    assert [card["memory_id"] for card in cards] == [remembered.structuredContent["memory_id"]]
    for card in cards:
        assert set(card) == RECALL_CARD_KEYS
        assert card["source_trust"] == "caller_asserted"
        assert "source_revision" not in card
    serialized = recalled.content[0].text
    assert "source_revision" not in serialized
    for hidden in (REV, REPO, PATH):
        assert hidden not in serialized


# JOIN-23: a direct local lexical read whose live policy is narrowed after the real
# lexical result but before the one-shot local release must fail closed through the
# real facade. The old core returned the stale hit at this point.
async def test_join23_revocation(env, monkeypatch):
    import strata_memory.application.project_memory as project_memory

    service, registry, tokens, _ = env
    facade = MemoryFacade(service)
    claim = payload()["fact_claim"]
    remembered = await facade.call(
        tokens["a"],
        "strata_remember",
        payload("join23-revocation", source_repo=REPO, source_path=PATH, source_rev=REV),
    )
    assert not remembered.isError
    mid = remembered.structuredContent["memory_id"]
    lexical = []
    original = project_memory.recall_context

    async def recall_then_narrow(**kwargs):
        result = await original(**kwargs)
        lexical.append([hit["id"] for hit in result["hits"]])
        # Shrink the live policy to get only after the real lexical result and before
        # capture/release. Only the registry changes; the memory DB is not touched.
        registry.set_policy("a", allowed_ops=["get"], expires_at=time.time() + 3600)
        return result

    monkeypatch.setattr(project_memory, "recall_context", recall_then_narrow)
    denied = await facade.call(tokens["a"], "strata_recall", {"query": "amber port 8017"})
    assert denied.isError
    # The lexical path really found the memory; the stale result was still not returned.
    assert lexical == [[mid]]
    data = denied.structuredContent
    assert set(data) == {"schema_version", "request_id", "status", "error"}
    assert set(data["error"]) == {"code", "message", "retry_safe"}
    assert data["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"
    assert data["error"]["retry_safe"] is False
    assert json.loads(denied.content[0].text) == data
    serialized = denied.content[0].text
    for hidden in (mid, claim, "amber", REPO, PATH, REV, REV[:7], "hit_count", "memories"):
        assert hidden not in serialized
    for hidden in ("source_revision", "source_trust", "caller_asserted", "fact_claim"):
        assert hidden not in serialized

    # The same credential is still authorized for get: a fresh direct read reports the
    # caller's full revision without elevating trust.
    fresh = await facade.call(tokens["a"], "strata_get", {"memory_id": mid})
    assert not fresh.isError
    detail = fresh.structuredContent
    assert set(detail) == {"schema_version", "request_id", *GET_CARD_KEYS}
    assert detail["memory_id"] == mid
    assert detail["fact_claim"] == claim
    assert detail["source_revision"] == REV
    assert detail["source_trust"] == "caller_asserted"
    assert detail["source_verification"] == "not_checked"
    fresh_text = fresh.content[0].text
    for hidden in (REPO, PATH, '"trusted"', "verified"):
        assert hidden not in fresh_text

    # The narrowed policy is live: a further recall is refused at the front door and
    # never reaches the lexical read again.
    again = await facade.call(tokens["a"], "strata_recall", {"query": "amber port 8017"})
    assert again.isError and again.structuredContent["error"]["code"] == "FORBIDDEN"
    assert lexical == [[mid]]
