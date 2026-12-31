import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run


@pytest.fixture
def cold(args, monkeypatch):
    def invoke(*opts, text=b"Use the tested local API"):
        monkeypatch.setattr(handoff.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(text)))
        return run(*opts)

    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "_foreground", lambda *_: pytest.fail("unexpected launch"))
    flags = [
        "--states",
        str(Path(args[4]).parent),
        "--repo",
        args[2],
        "--project",
        "demo",
        "--task",
        "repair",
        "--guided-stdin",
        "--total",
        "32000",
        "--reserved",
        "2048",
        "--o200k-file",
        args[2],
    ]
    return invoke, flags


def executable(args, name):
    exe = Path(args[4]).parent / name
    exe.write_bytes(b"inert")
    exe.chmod(0o700)
    return str(exe)


@pytest.mark.parametrize("host,client,write", [("codex", "codex", True), ("claude-code", "claude", False)])
def test_cold_launch(args, cold, monkeypatch, host, client, write):
    invoke, flags = cold
    exe = executable(args, client)
    if not write:
        args += ["--python-syntax", "api"]
        flags += ["--approve-python-syntax"]
    path = run(*args)["session"]
    flags += ["--host", host]
    plan = ["--plan-workspace-write"] if write else []
    approve = ["--approve-workspace-write"] if write else []
    preview = invoke("resume", *flags, "--plan-executable", exe, *plan)
    assert preview["session_id"] == Path(path).stem
    assert "Use the tested" not in json.dumps(preview)
    start = ["continue", *flags, "--executable", exe, "--approve-launch", "--cold-sha256"]
    for key in (preview["review_sha256"], "0" * 64):
        with pytest.raises(ValueError):
            invoke(*start, key, *approve)
    key = preview["cold_sha256"]
    with pytest.raises(ValueError):
        invoke(*start, key, *approve, text=b"Different operator instruction")
    with pytest.raises(ValueError):
        invoke(*start, key, *approve, "--total", "33000")
    if write:
        with pytest.raises(ValueError):
            invoke(*start, key)
    calls = []

    def launch(tool, kind, options, root, body, editable):
        calls.append(kind)
        assert str(tool) == exe and editable == write and body.endswith(b"Use the tested local API")
        spec = (
            json.loads(options[2])["mcpServers"]["strata"]["args"]
            if kind == "claude"
            else json.loads(options[3].split("=", 1)[1])
        )
        agent = _Delivery(*spec[-5:])
        assert json.loads(agent.recovery_context()) == preview["packet"]
        assert agent.save_checkpoint("edited", "verify", "unknown")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    for _ in range(2):
        assert invoke(*start, key, *approve)["state"] == "recorded"
    assert calls == [client]


def test_cold_replaced_and_ambiguous(args, cold):
    invoke, flags = cold
    path = run(*args)["session"]
    exe = executable(args, "codex")
    flags += ["--host", "codex"]
    key = invoke("resume", *flags, "--plan-executable", exe)["cold_sha256"]
    cmd = ["continue", *flags, "--executable", exe, "--approve-launch", "--cold-sha256", key]
    Path(exe).write_text("other")
    with pytest.raises(ValueError):
        invoke(*cmd)
    args[4] = str(Path(args[4]).with_name("other"))
    run(*args)
    assert invoke(*cmd, text=b"")["state"] == "selection_required"
    with pytest.raises(ValueError):
        invoke(*cmd, "--session-id", Path(path).stem)
    run("close", "--session", path)
    with pytest.raises(ValueError):
        invoke(*cmd)
    Path(args[2], "main.py").write_text("pass")
    assert invoke(*cmd, text=b"")["next_action"] == "review_workspace"


def test_plain_review_is_not_task_approval(args, cold):
    invoke, flags = cold
    path = run(*args)["session"]
    exe = executable(args, "codex")
    common = ["--session", path, "--host", "codex", "--total", "32000", "--reserved", "2048", "--o200k-file", exe]
    plain = run("inspect", *common)
    with pytest.raises(ValueError):
        invoke(
            "run",
            *common,
            "--review-sha256",
            plain["review_sha256"],
            "--instruction-stdin",
            "--executable",
            exe,
            "--approve-launch",
            "--approve-workspace-write",
        )
    assert run("status", "--session", path)["state"] == "not_started"


