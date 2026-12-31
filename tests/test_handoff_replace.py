import asyncio
import time

import pytest

from strata_memory.governance.errors import ToolError
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_lesson import FIELDS
from tests.test_handoff_lesson import lesson as lesson
from tests.test_handoff_verify import PROGRAM
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register

FIX = dict(
    FIELDS,
    event="new-check",
    problem="Sample returned an incorrect value",
    cause="Constant was absent",
    condition="Local fixture",
    solution="Set the demo return value to 42",
)


@pytest.fixture
def entry(lesson, register):
    verify = register(PROGRAM)
    assert run(*verify)["state"] == "passed"
    preview = lesson(verify)
    old = lesson(verify, "--approve", preview["approval"])
    return verify, old


def test_replace_verified_episode(lesson, entry, intake):
    verify, old = entry
    flags = ["--replace", old["handoff_reference"]]
    draft = lesson(verify, *flags, fields=FIX)
    assert draft["state"] == "pending" and draft["replaces_id"] == old["id"]
    assert FIELDS["problem"] in draft["previous_claim"] and FIX["problem"] in draft["claim"]
    approved = [*flags, "--approve", draft["approval"]]
    with pytest.raises(ValueError):
        lesson(verify, *approved, fields=dict(FIX, solution="Return 41"))
    new = lesson(verify, *approved, fields=FIX)
    assert new == lesson(verify, *approved, fields=FIX)
    _, service, writer, _, mid, _ = intake
    token = writer.read_text()
    before = service.get(token, {"memory_id": old["id"]})
    assert before["status"] == "archived" and before["superseded_by"] == new["id"]
    assert service.get(token, {"memory_id": new["id"]})["supersedes_id"] == old["id"]
    _, store, _ = service._context(token, "get")
    store.rebuild_fts()
    hits = asyncio.run(service.recall(token, {"query": "Sample"}))["hits"]
    assert [item["id"] for item in hits] == [new["id"]]
    service.forget(token, {"memory_id": mid})
    for item in (old, new):
        with pytest.raises(ToolError):
            service.get(token, {"memory_id": item["id"]})
    with pytest.raises(ValueError):
        lesson(verify, *approved, fields=FIX)


def test_wrong_target_and_no_forget(lesson, entry, intake):
    verify, old = entry
    _, service, writer, _, _, _ = intake
    ref = old["handoff_reference"]
    for bad in (
        "",
        ref.replace(old["sha256"], "0" * 64),
        ref.rsplit(":", 1)[0] + ":" + "0" * 64,
        intake[0][-1].split("=", 1)[1],
    ):
        with pytest.raises(ValueError):
            lesson(verify, "--replace", bad, fields=FIX)
    weak = writer.with_name("weak")
    weak.write_text(
        service.registry.issue_credential("binding", allowed_ops=["remember", "get"], expires_at=time.time() + 600)
    )
    weak.chmod(0o600)
    with pytest.raises(ValueError):
        lesson(verify, "--replace", ref, fields=FIX, token=weak)
    assert service.get(writer.read_text(), dict(memory_id=old["id"]))["status"] == "active"


def test_cannot_drop_original_sources(lesson, entry, intake):
    from strata_memory.storage.episode_dependencies import metadata

    verify, old = entry
    _, service, writer, _, _, _ = intake
    token = writer.read_text()
    extra = metadata("e" * 64, {"base": old})
    other = asyncio.run(
        service.remember(
            token,
            dict(
                idempotency_key="case-extra",
                memory_type="episodic_event",
                fact_claim="Billing receipts use the local invoice formatter.",
                confidence_score=0.91,
                **extra,
            ),
        )
    )
    import hashlib

    mid = other["memory_id"]
    digest = hashlib.sha256(b"Billing receipts use the local invoice formatter.").hexdigest()
    reference = f"{mid}:{digest}:" + old["handoff_reference"].rsplit(":", 1)[1]
    assert service.get(token, dict(memory_id=mid))["status"] == "active"
    with pytest.raises(ValueError):
        lesson(verify, "--replace", reference, fields=FIX)
    assert service.get(token, dict(memory_id=mid))["status"] == "active"
