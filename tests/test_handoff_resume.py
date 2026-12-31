from pathlib import Path

import pytest

from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_exit import interrupted as interrupted
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register


@pytest.fixture
def resume(args):
    return ["resume", "--states", str(Path(args[4]).parent), "--project", "demo", "--repo", args[2]]


def test_cold_session(args, resume, monkeypatch):
    path = run(*args)["session"]
    info = run(*resume)
    assert info["state"] == "not_started" and info["session"] == path
    assert info["task"] == "repair" and "packet" not in info
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "_foreground", lambda *_: pytest.fail("unexpected launch"))
    inspection = run(*resume, "--task", "repair", "--host", "codex", "--o200k-file", path, "--total", "32000")
    assert inspection["state"] == "inspected" and inspection["session"] == path
    assert inspection["packet"]["blocks"]["checkpoint"]["completed"] == "begin"
    assert run(*resume) == info
    with pytest.raises(ValueError):
        run(*resume, "--task", "other")
    run("close", "--session", path)
    with pytest.raises(ValueError):
        run(*resume)


def test_ambiguity(args, resume):
    path = run(*args)["session"]

    def second(task, name):
        other = list(args)
        other[4] = str(Path(args[4]).with_name(name))
        other[8] = task
        return run(*other)["session"]

    second("review", "two")
    selected = run(*resume)
    assert selected["state"] == "selection_required" and selected["tasks"] == ["repair", "review"]
    assert "session" not in selected
    assert run(*resume, "--task", "repair")["session"] == path
    second("repair", "three")
    same = run(*resume, "--task", "repair")
    assert same["next_action"] == "inspect_by_state" and "session" not in same


def test_memory_credential(args, resume, intake):
    flags, svc, writer, reader, *_ = intake
    path = run(*args, *flags)["session"]
    assert run(*resume, *flags[:4])["session"] == path
    with pytest.raises(ValueError):
        run(*resume)
    with pytest.raises(ValueError):
        run(*resume, *flags[:3], str(writer))
    reader.chmod(0o644)
    with pytest.raises(ValueError):
        run(*resume, *flags[:4])


def test_untrusted_state(args, resume):
    path = run(*args)["session"]
    parent = Path(args[4]).parent
    (parent / "alias").symlink_to(Path(args[4]))
    assert run(*resume)["session"] == path
    parent.chmod(0o755)
    with pytest.raises(ValueError):
        run(*resume)
    parent.chmod(0o700)
    control = Path(args[4]) / "control.json"
    control.write_bytes(control.read_bytes() + b" ")
    with pytest.raises(ValueError):
        run(*resume)


def test_tree_changed_while_offline(args, resume, monkeypatch):
    monkeypatch.setattr(handoff, "local_meter", lambda _: pytest.fail("stale session reached preview"))
    path = run(*args)["session"]
    (Path(args[2]) / "main.py").write_text("def sample(): return 2")
    observed = run(*resume, "--host", "codex", "--o200k-file", path)
    assert observed["checkpoint_state"] == "stale" and observed["next_action"] == "review_workspace"
    assert "packet" not in observed and "review_sha256" not in observed
    assert run("status", "--session", path)["state"] == "not_started"


def test_wrong_checkout_and_scan_budget(args, resume, tmp_path):
    run(*args)
    root = tmp_path / "other"
    root.mkdir()
    with pytest.raises(ValueError):
        run(*resume[:-1], str(root))
    private = Path(args[4]).parent
    for i in range(1025):
        (private / f"file{i}").touch()
    with pytest.raises(ValueError):
        run(*resume)


def test_exact_resume(args, resume):
    first = Path(run(*args)["session"])
    args[4] = str(first.parent.with_name("second"))
    other = Path(run(*args)["session"])
    pick = [*resume, "--task", "repair", "--session-id"]
    result = run(*resume)
    assert result["choices"] == [
        {"session_id": key, "state": "not_started"} for key in sorted([first.stem, other.stem])
    ]
    assert run(*pick, other.stem)["session"] == str(other)
    with pytest.raises(ValueError):
        run(*resume, "--session-id", first.stem)
    for bad in (first.name, first.stem.upper(), "../" + other.stem, first.stem[:12], ""):
        if bad != first.stem:
            with pytest.raises(ValueError):
                run(*pick, bad)
    run("close", "--session", str(other))
    with pytest.raises(ValueError):
        run(*pick, other.stem)
    assert run(*pick, first.stem)["session"] == str(first)
    Path(args[2], "main.py").write_text("pass")
    assert run(*pick, first.stem)["checkpoint_state"] == "stale"


