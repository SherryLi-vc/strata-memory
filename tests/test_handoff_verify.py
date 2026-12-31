import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run


@pytest.fixture
def finished(args, intake, monkeypatch):
    flags = intake[0]
    file = Path(args[2]) / "main.py"
    fake = Path(args[4]).parent / "claude"
    fake.write_text("inert")
    fake.chmod(0o700)
    session = run(*args, *flags)["session"]
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)

    def launch(exe, kind, argv, *a):
        editor = _Delivery(*json.loads(argv[2])["mcpServers"]["strata"]["args"][-5:])
        editor.recovery_context()
        file.write_text("def sample(): return 42")
        assert editor.save_checkpoint("fixed", "verify", "pending")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    assert (
        run(
            "run",
            "--session",
            session,
            "--executable",
            str(fake),
            "--approve-launch",
            "--o200k-file",
            str(fake),
            "--host",
            "claude-code",
            "--total",
            "32000",
        )["state"]
        == "recorded"
    )
    return ["next", "--session", session, "--approve-transfer", *flags]


@pytest.fixture
def register(finished, args):
    def issue(program):
        runner = Path(args[4]).parent / "independent.py"
        runner.write_text(program)
        runner.chmod(0o600)
        params = ["--verify-source", "api", "--verification-sha256", hashlib.sha256(runner.read_bytes()).hexdigest()]
        grant = run(*finished, *params)
        assert grant["state"] == "verification_ready"
        return ["verify", "--session", grant["session"], "--verifier", str(runner), "--approve-verifier"]

    return issue


PROGRAM = """import ast,sys
def verify(payload):
    assert sys.flags.isolated and sys.flags.no_site
    assert set(payload)=={"api"}
    tree=ast.parse(payload["api"])
    return tree.body[0].body[0].value.value==42
"""


def test_pass_once(register, monkeypatch):
    verify = register(PROGRAM)
    with pytest.raises(SystemExit):
        run(*verify[:-1])
    assert run("status", *verify[1:3])["state"] == "verification_ready"
    assert run(*verify)["state"] == "passed"
    assert run("status", *verify[1:3])["state"] == "passed"
    original = subprocess.run

    def guarded(cmd, *a, **kw):
        if "-ISB" in cmd:
            pytest.fail("duplicate test")
        return original(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", guarded)
    assert run(*verify)["state"] == "passed"


def test_reject_changed_verifier_and_tree(register, args):
    verify = register(PROGRAM)
    runner = Path(verify[4])
    runner.write_text("pass")
    with pytest.raises(ValueError):
        run(*verify)
    runner.write_text(PROGRAM)
    assert run("status", *verify[1:3])["state"] == "verification_ready"
    (Path(args[2]) / "main.py").write_text("pass")
    with pytest.raises(ValueError):
        run(*verify)


def test_failed_test_can_return_to_editing(register, intake):
    verify = register(PROGRAM.replace("==42", "==40"))
    assert run(*verify)["state"] == "failed"
    with pytest.raises(ValueError):
        run("next", *verify[1:3], "--approve-transfer")
    new = run("next", *verify[1:3], "--approve-transfer", *intake[0], "--edit", "api", "--python-syntax", "api")
    assert new["sequence"] == 2 and new["editable"] == ["api"]
    assert run("status", "--session", new["session"])["state"] == "not_started"
    with pytest.raises(ValueError):
        run(*verify)


def test_bad_grant(finished):
    pin = ["--verification-sha256", "a" * 64]
    source = ["--verify-source", "api"]
    for flags in (
        pin,
        source,
        pin + source + source,
        pin + source + ["--edit", "api"],
        pin + source + ["--python-syntax", "api"],
        pin + ["--verify-source", "missing"],
    ):
        with pytest.raises(ValueError):
            run(*finished, *flags)


def test_empty_success_is_not_a_pass(register):
    verify = register("import os\ndef verify(payload): os._exit(0)")
    assert run(*verify)["state"] == "failed"