def test_replacement_after_preview(args, cold, monkeypatch):
    invoke, flags = cold
    path = run(*args)["session"]
    exe = executable(args, "codex")
    flags += ["--host", "codex"]
    key = invoke("resume", *flags, "--plan-executable", exe)["cold_sha256"]
    preview = handoff.supervisor.preview

    def replace(*a, **kwargs):
        result = preview(*a, **kwargs)
        Path(exe).write_bytes(b"other")
        return result

    monkeypatch.setattr(handoff.supervisor, "preview", replace)
    with pytest.raises(ValueError):
        invoke("continue", *flags, "--executable", exe, "--approve-launch", "--cold-sha256", key)
    assert run("status", "--session", path)["state"] == "not_started"


@pytest.mark.parametrize("host,client", [("codex", "codex"), ("claude-code", "claude")])
def test_preview_rejects_in_place_replacement(args, cold, monkeypatch, host, client):
    invoke, flags = cold
    path = run(*args)["session"]
    exe = executable(args, client)
    flags += ["--host", host]
    preview = handoff.supervisor.preview
    swap = []

    def replace(*a, **kwargs):
        result = preview(*a, **kwargs)
        if swap:
            # Same path and inode; content, timestamps and ctime differ after the result was computed.
            Path(exe).write_bytes(b"other")
        return result

    monkeypatch.setattr(handoff.supervisor, "preview", replace)
    cmd = ["resume", *flags, "--plan-executable", exe]
    first = invoke(*cmd)
    assert first["state"] == "inspected" and first["session_id"] == Path(path).stem
    assert invoke(*cmd)["cold_sha256"] == first["cold_sha256"]
    swap.append(True)
    with pytest.raises(ValueError):
        invoke(*cmd)
    # No launch, reservation or stale key escaped the failed preview.
    assert run("status", "--session", path)["state"] == "not_started"
    swap.clear()
    assert invoke(*cmd)["cold_sha256"] != first["cold_sha256"]


def test_join10_installation(args, cold, monkeypatch):
    import os

    from strata_memory.ops import handoff_resume

    invoke, flags = cold
    path = run(*args)["session"]
    exe = executable(args, "codex")
    flags += ["--host", "codex"]
    preview = ["resume", *flags, "--plan-executable", exe]

    # 1. A guided preview whose installation changes in place after the result was computed
    #    fails closed: no stale key, no launch and no reservation.
    real_preview = handoff.supervisor.preview
    swap = []

    def replace(*a, **kwargs):
        result = real_preview(*a, **kwargs)
        if swap:
            Path(exe).write_bytes(b"other")
        return result

    monkeypatch.setattr(handoff.supervisor, "preview", replace)
    swap.append(True)
    with pytest.raises(ValueError):
        invoke(*preview)
    assert run("status", "--session", path)["state"] == "not_started"
    swap.clear()
    monkeypatch.setattr(handoff.supervisor, "preview", real_preview)

    # 2. Real guided resume then continue. The same inode is edited after the second cold_guard
    #    call, so only the in-place recheck immediately before _foreground can reject it.
    key = invoke(*preview)["cold_sha256"]
    before = os.stat(exe)
    foreground = []

    def spy(*a, **kwargs):
        foreground.append(a)
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", spy)
    pins = []
    real_pin = handoff_resume._installation_pin

    def pin(*call):
        result = real_pin(*call)
        pins.append(result)
        if len(pins) == 3:
            # The initial pin, the guard before the runner and the guard in the launch callback
            # all accepted this installation. Edit it now: same path, same inode, new content.
            Path(exe).write_bytes(b"mutated")
        return result

    monkeypatch.setattr(handoff_resume, "_installation_pin", pin)
    cmd = ["continue", *flags, "--executable", exe, "--approve-launch", "--cold-sha256", key]
    result = invoke(*cmd)
    # Decisive: a samestat-only control would reach _foreground here.
    assert not foreground
    after = os.stat(exe)
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert Path(exe).read_bytes() == b"mutated"
    assert len(pins) == 3 and len(set(pins)) == 1
    assert result["state"] == "in_doubt"
    assert run("status", "--session", path)["state"] == "in_doubt"