def test_resume_choices_changed(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume

    first = Path(run(*args)["session"])
    args[4] = str(first.parent.with_name("another"))
    run(*args)
    real = handoff_resume._execute
    seen = set()

    def race(params):
        result = real(params)
        if params.session in seen:
            result["state"] = "changed"
        seen.add(params.session)
        return result

    monkeypatch.setattr(handoff_resume, "_execute", race)
    with pytest.raises(ValueError):
        run(*resume)


def test_filtered_choices(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    old = run(*args)["session"]
    args[4] = str(Path(args[4]).with_name("valid"))
    args[8] = "active"
    good = run(*args)["session"]
    original = module._execute
    refused = {old}

    def checked(params):
        if params.session in refused:
            raise module.bg._LostAccess("UNAVAILABLE")
        return original(params)

    monkeypatch.setattr(module, "_execute", checked)
    view = run(*resume)
    assert view == dict(
        state="selection_required",
        tasks=["active"],
        next_action="inspect_by_state",
        choices=[dict(session_id=Path(good).stem, state="not_started")],
    )
    with pytest.raises(ValueError):
        run(*resume, "--task", "repair", "--session-id", Path(old).stem)
    refused.add(good)
    with pytest.raises(ValueError):
        run(*resume)


def test_cold_review(args, resume, interrupted):
    opts, file = interrupted(0, True)
    cold = [*resume, "--task", "repair", "--review-saved"]
    with pytest.raises(ValueError):
        run(*resume, "--review-saved")
    with pytest.raises(ValueError):
        run(*cold, "--host", "codex", "--o200k-file", opts[1])
    data = run(*cold)
    expected = run("review-save", *opts)
    assert all(data[k] == v for k, v in expected.items())
    assert data["session"] == opts[1] and data["session_id"] == Path(opts[1]).stem
    assert run(*cold, "--session-id", data["session_id"]) == data
    content = file.read_bytes()
    file.write_text("pass")
    with pytest.raises(ValueError):
        run(*cold)
    file.write_bytes(content)
    assert run("next", *opts, "--saved-sha256", data["review_sha256"], "--approve-transfer")["session"] != opts[1]
    with pytest.raises(ValueError):
        run(*cold)


def test_abnormal_save(args, resume, interrupted):
    interrupted(1, True)
    with pytest.raises(ValueError):
        run(*resume, "--task", "repair", "--review-saved")


def test_resume_review_exit(args, resume, interrupted):
    opts, _ = interrupted(1, True)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_exit = True
    expected = run("recover", *opts)
    result = handoff._execute(params)
    assert result == dict(
        expected,
        project="demo",
        task="repair",
        session=opts[1],
        session_id=Path(opts[1]).stem,
        next_action="review_then_next_or_close",
    )
    brief = handoff._parser().parse_args([*resume, "--task", "repair", "--brief", "zh"])
    brief.review_exit = True
    assert handoff._execute(brief) == result


def test_resume_review_exit_requires_exact_task(args, resume, interrupted):
    interrupted(1, True)
    for extra in ([], ["--task", "other"], ["--task", "repair", "--review-saved"]):
        params = handoff._parser().parse_args([*resume, *extra])
        params.review_exit = True
        with pytest.raises(ValueError):
            handoff._execute(params)


def test_resume_review_exit_rejects_host_options(args, resume, interrupted):
    opts, _ = interrupted(1, True)
    for extra in (
        ["--host", "codex", "--o200k-file", opts[1]],
        ["--approve-python-syntax"],
        ["--plan-workspace-write"],
        ["--guided-stdin", "--host", "codex", "--o200k-file", opts[1]],
        ["--plan-executable", opts[1], "--guided-stdin", "--host", "codex", "--o200k-file", opts[1]],
    ):
        params = handoff._parser().parse_args([*resume, "--task", "repair", *extra])
        params.review_exit = True
        with pytest.raises(ValueError):
            handoff._execute(params)


@pytest.mark.parametrize("state", ["not_started", "recorded", "in_doubt"])
def test_resume_review_exit_rejects_other_states(args, resume, interrupted, state):
    if state == "not_started":
        run(*args)
    elif state == "recorded":
        interrupted(0, True)
    else:
        interrupted(None)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_exit = True
    with pytest.raises(ValueError):
        handoff._execute(params)


def test_resume_review_exit_selectors(args, resume, interrupted):
    opts, _ = interrupted(1, True)
    args[4] = str(Path(opts[1]).parent.with_name("second"))
    run(*args)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_exit = True
    selected = handoff._execute(params)
    assert selected["state"] == "selection_required" and "session" not in selected
    params = handoff._parser().parse_args([*resume, "--task", "repair", "--session-id", Path(opts[1]).stem])
    params.review_exit = True
    assert handoff._execute(params)["session"] == opts[1]
    params.session_id = "0" * 32
    with pytest.raises(ValueError):
        handoff._execute(params)


def test_resume_review_exit_detects_preview_drift(args, resume, interrupted, monkeypatch):
    from strata_memory.ops import handoff_resume

    interrupted(1, True)
    original = handoff_resume._execute
    calls = 0

    def drifting(params):
        nonlocal calls
        result = original(params)
        if params.action == "recover":
            calls += 1
            if calls == 2:
                result["review_sha256"] = "0" * 64
        return result

    monkeypatch.setattr(handoff_resume, "_execute", drifting)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_exit = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2


def test_resume_review_exit_detects_denial(args, resume, interrupted):
    import subprocess

    _, file = interrupted(1, True)
    subprocess.run(["git", "add", "main.py"], cwd=file.parent, check=True)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_exit = True
    with pytest.raises(ValueError):
        handoff._execute(params)


def test_resume_review_changes_reads_exact_stale_workspace(args, resume):
    path = run(*args)["session"]
    file = Path(args[2]) / "main.py"
    before = run("status", "--session", path)
    file.write_text("def sample(new_input): return new_input")
    content = file.read_bytes()
    expected = run("changes", "--session", path)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_changes = True
    result = handoff._execute(params)
    assert result == dict(
        expected,
        session=path,
        session_id=Path(path).stem,
        checkpoint_state="stale",
    )
    assert result["state"] == "workspace_review"
    assert result["review_sha256"] == expected["review_sha256"]
    assert result["next_action"] == expected["next_action"] == "review_before_transfer"
    assert "after_save" not in result and "cold_sha256" not in result
    brief = handoff._parser().parse_args([*resume, "--task", "repair", "--brief", "zh"])
    brief.review_changes = True
    assert handoff._execute(brief) == result
    assert file.read_bytes() == content
    assert run("status", "--session", path) == before
    assert run("changes", "--session", path) == expected
    plain = handoff._parser().parse_args([*resume, "--task", "repair"])
    control = handoff._execute(plain)
    assert control["checkpoint_state"] == "stale" and "review_sha256" not in control


def test_resume_review_changes_preserves_selection(args, resume):
    stale = run(*args)["session"]
    (Path(args[2]) / "main.py").write_text("def sample(): return 2")
    args[4] = str(Path(stale).parent.with_name("second"))
    current = run(*args)["session"]
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_changes = True
    selected = handoff._execute(params)
    assert selected["state"] == "selection_required"
    assert selected["choices"] == [
        {"session_id": key, "state": "not_started"} for key in sorted([Path(stale).stem, Path(current).stem])
    ]
    assert "session" not in selected and "review_sha256" not in selected
    params = handoff._parser().parse_args([*resume, "--task", "repair", "--session-id", Path(stale).stem])
    params.review_changes = True
    assert handoff._execute(params)["session"] == stale
    for session_id in (Path(current).stem, "0" * 32, Path(stale).name):
        params = handoff._parser().parse_args([*resume, "--task", "repair", "--session-id", session_id])
        params.review_changes = True
        with pytest.raises(ValueError):
            handoff._execute(params)


def test_resume_review_changes_rejects_options(args, resume):
    path = run(*args)["session"]
    for extra in (
        [],
        ["--task", "other"],
        ["--task", "repair", "--review-saved"],
        ["--task", "repair", "--review-exit"],
        ["--task", "repair", "--host", "codex", "--o200k-file", path],
        ["--task", "repair", "--plan-executable", path],
        ["--task", "repair", "--approve-python-syntax"],
        ["--task", "repair", "--plan-workspace-write"],
        [
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            path,
            "--plan-executable",
            path,
            "--guided-stdin",
        ],
    ):
        params = handoff._parser().parse_args([*resume, *extra])
        params.review_changes = True
        with pytest.raises(ValueError):
            handoff._execute(params)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_changes = True
    params.include_merges = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_changes = True
    params.action = "continue"
    with pytest.raises(ValueError):
        handoff._execute(params)


@pytest.mark.parametrize("state", ["current", "transfer_pending", "recorded", "review_required", "in_doubt"])
def test_resume_review_changes_rejects_non_stale_states(args, resume, interrupted, monkeypatch, state):
    if state == "current":
        path = run(*args)["session"]
    elif state == "transfer_pending":
        path = run(*args)["session"]
        (Path(args[2]) / "main.py").write_text("def sample(): return 2")
        review = run("changes", "--session", path)

        def fail(*unused, **keywords):
            raise ValueError

        monkeypatch.setattr(handoff, "transfer", fail)
        with pytest.raises(ValueError):
            run(
                "next",
                "--session",
                path,
                "--approve-transfer",
                "--refresh-sha256",
                review["review_sha256"],
            )
        assert run("status", "--session", path)["state"] == "not_started"
    else:
        code, saved = {
            "recorded": (0, True),
            "review_required": (1, True),
            "in_doubt": (None, False),
        }[state]
        opts, _ = interrupted(code, saved)
        path = opts[1]
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_changes = True
    with pytest.raises(ValueError):
        handoff._execute(params)


def test_resume_review_changes_detects_preview_drift(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume

    path = run(*args)["session"]
    file = Path(args[2]) / "main.py"
    file.write_text("def sample(): return 2")
    original = handoff_resume._execute
    calls = 0

    def drifting(params, **keywords):
        nonlocal calls
        if params.action == "changes":
            calls += 1
            if calls == 2:
                file.write_text("def sample(): return 3")
        return original(params, **keywords)

    monkeypatch.setattr(handoff_resume, "_execute", drifting)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_changes = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2
    assert run("status", "--session", path)["state"] == "not_started"


def test_resume_review_changes_detects_revocation(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume

    path = run(*args)["session"]
    (Path(args[2]) / "main.py").write_text("def sample(): return 2")
    original = handoff_resume._execute
    calls = 0

    def revoking(params, **keywords):
        nonlocal calls
        if params.action == "changes":
            calls += 1
            if calls == 2:
                close = handoff._parser().parse_args(["close", "--session", path])
                original(close)
        return original(params, **keywords)

    monkeypatch.setattr(handoff_resume, "_execute", revoking)
    params = handoff._parser().parse_args([*resume, "--task", "repair"])
    params.review_changes = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2
    with pytest.raises(ValueError):
        run("status", "--session", path)


@pytest.mark.parametrize(
    ("body", "verdict", "verification_status", "outcome_status"),
    [
        ("return False", "check_false", "observed", "check_false"),
        ("return 0", "execution_error", "inconclusive", "not_verified"),
    ],
)
def test_resume_review_outcome_returns_only_authorized_history(
    register, intake, resume, body, verdict, verification_status, outcome_status
):
    cmd = register("def verify(payload): " + body)
    assert run(*cmd, "--record-outcome")["state"] == "failed"
    carried = run(
        "next",
        *cmd[1:3],
        "--approve-transfer",
        *intake[0],
        "--edit",
        "api",
        "--carry-check",
        "failed",
        "--carry-outcome",
    )
    receipt = run("outcome", "--session", carried["session"])
    params = handoff._parser().parse_args([*resume, *intake[0][:4], "--task", "repair"])
    params.review_outcome = True
    result = handoff._execute(params)
    assert result == dict(
        state="historical_check",
        observed_at=receipt["observed_at"],
        verification_status=verification_status,
        outcome_status=outcome_status,
        recheck_required=True,
        verdict=verdict,
        next_action="recheck_before_use",
    )
    assert carried["session"] not in str(result) and receipt["episode_id"] not in str(result)
    assert run("status", "--session", carried["session"])["state"] == "not_started"


def test_resume_review_outcome_rejects_other_modes(register, intake, resume):
    from tests.test_handoff_verify import PROGRAM

    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    carried = run(
        "next",
        *cmd[1:3],
        "--approve-transfer",
        *intake[0],
        "--carry-check",
        "passed",
        "--carry-outcome",
    )
    path = carried["session"]
    for extra in (
        [],
        ["--task", "other"],
        ["--task", "repair", "--review-saved"],
        ["--task", "repair", "--review-exit"],
        ["--task", "repair", "--review-changes"],
        ["--task", "repair", "--brief", "en"],
        ["--task", "repair", "--host", "codex", "--o200k-file", path],
        ["--task", "repair", "--approve-python-syntax"],
        ["--task", "repair", "--plan-workspace-write"],
        ["--task", "repair", "--plan-executable", path],
        [
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            path,
            "--plan-executable",
            path,
            "--guided-stdin",
        ],
    ):
        params = handoff._parser().parse_args([*resume, *intake[0][:4], *extra])
        params.review_outcome = True
        with pytest.raises(ValueError):
            handoff._execute(params)
    params = handoff._parser().parse_args([*resume, *intake[0][:4], "--task", "repair"])
    params.review_outcome = True
    params.include_merges = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    params = handoff._parser().parse_args([*resume, *intake[0][:4], "--task", "repair"])
    params.review_outcome = True
    params.action = "continue"
    with pytest.raises(ValueError):
        handoff._execute(params)


def test_resume_review_outcome_preserves_selection_without_reading(register, intake, args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module
    from tests.test_handoff_verify import PROGRAM

    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    carried = run(
        "next",
        *cmd[1:3],
        "--approve-transfer",
        *intake[0],
        "--carry-check",
        "passed",
        "--carry-outcome",
    )
    args[4] = str(Path(carried["session"]).parent.with_name("second"))
    other = run(*args, *intake[0])["session"]
    original = module._execute
    outcomes = []

    def checked(params, **keywords):
        if params.action == "outcome":
            outcomes.append(params.session)
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", checked)
    params = handoff._parser().parse_args([*resume, *intake[0][:4], "--task", "repair"])
    params.review_outcome = True
    selected = handoff._execute(params)
    assert selected["state"] == "selection_required"
    assert selected["choices"] == [
        {"session_id": key, "state": "not_started"} for key in sorted([Path(carried["session"]).stem, Path(other).stem])
    ]
    assert "session" not in selected and outcomes == []
    params = handoff._parser().parse_args(
        [
            *resume,
            *intake[0][:4],
            "--task",
            "repair",
            "--module",
            "demo",
            "--session-id",
            Path(carried["session"]).stem,
        ]
    )
    params.review_outcome = True
    assert handoff._execute(params)["state"] == "historical_check"
    assert outcomes == [carried["session"], carried["session"]]


def test_resume_review_outcome_requires_current_checkpoint(register, intake, args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module
    from tests.test_handoff_verify import PROGRAM

    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    _carried = run(
        "next",
        *cmd[1:3],
        "--approve-transfer",
        *intake[0],
        "--carry-check",
        "passed",
        "--carry-outcome",
    )
    original = module._execute
    outcomes = []

    def checked(params, **keywords):
        if params.action == "outcome":
            outcomes.append(params.session)
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", checked)
    (Path(args[2]) / "main.py").write_text("def sample(): return 43")
    params = handoff._parser().parse_args([*resume, *intake[0][:4], "--task", "repair"])
    params.review_outcome = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert outcomes == []


def test_resume_review_outcome_detects_repeat_drift(register, intake, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module
    from tests.test_handoff_verify import PROGRAM

    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    _carried = run(
        "next",
        *cmd[1:3],
        "--approve-transfer",
        *intake[0],
        "--carry-check",
        "passed",
        "--carry-outcome",
    )
    original = module._execute
    calls = 0

    def drifting(params, **keywords):
        nonlocal calls
        result = original(params, **keywords)
        if params.action == "outcome":
            calls += 1
            if calls == 2:
                result = dict(result, observed_at="2000-01-01T00:00:00+00:00")
        return result

    monkeypatch.setattr(module, "_execute", drifting)
    params = handoff._parser().parse_args([*resume, *intake[0][:4], "--task", "repair"])
    params.review_outcome = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2


def test_resume_review_outcome_detects_revocation(register, intake, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module
    from tests.test_handoff_verify import PROGRAM

    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    carried = run(
        "next",
        *cmd[1:3],
        "--approve-transfer",
        *intake[0],
        "--carry-check",
        "passed",
        "--carry-outcome",
    )
    original = module._execute
    calls = 0

    def revoking(params, **keywords):
        nonlocal calls
        if params.action == "outcome":
            calls += 1
            if calls == 2:
                original(handoff._parser().parse_args(["close", "--session", carried["session"]]))
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", revoking)
    params = handoff._parser().parse_args([*resume, *intake[0][:4], "--task", "repair"])
    params.review_outcome = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2
    with pytest.raises(ValueError):
        run("status", "--session", carried["session"])


@pytest.mark.parametrize("host", ["claude-code", "codex"])
def test_resume_plan_budget_returns_exact_direct_plan(args, resume, host, monkeypatch):
    session = run(*args)["session"]
    meter = str(Path(args[4]).parent / "meter")
    Path(meter).touch()
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "measured_preflight", lambda *a, **k: pytest.fail("unexpected MCP"))
    direct = [
        "check",
        "--session",
        session,
        "--host",
        host,
        "--o200k-file",
        meter,
        "--reserved",
        "10",
        "--plan-budget",
    ]
    expected = run(*direct, "--total", "11")
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            host,
            "--o200k-file",
            meter,
            "--reserved",
            "10",
            "--total",
            "11",
        ]
    )
    params.plan_budget = True
    blocked = handoff._execute(params)
    assert blocked == expected
    assert blocked["state"] == "budget_blocked"

    expected = run(*direct, "--total", str(blocked["minimum_total"]))
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            host,
            "--o200k-file",
            meter,
            "--reserved",
            "10",
            "--total",
            str(blocked["minimum_total"]),
        ]
    )
    params.plan_budget = True
    ready = handoff._execute(params)
    assert ready == expected
    assert ready["state"] == "budget_ready"
    assert run("status", "--session", session)["state"] == "not_started"


def test_resume_plan_budget_rejects_missing_and_conflicting_options(args, resume, monkeypatch):
    session = run(*args)["session"]
    meter = str(Path(args[4]).parent / "meter")
    Path(meter).touch()
    monkeypatch.setattr(handoff, "local_meter", lambda _: pytest.fail("unexpected measurement"))
    valid = ["--task", "repair", "--host", "codex", "--o200k-file", meter]
    for extra in (
        [],
        ["--task", "repair"],
        ["--task", "repair", "--host", "codex"],
        ["--task", "repair", "--o200k-file", meter],
        ["--host", "codex", "--o200k-file", meter],
        [*valid, "--review-saved"],
        [*valid, "--review-exit"],
        [*valid, "--review-changes"],
        [*valid, "--review-outcome"],
        [*valid, "--brief", "zh"],
        [*valid, "--approve-python-syntax"],
        [*valid, "--plan-workspace-write"],
        [*valid, "--plan-executable", session, "--guided-stdin"],
    ):
        params = handoff._parser().parse_args([*resume, *extra])
        params.plan_budget = True
        with pytest.raises(ValueError):
            handoff._execute(params)
    for key, value in (("executable", session), ("approve_workspace_write", True)):
        params = handoff._parser().parse_args([*resume, *valid])
        params.plan_budget = True
        setattr(params, key, value)
        with pytest.raises(ValueError):
            handoff._execute(params)
    params = handoff._parser().parse_args([*resume, *valid])
    params.plan_budget = True
    params.action = "continue"
    with pytest.raises(ValueError):
        handoff._execute(params)


def test_resume_plan_budget_preserves_direct_check_denial(args, resume, monkeypatch):
    session = run(*args, "--python-syntax", "api")["session"]
    meter = str(Path(args[4]).parent / "meter")
    Path(meter).touch()
    monkeypatch.setattr(handoff, "local_meter", lambda _: pytest.fail("denied session reached measurement"))
    params = handoff._parser().parse_args([*resume, "--task", "repair", "--host", "codex", "--o200k-file", meter])
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert run("status", "--session", session)["state"] == "not_started"


def test_resume_plan_budget_rejects_stale_checkpoint(args, resume, monkeypatch):
    session = run(*args)["session"]
    (Path(args[2]) / "main.py").write_text("def sample(): return 2")
    meter = str(Path(args[4]).parent / "meter")
    Path(meter).touch()
    monkeypatch.setattr(handoff, "local_meter", lambda _: pytest.fail("stale session reached measurement"))
    params = handoff._parser().parse_args([*resume, "--task", "repair", "--host", "codex", "--o200k-file", meter])
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert run("status", "--session", session)["state"] == "not_started"


def test_resume_plan_budget_detects_repeat_measurement_drift(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "meter")
    Path(meter).touch()
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    original = module._execute
    calls = 0

    def drifting(params, **keywords):
        nonlocal calls
        result = original(params, **keywords)
        if params.action == "check":
            calls += 1
            if calls == 2:
                result = dict(result, selected=-1)
        return result

    monkeypatch.setattr(module, "_execute", drifting)
    params = handoff._parser().parse_args([*resume, "--task", "repair", "--host", "codex", "--o200k-file", meter])
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2


def test_resume_plan_budget_preserves_selectors_without_measuring(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    first = run(*args)["session"]
    other_args = list(args)
    other_args[4] = str(Path(args[4]).with_name("second"))
    second = run(*other_args, "--module", "other")["session"]
    meter = str(Path(args[4]).parent / "meter")
    Path(meter).touch()
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    original = module._execute
    measured = []

    def checked(params, **keywords):
        if params.action == "check":
            measured.append(params.session)
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", checked)
    base = [*resume, "--task", "repair", "--host", "codex", "--o200k-file", meter]
    params = handoff._parser().parse_args(base)
    params.plan_budget = True
    selected = handoff._execute(params)
    assert selected["state"] == "selection_required"
    assert selected["choices"] == [
        {"session_id": key, "state": "not_started"} for key in sorted([Path(first).stem, Path(second).stem])
    ]
    assert measured == []

    params = handoff._parser().parse_args([*base, "--session-id", Path(first).stem])
    params.plan_budget = True
    assert handoff._execute(params)["state"] in ("budget_ready", "budget_blocked")
    assert measured == [first, first]

    params = handoff._parser().parse_args([*base, "--module", "other"])
    params.plan_budget = True
    assert handoff._execute(params)["state"] in ("budget_ready", "budget_blocked")
    assert measured == [first, first, second, second]

    params = handoff._parser().parse_args([*base, "--session-id", "0" * 32])
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert measured == [first, first, second, second]


def test_resume_plan_budget_rechecks_workspace_binding(args, resume, monkeypatch):
    from strata_memory.ops import handoff_workspace

    session = run(*args)["session"]
    parent = Path(args[4]).parent
    meter = parent / "meter"
    meter.write_bytes(b"test")
    executable = parent.parent / "codex"
    executable.write_bytes(b"inert")
    executable.chmod(0o700)
    workspace = parent / "dev.workspace"
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff_workspace, "_installation_pin", lambda *_: "installation-pin")
    run(
        "bind",
        "--workspace",
        str(workspace),
        "--repo",
        args[2],
        "--project",
        "demo",
        "--o200k-file",
        str(meter),
        "--codex",
        str(executable),
    )
    expected = run(
        "check",
        "--session",
        session,
        "--host",
        "codex",
        "--o200k-file",
        str(meter),
        "--reserved",
        "10",
        "--total",
        "11",
        "--plan-budget",
    )
    original = handoff_workspace.recheck
    calls = 0

    def rechecked(params):
        nonlocal calls
        calls += 1
        return original(params)

    monkeypatch.setattr(handoff_workspace, "recheck", rechecked)
    params = handoff._parser().parse_args(
        [
            "resume",
            "--workspace",
            str(workspace),
            "--task",
            "repair",
            "--host",
            "codex",
            "--reserved",
            "10",
            "--total",
            "11",
        ]
    )
    params.plan_budget = True
    assert handoff._execute(params) == expected
    assert calls == 1


@pytest.mark.parametrize("host", ["claude-code", "codex"])
def test_resume_check_delivery_returns_one_validated_measurement(args, resume, host, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    session = run(*args)["session"]
    meter = str(Path(args[4]).parent / "delivery-meter")
    Path(meter).touch()
    original = module._execute
    calls = []
    expected = dict(
        client="claude" if host == "claude-code" else "codex",
        state="measured",
        purpose="handoff",
        tools=["recovery_context", "save_checkpoint"],
        meter="o200k_base",
        tokens=700,
        remaining=200,
    )

    def measured(params, **keywords):
        if params.action == "check":
            calls.append(params)
            return dict(expected)
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", measured)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            host,
            "--o200k-file",
            meter,
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.check_delivery = True
    assert handoff._execute(params) == expected
    assert len(calls) == 1
    assert vars(calls[0]) == dict(
        action="check",
        session=session,
        host=host,
        o200k_file=meter,
        total=1000,
        reserved=100,
        plan_budget=False,
    )
    assert run("status", "--session", session)["state"] == "not_started"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client", "claude"),
        ("state", "budget_ready"),
        ("purpose", "other"),
        ("meter", "other"),
        ("tools", ["recovery_context"]),
        ("tools", ["save_checkpoint", "recovery_context"]),
        ("tokens", True),
        ("tokens", 0),
        ("tokens", 1.0),
        ("remaining", True),
        ("remaining", -1),
        ("remaining", 201),
        ("payload", "private"),
    ],
)
def test_resume_check_delivery_rejects_invalid_measurement_without_retry(args, resume, monkeypatch, field, value):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "delivery-meter")
    Path(meter).touch()
    original = module._execute
    calls = 0

    def invalid(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            measurement = dict(
                client="codex",
                state="measured",
                purpose="handoff",
                tools=["recovery_context", "save_checkpoint"],
                meter="o200k_base",
                tokens=700,
                remaining=200,
            )
            measurement[field] = value
            return measurement
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", invalid)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            meter,
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.check_delivery = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 1


def test_resume_check_delivery_rejects_missing_and_conflicting_options(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    session = run(*args)["session"]
    meter = str(Path(args[4]).parent / "delivery-meter")
    Path(meter).touch()
    original = module._execute

    def no_delivery(params, **keywords):
        if params.action == "check":
            pytest.fail("conflicting options reached MCP check")
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", no_delivery)
    valid = ["--task", "repair", "--host", "codex", "--o200k-file", meter]
    for extra in (
        [],
        ["--task", "repair"],
        ["--task", "repair", "--host", "codex"],
        ["--task", "repair", "--o200k-file", meter],
        ["--host", "codex", "--o200k-file", meter],
        [*valid, "--plan-budget"],
        [*valid, "--review-saved"],
        [*valid, "--review-exit"],
        [*valid, "--review-changes"],
        [*valid, "--review-outcome"],
        [*valid, "--brief", "zh"],
        [*valid, "--approve-python-syntax"],
        [*valid, "--plan-workspace-write"],
        [*valid, "--plan-executable", session, "--guided-stdin"],
    ):
        params = handoff._parser().parse_args([*resume, *extra])
        params.check_delivery = True
        with pytest.raises(ValueError):
            handoff._execute(params)
    for key, value in (
        ("executable", session),
        ("approve_workspace_write", True),
        ("approve_launch", True),
    ):
        params = handoff._parser().parse_args([*resume, *valid])
        params.check_delivery = True
        setattr(params, key, value)
        with pytest.raises(ValueError):
            handoff._execute(params)
    params = handoff._parser().parse_args([*resume, *valid])
    params.check_delivery = True
    params.action = "continue"
    with pytest.raises(ValueError):
        handoff._execute(params)


@pytest.mark.parametrize("state", ["stale", "python_syntax", "recorded"])
def test_resume_check_delivery_requires_current_unstarted_checkpoint(args, resume, interrupted, monkeypatch, state):
    from strata_memory.ops import handoff_resume as module

    if state == "recorded":
        interrupted(0, True)
    else:
        run(*args, *(["--python-syntax", "api"] if state == "python_syntax" else []))
        if state == "stale":
            (Path(args[2]) / "main.py").write_text("def sample(): return 2")
    meter = str(Path(args[4]).parent / "delivery-meter")
    Path(meter).touch()
    original = module._execute
    calls = []

    def checked(params, **keywords):
        if params.action == "check":
            calls.append(params.session)
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", checked)
    params = handoff._parser().parse_args([*resume, "--task", "repair", "--host", "codex", "--o200k-file", meter])
    params.check_delivery = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == []


def test_resume_check_delivery_preserves_selection_without_measuring(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    first = run(*args)["session"]
    other_args = list(args)
    other_args[4] = str(Path(args[4]).with_name("delivery-second"))
    second = run(*other_args)["session"]
    meter = str(Path(args[4]).parent / "delivery-meter")
    Path(meter).touch()
    original = module._execute
    calls = []

    def measured(params, **keywords):
        if params.action == "check":
            calls.append(params.session)
            return dict(
                client="codex",
                state="measured",
                purpose="handoff",
                tools=["recovery_context", "save_checkpoint"],
                meter="o200k_base",
                tokens=3000,
                remaining=584,
            )
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", measured)
    base = [*resume, "--task", "repair", "--host", "codex", "--o200k-file", meter]
    params = handoff._parser().parse_args(base)
    params.check_delivery = True
    selected = handoff._execute(params)
    assert selected["state"] == "selection_required"
    assert selected["choices"] == [
        {"session_id": key, "state": "not_started"} for key in sorted([Path(first).stem, Path(second).stem])
    ]
    assert calls == []

    params = handoff._parser().parse_args([*base, "--session-id", Path(first).stem])
    params.check_delivery = True
    assert handoff._execute(params)["state"] == "measured"
    assert calls == [first]


def test_resume_check_delivery_detects_drift_without_retry(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "delivery-meter")
    Path(meter).touch()
    original = module._execute
    calls = 0

    def drifting(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            (Path(args[2]) / "main.py").write_text("def sample(): return 2")
            return dict(
                client="codex",
                state="measured",
                purpose="handoff",
                tools=["recovery_context", "save_checkpoint"],
                meter="o200k_base",
                tokens=3000,
                remaining=584,
            )
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", drifting)
    params = handoff._parser().parse_args([*resume, "--task", "repair", "--host", "codex", "--o200k-file", meter])
    params.check_delivery = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 1


def test_resume_check_delivery_rechecks_workspace_around_single_read(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module
    from strata_memory.ops import handoff_workspace

    run(*args)
    parent = Path(args[4]).parent
    meter = parent / "delivery-meter"
    meter.write_bytes(b"test")
    executable = parent.parent / "codex"
    executable.write_bytes(b"inert")
    executable.chmod(0o700)
    workspace = parent / "delivery.workspace"
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff_workspace, "_installation_pin", lambda *_: "installation-pin")
    run(
        "bind",
        "--workspace",
        str(workspace),
        "--repo",
        args[2],
        "--project",
        "demo",
        "--o200k-file",
        str(meter),
        "--codex",
        str(executable),
    )
    original = module._execute
    original_recheck = handoff_workspace.recheck
    events = []

    def measured(params, **keywords):
        if params.action == "check":
            events.append("check")
            return dict(
                client="codex",
                state="measured",
                purpose="handoff",
                tools=["recovery_context", "save_checkpoint"],
                meter="o200k_base",
                tokens=700,
                remaining=200,
            )
        return original(params, **keywords)

    def rechecked(params):
        events.append("workspace")
        return original_recheck(params)

    monkeypatch.setattr(module, "_execute", measured)
    monkeypatch.setattr(handoff_workspace, "recheck", rechecked)
    params = handoff._parser().parse_args(
        [
            "resume",
            "--workspace",
            str(workspace),
            "--task",
            "repair",
            "--host",
            "codex",
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.check_delivery = True
    assert handoff._execute(params)["state"] == "measured"
    assert events == ["workspace", "check", "workspace"]


@pytest.mark.parametrize(
    ("total", "reserved", "selected", "minimum", "preferred", "state", "next_action"),
    [
        (1000, 100, 600, 500, 700, "budget_ready", "inspect"),
        (600, 100, 500, 600, 600, "budget_ready", "inspect"),
        (600, 100, 400, 500, None, "budget_ready", "inspect"),
        (500, 100, None, 501, 700, "budget_blocked", "review_budget"),
        (500, 100, None, None, None, "budget_blocked", "review_scope"),
    ],
    ids=["ample-nonmonotonic", "tight", "absent-preferred", "blocked", "unavailable"],
)
def test_resume_plan_budget_validates_stable_positive_variants(
    args, resume, monkeypatch, total, reserved, selected, minimum, preferred, state, next_action
):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "plan-bound-meter")
    Path(meter).touch()
    original = module._execute
    expected = dict(
        state=state,
        client="codex",
        meter="o200k_base",
        total=total,
        reserved=reserved,
        selected=selected,
        minimum_total=minimum,
        preferred_total=preferred,
        next_action=next_action,
    )
    calls = 0

    def checked(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            return dict(expected)
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", checked)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            meter,
            "--total",
            str(total),
            "--reserved",
            str(reserved),
        ]
    )
    params.plan_budget = True
    result = handoff._execute(params)
    assert result == expected and type(result) is dict
    assert calls == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("payload", "private"),
        ("client", "claude"),
        ("client", True),
        ("meter", "other"),
        ("state", "budget_blocked"),
        ("state", True),
        ("next_action", "review_budget"),
        ("next_action", True),
        ("total", 1001),
        ("total", True),
        ("reserved", 99),
        ("reserved", True),
        ("minimum_total", 100),
        ("minimum_total", True),
        ("minimum_total", 2**63),
        ("preferred_total", 400),
        ("preferred_total", True),
        ("preferred_total", 2**63),
        ("selected", None),
        ("selected", True),
        ("selected", 0),
        ("selected", 901),
        ("selected", 700),
    ],
)
def test_resume_plan_budget_rejects_stable_malformed_responses(args, resume, monkeypatch, field, value):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "plan-bound-meter")
    Path(meter).touch()
    original = module._execute
    calls = 0

    def invalid(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            plan = dict(
                state="budget_ready",
                client="codex",
                meter="o200k_base",
                total=1000,
                reserved=100,
                selected=600,
                minimum_total=500,
                preferred_total=700,
                next_action="inspect",
            )
            plan[field] = value
            return plan
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", invalid)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            meter,
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 1


@pytest.mark.parametrize(
    "plan",
    [
        None,
        [],
        dict(
            state="budget_ready",
            client="codex",
            meter="o200k_base",
            total=1000,
            reserved=100,
            selected=600,
            minimum_total=500,
            preferred_total=700,
        ),
    ],
    ids=["not-a-dict", "list", "missing-field"],
)
def test_resume_plan_budget_rejects_invalid_containers_and_missing_fields(args, resume, monkeypatch, plan):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "plan-bound-meter")
    Path(meter).touch()
    original = module._execute
    calls = 0

    def invalid(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            return plan
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", invalid)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            meter,
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 1


@pytest.mark.parametrize(
    ("state", "selected", "minimum", "preferred", "next_action"),
    [
        ("budget_ready", 400, None, None, "inspect"),
        ("budget_ready", 400, 1001, 1001, "inspect"),
        ("budget_blocked", 400, 1001, 1001, "review_budget"),
        ("budget_blocked", None, 1001, 1001, "review_scope"),
        ("budget_blocked", None, None, None, "review_budget"),
    ],
    ids=[
        "ready-without-minimum",
        "ready-above-total",
        "blocked-with-selection",
        "known-minimum-wrong-action",
        "unknown-minimum-wrong-action",
    ],
)
def test_resume_plan_budget_rejects_inconsistent_blocked_and_ready_responses(
    args, resume, monkeypatch, state, selected, minimum, preferred, next_action
):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "plan-bound-meter")
    Path(meter).touch()
    original = module._execute
    calls = 0

    def invalid(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            return dict(
                state=state,
                client="codex",
                meter="o200k_base",
                total=1000,
                reserved=100,
                selected=selected,
                minimum_total=minimum,
                preferred_total=preferred,
                next_action=next_action,
            )
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", invalid)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            meter,
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 1


def test_resume_plan_budget_rejects_second_read_alias_mutation(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "plan-bound-meter")
    Path(meter).touch()
    original = module._execute
    shared = dict(
        state="budget_ready",
        client="codex",
        meter="o200k_base",
        total=1000,
        reserved=100,
        selected=600,
        minimum_total=500,
        preferred_total=700,
        next_action="inspect",
    )
    calls = 0

    def mutating(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            if calls == 2:
                shared["selected"] = True
            return shared
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", mutating)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            meter,
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2


def test_resume_plan_budget_rejects_second_read_valid_drift(args, resume, monkeypatch):
    from strata_memory.ops import handoff_resume as module

    run(*args)
    meter = str(Path(args[4]).parent / "plan-bound-meter")
    Path(meter).touch()
    original = module._execute
    first = dict(
        state="budget_ready",
        client="codex",
        meter="o200k_base",
        total=1000,
        reserved=100,
        selected=600,
        minimum_total=500,
        preferred_total=700,
        next_action="inspect",
    )
    second = dict(first, selected=500, preferred_total=600)
    calls = 0

    def drifting(params, **keywords):
        nonlocal calls
        if params.action == "check":
            calls += 1
            return dict(first if calls == 1 else second)
        return original(params, **keywords)

    monkeypatch.setattr(module, "_execute", drifting)
    params = handoff._parser().parse_args(
        [
            *resume,
            "--task",
            "repair",
            "--host",
            "codex",
            "--o200k-file",
            meter,
            "--total",
            "1000",
            "--reserved",
            "100",
        ]
    )
    params.plan_budget = True
    with pytest.raises(ValueError):
        handoff._execute(params)
    assert calls == 2
