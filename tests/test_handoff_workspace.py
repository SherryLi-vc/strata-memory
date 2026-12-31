import os
from pathlib import Path

import pytest

from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_continue import cold as cold
from tests.test_handoff_exit import interrupted as interrupted


@pytest.fixture
def binding(args, cold):
    parent = Path(args[4]).parent
    path = parent / "dev.workspace"
    flags = ["--workspace", str(path)]

    def executable(name):
        exe = parent.parent / name
        exe.write_bytes(b"inert")
        exe.chmod(0o700)
        return str(exe)

    cmd = [
        "bind",
        *flags,
        "--repo",
        args[2],
        "--project",
        "demo",
        "--o200k-file",
        str(parent / "meter"),
        "--codex",
        executable("codex"),
        "--claude-code",
        executable("claude"),
    ]
    (parent / "meter").write_bytes(b"test")
    return cmd, flags, path


def test_private_workspace(args, binding):
    cmd, flags, path = binding
    run(*args)
    assert run(*cmd)["state"] == "bound"
    assert path.stat().st_mode & 0o777 == 0o600
    data = path.read_bytes()
    with pytest.raises((ValueError, FileExistsError)):
        run(*cmd)
    assert path.read_bytes() == data
    assert run("resume", *flags)["state"] == "not_started"
    for name in ("--states", "--project", "--repo", "--memory-reader", "--o200k-file", "--plan-executable"):
        with pytest.raises(ValueError):
            run("resume", *flags, name, "bad")
    path.chmod(0o644)
    with pytest.raises(ValueError):
        run("resume", *flags)
    path.chmod(0o600)
    os.link(path, path.with_suffix(".copy"))
    with pytest.raises(ValueError):
        run("resume", *flags)


def test_reader_revalidation(args, binding, intake):
    cmd, flags, path = binding
    options, _, _, reader, *_ = intake
    session = run(*args, *options)["session"]
    run(*cmd, *options[:4])
    assert reader.read_bytes().strip() not in path.read_bytes()
    assert run("resume", *flags)["session"] == session
    reader.chmod(0o644)
    with pytest.raises(ValueError):
        run("resume", *flags)


def test_switch_installation(args, binding, cold):
    cmd, flags, path = binding
    invoke, _ = cold
    run(*args)
    run(*cmd)
    common = [*flags, "--task", "repair", "--guided-stdin", "--total", "32000", "--reserved", "2048", "--host"]
    before = invoke("resume", *common, "codex")
    assert before["state"] == "inspected"
    (path.parent.parent / "codex").write_bytes(b"changed")
    with pytest.raises(ValueError):
        invoke("continue", *common, "codex", "--cold-sha256", before["cold_sha256"], "--approve-launch")
    assert invoke("resume", *common, "claude-code")["state"] == "inspected"
    assert run("resume", *flags)["state"] == "not_started"
    path.write_bytes(path.read_bytes().replace(b"demo", b"evil"))
    with pytest.raises(ValueError):
        run("resume", *flags)


def test_cold_transfer(args, binding, interrupted):
    cmd, flags, path = binding
    opts, _ = interrupted(0, True)
    run(*cmd)
    view = run("resume", *flags, "--task", "repair", "--review-saved")
    params = ["next", *flags, "--task", "repair", "--saved-sha256", view["review_sha256"], "--approve-transfer"]
    with pytest.raises(ValueError):
        run(*params, "--session-id", "1" * 32)
    new = run(*params, "--session-id", Path(opts[1]).stem)
    assert new["session"] == run("resume", *flags)["session"]
    with pytest.raises(ValueError):
        run(*params)


def test_approval_bound_to_workspace(args, binding, cold):
    cmd, flags, path = binding
    invoke, _ = cold
    run(*args)
    run(*cmd)
    other = [*cmd]
    other[2] = str(path.with_name("other.workspace"))
    run(*other)
    common = ["--host", "codex", "--guided-stdin", "--total", "32000", "--reserved", "2048", "--task", "repair"]
    preview = invoke("resume", *flags, *common)
    other_flags = other[1:3]
    changed = invoke("resume", *other_flags, *common)
    assert changed["cold_sha256"] != preview["cold_sha256"]
    with pytest.raises(ValueError):
        invoke("continue", *other_flags, *common, "--cold-sha256", preview["cold_sha256"], "--approve-launch")
    assert run("resume", *flags)["state"] == "not_started"
