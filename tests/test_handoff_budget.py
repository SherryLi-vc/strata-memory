import json
from pathlib import Path

import pytest

from strata_memory.application import host_pack
from strata_memory.ops import handoff, handoff_resume
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_handoff_continue import cold as cold
from tests.test_handoff_workspace import binding as binding


@pytest.mark.parametrize("host", ["claude-code", "codex"])
def test_plan_only(args, host, monkeypatch, capsys):
    session = run(*args)["session"]
    (Path(args[4]).parent / "meter").touch()
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "measured_preflight", lambda *a, **k: pytest.fail("unexpected MCP"))
    opt = [
        "check",
        "--session",
        session,
        "--host",
        host,
        "--o200k-file",
        str(Path(args[4]).parent / "meter"),
        "--reserved",
        "10",
        "--plan-budget",
    ]
    small = run(*opt, "--total", "11")
    assert small["state"] == "budget_blocked" and small["selected"] is None
    assert "implement" not in json.dumps(small) and "review_sha256" not in small
    with pytest.raises(SystemExit) as failure:
        handoff.main([*opt, "--total", "11"])
    assert failure.value.code == 1 and json.loads(capsys.readouterr().out) == small
    exact = run(*opt, "--total", str(small["minimum_total"]))
    assert exact["state"] == "budget_ready" and exact["selected"] + 10 == small["minimum_total"]
    assert exact["preferred_total"] >= exact["minimum_total"]
    assert run("status", "--session", session)["state"] == "not_started"


def test_nonmonotone_and_loss(monkeypatch):
    monkeypatch.setattr(host_pack, "_Bridge", lambda _: None)
    monkeypatch.setattr(host_pack, "_collect", lambda *_: {})
    monkeypatch.setattr(host_pack, "_revalidate", lambda *_: None)
    packets = [b"x" * 65537, b"a", b"b", b"c"]
    monkeypatch.setattr(host_pack, "_variants", lambda *a, **kw: iter(packets))

    def plan(count):
        return host_pack.plan_budget(None, "codex", 7, 2, count)

    view = plan({b"a": 12, b"b": 4, b"c": 5}.get)
    assert view["preferred_total"] is None and view["selected"] == 4 and view["minimum_total"] == 6
    with pytest.raises(ValueError):
        plan(lambda _: True)
    readings = iter([1, 2])
    with pytest.raises(ValueError):
        plan(lambda _: next(readings))

    def lost(*a):
        raise ValueError("private")

    monkeypatch.setattr(host_pack, "_revalidate", lost)
    with pytest.raises(ValueError, match="^PACK_UNAVAILABLE$"):
        plan(len)
    monkeypatch.setattr(host_pack, "_revalidate", lambda *_: None)
    packets[:] = packets[:1]
    view = plan(len)
    assert view["minimum_total"] is None and view["next_action"] == "review_scope"


def test_no_implicit_action(args, monkeypatch):
    session = run(*args, "--python-syntax", "api")["session"]
    monkeypatch.setattr(handoff, "local_meter", lambda _: pytest.fail("pending action"))
    with pytest.raises(ValueError):
        run("check", "--session", session, "--host", "codex", "--o200k-file", session, "--plan-budget")


# UX-BUDGET-18: resume --plan-budget is a parser and dispatch surface only here. The resume
# backend that measures is reviewed separately, so these solo tests stub it and never start MCP.


@pytest.fixture
def stub(monkeypatch):
    """Replace the resume backend and record every dispatched Namespace."""
    seen = []

    def resume(args):
        seen.append(args)
        return dict(state="budget_ready", minimum_total=7, preferred_total=9, selected=5)

    monkeypatch.setattr(handoff_resume, "resume", resume)
    return seen


def _resume(args):
    """Return the resume prefix before --task, and the required task/host/vocabulary option pairs."""
    session = run(*args)["session"]
    prefix = [
        "resume",
        "--states",
        str(Path(args[4]).parent),
        "--repo",
        args[2],
        "--project",
        "demo",
    ]
    return prefix, [["--task", "repair"], ["--host", "codex"], ["--o200k-file", session]]


def test_resume_plan_budget_parser(capsys):
    parsed = handoff._parser().parse_args(["resume", "--plan-budget"])
    assert parsed.action == "resume" and parsed.plan_budget is True
    # The flag alone selects nothing and grants nothing.
    assert parsed.task is None and parsed.host is None and parsed.o200k_file is None
    assert parsed.brief is None and parsed.plan_executable is None
    assert parsed.session_id is None and parsed.module is None and parsed.workspace is None
    for key in ("review_saved", "review_exit", "review_changes", "review_outcome"):
        assert getattr(parsed, key) is False
    for key in ("guided_stdin", "approve_python_syntax", "plan_workspace_write"):
        assert getattr(parsed, key) is False
    # The direct check flag is unchanged.
    direct = handoff._parser().parse_args(
        ["check", "--session", "s", "--host", "codex", "--o200k-file", "v", "--plan-budget"]
    )
    assert direct.plan_budget is True and direct.total == 4096 and direct.reserved == 512
    # No other action accepts the flag.
    with pytest.raises(SystemExit) as failure:
        handoff._parser().parse_args(["continue", "--plan-budget", "--cold-sha256", "a" * 64])
    assert failure.value.code == 2
    # Help promises a local measurement only, never approval or the real host cost. argparse
    # re-wraps help text to the terminal width, so compare with whitespace collapsed.
    with pytest.raises(SystemExit) as shown:
        handoff.main(["resume", "--help"])
    assert shown.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "--plan-budget" in text and "one current checkpoint locally" in text
    assert "not an approval and not the actual host cost" in text
    with pytest.raises(SystemExit) as shown:
        handoff.main(["check", "--help"])
    assert shown.value.code == 0
    assert "Measure minimum and preferred totals locally without starting MCP or a model." in " ".join(
        capsys.readouterr().out.split()
    )


