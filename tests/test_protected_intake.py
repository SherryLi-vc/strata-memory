import json
from argparse import Namespace

import pytest

from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.governance import ToolError
from strata_memory.ops import ingest
from strata_memory.ops import source_loss as loss
from strata_memory.ops.recovery import RecoveryError
from tests.test_host_experience import preview, save
from tests.test_host_experience import setup as setup
from tests.test_project_memory import env as env
from tests.test_project_memory import payload
from tests.test_source_loss import lose, recover
from tests.test_source_loss import protected as protected


def head(opts):
    return loss._head(opts["witness"], opts["series"])


@pytest.fixture
def client(env, protected):
    _, registry, tokens, root = env
    opts, _ = protected
    return ProjectMemoryService(registry, recovery_writer=loss.RecoveryWriter(**opts)), tokens["a"], opts, root


@pytest.mark.asyncio
async def test_project(client, env):
    s, t, o, root = client
    data = payload("fresh", fact_claim="The project backend serves requests on port 2209.")
    result = await s.remember(t, data)
    assert result == await s.remember(t, data)
    with pytest.raises(ToolError):
        await s.remember(t, payload("fresh"))
    mid = dict(memory_id=result["memory_id"])
    assert "2209" in s.get(t, mid)["detail"]
    assert (await s.recall(t, dict(query="2209")))["hits"]
    with pytest.raises(RecoveryError):
        await s.remember(env[2]["b"], data)
    assert head(o)["seq"] == 4
    assert s.forget(t, mid)["deleted_count"] == 1
    assert s.forget(t, mid)["already_deleted"]
    s.registry.revoke(t)
    with pytest.raises(ToolError):
        await s.remember(t, data)
    assert head(o)["seq"] == 6


@pytest.mark.asyncio
async def test_failure(client, monkeypatch):
    s, t, o, root = client
    data = payload("fresh", fact_claim="There is a second project gateway in Berlin.")
    with monkeypatch.context() as m:

        def fail(*args):
            raise OSError("disk")

        m.setattr(loss, "_seal", fail)
        with pytest.raises(OSError):
            await s.remember(t, data)
    assert head(o)["state"] == "pending"
    with pytest.raises(RecoveryError):
        await s.remember(t, data)
    loss.repair(**o, maintenance_confirmed=True)
    assert (await s.remember(t, data))["memory_id"]
    assert head(o)["seq"] == 4
    (o["archive"] / head(o)["snapshot"]).write_bytes(b"broken")
    with pytest.raises(RecoveryError):
        await s.remember(t, data)
    path = root / "a/truth/strata.db"
    path.rename(root / "lost")
    with pytest.raises(RecoveryError):
        await s.remember(t, payload("later"))
    assert not path.exists()


@pytest.mark.asyncio
async def test_intake(client):
    s, t, o, root = client
    token = root / "secret"
    token.write_text(t)
    token.chmod(0o600)
    args = Namespace(registry=s.registry.path, token_file=token, replace=None, approve=None, **o)
    scope = dict(binding_id="a", project_id="a", tenant_id="t", user_id="u", memory_space_id="shared")
    for i in range(2):
        raw = json.dumps(
            dict(
                scope=scope,
                conversation_id="chat",
                messages=[
                    dict(
                        role="user", at=f"2026-12-14T1{i}:00:00Z", id=f"m{i}", text=f"本项目的 API 端口是 {9017 + i}。"
                    )
                ],
            )
        ).encode()
        args.approve = None
        args.approve = (await ingest._run(args, raw))["candidates"][0]["approval"]
        assert head(o)["seq"] == 2 + i * 2
        saved = await ingest._run(args, raw)
        assert saved["memory_id"] == (await ingest._run(args, raw))["memory_id"]
        args.replace = saved["handoff_reference"]
        assert head(o)["seq"] == 4 + i * 2
    assert s.forget(t, dict(memory_id=saved["memory_id"]))["deleted_count"] == 2
    lose(root)
    assert recover(o, root)


def test_experience(setup, tmp_path):
    (path, pin, service, t), data, _, count, *_ = setup
    o = dict(witness=tmp_path / "witness", archive=tmp_path / "archive")
    o["series"] = loss.enroll(
        registry_path=service.registry.path, binding_id="project", maintenance_confirmed=True, **o
    )["series"]
    args = (path, pin, ProjectMemoryService(service.registry, recovery_writer=loss.RecoveryWriter(**o)), t)
    draft = preview(*args, **data)
    assert save(args, draft) == save(args, draft)
    assert head(o)["seq"] == 4 and count() == (1, 1, 1)


def test_concurrent_retry(client):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    service, token, opts, _ = client
    gate = Barrier(2)

    def worker():
        gate.wait(timeout=5)
        return asyncio.run(service.remember(token, payload("shared", fact_claim="The checkout retry limit is three.")))

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = [workers.submit(worker) for _ in range(2)]
        assert first.result(timeout=10) == second.result(timeout=10)
    assert head(opts)["seq"] == 4
