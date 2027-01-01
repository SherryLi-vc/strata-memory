import json
import subprocess
from pathlib import Path

import pytest

from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run


def test_two_clients(args, monkeypatch):
    target = Path(args[2]) / "main.py"
    target.write_text("def broken(:")
    with pytest.raises(ValueError):
        run(*args, "--python-syntax", "missing")
    selected = ["--python-syntax", "api"]
    session = run(*args, *selected)["session"]
    assert run("status", "--session", session)["python_syntax"] == "api"
    calls = []

    def launch(kind, options, attempt):
        config = json.loads(options[2])["mcpServers"]["strata"] if kind == "claude" else None
        if config:
            editor = _Delivery(*config["args"][-5:])
            blocks = json.loads(editor.recovery_context())["blocks"]
            assert blocks["observations"]["tests"] == {"python_syntax": "failed"}
            target.write_text("raise RuntimeError('never execute')")
            assert editor.save_checkpoint("fixed", "verify", "pending")["state"] == "new"
        else:
            editor = _Delivery(*json.loads(options[3].split("=", 1)[1])[-5:])
            value = json.loads(editor.recovery_context())["blocks"]
            assert value["observations"]["tests"] == {"python_syntax": "passed"}
            assert value["previous_change"]["check_mapping"]["api"] == "mapped_pass"
            assert value["previous_change"]["check_priority"] == []
            assert value["previous_change"]["test_transitions"] == {"python_syntax": "failed_then_passed"}
            assert editor.save_checkpoint("verified", "review", "pending")["state"] == "new"
        calls.append(kind)
        return subprocess.CompletedProcess([], 0)

    original = handoff.supervisor.run_checked
    monkeypatch.setattr(handoff.supervisor, "run_checked", lambda *a, **kw: original(*a, **dict(kw, launch=launch)))
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)

    def execute(session, client, host):
        fake = Path(session).parent.parent / client
        fake.write_text("inert")
        fake.chmod(0o700)
        params = [
            "run",
            "--session",
            session,
            "--approve-launch",
            "--executable",
            str(fake),
            "--o200k-file",
            str(fake),
            "--host",
            host,
            "--total",
            "32000",
        ]
        with pytest.raises(ValueError):
            run(*params)
        return run(*params, "--approve-python-syntax")

    assert execute(session, "claude", "claude-code")["state"] == "recorded"
    assert execute(session, "claude", "claude-code")["state"] == "recorded"
    second = run("next", "--session", session, "--approve-transfer", *selected)["session"]
    assert execute(second, "codex", "codex")["state"] == "recorded"
    assert calls == ["claude", "codex"]


@pytest.mark.parametrize("content", [b"#" * 262145, b"\xff"], ids=["too-large", "invalid-utf8"])
def test_invalid_input_before_grant(args, content):
    target = Path(args[2]) / "main.py"
    target.write_bytes(content)
    with pytest.raises(ValueError):
        run(*args, "--python-syntax", "api")
    assert not Path(args[4]).exists()


def _registered(args, monkeypatch, host, action="run"):
    """UX-RECHECK-54: a real temporary session with one registered syntax check, an inert installation,
    the local meter, and recordings of the real compile check and of any client start."""
    session = run(*args, "--python-syntax", "api")["session"]
    exe = Path(session).parent.parent / ("claude" if host == "claude-code" else "codex")
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    started, checked = [], []
    original = handoff.syntax.run
    monkeypatch.setattr(handoff.syntax, "run", lambda *a: checked.append(a) or original(*a))
    monkeypatch.setattr(handoff, "_foreground", lambda *a: started.append(a) or subprocess.CompletedProcess([], 0))
    params = [
        action,
        "--session",
        session,
        "--o200k-file",
        str(exe),
        "--host",
        host,
        "--total",
        "32000",
        "--approve-python-syntax",
    ]
    if action == "run":
        params[1:1] = ["--approve-launch", "--executable", str(exe)]
    return handoff._parser().parse_args(params), started, checked


