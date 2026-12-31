"""Personal CLI, using an isolated local Git repository."""

import json
import subprocess
from pathlib import Path

import pytest

from strata_memory.ops import handoff


@pytest.fixture
def args(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    control = tmp_path / "private"
    control.mkdir(mode=0o700)
    file = repo / "main.py"
    file.write_text("def sample(): pass")
    for cmd in (["init", "-q"], ["add", "main.py"], ["commit", "-qm", "seed"]):
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Dev",
                "-c",
                "user.email=test@example.invalid",
                *cmd,
            ],
            cwd=repo,
            check=True,
        )
    file.write_text("# ongoing work\ndef sample(): pass")
    return [
        "start",
        "--repo",
        str(repo),
        "--state",
        str(control / "one"),
        "--project",
        "demo",
        "--task",
        "repair",
        "--source",
        "api=main.py",
        "--edit",
        "api",
        "--completed",
        "begin",
        "--next",
        "implement",
        "--decision",
        "unverified",
    ]


def run(*args):
    return handoff._execute(handoff._parser().parse_args(args))


def test_switch(args, monkeypatch):
    init = run(*args)
    path = Path(init["session"])
    assert init["editable"] == ["api"]
    assert run("status", "--state", str(path.parent))["session"] == str(path)
    session = ["--session", str(path)]
    with pytest.raises(ValueError):
        run("review-save", *session)
    assert run("status", *session)["state"] == "not_started"
    with pytest.raises(ValueError):
        run("next", *session, "--approve-transfer")
    with pytest.raises(SystemExit):
        run("next", *session)
    with pytest.raises(SystemExit):
        run("run", *session, "--host", "codex", "--executable", "/bin/codex", "--o200k-file", "/tmp/vocab")
    with pytest.raises(ValueError):
        run(*args)
    from strata_memory.application.host_pack_server import _Delivery

    count = []

    def launch(kind, options, attempt):
        cfg = json.loads(options[2])["mcpServers"]["strata"]
        editor = _Delivery(*cfg["args"][-5:])
        data = json.loads(editor.recovery_context())["blocks"]
        assert data["checkpoint"]["next_step"] == "implement"
        f = Path(args[2]) / "main.py"
        f.write_text(f.read_text().replace("pass", "return 42"))
        assert editor.save_checkpoint("implemented", "check", "unverified")["state"] == "new"
        count.append(kind)
        return subprocess.CompletedProcess([], 0)

    orig = handoff.supervisor.run_once
    monkeypatch.setattr(handoff.supervisor, "run_once", lambda *a, **kw: orig(*a, **dict(kw, launch=launch)))
    fake = path.parent.parent / "claude"
    fake.write_text("inert")
    fake.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    params = [
        "run",
        *session,
        "--approve-launch",
        "--executable",
        str(fake),
        "--o200k-file",
        str(fake),
        "--host",
        "claude-code",
        "--total",
        "32000",
    ]
    assert run(*params)["sequence"] == run(*params)["sequence"] == 2 and count == ["claude"]
    assert run("status", *session)["state"] == "recorded"
    review = run("review-save", *session)
    assert review == run("review-save", "--state", str(path.parent))
    assert review["source_host"] == "claude-code" and review["sequence"] == 2
    assert review["report"] == dict(completed="implemented", next_step="check", decision="unverified")
    assert review["changed"] == ["api"] and review["grade"] == "reported"
    assert "main.py" not in json.dumps(review)
    transfer = ["next", *session, "--approve-transfer", "--saved-sha256"]
    with pytest.raises(ValueError):
        run(*transfer, "0" * 64)
    edit = Path(args[2]) / "main.py"
    original = edit.read_bytes()
    edit.write_bytes(original + b"\n# offline")
    with pytest.raises(ValueError):
        run("review-save", *session)
    with pytest.raises(ValueError):
        run(*transfer, review["review_sha256"])
    edit.write_bytes(original)
    other = run(*transfer, review["review_sha256"])
    with pytest.raises(ValueError):
        run(*transfer, review["review_sha256"])
    assert other["editable"] == []
    with pytest.raises(ValueError):
        run("close", *session)
    view = handoff._Bridge(other["session"]).resume_checkpoint()
    assert view["next_step"] == "check" and view["project"]["previous_change"]
    assert (Path(args[2]) / "main.py").read_text().startswith("# ongoing work")
    assert run("close", "--session", other["session"]) == {"state": "revoked"}


