import json

import pytest

from strata_memory import server
from strata_memory.config import Config, save_config
from tests.test_cli_inspection import init, signature
from tests.test_cli_inspection import palace as palace


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for attr in ("_config", "_chroma", "_store", "_embed_provider", "_embed_sig", "_auditor"):
        monkeypatch.setattr(server, attr, None)
    yield
    if server._chroma is not None:
        server._chroma.close()


async def call(name, **payload):
    return json.loads((await server.handle_call_tool("strata_" + name, payload))[0].text)


@pytest.mark.parametrize("action", ["stats", "doctor", "digest", "hygiene"])
async def test_absent(palace, action):
    result = await call(action)
    assert not palace.exists()
    assert result["status"] in ("degraded", "error")


async def test_readonly(palace):
    init(palace)
    before = signature(palace)
    assert (await call("stats", user_id="sam"))["user_slice"]["user_id"] == "sam"
    assert "issues" in await call("doctor")
    assert (await call("digest"))["dry_run"]
    assert (await call("hygiene", dry_run=True, rebuild_fts=True))["fts_rebuild"]["reason"] == "dry_run"
    for uri in ("strata://stats", "strata://audit/logs"):
        assert json.loads(await server.handle_read_resource(uri))["mode"] == "personal"
    assert before == signature(palace) and server._store is None


@pytest.mark.parametrize("action", ["digest", "hygiene"])
async def test_maintenance(palace, action):
    store = init(palace)
    before = signature(palace)
    for bad in (None, 0, [], "false"):
        assert (await call(action, dry_run=bad))["status"] == "error"
    assert signature(palace) == before
    assert not (await call(action, dry_run=False))["dry_run"]
    assert [r["tool_name"] for r in store.trajectory_summary()] == ["strata_" + action]


async def test_drift(palace, monkeypatch):
    init(palace)
    server._get_state()
    other = palace.parent / "other"
    init(other)
    before = signature(other)
    monkeypatch.setenv("STRATA_PALACE", str(other))
    assert (await call("stats"))["status"] == "degraded"
    assert signature(other) == before
    monkeypatch.setenv("STRATA_PALACE", str(palace))
    save_config(Config(palace_path=str(palace), mode="company", tenant_id="tenant"))
    assert (await call("stats"))["status"] == "degraded"


async def test_failed_maintenance_traced(palace, monkeypatch):
    store = init(palace)

    def fail(*args, **kwargs):
        raise ValueError("maintenance failed")

    monkeypatch.setattr(server, "run_digest", fail)
    await call("digest", dry_run=False)
    assert store.trajectory_summary() == [{"tool_name": "strata_digest", "result_status": "error", "n": 1}]


async def test_explicit_wrong_palace(palace, monkeypatch):
    init(palace)
    server._get_state()
    other = palace.parent / "other"
    init(other)
    before = signature(palace.parent)
    monkeypatch.setenv("STRATA_PALACE", str(other))
    assert (await call("digest", dry_run=False))["status"] == "error"
    assert signature(palace.parent) == before


async def test_resource_wire_uri(palace):
    from pydantic import AnyUrl

    init(palace)
    before = signature(palace)
    for uri in ("strata://stats", "strata://audit/logs"):
        report = await server.handle_read_resource(AnyUrl(uri))
        assert json.loads(report)["mode"] == "personal"
    with pytest.raises(ValueError) as unknown:
        await server.handle_read_resource(AnyUrl("strata://stats?private=marker"))
    assert "marker" not in str(unknown.value)
    assert signature(palace) == before