def _boundary(monkeypatch, action, before):
    """Wrap the supervisor entry for this action so ``before`` runs at the boundary, then call the original."""
    name = "run_checked" if action == "run" else "preview"
    original = getattr(handoff.supervisor, name)

    def wrapper(*a, **kw):
        before(kw)
        return original(*a, **kw)

    monkeypatch.setattr(handoff.supervisor, name, wrapper)


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("action,state", [("run", "review_required"), ("inspect", "inspected")])
def test_syntax_permit_is_bound_to_the_live_request(args, monkeypatch, host, action, state):
    """UX-RECHECK-54: both clients record the exact alias permit; it is repeatable and exclusive.

    The inert client saves nothing, so a launched run ends review_required rather than recorded.
    """
    ns, started, checked = _registered(args, monkeypatch, host, action)
    permits = []
    _boundary(monkeypatch, action, lambda kw: permits.append(kw["permit"]))
    assert handoff._execute(ns)["state"] == state
    (permit,) = permits
    assert permit(handoff.syntax.ACTION) is True and permit(handoff.syntax.ACTION) is True
    assert permit("other") is False and permit(None) is False
    assert len(checked) == 1 and checked[0][2] == "api"
    assert len(started) == (1 if action == "run" else 0)
    # A preview never reserves or launches, so an inspected session stays not_started.
    assert run("status", "--session", ns.session)["state"] == ("review_required" if action == "run" else "not_started")


@pytest.mark.parametrize("action", ["run", "inspect"])
@pytest.mark.parametrize("value", [False, 1, "yes"])
def test_syntax_refuses_non_true_approval_at_entry(args, monkeypatch, action, value):
    """UX-RECHECK-54: only a plain True is a syntax approval; False or a non-bool never enables a check."""
    ns, started, checked = _registered(args, monkeypatch, "claude-code", action)
    ns.approve_python_syntax = value
    with pytest.raises(ValueError):
        handoff._execute(ns)
    assert checked == [] and started == []
    assert run("status", "--session", ns.session)["state"] == "not_started"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("action", ["run", "inspect"])
@pytest.mark.parametrize("value", [False, 1])
def test_syntax_permit_refuses_withdrawal_before_check(args, monkeypatch, host, action, value):
    """UX-RECHECK-54: a flag withdrawn or turned non-bool before the supervisor refuses; no check, no client."""
    ns, started, checked = _registered(args, monkeypatch, host, action)

    def drift(kw):
        ns.approve_python_syntax = value

    _boundary(monkeypatch, action, drift)
    assert handoff._execute(ns) == {"state": "unavailable"}
    assert checked == [] and started == []
    assert run("status", "--session", ns.session)["state"] == "not_started"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("action", ["run", "inspect"])
@pytest.mark.parametrize("field", ["action", "host", "session"])
def test_syntax_permit_refuses_request_drift(args, monkeypatch, host, action, field):
    """UX-RECHECK-54: the permit holds the approved action, host and session; inspect never becomes run."""
    ns, started, checked = _registered(args, monkeypatch, host, action)
    session = ns.session
    other = {
        "action": "inspect" if action == "run" else "run",
        "host": "codex" if host == "claude-code" else "claude-code",
        "session": str(Path(session).with_name("other.json")),
    }[field]

    def drift(kw):
        setattr(ns, field, other)

    _boundary(monkeypatch, action, drift)
    assert handoff._execute(ns) == {"state": "unavailable"}
    assert checked == [] and started == []
    assert run("status", "--session", session)["state"] == "not_started"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("drift", ["write", "launch"])
def test_run_syntax_permit_refuses_launch_permission_drift(args, monkeypatch, host, drift):
    """UX-RECHECK-54: for run, D43 bound launch/write drift during preflight refuses before any check."""
    ns, started, checked = _registered(args, monkeypatch, host)

    def drift_now(kw):
        if drift == "write":
            ns.approve_workspace_write = True
        else:
            ns.approve_launch = False

    _boundary(monkeypatch, "run", drift_now)
    assert handoff._execute(ns) == {"state": "unavailable"}
    assert checked == [] and started == []
    assert run("status", "--session", ns.session)["state"] == "not_started"


@pytest.mark.parametrize("action", ["run", "inspect"])
def test_syntax_runner_rechecks_permit_before_run(args, monkeypatch, action):
    """UX-RECHECK-54: the registered check itself rechecks the permit immediately before syntax.run."""
    ns, started, checked = _registered(args, monkeypatch, "claude-code", action)
    original = handoff.supervisor._reserve_check

    def reserve(*a, **kw):
        # Drift after the first permit and reservation, right before the check runner.
        ns.approve_python_syntax = False
        return original(*a, **kw)

    monkeypatch.setattr(handoff.supervisor, "_reserve_check", reserve)
    assert handoff._execute(ns) == {"state": "unavailable"}
    assert checked == [] and started == []
    assert run("status", "--session", ns.session)["state"] == "not_started"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("value", [False, 1])