@pytest.mark.parametrize("mode", ["weak", "in-tree", "untracked", "link", "outside", "unknown", "hidden"])
def test_safe_start(args, mode):
    root = Path(args[2])
    if mode == "weak":
        Path(args[4]).parent.chmod(0o755)
    if mode == "in-tree":
        args[4] = str(root / "control")
    if mode == "unknown":
        args[12] = "other"
    if mode in ("link", "untracked", "outside", "hidden"):
        args[10] = (
            "api=" + {"link": "link.py", "untracked": "new.py", "outside": "../main.py", "hidden": ".secret.py"}[mode]
        )
        (root / "link.py").symlink_to("main.py")
        (root / "new.py").write_text("never publish")
    with pytest.raises((ValueError, KeyError)):
        run(*args)
    assert not Path(args[4]).exists()


def test_interrupted_issue(args, monkeypatch):
    def fail(*a, **kw):
        raise ValueError

    with monkeypatch.context() as m:
        m.setattr(handoff, "transfer", fail)
        with pytest.raises(ValueError):
            run(*args)
    current = run("status", "--state", args[4])
    assert current["role"] == "seed" and current["sequence"] == 1
    new = run("next", "--session", current["session"], "--approve-transfer")
    assert run("status", "--state", args[4])["session"] == new["session"]
    with pytest.raises(ValueError):
        run("next", "--session", current["session"], "--approve-transfer")


@pytest.mark.parametrize("bad", [b"", b" \t", b"\x00", b"\xff", b"x" * 4097, b"sk-12345678901234567890"])
def test_refuse_instruction(bad):
    import io
    from argparse import Namespace

    args = Namespace(approve_workspace_write=False, instruction_stdin=True)
    with pytest.raises(ValueError):
        handoff._instruction(args, [], io.TextIOWrapper(io.BytesIO(bad)))


@pytest.mark.parametrize("host,write", [("codex", False), ("codex", True), ("claude", False)])
def test_foreground(monkeypatch, host, write):
    import io
    from argparse import Namespace

    body = "工作断点".encode()
    args = Namespace(approve_workspace_write=write, instruction_stdin=True, host=host)
    stream = io.TextIOWrapper(io.BytesIO(body))
    if write:
        with pytest.raises(ValueError):
            handoff._instruction(args, [], stream)
    instruction = handoff._instruction(args, ["api.py"], stream)
    assert instruction == body
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: (cmd, kwargs))
    cmd, opts = handoff._foreground("/bin/" + host, host, ["mcp"], Path("/tmp"), instruction, write)
    assert opts["input"] == body and body.decode() not in str(cmd)
    assert opts["stdout"] == opts["stderr"] == subprocess.DEVNULL
    if host == "codex":
        assert cmd[cmd.index("--sandbox") + 1] == ("workspace-write" if write else "read-only")
        assert cmd[-1] == "-" and "--ignore-user-config" in cmd
    else:
        assert cmd[cmd.index("--tools") + 1] == "" and "--bare" in cmd and "-p" in cmd
    args.approve_workspace_write = True
    args.host = "claude-code"
    with pytest.raises(ValueError):
        handoff._instruction(args, ["api.py"], stream)
    args.host = "codex"
    args.instruction_stdin = False
    with pytest.raises(ValueError):
        handoff._instruction(args, ["api.py"], stream)
    monkeypatch.setattr(handoff.sys, "stdin", stream)
    assert handoff._foreground("/bin/" + host, host, [], Path("/tmp"), None, False)[1]["stdin"] == subprocess.DEVNULL