@pytest.mark.parametrize("switch", ["--review-saved", "--review-exit", "--review-changes", "--review-outcome"])
def test_resume_plan_budget_conflicts(switch):
    with pytest.raises(SystemExit) as failure:
        handoff._parser().parse_args(["resume", "--plan-budget", switch])
    assert failure.value.code == 2
    # Each review switch alone keeps its previous meaning.
    assert handoff._parser().parse_args(["resume", switch]).plan_budget is False


def test_resume_plan_budget_dispatch(args, stub):
    prefix, pairs = _resume(args)
    session = pairs[2][1]
    view = run(
        *prefix,
        *(item for pair in pairs for item in pair),
        "--plan-budget",
        "--module",
        "demo",
        "--session-id",
        Path(session).stem,
        "--total",
        "32000",
        "--reserved",
        "10",
    )
    assert view == dict(state="budget_ready", minimum_total=7, preferred_total=9, selected=5)
    (sent,) = stub
    assert sent.action == "resume" and sent.plan_budget is True
    assert sent.task == "repair" and sent.host == "codex" and sent.o200k_file == session
    # Module, workspace and exact session selectors reach the backend untouched.
    assert sent.module == "demo" and sent.session_id == Path(session).stem and sent.workspace is None
    assert sent.total == 32000 and sent.reserved == 10
    assert sent.brief is None and sent.plan_executable is None and not sent.guided_stdin
    assert run("status", "--session", session)["state"] == "not_started"


def test_resume_plan_budget_exit(args, stub, monkeypatch, capsys):
    prefix, pairs = _resume(args)
    flags = [*prefix, *(item for pair in pairs for item in pair), "--plan-budget"]
    handoff.main(flags)
    assert json.loads(capsys.readouterr().out)["state"] == "budget_ready"
    monkeypatch.setattr(handoff_resume, "resume", lambda _: dict(state="budget_blocked", minimum_total=None))
    with pytest.raises(SystemExit) as failure:
        handoff.main(flags)
    assert failure.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"state": "budget_blocked", "minimum_total": None}
    assert [sent.plan_budget for sent in stub] == [True]


@pytest.mark.parametrize(
    "missing, extra",
    [
        (0, []),  # explicit task
        (1, []),  # host
        (2, []),  # vocabulary
        (None, ["--brief", "en"]),
        (None, ["--guided-stdin"]),
        (None, ["--plan-executable", "/bin/codex"]),
        (None, ["--guided-stdin", "--plan-executable", "/bin/codex"]),
        (None, ["--approve-python-syntax"]),
        (None, ["--plan-workspace-write"]),
    ],
)
def test_resume_plan_budget_rejected(args, stub, missing, extra):
    prefix, pairs = _resume(args)
    kept = [item for index, pair in enumerate(pairs) if index != missing for item in pair]
    # Refused in the CLI before any backend call; no stdin read, MCP or inspect fallback.
    with pytest.raises(ValueError):
        run(*prefix, *kept, "--plan-budget", *extra)
    assert stub == []


def test_resume_plan_budget_workspace(args, binding, stub):
    cmd, flags, path = binding
    session = run(*args)["session"]
    assert run(*cmd)["state"] == "bound"
    base = ["resume", *flags, "--task", "repair", "--plan-budget"]
    # A binding without --host supplies no vocabulary: refused before the backend.
    with pytest.raises(ValueError):
        run(*base)
    assert stub == []
    view = run(*base, "--host", "codex", "--session-id", Path(session).stem)
    assert view["state"] == "budget_ready"
    (sent,) = stub
    assert sent.plan_budget is True and sent.host == "codex" and sent.task == "repair"
    # The vocabulary and bound installation come from the resolved workspace, never from flags;
    # the workspace selector itself stays for the backend's binding recheck.
    assert sent.o200k_file == str(path.parent / "meter") and sent.workspace == str(path)
    assert sent.workspace_digest and sent.bound_installation and sent.plan_executable is None
    assert sent.session_id == Path(session).stem


# UX-DELIVERY-19: resume --check-delivery is a parser and dispatch surface only here. The resume
# backend that performs the single local MCP read is reviewed separately, so these solo tests stub
# it with a synthetic measurement and never start MCP or a model.


def _delivery_stub(monkeypatch, view=None):
    """Replace the resume backend with a synthetic measurement and record every dispatched Namespace."""
    seen = []
    synthetic = dict(view or dict(state="measured", client="codex", total=4096, reserved=512, tokens=100))

    def resume(args):
        seen.append(args)
        return dict(synthetic)

    monkeypatch.setattr(handoff_resume, "resume", resume)
    return seen


def _no_execution(monkeypatch):
    monkeypatch.setattr(handoff, "measured_preflight", lambda *a, **k: pytest.fail("unexpected MCP"))
    monkeypatch.setattr(handoff, "_foreground", lambda *_: pytest.fail("unexpected launch"))