def test_run_refuses_syntax_withdrawal_after_check(args, monkeypatch, host, value):
    """UX-RECHECK-54: withdrawal after the check result but before the client never launches."""
    ns, started, checked = _registered(args, monkeypatch, host)
    inner = handoff.syntax.run

    def withdraw(*a):
        result = inner(*a)
        ns.approve_python_syntax = value
        return result

    monkeypatch.setattr(handoff.syntax, "run", withdraw)
    assert handoff._execute(ns)["state"] != "recorded"
    assert len(checked) == 1 and started == []
    assert run("status", "--session", ns.session)["state"] != "recorded"


@pytest.mark.parametrize("action", ["run", "inspect"])
def test_syntax_registered_cannot_enable_unapproved_request(args, monkeypatch, action):
    """UX-RECHECK-54: a False bound on entry stays unapproved even if registered edits the flag to True."""
    ns, started, checked = _registered(args, monkeypatch, "claude-code", action)
    ns.approve_python_syntax = False
    original = handoff.syntax.registered

    def registered(c):
        alias = original(c)
        ns.approve_python_syntax = True
        return alias

    monkeypatch.setattr(handoff.syntax, "registered", registered)
    with pytest.raises(ValueError):
        handoff._execute(ns)
    assert checked == [] and started == []
    assert run("status", "--session", ns.session)["state"] == "not_started"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
def test_inspect_cannot_become_run_after_entry(args, monkeypatch, host):
    """UX-RECHECK-54: an inspect request edited to run after entry still dispatches as inspect and refuses."""
    ns, started, checked = _registered(args, monkeypatch, host, "inspect")

    def meter(vocab):
        ns.action = "run"
        return len

    monkeypatch.setattr(handoff, "local_meter", meter)
    assert handoff._execute(ns) == {"state": "unavailable"}
    assert checked == [] and started == []
    assert run("status", "--session", ns.session)["state"] == "not_started"


def test_join54_recheck(args, monkeypatch):
    """JOIN-54: the second live permit after reservation (CORE-RECHECK-54) is the CLI syntax permit
    bound by UX-RECHECK-54.

    The wrapper forwards the real first permit and refuses the repeat after the reservation, without
    touching the namespace. The refusal must cancel that exact reservation before the runner: no
    compile check, no client, unavailable, and the session stays retryable. With the refusal lifted,
    an isolated inspect reserves again and checks exactly once without starting any client.
    """
    session = run(*args, "--python-syntax", "api")["session"]
    exe = Path(session).parent.parent / "claude"
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    started, checked, permits = [], [], []
    original_run, original_checked = handoff.syntax.run, handoff.supervisor.run_checked
    monkeypatch.setattr(handoff.syntax, "run", lambda *a: checked.append(a) or original_run(*a))
    monkeypatch.setattr(handoff, "_foreground", lambda *a: started.append(a) or subprocess.CompletedProcess([], 0))
    refuse = [True]

    def run_checked(*a, **kw):
        cli_permit = kw["permit"]

        def permit(action):
            permits.append(action)
            # First call: the real CLI approval. The repeat after reservation: refused while flagged.
            return False if refuse[0] and len(permits) > 1 else cli_permit(action)

        return original_checked(*a, **dict(kw, permit=permit))

    monkeypatch.setattr(handoff.supervisor, "run_checked", run_checked)
    params = [
        "run",
        "--session",
        session,
        "--approve-launch",
        "--executable",
        str(exe),
        "--o200k-file",
        str(exe),
        "--host",
        "claude-code",
        "--total",
        "32000",
    ]
    assert run(*params, "--approve-python-syntax") == {"state": "unavailable"}
    # Decisive: the refused second permit stops the runner (pre-Kimi the check ran once) and launch.
    assert checked == [] and started == []
    assert permits == [handoff.syntax.ACTION, handoff.syntax.ACTION]
    assert run("status", "--session", session)["state"] == "not_started"

    refuse[0] = False
    inspect = [
        "inspect",
        "--session",
        session,
        "--o200k-file",
        str(exe),
        "--host",
        "claude-code",
        "--total",
        "32000",
        "--approve-python-syntax",
    ]
    # The cancelled reservation lets an authorized inspect reserve anew and check exactly once.
    assert run(*inspect)["state"] == "inspected"
    assert len(checked) == 1 and checked[0][2] == "api" and started == []
    assert run("status", "--session", session)["state"] == "not_started"