@pytest.fixture
def intake(tmp_path):
    import asyncio
    import time
    from argparse import Namespace

    from strata_memory.application.project_memory import ProjectMemoryService
    from strata_memory.governance.project_access import ProjectAccessRegistry
    from strata_memory.ops.ingest import _run

    private = tmp_path / "owner"
    private.mkdir(mode=0o700)
    registry = ProjectAccessRegistry(private / "auth")
    scope = dict(binding_id="binding", tenant_id="org", user_id="person", project_id="demo", memory_space_id="common")
    ops = ["remember", "get", "recall", "forget"]
    registry.register(**scope, allowed_ops=ops, palace=private / "store", expires_at=time.time() + 600)
    writer = private / "writer"
    reader = private / "reader"
    for target, rights in ((writer, ops), (reader, ["recall"])):
        target.write_text(registry.issue_credential("binding", allowed_ops=rights, expires_at=time.time() + 600))
        target.chmod(0o600)
    params = Namespace(registry=registry.path, token_file=writer, approve=None)
    claim = "The project API listens on port 9017."
    source = json.dumps(
        dict(
            scope=scope,
            conversation_id="chat",
            messages=[dict(role="user", id="m1", at="2026-12-14T10:00:00Z", text=claim)],
        )
    ).encode()
    params.approve = asyncio.run(_run(params, source))["candidates"][0]["approval"]
    saved = asyncio.run(_run(params, source))
    opts = [
        "--memory-registry",
        str(registry.path),
        "--memory-reader",
        str(reader),
        "--reference",
        "endpoint=" + saved["handoff_reference"],
    ]
    return opts, ProjectMemoryService(registry), writer, reader, saved["memory_id"], claim


@pytest.mark.parametrize("mode", ["project", "token", "incomplete", "digest", "target", "deleted", "alias"])
def test_wrong_reference(args, intake, mode):
    opts, service, writer, reader, mid, _ = intake
    if mode == "project":
        args[6] = "other"
    if mode == "token":
        opts[3] = str(writer)
    if mode == "incomplete":
        opts = opts[:-2]
    if mode == "digest":
        name, _, target = opts[-1].rsplit(":", 2)
        opts[-1] = name + ":" + "0" * 64 + ":" + target
    if mode == "target":
        opts[-1] = opts[-1][:-64] + "f" * 64
    if mode == "deleted":
        service.forget(writer.read_text(), {"memory_id": mid})
    if mode == "alias":
        opts += opts[-2:]
    with pytest.raises(ValueError):
        run(*args, *opts)
    assert not Path(args[4]).exists()