def test_resume_check_delivery_parser(capsys):
    parsed = handoff._parser().parse_args(["resume", "--check-delivery"])
    assert parsed.action == "resume" and parsed.check_delivery is True
    # The flag alone selects nothing and grants nothing.
    assert parsed.task is None and parsed.host is None and parsed.o200k_file is None
    assert parsed.brief is None and parsed.plan_executable is None
    assert parsed.session_id is None and parsed.module is None and parsed.workspace is None
    assert parsed.total == 4096 and parsed.reserved == 512
    assert parsed.plan_budget is False
    for key in ("review_saved", "review_exit", "review_changes", "review_outcome"):
        assert getattr(parsed, key) is False
    for key in ("guided_stdin", "approve_python_syntax", "plan_workspace_write"):
        assert getattr(parsed, key) is False
    # Every other resume invocation keeps its meaning; the flag exists only on resume.
    assert handoff._parser().parse_args(["resume"]).check_delivery is False
    assert handoff._parser().parse_args(["resume", "--plan-budget"]).check_delivery is False
    for other in (
        ["check", "--session", "s", "--host", "codex", "--o200k-file", "v"],
        ["continue", "--cold-sha256", "a" * 64],
        ["inspect", "--session", "s", "--host", "codex", "--o200k-file", "v"],
    ):
        with pytest.raises(SystemExit) as failure:
            handoff._parser().parse_args([*other, "--check-delivery"])
        assert failure.value.code == 2
    # Help distinguishes the actual local MCP read from the --plan-budget estimate, and promises
    # no launch or save. argparse re-wraps help text, so compare with whitespace collapsed.
    with pytest.raises(SystemExit) as shown:
        handoff.main(["resume", "--help"])
    assert shown.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "--check-delivery" in text and "one actual local stdio MCP read" in text
    assert "not an estimate like --plan-budget" in text
    assert "No model launch or save" in text and "Not an approval and not the actual host cost" in text
    # The estimate keeps its own wording and does not claim an MCP read. The group title names both
    # switches once, so the second mention of --plan-budget is its help body.
    body = text[text.index("--plan-budget", text.index("--plan-budget") + 1) :]
    plan, delivery = body.split("--check-delivery", 1)
    assert plan.startswith("--plan-budget") and "No MCP, model or launch" in plan and "MCP read" not in plan
    assert "one actual local stdio MCP read" in delivery and "No MCP, model or launch" not in delivery
    with pytest.raises(SystemExit) as shown:
        handoff.main(["check", "--help"])
    assert shown.value.code == 0
    direct = " ".join(capsys.readouterr().out.split())
    assert "--check-delivery" not in direct
    assert "Measure minimum and preferred totals locally without starting MCP or a model." in direct


@pytest.mark.parametrize(
    "switch",
    ["--plan-budget", "--review-saved", "--review-exit", "--review-changes", "--review-outcome"],
)
def test_resume_check_delivery_conflicts(switch):
    with pytest.raises(SystemExit) as failure:
        handoff._parser().parse_args(["resume", "--check-delivery", switch])
    assert failure.value.code == 2
    with pytest.raises(SystemExit) as failure:
        handoff._parser().parse_args(["resume", switch, "--check-delivery"])
    assert failure.value.code == 2
    # Each switch alone keeps its previous meaning.
    alone = handoff._parser().parse_args(["resume", switch])
    assert alone.check_delivery is False and alone.plan_budget is (switch == "--plan-budget")


@pytest.mark.parametrize("host", ["codex", "claude-code"])
def test_resume_check_delivery_dispatch(args, monkeypatch, host):
    prefix, pairs = _resume(args)
    pairs[1] = ["--host", host]
    session = pairs[2][1]
    _no_execution(monkeypatch)
    seen = _delivery_stub(monkeypatch)
    before = run("status", "--session", session)
    assert before["state"] == "not_started"
    view = run(
        *prefix,
        *(item for pair in pairs for item in pair),
        "--check-delivery",
        "--module",
        "demo",
        "--session-id",
        Path(session).stem,
        "--total",
        "32000",
        "--reserved",
        "10",
    )
    # The backend result is returned unchanged: no new renderer or second execution path.
    assert view == dict(state="measured", client="codex", total=4096, reserved=512, tokens=100)
    (sent,) = seen
    assert sent.action == "resume" and sent.check_delivery is True and sent.plan_budget is False
    assert sent.task == "repair" and sent.host == host and sent.o200k_file == session
    # Module, workspace and exact session selectors reach the backend untouched.
    assert sent.module == "demo" and sent.session_id == Path(session).stem and sent.workspace is None
    assert sent.total == 32000 and sent.reserved == 10
    assert sent.brief is None and sent.plan_executable is None and not sent.guided_stdin
    assert sent.states == prefix[2] and sent.repo == prefix[4] and sent.project == "demo"
    assert run("status", "--session", session) == before


def test_resume_check_delivery_exit(args, monkeypatch, capsys):
    prefix, pairs = _resume(args)
    flags = [*prefix, *(item for pair in pairs for item in pair), "--check-delivery"]
    _no_execution(monkeypatch)
    seen = _delivery_stub(monkeypatch)
    handoff.main(flags)
    assert json.loads(capsys.readouterr().out) == dict(
        state="measured", client="codex", total=4096, reserved=512, tokens=100
    )
    assert [sent.check_delivery for sent in seen] == [True]
    # A refused backend check fails closed exactly like every other handoff read: no retry, no MCP.
    reruns = []

    def refused(args):
        reruns.append(args)
        raise ValueError("private")

    monkeypatch.setattr(handoff_resume, "resume", refused)
    with pytest.raises(SystemExit) as failure:
        handoff.main(flags)
    assert failure.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"state": "unavailable"}
    assert len(seen) == 1 and len(reruns) == 1


@pytest.mark.parametrize(
    "missing, extra",
    [
        (0, []),  # explicit task
        (1, []),  # host
        (2, []),  # vocabulary
        (None, ["--brief", "en"]),
        (None, ["--guided-stdin"]),
        (None, ["--plan-executable", "/bin/codex"]),
        (None, ["--guided-stdin", "--plan-executable", "/bin/codex"]),
        (None, ["--approve-python-syntax"]),
        (None, ["--plan-workspace-write"]),
    ],
)
def test_resume_check_delivery_rejected(args, monkeypatch, missing, extra):
    prefix, pairs = _resume(args)
    kept = [item for index, pair in enumerate(pairs) if index != missing for item in pair]
    _no_execution(monkeypatch)
    seen = _delivery_stub(monkeypatch)
    # Refused in the CLI before any backend call; no stdin read, MCP or inspect fallback.
    with pytest.raises(ValueError):
        run(*prefix, *kept, "--check-delivery", *extra)
    assert seen == []


