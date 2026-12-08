"""Existing caller-asserted source semantics must agree across get and recall."""

import json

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