@pytest.mark.parametrize(
    "mode", ["keep", "drop", "revoke", "replace", "reuse", "forget", "revoked", "deleted", "before"]
)
def test_transfer_reference(args, intake, mode, monkeypatch, capsys):
    import time

    from strata_memory.application.host_pack import compose
    from strata_memory.application.host_pack_server import _Delivery

    opts, service, writer, reader, mid, claim = intake
    args[args.index("--next") + 1] = "api"
    path = Path(run(*args, *opts)["session"])
    assert run("status", "--session", str(path))["references"] == ["endpoint"]

    def launch(kind, options, attempt):
        cfg = json.loads(options[2])["mcpServers"]["strata"]
        editor = _Delivery(*cfg["args"][-5:])
        data = editor.recovery_context()
        assert reader.read_text() not in data and writer.read_text() not in data
        block = json.loads(data)["blocks"]["background"]
        assert block["items"][0]["text"] == claim and block["authority"] == "reference_only"
        assert editor.save_checkpoint("port9017", "api", "local")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    orig = handoff.supervisor.run_once
    monkeypatch.setattr(handoff.supervisor, "run_once", lambda *a, **kw: orig(*a, **dict(kw, launch=launch)))
    exe = path.parent.parent / "claude"
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    assert (
        run(
            "run",
            "--session",
            str(path),
            "--approve-launch",
            "--executable",
            str(exe),
            "--host",
            "claude-code",
            "--o200k-file",
            str(exe),
            "--total",
            "32000",
        )["state"]
        == "recorded"
    )
    transfer = ["next", "--session", str(path), "--approve-transfer"]
    if mode in {"reuse", "forget", "revoked", "replace"}:
        view = run("review-save", "--session", str(path))
        assert view["reference_digests"] == {"endpoint": opts[-1].rsplit(":", 2)[1]}
        assert mid not in json.dumps(view)
        flags = [*opts[:4], "--reuse-references", "--saved-sha256", view["review_sha256"]]
        for bad in (
            flags[:-2],
            flags[4:],
            flags + opts[4:],
            flags[:-1] + ["0" * 64],
            flags[:3] + [str(writer)] + flags[4:],
        ):
            with pytest.raises(ValueError):
                run(*transfer, *bad)
        if mode == "forget":
            service.forget(writer.read_text(), {"memory_id": mid})
        if mode == "revoked":
            service.registry.revoke(reader.read_text())
        if mode in ("forget", "revoked"):
            capsys.readouterr()
            with pytest.raises(SystemExit) as exited:
                handoff.main([*transfer, *flags])
            assert exited.value.code == 1 and json.loads(capsys.readouterr().out) == {"state": "unavailable"}
            assert run("close", "--session", str(path))["state"] == "revoked"
            return
        if mode == "reuse":
            opts = flags
    if mode == "replace":
        checked = run("review-save", "--session", str(path))
        assert claim not in json.dumps(checked)
        reader.write_text(
            service.registry.issue_credential("binding", allowed_ops=["recall"], expires_at=time.time() + 600)
        )
        with pytest.raises(ValueError):
            run("review-save", "--session", str(path))
        with pytest.raises(ValueError):
            run(*transfer, *opts)
        with pytest.raises(ValueError):
            run(*transfer, *flags)
        assert run("close", "--session", str(path))["state"] == "revoked"
        return
    if mode == "before":
        service.forget(writer.read_text(), {"memory_id": mid})
        with pytest.raises(ValueError):
            run(*transfer)
        assert run("close", "--session", str(path))["state"] == "revoked"
        return
    next_path = Path(run(*transfer, *([] if mode in ("drop", "deleted") else opts))["session"])
    if mode in ("revoke", "deleted"):
        import hashlib

        from strata_memory.application.host_bridge import _Bridge
        from strata_memory.application.host_delta import poll

        payload = compose(next_path, "handoff", 32000, 128, len)[0]
        editor = _Delivery(next_path, _Bridge(next_path).pin, "handoff", hashlib.sha256(payload).hexdigest())
        assert "port9017" in editor.recovery_context()
        if mode == "revoke":
            service.registry.revoke(reader.read_text())
        else:
            assert claim not in payload.decode() and mid not in payload.decode()
            service.forget(writer.read_text(), {"memory_id": mid})
        with pytest.raises(ValueError, match="PACK_UNAVAILABLE"):
            compose(next_path, "handoff", 32000, 128, len)
        assert editor.save_checkpoint("done", "verify", "local")["state"] == "unavailable"
        assert json.loads(editor.recovery_context()) == {"state": "unavailable"}
        assert "port9017" not in str(poll(next_path, "client"))
        assert run("close", "--session", str(next_path))["state"] == "revoked"
        return
    raw = compose(next_path, "handoff", 32000, 128, len)[0].decode()
    assert (claim in raw) == (mode in ("keep", "reuse"))
    assert claim not in compose(next_path, "resume", 32000, 128, len)[0].decode()
    with pytest.raises(ValueError, match="PACK_UNAVAILABLE"):
        compose(next_path, "review", 32000, 128, len)
    assert run("close", "--session", str(next_path))["state"] == "revoked"


