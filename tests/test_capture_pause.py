import asyncio
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from strata_memory.application.ingest import confirm, preview
from strata_memory.application.ingest_change import confirm_change, preview_change
from strata_memory.ops.ingest import main
from tests.test_ingest import allow, transcript
from tests.test_ingest import env as env
from tests.test_ingest_change import original as original
from tests.test_ingest_change import source
from tests.test_selector_gate import FIRST, selector


def control(srv, op="status", revision=None, identity="alpha"):
    from strata_memory.governance.capture import change

    return change(srv.registry, identity, op, expected=revision)


def cycle(srv):
    pause = control(srv, "pause")
    return control(srv, "resume", pause["revision"])


@pytest.mark.asyncio
async def test_existing_credential_and_reapproval(env):
    svc, key, other = env
    alternate = svc.registry.issue_credential("alpha", expires_at=time.time() + 600)
    data = transcript(FIRST)
    (old,) = await preview(svc, key, data)
    assert control(svc) == {"status": "enabled", "revision": None}
    paused = control(svc, "pause")
    assert control(svc, "pause") == paused == control(svc)
    for token in (key, alternate):
        with pytest.raises(ValueError):
            await preview(svc, token, data)
        with pytest.raises(ValueError):
            await confirm(svc, token, data, old, approve=allow)
    beta = transcript(FIRST)
    beta["scope"].update(project_id="beta", binding_id="beta")
    assert (await preview(svc, other, beta))[0]["status"] == "pending"
    manual = await svc.remember(
        key,
        dict(
            idempotency_key="example",
            memory_type="user_preference",
            fact_claim="I prefer dark mode for this project.",
            confidence_score=0.8,
        ),
    )
    assert (await svc.recall(key, {"query": "dark"}))["hits"]
    assert svc.forget(key, {"memory_id": manual["memory_id"]})["deleted_count"] == 1
    with pytest.raises(ValueError):
        control(svc, "resume", "0" * 64)
    current = cycle(svc)
    assert current["revision"] != paused["revision"]
    with pytest.raises(ValueError):
        await confirm(svc, key, data, old, approve=allow)
    (fresh,) = await preview(svc, key, data)
    assert fresh["capture_revision"] == current["revision"]
    saved = await confirm(svc, key, data, fresh, approve=allow)
    cycle(svc)
    (recorded,) = await preview(svc, key, data)
    assert recorded["status"] == "recorded"
    assert await confirm(svc, key, data, recorded, approve=allow) == saved


@pytest.mark.asyncio
async def test_pause_in_approval(env):
    svc, key, _ = env
    data = transcript(FIRST)
    (row,) = await preview(svc, key, data)

    def approve(_):
        cycle(svc)
        return True

    with pytest.raises(ValueError):
        await confirm(svc, key, data, row, approve=approve)
    assert not (await svc.recall(key, {"query": "pytest"}))["hits"]


@pytest.mark.asyncio
async def test_pause_in_provider(env):
    svc, key, _ = env
    data = transcript(FIRST)
    calls = []

    async def update():
        cycle(svc)

    with pytest.raises(ValueError):
        await preview(svc, key, data, **selector(calls, run=update))
    assert len(calls) == 2
    control(svc, "pause")
    with pytest.raises(ValueError):
        await preview(svc, key, data, brief=True, **selector(calls))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_paused_correction(env, original):
    svc, key, _ = env
    data = source(9200, 15)
    old = preview_change(svc, key, data, *original)
    cycle(svc)
    with pytest.raises(ValueError):
        await confirm_change(svc, key, data, old, approve=allow)
    review = preview_change(svc, key, data, *original)
    assert (await confirm_change(svc, key, data, review, approve=allow))["superseded"]


def test_resume_one_winner(env):
    svc, _, _ = env
    pin = control(svc, "pause")["revision"]
    barrier = Barrier(2)

    def resume(_):
        barrier.wait(5)
        try:
            control(svc, "resume", pin)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(2) as executor:
        assert sum(executor.map(resume, range(2))) == 1
    control(svc, "pause")
    with pytest.raises(ValueError):
        control(svc, "resume", pin)


@pytest.mark.parametrize("case", ["bad", "missing", "alias", "scope", "mode"])
def test_policy_corruption(env, case):
    svc, key, _ = env
    cycle(svc)
    root = Path(svc.registry.authorize(key, "get")["palace"])
    path = root / ".strata-intake-v1" / "state"
    if case == "bad":
        path.write_bytes(b"malformed")
    elif case == "mode":
        path.chmod(0o644)
    elif case == "scope":
        cycle(svc)  # restore alpha, then swap with beta
        b = control(svc, "pause", identity="beta")
        control(svc, "resume", b["revision"], "beta")
        path.write_bytes((root.parent / "beta" / ".strata-intake-v1" / "state").read_bytes())
    else:
        path.rename(path.with_name("moved"))
        if case == "alias":
            path.symlink_to("moved")
    with pytest.raises((OSError, ValueError)):
        asyncio.run(preview(svc, key, transcript(FIRST)))


def test_no_stdin_on_pause(env, tmp_path, monkeypatch):
    svc, key, _ = env
    token = tmp_path / "token"
    token.write_text(key)
    token.chmod(0o600)
    control(svc, "pause")
    touched = []

    class Stream:
        @property
        def buffer(self):
            touched.append(True)
            raise AssertionError

    monkeypatch.setattr(sys, "stdin", Stream())
    with pytest.raises(SystemExit) as err:
        main(["--registry", str(svc.registry.path), "--token-file", str(token)])
    assert err.value.code == 1 and not touched


@pytest.mark.parametrize("mode", ["revision", "credential"])
def test_change_during_input(env, tmp_path, monkeypatch, mode):
    import json
    from types import SimpleNamespace

    svc, key, _ = env
    token = tmp_path / "token"
    token.write_text(key)
    token.chmod(0o600)

    class Reader:
        def read(self, _):
            if mode == "credential":
                token.write_text(svc.registry.issue_credential("alpha", expires_at=time.time() + 600))
            else:
                cycle(svc)
            return json.dumps(transcript(FIRST)).encode()

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=Reader()))
    with pytest.raises(SystemExit) as err:
        main(["--registry", str(svc.registry.path), "--token-file", str(token)])
    assert err.value.code == 1


def test_failed_first_install(env, monkeypatch):
    from strata_memory.governance import capture

    svc, key, _ = env

    def fail(*a, **kwargs):
        raise OSError

    with monkeypatch.context() as m:
        m.setattr(capture.os, "replace", fail)
        with pytest.raises(OSError):
            control(svc, "pause")
    assert control(svc, "pause")["status"] == "paused"
    assert not list(Path(svc.registry.authorize(key, "get")["palace"]).glob(".intake-new-*"))