@pytest.mark.parametrize(
    "conflict",
    ["plan_budget", "review_saved", "review_exit", "review_changes", "review_outcome", "executable"],
)
def test_resume_check_delivery_conflicts_before_dispatch(args, monkeypatch, conflict):
    prefix, pairs = _resume(args)
    session = pairs[2][1]
    _no_execution(monkeypatch)
    seen = _delivery_stub(monkeypatch)
    # A Namespace assembled by hand bypasses argparse: the dispatch still refuses to mix a delivery
    # check with a budget plan, a review or an executable, before any backend call.
    parsed = handoff._parser().parse_args([*prefix, *(item for pair in pairs for item in pair), "--check-delivery"])
    setattr(parsed, conflict, True if conflict != "executable" else "/bin/codex")
    with pytest.raises(ValueError):
        handoff._execute(parsed)
    assert seen == []
    # The same Namespace without the conflicting option reaches the backend.
    clean = handoff._parser().parse_args([*prefix, *(item for pair in pairs for item in pair), "--check-delivery"])
    assert handoff._execute(clean)["state"] == "measured" and len(seen) == 1
    assert run("status", "--session", session)["state"] == "not_started"


def test_resume_check_delivery_workspace(args, binding, monkeypatch):
    cmd, flags, path = binding
    session = run(*args)["session"]
    assert run(*cmd)["state"] == "bound"
    _no_execution(monkeypatch)
    seen = _delivery_stub(monkeypatch)
    base = ["resume", *flags, "--task", "repair", "--check-delivery"]
    # A binding without --host supplies no vocabulary: refused after resolution, before the backend.
    with pytest.raises(ValueError):
        run(*base)
    assert seen == []
    view = run(*base, "--host", "codex", "--session-id", Path(session).stem)
    assert view["state"] == "measured"
    (sent,) = seen
    assert sent.check_delivery is True and sent.plan_budget is False
    assert sent.host == "codex" and sent.task == "repair"
    # The vocabulary and bound installation come from the resolved workspace, never from flags;
    # the workspace selector itself stays for the backend's binding recheck.
    assert sent.o200k_file == str(path.parent / "meter") and sent.workspace == str(path)
    assert sent.workspace_digest and sent.bound_installation and sent.plan_executable is None
    assert sent.session_id == Path(session).stem and sent.repo and sent.states and sent.project == "demo"
    assert sent.brief is None and not sent.guided_stdin
    # A conflicting brief is still refused after workspace resolution.
    with pytest.raises(ValueError):
        run(*base, "--host", "codex", "--brief", "en")
    assert len(seen) == 1
    assert run("status", "--session", session)["state"] == "not_started"


# UX-PLANBOUND-20: resume --plan-budget and --check-delivery bound the operator's budget in the CLI,
# after workspace resolution and before the backend. The solo tests below stub resume and never start
# MCP, a model or a model client.


_SWITCHES = ["--plan-budget", "--check-delivery"]


def _measurement(prefix, pairs, switch, *extra):
    """Return one complete resume measurement command line plus extra options."""
    return [*prefix, *(item for pair in pairs for item in pair), switch, *extra]


@pytest.mark.parametrize("switch", _SWITCHES)
@pytest.mark.parametrize(
    "total, reserved",
    [
        ("10", "10"),  # equal: nothing is left for the estimate
        ("9", "10"),  # the reservation exceeds the total
        ("0", "0"),
        ("-5", "0"),  # negative total
        ("11", "-1"),  # negative reservation
        ("9223372036854775808", "10"),  # 2**63 itself is out of range
        ("18446744073709551616", "0"),
    ],
)
def test_resume_budget_bounds_rejected(args, stub, monkeypatch, capsys, switch, total, reserved):
    prefix, pairs = _resume(args)
    _no_execution(monkeypatch)
    cmd = _measurement(prefix, pairs, switch, "--total", total, "--reserved", reserved)
    # Refused by the CLI as a closed failure; the backend, MCP and launch are never reached.
    with pytest.raises(ValueError):
        run(*cmd)
    with pytest.raises(SystemExit) as failure:
        handoff.main(cmd)
    assert failure.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"state": "unavailable"}
    assert stub == []


@pytest.mark.parametrize("switch", _SWITCHES)
@pytest.mark.parametrize("pair", [("--total", "abc"), ("--reserved", "abc"), ("--total", "1.5")])
def test_resume_budget_bounds_malformed(args, stub, monkeypatch, capsys, switch, pair):
    prefix, pairs = _resume(args)
    _no_execution(monkeypatch)
    # A non-integer is refused by the parser itself, with its fixed message and exit code.
    with pytest.raises(SystemExit) as failure:
        run(*_measurement(prefix, pairs, switch, *pair))
    assert failure.value.code == 2
    capsys.readouterr()
    assert stub == []