def test_save_review_decision_visibility():
    from strata_memory.ops.handoff_saved import _labels

    for config in ({"catalog": {}, "mask_decision": True}, {"catalog": {"decisions": []}}):
        assert _labels(config, "done:verify:private") == dict(completed="done", next_step="verify", decision=None)


def test_legacy_project_checkpoint_without_lineage():
    from strata_memory.application.host_bridge import _Bridge

    old = object.__new__(_Bridge)
    old.c = dict(scope=["tenant", "user", "project", "task", "project-cli-v1-old"], upper=1)
    old._release(file_only=True)
    old.c["upper"] = 2
    with pytest.raises(ValueError):
        old._release(file_only=True)
    old.c["scope"][-1] = "personal"
    old._release(file_only=True)


def _run_params(path, exe, host):
    return [
        "run",
        "--session",
        str(path),
        "--approve-launch",
        "--executable",
        str(exe),
        "--o200k-file",
        str(exe),
        "--host",
        host,
        "--total",
        "32000",
    ]


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("drift", ["write", "launch", "host", "nonbool"])
def test_run_live_allow_blocks_drift_after_first_check(args, monkeypatch, host, drift):
    """UX-LAUNCH-43: allow is a live check. Passing once never approves a changed namespace."""
    path = Path(run(*args)["session"])
    exe = path.parent.parent / ("claude" if host == "claude-code" else "codex")
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    started = []
    monkeypatch.setattr(handoff, "_foreground", lambda *a: started.append(a) or subprocess.CompletedProcess([], 0))
    ns = handoff._parser().parse_args(_run_params(path, exe, host))
    orig = handoff.supervisor.run_once
    seen = []

    def runner(config, pin, **kw):
        seen.append(kw["allow"]())
        if drift == "write":
            ns.approve_workspace_write = True
        elif drift == "launch":
            ns.approve_launch = False
        elif drift == "host":
            ns.host = "codex" if host == "claude-code" else "claude-code"
        else:
            ns.approve_workspace_write = 1
        return orig(config, pin, **kw)

    monkeypatch.setattr(handoff.supervisor, "run_once", runner)
    assert handoff._execute(ns)["state"] != "recorded"
    assert seen == [True] and started == []
    assert run("status", "--session", str(path))["state"] != "recorded"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
def test_run_rechecks_allow_immediately_before_foreground(args, monkeypatch, host):
    """UX-LAUNCH-43: a drift at the cold check inside launch is caught after the executable checks."""
    path = Path(run(*args)["session"])
    exe = path.parent.parent / ("claude" if host == "claude-code" else "codex")
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    started = []
    monkeypatch.setattr(handoff, "_foreground", lambda *a: started.append(a) or subprocess.CompletedProcess([], 0))
    ns = handoff._parser().parse_args(_run_params(path, exe, host))
    armed = []
    seen = []

    def guard():
        if armed:
            ns.approve_workspace_write = True

    def runner(config, pin, *, allow, launch, **kw):
        seen.append(allow())
        armed.append(1)
        with pytest.raises(ValueError):
            launch("claude" if host == "claude-code" else "codex", (), "0" * 32)
        return {"state": "not_started"}

    monkeypatch.setattr(handoff.supervisor, "run_once", runner)
    assert handoff._execute(ns, cold_guard=guard) == {"state": "not_started"}
    assert seen == [True] and started == []


@pytest.mark.parametrize("host", ["claude-code", "codex"])
def test_run_cold_guard_drift_blocks_launch(args, monkeypatch, host):
    """UX-LAUNCH-43: with the real supervisor a cold guard drift fails closed before any launch."""
    path = Path(run(*args)["session"])
    exe = path.parent.parent / ("claude" if host == "claude-code" else "codex")
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    started = []
    monkeypatch.setattr(handoff, "_foreground", lambda *a: started.append(a) or subprocess.CompletedProcess([], 0))
    ns = handoff._parser().parse_args(_run_params(path, exe, host))

    def guard():
        ns.approve_workspace_write = True

    assert handoff._execute(ns, cold_guard=guard) == {"state": "unavailable"}
    assert started == [] and run("status", "--session", str(path))["state"] == "not_started"


