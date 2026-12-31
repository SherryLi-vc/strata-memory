from pathlib import Path

import pytest

from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_handoff_continue import cold as cold
from tests.test_handoff_continue import executable
from tests.test_handoff_resume import resume as resume
from tests.test_handoff_workspace import binding as binding


def fork(args, module, subdir):
    opts = list(args)
    opts[4] = str(Path(args[4]).with_name(subdir))
    return Path(run(*opts, "--module", module)["session"])


def test_cold_module_identity(args, resume):
    first = fork(args, "orders", "orders-one")
    second = fork(args, "ledger", "ledger")
    query = [*resume, "--task", "repair"]
    assert run(*query)["state"] == "selection_required"
    assert run(*query, "--module", "orders")["session"] == str(first)
    assert run(*query, "--module", "ledger")["session"] == str(second)
    with pytest.raises(ValueError):
        run(*query, "--module", "unknown")
    with pytest.raises(ValueError):
        run(*query, "--module", "ledger", "--session-id", first.stem)
    third = fork(args, "orders", "orders-two")
    choice = run(*query, "--module", "orders")
    assert choice["state"] == "selection_required"
    assert {x["session_id"] for x in choice["choices"]} == {first.stem, third.stem}
    run("close", "--session", str(first))
    with pytest.raises(ValueError):
        run(*query, "--module", "orders", "--session-id", first.stem)
    assert run(*query, "--module", "orders")["session"] == str(third)


def test_workspace_same_task_not_duplicated(args, binding):
    cmd, flags, _ = binding
    run(*cmd)
    opts = ["start", *flags, *args[7:]]
    path = run(*opts, "--module", "orders")["session"]
    with pytest.raises(ValueError):
        run(*opts, "--module", "ledger")
    assert run("resume", *flags, "--task", "repair", "--module", "orders")["session"] == path
    for command in ("changes", "recover", "next"):
        options = ["--approve-transfer", "--saved-sha256", "0" * 64] if command == "next" else []
        with pytest.raises(ValueError):
            run(command, "--session", path, "--module", "orders", *options)
        with pytest.raises(ValueError):
            run(command, *flags, "--task", "repair", "--module", "ledger", *options)


def test_guided_digest_does_not_transfer_between_modules(args, cold):
    invoke, flags = cold
    exe = executable(args, "codex")
    fork(args, "orders", "orders-one")
    fork(args, "ledger", "ledger")
    review = invoke(
        "resume", *flags, "--module", "orders", "--host", "codex", "--plan-executable", exe, "--plan-workspace-write"
    )
    assert review["packet"]["blocks"]["project"]["module"] == "orders"
    with pytest.raises(ValueError):
        invoke(
            "continue",
            *flags,
            "--module",
            "ledger",
            "--host",
            "codex",
            "--executable",
            exe,
            "--cold-sha256",
            review["cold_sha256"],
            "--approve-launch",
            "--approve-workspace-write",
        )