@pytest.mark.parametrize("switch", _SWITCHES)
@pytest.mark.parametrize(
    "values",
    [
        dict(total=True, reserved=False),  # numerically 0 <= 0 < 1: a bool is still not a budget
        dict(total=True, reserved=0),
        dict(reserved=False, total=1),
        dict(total="1", reserved=0),
        dict(total=1, reserved="0"),
        dict(total=None),
        dict(reserved=None),
        dict(total=1.0, reserved=0),
        dict(total=2**63, reserved=0),
        dict(total=10, reserved=2**63 - 1),
    ],
)
def test_resume_budget_bounds_types(args, stub, monkeypatch, switch, values):
    prefix, pairs = _resume(args)
    _no_execution(monkeypatch)
    # A Namespace assembled by hand bypasses argparse: the dispatch still refuses a bool, a string,
    # a float, a missing value or an out-of-range integer before any backend call.
    parsed = handoff._parser().parse_args(_measurement(prefix, pairs, switch))
    for field, value in values.items():
        setattr(parsed, field, value)
    with pytest.raises(ValueError):
        handoff._execute(parsed)
    assert stub == []
    # The same Namespace without the override reaches the backend with the plain default ints.
    clean = handoff._parser().parse_args(_measurement(prefix, pairs, switch))
    assert handoff._execute(clean)["state"] == "budget_ready"
    (sent,) = stub
    assert sent.total == 4096 and sent.reserved == 512 and type(sent.total) is int


@pytest.mark.parametrize("switch", _SWITCHES)
@pytest.mark.parametrize(
    "total, reserved",
    [
        ("1", "0"),  # both inclusive lower bounds
        ("11", "10"),
        ("4096", "512"),
        ("9223372036854775807", "9223372036854775806"),  # 2**63 - 1 is the inclusive upper bound
    ],
)
def test_resume_budget_bounds_dispatch(args, stub, monkeypatch, switch, total, reserved):
    prefix, pairs = _resume(args)
    session = pairs[2][1]
    _no_execution(monkeypatch)
    view = run(*_measurement(prefix, pairs, switch, "--total", total, "--reserved", reserved))
    assert view["state"] == "budget_ready"
    (sent,) = stub
    # A bounded budget reaches the backend as the exact plain ints typed on the command line.
    assert sent.total == int(total) and sent.reserved == int(reserved)
    assert type(sent.total) is int and type(sent.reserved) is int
    assert sent.plan_budget is (switch == "--plan-budget")
    assert sent.check_delivery is (switch == "--check-delivery")
    assert run("status", "--session", session)["state"] == "not_started"


def test_resume_budget_bounds_ambiguous(args, monkeypatch, capsys):
    prefix, pairs = _resume(args)
    session = pairs[2][1]
    other = list(args)
    other[4] = str(Path(args[4]).with_name("second"))
    second = run(*other, "--module", "other")["session"]
    # With the real backend this task is ambiguous: selection comes before any budget consideration.
    ambiguous = run(*prefix, "--task", "repair")
    assert ambiguous["state"] == "selection_required" and ambiguous["next_action"] == "inspect_by_state"
    assert [row["session_id"] for row in ambiguous["choices"]] == sorted((Path(session).stem, Path(second).stem))
    _no_execution(monkeypatch)
    seen = []

    def resume(args):
        seen.append(args)
        return dict(state="selection_required", tasks=["repair"], next_action="inspect_by_state")

    monkeypatch.setattr(handoff_resume, "resume", resume)
    for switch in _SWITCHES:
        # An invalid budget is refused before the backend even though selection would be ambiguous.
        for total, reserved in (("10", "10"), ("11", "-1"), ("9223372036854775808", "0")):
            with pytest.raises(ValueError):
                run(*_measurement(prefix, pairs, switch, "--total", total, "--reserved", reserved))
        with pytest.raises(SystemExit) as failure:
            handoff.main(_measurement(prefix, pairs, switch, "--total", "10", "--reserved", "10"))
        assert failure.value.code == 1
        assert json.loads(capsys.readouterr().out) == {"state": "unavailable"}
    assert seen == []
    # A bounded budget reaches the backend, which then reports the ambiguity itself.
    for switch in _SWITCHES:
        view = run(*_measurement(prefix, pairs, switch, "--total", "11", "--reserved", "10"))
        assert view["state"] == "selection_required"
    assert [(sent.plan_budget, sent.check_delivery, sent.total, sent.reserved) for sent in seen] == [
        (True, False, 11, 10),
        (False, True, 11, 10),
    ]
    assert run("status", "--session", session)["state"] == "not_started"
    assert run("status", "--session", second)["state"] == "not_started"


@pytest.mark.parametrize("action", ["resume", "continue"])
def test_resume_budget_bounds_ordinary_preserved(args, stub, monkeypatch, action):
    prefix, pairs = _resume(args)
    _no_execution(monkeypatch)
    # continue also requires its guided input and launch approval flags; the stub reads no stdin.
    tail = ["--cold-sha256", "a" * 64, "--guided-stdin", "--approve-launch"] if action == "continue" else []
    base = [action, *prefix[1:], *(item for pair in pairs for item in pair), *tail]
    # Defaults reach the backend untouched.
    assert run(*base)["state"] == "budget_ready"
    # The bound is for the two measurement switches only: an ordinary resume or continue still
    # carries any typed budget to the backend, which keeps its own later check.
    assert run(*base, "--total", "0")["state"] == "budget_ready"
    for field, value in (("total", True), ("reserved", -1), ("total", "9223372036854775808")):
        parsed = handoff._parser().parse_args(base)
        setattr(parsed, field, value)
        assert handoff._execute(parsed)["state"] == "budget_ready"
    assert [(sent.total, sent.reserved) for sent in stub] == [
        (4096, 512),
        (0, 512),
        (True, 512),
        (4096, -1),
        ("9223372036854775808", 512),
    ]
    assert all(not getattr(sent, "plan_budget", False) for sent in stub)
    assert all(not getattr(sent, "check_delivery", False) for sent in stub)


