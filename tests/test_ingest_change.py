import asyncio
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from strata_memory.application.ingest import confirm, preview
from strata_memory.application.ingest_change import confirm_change, preview_change
from strata_memory.application.project_memory import ProjectMemoryService
from strata_memory.governance import ToolError
from strata_memory.governance.project_access import ProjectAccessRegistry
from strata_memory.ops.recovery import create_backup, restore_backup
from tests.test_ingest import allow, transcript
from tests.test_ingest import env as env


def source(port, day):
    data = transcript(f"本项目的 API 端口是 {port}。")
    data["messages"][0].update(id=f"id{port}", at=f"2026-12-{day:02d}T12:00:00Z")
    return data


@pytest.fixture
def original(env):
    service, token, _ = env
    data = transcript("The project API listens on port 9017.")
    (row,) = asyncio.run(preview(service, token, data))
    result = asyncio.run(confirm(service, token, data, row, approve=allow))
    return result["memory_id"], hashlib.sha256(row["claim"].encode()).hexdigest()


@pytest.mark.asyncio
async def test_history_and_replay(env, original):
    srv, token, _ = env
    data = source(9231, 15)
    review = preview_change(srv, token, data, *original)
    assert review["status"] == "replacement" and "9017" in review["previous_claim"]
    result = await confirm_change(srv, token, data, review, approve=allow)
    assert await confirm_change(srv, token, data, review, approve=allow) == result
    assert result["superseded"]
    old = srv.get(token, dict(memory_id=original[0]))
    new = srv.get(token, dict(memory_id=result["memory_id"]))
    assert old["status"] == "archived" and old["superseded_by"] == result["memory_id"]
    assert new["status"] == "active" and new["supersedes_id"] == original[0]
    assert old["source"]["ref"] == review["previous_source"] and new["source"]["ref"] == review["source"]
    assert [r["id"] for r in (await srv.recall(token, dict(query="API 9017 9231")))["hits"]] == [result["memory_id"]]
    following = source(9210, 16)
    selected = preview_change(
        srv, token, following, result["memory_id"], hashlib.sha256(review["claim"].encode()).hexdigest()
    )
    await confirm_change(srv, token, following, selected, approve=allow)
    with pytest.raises(ValueError):
        await confirm_change(srv, token, data, review, approve=allow)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "weak",
        "wrong_project",
        "same",
        "older",
        "different",
        "tamper",
        "revoked",
        "delete",
        "rollback",
        "decline",
        "forged",
    ],
)
async def test_refuse(env, original, case, monkeypatch):
    srv, token, other = env
    data = source(9231, 15)
    row = preview_change(srv, token, data, *original)
    credential = token
    if case == "weak":
        credential = srv.registry.issue_credential(
            "alpha", allowed_ops=["get", "remember"], expires_at=time.time() + 600
        )
    if case == "wrong_project":
        credential = other
    if case == "same":
        data = source(9017, 15)
    if case == "older":
        data = source(9210, 11)
    if case == "different":
        data["messages"][0]["text"] = "I prefer English replies."
    if case == "tamper":
        row["previous_claim"] = "wrong"
    if case == "forged":
        from strata_memory.storage import project_state

        _, store, _ = srv._context(token, "get")
        with store._conn() as db:
            db.execute(
                "UPDATE memory_annotations SET source_json=? WHERE memory_id=?",
                ('{"kind":"conversation","ref":"spoof"}', original[0]),
            )
        assert project_state.annotations(store, original[0])["source"]["ref"] == "spoof"
    if case == "rollback":
        from strata_memory.application import ingest_change

        link = ingest_change._link

        def fail(*args):
            link(*args)
            raise ValueError

        monkeypatch.setattr(ingest_change, "_link", fail)

    def review(_):
        if case == "delete":
            srv.forget(token, dict(memory_id=original[0]))
        if case == "revoked":
            srv.registry.revoke(token)
        return case != "decline"

    with pytest.raises((ValueError, ToolError)):
        await confirm_change(srv, credential, data, row, approve=review)
    check = srv.registry.issue_credential("alpha", allowed_ops=["get", "recall"], expires_at=time.time() + 600)
    hits = (await srv.recall(check, dict(query="API 9017 9231")))["hits"]
    assert [r["id"] for r in hits] == ([] if case == "delete" else [original[0]])


def test_race(env, original):
    srv, token, _ = env
    gate = Barrier(2)

    def approve(_):
        gate.wait(10)
        return True

    def work(port):
        data = source(port, 15)
        row = preview_change(srv, token, data, *original)
        try:
            return asyncio.run(confirm_change(srv, token, data, row, approve=approve))["memory_id"]
        except ValueError:
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = [x for x in pool.map(work, [9020, 9021]) if x]
    assert winners == [srv.get(token, dict(memory_id=original[0]))["superseded_by"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_old_backup(tmp_path, env, original, delete):
    srv, token, _ = env
    params = dict(registry_path=srv.registry.path, binding_id="alpha", maintenance_confirmed=True)
    create_backup(**params, destination=tmp_path / "backup")
    data = source(9231, 15)
    row = preview_change(srv, token, data, *original)
    new = await confirm_change(srv, token, data, row, approve=allow)
    if delete:
        srv.forget(token, dict(memory_id=new["memory_id"]))
    restore_backup(**params, backup_dir=tmp_path / "backup", destination=tmp_path / "restored")
    auth = ProjectAccessRegistry.open_existing(tmp_path / "restored/access.db")
    ops = ["get", "recall", "remember", "forget"]
    auth.set_policy("alpha", allowed_ops=ops, expires_at=time.time() + 600)
    fresh = auth.issue_credential("alpha", allowed_ops=ops, expires_at=time.time() + 600)
    restored = ProjectMemoryService(auth)
    hits = (await restored.recall(fresh, dict(query="API 9017 9231")))["hits"]
    assert [r["id"] for r in hits] == ([] if delete else [new["memory_id"]])
    if not delete:
        assert restored.get(fresh, dict(memory_id=original[0]))["status"] == "archived"
        assert await confirm_change(restored, fresh, data, row, approve=allow) == new
    else:
        for mid in (original[0], new["memory_id"]):
            with pytest.raises(ToolError, match="unavailable"):
                restored.get(fresh, dict(memory_id=mid))
        with pytest.raises(ValueError):
            await confirm_change(restored, fresh, data, row, approve=allow)


@pytest.mark.asyncio
async def test_cli_correction(env, tmp_path):
    import json
    from argparse import Namespace

    from strata_memory.ops.ingest import _run

    srv, token, _ = env
    key = tmp_path / "cred"
    key.write_text(token)
    key.chmod(0o600)
    args = Namespace(token_file=key, registry=srv.registry.path, approve=None, replace=None)
    raw = json.dumps(source(9017, 13)).encode()
    args.approve = (await _run(args, raw))["candidates"][0]["approval"]
    old = await _run(args, raw)
    args.replace = old["handoff_reference"]
    changed = json.dumps(source(8011, 14)).encode()
    with pytest.raises(ValueError):
        await _run(args, changed)
    args.approve = None
    (review,) = (await _run(args, changed))["candidates"]
    assert review["status"] == "replacement" and "9017" in review["previous_claim"]
    args.approve = review["approval"]
    with pytest.raises(ValueError):
        await _run(args, changed + b" ")
    new = await _run(args, changed)
    assert new == await _run(args, changed)
    assert new["previous_id"] == old["memory_id"] and new["handoff_reference"] != old["handoff_reference"]
    args.replace = None
    with pytest.raises(ValueError):
        await _run(args, changed)