@pytest.mark.parametrize("host", ["claude-code", "codex"])
@pytest.mark.parametrize("field", ["approve_launch", "approve_workspace_write"])
def test_run_refuses_non_bool_approval(args, monkeypatch, host, field):
    """UX-LAUNCH-43: only plain bools bind as approvals; a non-bool flag fails closed up front."""
    path = Path(run(*args)["session"])
    exe = path.parent.parent / ("claude" if host == "claude-code" else "codex")
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    started = []
    monkeypatch.setattr(handoff, "_foreground", lambda *a: started.append(a) or subprocess.CompletedProcess([], 0))
    ns = handoff._parser().parse_args(_run_params(path, exe, host))
    setattr(ns, field, 1)
    with pytest.raises(ValueError):
        handoff._execute(ns)
    assert started == [] and run("status", "--session", str(path))["state"] == "not_started"


@pytest.mark.parametrize("host,write", [("codex", False), ("codex", True), ("claude-code", False)])
def test_run_launches_with_bound_flags(args, monkeypatch, host, write):
    """UX-LAUNCH-43: an unchanged approval launches once and the bound write flag reaches the client."""
    import io

    path = Path(run(*args)["session"])
    exe = path.parent.parent / ("claude" if host == "claude-code" else "codex")
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"continue the repair")))
    started = []

    def foreground(executable, kind, argv, root, instruction, flag):
        started.append((executable, kind, flag, instruction))
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", foreground)
    params = [*_run_params(path, exe, host), "--instruction-stdin", *(["--approve-workspace-write"] if write else [])]
    assert handoff._execute(handoff._parser().parse_args(params))["state"] == "review_required"
    assert started == [(exe, "codex" if host == "codex" else "claude", write, b"continue the repair")]
    assert run("status", "--session", str(path))["state"] == "review_required"


def test_join43_launch(args, monkeypatch, capsys):
    """JOIN-43: real start + real run CLI + real supervisor, with allow live only on the first check.

    The wrapped run_once passes the CLI's own allow_live through for its first invocation and
    returns False afterwards, so the winning claim's second post-reservation live check (CORE) must
    refuse the drift the bound allow_live (UX) would otherwise still accept. Only _foreground is
    patched; a supervisor without the second check would reach it exactly once.
    """
    import io

    path = Path(run(*args)["session"])
    exe = path.parent.parent / "claude"
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    launches = []
    monkeypatch.setattr(handoff, "_foreground", lambda *a: launches.append(a) or subprocess.CompletedProcess([], 1))
    instruction = b"continue the repair"
    monkeypatch.setattr(handoff.sys, "stdin", io.TextIOWrapper(io.BytesIO(instruction)))
    ns = handoff._parser().parse_args([*_run_params(path, exe, "claude-code"), "--instruction-stdin"])
    original = handoff.supervisor.run_once
    checks = []

    def runner(config, pin, *, allow, launch, **kw):
        def gated():
            # First invocation: the real CLI decision. Every later one: withdrawn.
            value = allow() if not checks else False
            checks.append(value)
            return value

        return original(config, pin, allow=gated, launch=launch, **kw)

    monkeypatch.setattr(handoff.supervisor, "run_once", runner)
    result = handoff._execute(ns)
    assert checks == [True, False]
    # Decisive: a supervisor without the post-reservation check calls _foreground once.
    assert launches == []
    # Durable not_launched is reported as review_required; nothing else is returned or printed.
    assert result == {"state": "review_required"}
    assert run("status", "--session", str(path))["state"] == "review_required"
    captured = capsys.readouterr()
    assert instruction.decode() not in captured.out + captured.err
    assert "payload" not in captured.out + captured.err