def test_resume_budget_bounds_help(capsys):
    with pytest.raises(SystemExit) as shown:
        handoff.main(["resume", "--help"])
    assert shown.value.code == 0
    # argparse re-wraps help text to the terminal width, so compare with whitespace collapsed. The
    # usage line and the option list each name --plan-budget once; the option body follows the second.
    text = " ".join(capsys.readouterr().out.split())
    body = text[text.index("--plan-budget", text.index("--plan-budget") + 1) :]
    plan, delivery = body.split("--check-delivery", 1)
    assert plan.startswith("--plan-budget")
    # Existing promises stay word for word.
    for kept in (
        "one current checkpoint locally",
        "No MCP, model or launch",
        "not an approval and not the actual host cost",
    ):
        assert kept in plan
    for kept in (
        "one actual local stdio MCP read",
        "not an estimate like --plan-budget",
        "No model launch or save",
        "Not an approval and not the actual host cost",
    ):
        assert kept in delivery
    # The range, the reservation and the blocked estimate are now stated, without adding an MCP read
    # claim to the estimate or a launch promise to the delivery check.
    bound = "0 <= --reserved < --total < 2**63"
    assert bound in plan and bound in delivery
    assert "plain integer --total and --reserved" in plan
    assert "held back before the estimate" in plan
    assert "budget_blocked" in plan and "review_budget" in plan and "review_scope" in plan
    assert "MCP read" not in plan and "No MCP, model or launch" not in delivery
    # The direct check help is unchanged: it keeps its own wording and owns no delivery switch.
    with pytest.raises(SystemExit) as shown:
        handoff.main(["check", "--help"])
    assert shown.value.code == 0
    direct = " ".join(capsys.readouterr().out.split())
    assert "Measure minimum and preferred totals locally without starting MCP or a model." in direct
    assert bound not in direct and "budget_blocked" not in direct and "--check-delivery" not in direct


# JOIN-18: the real parser meets the real resume backend. Only the local meter is replaced; MCP
# and launch entry points are forbidden, and every view must equal the direct check --plan-budget.


def test_join18_budget(args, monkeypatch, capsys):
    session = run(*args)["session"]
    parent = Path(args[4]).parent
    meter = parent / "meter"
    meter.write_bytes(b"join18")
    measured = []

    def count(packet):
        measured.append(len(packet))
        return len(packet)

    # local_meter(vocabulary) returns the counter that the plan applies to each variant.
    monkeypatch.setattr(handoff, "local_meter", lambda vocabulary: count)
    monkeypatch.setattr(handoff, "measured_preflight", lambda *a, **k: pytest.fail("unexpected MCP"))
    monkeypatch.setattr(handoff, "_foreground", lambda *_: pytest.fail("unexpected launch"))
    before = run("status", "--session", session)
    assert before["state"] == "not_started"
    prefix = [
        "resume",
        "--states",
        str(parent),
        "--repo",
        args[2],
        "--project",
        "demo",
        "--task",
        "repair",
        "--o200k-file",
        str(meter),
        "--reserved",
        "512",
        "--plan-budget",
    ]
    direct = ["check", "--session", session, "--o200k-file", str(meter), "--reserved", "512", "--plan-budget"]
    for host in ("codex", "claude-code"):
        resume = [*prefix, "--host", host]
        check = [*direct, "--host", host]
        # Decisive first: a large total must return the measured plan, never the generic "inspected".
        ready = run(*resume, "--total", "32000")
        assert ready["state"] == "budget_ready"
        assert ready == run(*check, "--total", "32000")
        assert ready["client"] == ("claude" if host == "claude-code" else "codex")
        assert ready["meter"] == "o200k_base" and ready["total"] == 32000 and ready["reserved"] == 512
        assert ready["next_action"] == "inspect" and ready["preferred_total"] >= ready["minimum_total"] > 512
        # Measurements only: no packet, session path, launch key or review hash anywhere.
        text = json.dumps(ready)
        assert set(ready) == {
            "state",
            "client",
            "meter",
            "total",
            "reserved",
            "selected",
            "minimum_total",
            "preferred_total",
            "next_action",
        }
        for leak in ("packet", "session", "cold_sha256", "review_sha256", "instruction_sha256", str(parent)):
            assert leak not in text
        # A tiny budget is blocked exactly as the direct check reports it, and main exits 1.
        blocked = run(*resume, "--total", "513")
        assert blocked["state"] == "budget_blocked" and blocked["selected"] is None
        assert blocked == run(*check, "--total", "513")
        with pytest.raises(SystemExit) as failure:
            handoff.main([*resume, "--total", "513"])
        assert failure.value.code == 1 and json.loads(capsys.readouterr().out) == blocked
        # The exact minimum is ready with nothing to spare.
        exact = run(*resume, "--total", str(blocked["minimum_total"]))
        assert exact["state"] == "budget_ready" and exact["selected"] + 512 == blocked["minimum_total"]
        assert exact == run(*check, "--total", str(blocked["minimum_total"]))
        assert len(measured) > 0 and run("status", "--session", session) == before

    # Selectors: ambiguity never measures; exact session and module selectors measure that one only.
    other = list(args)
    other[4] = str(Path(args[4]).with_name("second"))
    second = run(*other, "--module", "other")["session"]
    resume = [*prefix, "--host", "codex"]
    seen = len(measured)
    ambiguous = run(*resume, "--total", "32000")
    assert ambiguous["state"] == "selection_required" and ambiguous["next_action"] == "inspect_by_state"
    assert ambiguous["choices"] == [
        dict(session_id=key, state="not_started") for key in sorted((Path(session).stem, Path(second).stem))
    ]
    assert "session" not in ambiguous and len(measured) == seen
    chosen = run(*resume, "--session-id", Path(session).stem, "--total", "32000")
    assert chosen["state"] == "budget_ready" and chosen == run(*direct, "--host", "codex", "--total", "32000")
    narrowed = run(*resume, "--module", "other", "--total", "32000")
    assert narrowed["state"] == "budget_ready"
    assert narrowed == run(
        "check",
        "--session",
        second,
        "--host",
        "codex",
        "--o200k-file",
        str(meter),
        "--reserved",
        "512",
        "--plan-budget",
        "--total",
        "32000",
    )
    assert len(measured) > seen
    with pytest.raises(ValueError):
        run(*resume, "--session-id", "0" * 32, "--total", "32000")
    assert run("status", "--session", session) == before
    assert run("status", "--session", second)["state"] == "not_started"

    # Revocation is refused: no path derived from the selector, no fallback to the other candidate.
    run("close", "--session", session)
    with pytest.raises(ValueError):
        run(*resume, "--session-id", Path(session).stem, "--total", "32000")
    run("close", "--session", second)
    with pytest.raises(ValueError):
        run(*resume, "--total", "32000")
    with pytest.raises(SystemExit) as failure:
        handoff.main([*resume, "--total", "32000"])
    assert failure.value.code == 1 and json.loads(capsys.readouterr().out) == {"state": "unavailable"}


