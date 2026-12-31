import io
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from strata_memory.ops import handoff, handoff_workspace
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_continue import cold as cold
from tests.test_handoff_workspace import binding as binding


def test_concurrent_start(args, binding):
    cmd, flags, path = binding
    run(*cmd)
    barrier = Barrier(2)

    def begin(_):
        barrier.wait(5)
        try:
            return run("start", *flags, *args[7:])["session"]
        except ValueError:
            return None

    with ThreadPoolExecutor(2) as pool:
        sessions = list(filter(None, pool.map(begin, range(2))))
    assert len(sessions) == 1 and len(list(path.parent.glob("task-*"))) == 1
    assert run("resume", *flags, "--task", "repair")["session"] == sessions[0]
    run("close", "--session", sessions[0])
    assert run("start", *flags, *args[7:])["session"] != sessions[0]
    assert Path(sessions[0]).is_file()


def test_overrides_and_legacy(args, binding):
    cmd, flags, path = binding
    run(*cmd)
    for field in ("--repo", "--state", "--project", "--memory-reader", "--memory-registry"):
        with pytest.raises(ValueError):
            run("start", *flags, *args[7:], field, "bad")
    with pytest.raises(ValueError):
        run("start", *args[7:])
    run(*args)
    with pytest.raises(ValueError):
        run("start", *flags, *args[7:])
    assert not list(path.parent.glob("task-*"))


def test_bound_lookup_and_resume(args, binding, intake, cold, monkeypatch):
    cmd, flags, path = binding
    opts, _, writer, reader, _, claim = intake
    run(*cmd, *opts[:4])

    def search(token, *extra):
        monkeypatch.setattr(handoff.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"API port")))
        return run("find", *flags, "--token-file", str(token), *extra)

    for token, extra in [(reader, []), (writer, ["--registry", opts[1]])]:
        with pytest.raises(ValueError):
            search(token, *extra)
    with pytest.raises(ValueError):
        run("start", *flags, *args[7:])
    with monkeypatch.context() as m:
        m.setattr(handoff_workspace, "reader_target", lambda _: "wrong")
        with pytest.raises(ValueError):
            search(writer)
    (item,) = search(writer)["candidates"]
    assert item["text"] == claim
    args[args.index("--next") + 1] = "repair_api"
    session = run("start", *flags, *args[7:], "--reference", "endpoint=" + item["handoff_reference"])["session"]
    invoke, _ = cold
    for host in ("codex", "claude-code"):
        result = invoke(
            "resume",
            *flags,
            "--task",
            "repair",
            "--total",
            "32000",
            "--reserved",
            "2048",
            "--guided-stdin",
            "--host",
            host,
        )
        assert result["state"] == "inspected"
        assert result["packet"]["blocks"]["background"]["items"][0]["text"] == claim
    assert run("resume", *flags)["session"] == session
    assert writer.read_bytes().strip() not in path.read_bytes()
    reader.chmod(0o644)
    with pytest.raises(ValueError):
        search(writer)


def test_changed_binding_before_mkdir(args, binding, monkeypatch):
    cmd, flags, path = binding
    run(*cmd)
    original = handoff._projection

    def changed(*a, **kwargs):
        path.chmod(0o644)
        return original(*a, **kwargs)

    monkeypatch.setattr(handoff, "_projection", changed)
    with pytest.raises(ValueError):
        run("start", *flags, *args[7:])
    assert not list(path.parent.glob("task-*"))


def test_bound_start_preserves_cold_scan(args, binding):
    cmd, flags, path = binding
    run(*cmd)
    for i in range(1022 - len(list(path.parent.iterdir()))):
        (path.parent / f"entry{i}").touch()
    with pytest.raises(ValueError):
        run("start", *flags, *args[7:])
    assert not list(path.parent.glob("task-*"))
    (path.parent / "entry0").unlink()
    created = run("start", *flags, *args[7:])
    assert len(list(path.parent.iterdir())) == 1024
    assert run("resume", *flags, "--task", "repair")["session"] == created["session"]