# JOIN-19: the real parser meets the real resume backend for resume --check-delivery. Only the
# measured_preflight transport boundary is replaced by an async double; the direct check it reuses,
# the budget estimate, local_meter and the forbidden launch stay as in JOIN-18.


def test_join19_delivery(args, monkeypatch, capsys):
    session = run(*args)["session"]
    parent = Path(args[4]).parent
    meter = parent / "meter"
    meter.write_bytes(b"join19")
    tools = ["recovery_context", "save_checkpoint"]
    calls = []

    def record(client, config, check, purpose, total, reserved, vocab, *, subscriber=None):
        calls.append(
            dict(
                client=client,
                subscriber=subscriber,
                config=config,
                check=check,
                purpose=purpose,
                total=total,
                reserved=reserved,
                vocab=vocab,
            )
        )

    def contract(client, purpose, total, reserved):
        tokens = 700
        return dict(
            client=client,
            state="measured",
            purpose=purpose,
            tools=list(tools),
            meter="o200k_base",
            tokens=tokens,
            remaining=total - reserved - tokens,
        )

    async def measured(client, config, check, purpose, total, reserved, vocab, *, subscriber=None):
        """One local stdio MCP read for the selected subscriber; never a model or a launch."""
        record(client, config, check, purpose, total, reserved, vocab, subscriber=subscriber)
        return contract(client, purpose, total, reserved)

    async def lost(*a, **k):
        record(*a, **k)
        raise ValueError("private transport detail")

    async def drifting(client, config, check, purpose, total, reserved, vocab, *, subscriber=None):
        # The checkout changes while the read runs: the contract stays valid, the rechecks must fail.
        (Path(args[2]) / "main.py").write_text("def sample(): return 2")
        record(client, config, check, purpose, total, reserved, vocab, subscriber=subscriber)
        return contract(client, purpose, total, reserved)

    monkeypatch.setattr(handoff, "measured_preflight", measured)
    # local_meter only counts for the budget plan control; a launch is never allowed.
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "_foreground", lambda *_: pytest.fail("unexpected launch"))
    before = run("status", "--session", session)
    assert before["state"] == "not_started"
    prefix = [
        "resume",
        "--states",
        str(parent),
        "--repo",
        args[2],
        "--project",
        "demo",
        "--task",
        "repair",
        "--o200k-file",
        str(meter),
        "--reserved",
        "512",
    ]
    direct = ["check", "--session", session, "--o200k-file", str(meter), "--reserved", "512"]
    for host in ("codex", "claude-code"):
        client = "claude" if host == "claude-code" else "codex"
        resume = [*prefix, "--host", host]
        seen = len(calls)
        view = run(*resume, "--check-delivery", "--total", "32000")
        # Decisive first: the flag returns the measured delivery, never the generic "inspected".
        assert view["state"] == "measured"
        assert view == dict(
            client=client,
            state="measured",
            purpose="handoff",
            tools=tools,
            meter="o200k_base",
            tokens=700,
            remaining=32000 - 512 - 700,
        )
        # Exactly one read per request: selected client and subscriber, exact session, vocabulary, budget.
        assert len(calls) == seen + 1
        assert calls[seen] == dict(
            client=client,
            subscriber=client,
            config=Path(session),
            check=True,
            purpose="handoff",
            total=32000,
            reserved=512,
            vocab=meter,
        )
        # Measurement fields only: no packet, session path, launch key or review hash anywhere.
        text = json.dumps(view)
        assert set(view) == {"client", "state", "purpose", "tools", "meter", "tokens", "remaining"}
        for leak in ("packet", "session", "cold_sha256", "review_sha256", "instruction_sha256", str(parent)):
            assert leak not in text
        # The same single read as the existing direct check, which is not the --plan-budget estimate.
        assert run(*direct, "--host", host, "--total", "32000") == view
        assert len(calls) == seen + 2 and calls[seen + 1] == calls[seen]
        plan = run(*resume, "--plan-budget", "--total", "32000")
        assert plan["state"] == "budget_ready"
        assert len(calls) == seen + 2
        assert run("status", "--session", session) == before

    # Selectors: ambiguity never reads; the exact session and module selectors read that one only.
    resume = [*prefix, "--host", "codex"]
    seen = len(calls)
    other = list(args)
    other[4] = str(Path(args[4]).with_name("second"))
    second = run(*other, "--module", "other")["session"]
    second_before = run("status", "--session", second)
    assert second_before["state"] == "not_started"
    ambiguous = run(*resume, "--check-delivery")
    assert ambiguous["state"] == "selection_required" and ambiguous["next_action"] == "inspect_by_state"
    assert ambiguous["choices"] == [
        dict(session_id=key, state="not_started") for key in sorted((Path(session).stem, Path(second).stem))
    ]
    assert "session" not in ambiguous and len(calls) == seen
    picked = [*resume, "--session-id", Path(session).stem]
    assert run(*picked, "--check-delivery", "--total", "32000")["state"] == "measured"
    assert [call["config"] for call in calls[seen:]] == [Path(session)]
    narrowed = run(*resume, "--module", "other", "--check-delivery", "--total", "32000")
    assert narrowed["state"] == "measured" and narrowed["client"] == "codex"
    assert [call["config"] for call in calls[seen:]] == [Path(session), Path(second)]
    with pytest.raises(ValueError):
        run(*resume, "--session-id", "0" * 32, "--check-delivery")
    assert len(calls) == seen + 2

    # A failing transport is refused once: no retry, no private detail, exit 1.
    monkeypatch.setattr(handoff, "measured_preflight", lost)
    seen = len(calls)
    with pytest.raises(SystemExit) as failure:
        handoff.main([*picked, "--check-delivery", "--total", "32000"])
    assert failure.value.code == 1 and json.loads(capsys.readouterr().out) == {"state": "unavailable"}
    assert len(calls) == seen + 1

    # Drift during the read: the valid-looking measurement is discarded and never repeated.
    monkeypatch.setattr(handoff, "measured_preflight", drifting)
    with pytest.raises(ValueError):
        run(*picked, "--check-delivery", "--total", "32000")
    assert len(calls) == seen + 2
    # After that workspace edit the checkpoint is stale: refused before any read, by run and main.
    monkeypatch.setattr(handoff, "measured_preflight", measured)
    with pytest.raises(ValueError):
        run(*picked, "--check-delivery", "--total", "32000")
    with pytest.raises(SystemExit) as failure:
        handoff.main([*picked, "--check-delivery", "--total", "32000"])
    assert failure.value.code == 1 and json.loads(capsys.readouterr().out) == {"state": "unavailable"}
    assert len(calls) == seen + 2
    # Nothing above started, recorded or changed either checkpoint.
    assert run("status", "--session", session) == before
    assert run("status", "--session", second) == second_before
    # Revocation is refused as well: no path derived from the selector, no fallback to the other session.
    run("close", "--session", session)
    with pytest.raises(ValueError):
        run(*picked, "--check-delivery")
    assert len(calls) == seen + 2
    assert run("status", "--session", second) == second_before


# JOIN-20: the real parser meets the real resume backend for resume --plan-budget while every check
# budget plan keeps its measured values and carries one identical synthetic extra field. The backend
# must refuse such a plan before exposing it, by run and by main. With the extra field gone the same
# commands return the measured plan, equal to the direct check --plan-budget. Only the local meter is
# replaced; MCP and launch entry points are forbidden as in JOIN-18.


def test_join20_planbound(args, monkeypatch, capsys):
    session = run(*args)["session"]
    parent = Path(args[4]).parent
    meter = parent / "meter"
    meter.write_bytes(b"join20")

    # local_meter(vocabulary) returns the counter that the plan applies to each variant.
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "measured_preflight", lambda *a, **k: pytest.fail("unexpected MCP"))
    monkeypatch.setattr(handoff, "_foreground", lambda *_: pytest.fail("unexpected launch"))
    before = run("status", "--session", session)
    assert before["state"] == "not_started"
    direct = ["check", "--session", session, "--o200k-file", str(meter), "--reserved", "512", "--plan-budget"]
    resume = [
        "resume",
        "--states",
        str(parent),
        "--repo",
        args[2],
        "--project",
        "demo",
        "--task",
        "repair",
        "--o200k-file",
        str(meter),
        "--plan-budget",
    ]
    original = handoff_resume._execute
    wrapped = []

    def extra(call):
        # Every check budget plan gains the same extra field on every read; nothing else changes.
        view = original(call)
        if call.action == "check" and getattr(call, "plan_budget", False):
            wrapped.append(view["state"])
            return dict(view, join20_extra="stable")
        return view

    monkeypatch.setattr(handoff_resume, "_execute", extra)
    for host in ("codex", "claude-code"):
        for total, state in (("32000", "budget_ready"), ("513", "budget_blocked")):
            cmd = [*resume, "--host", host, "--total", total]
            rejected = False
            try:
                run(*cmd)
            except ValueError:
                rejected = True
            # Decisive first: an unexpected field is refused even when every read carries the same one.
            assert rejected
            assert wrapped and wrapped[-1] == state
            # main reports the generic closed failure and exit 1; no plan value or field name is printed.
            with pytest.raises(SystemExit) as failure:
                handoff.main(cmd)
            assert failure.value.code == 1
            out = capsys.readouterr().out
            assert json.loads(out) == {"state": "unavailable"}
            assert "join20_extra" not in out and state not in out

    # Wrapper removed: the same commands return the measured ready and blocked plans, each equal to
    # the direct check, and the checkpoint is neither started nor changed.
    monkeypatch.setattr(handoff_resume, "_execute", original)
    for host in ("codex", "claude-code"):
        ready = run(*resume, "--host", host, "--total", "32000")
        assert ready["state"] == "budget_ready" and ready["selected"] > 0
        assert ready == run(*direct, "--host", host, "--total", "32000")
        blocked = run(*resume, "--host", host, "--total", "513")
        assert blocked["state"] == "budget_blocked" and blocked["selected"] is None
        assert blocked == run(*direct, "--host", host, "--total", "513")
        assert run(*resume, "--host", host, "--total", str(blocked["minimum_total"])) == run(
            *direct, "--host", host, "--total", str(blocked["minimum_total"])
        )
    assert run("status", "--session", session) == before
