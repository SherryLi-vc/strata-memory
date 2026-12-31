import json
from pathlib import Path

import pytest

from strata_memory.application import host_observations as obs
from strata_memory.application.host_bridge import _Bridge
from strata_memory.application.host_pack import compose
from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_verify import PROGRAM
from tests.test_handoff_verify import finished as finished
from tests.test_handoff_verify import register as register


def test_pass_and_carry(register, intake, args):
    cmd = register(PROGRAM)
    query = ["outcome", *cmd[1:3]]
    with pytest.raises(ValueError):
        run(*query)
    assert run(*cmd, "--record-outcome")["state"] == "passed"
    record = run(*query)
    assert record["outcome_status"] == "passed" and record["verification_status"] == "observed"
    assert record["sources"] == ["api"] and record["recheck_required"]
    assert record["training_allowed"] is False and record["sequence"] == 2
    assert "main.py" not in str(record) and "return 42" not in str(record)
    run(*cmd, "--record-outcome")
    assert record == run(*query)
    nxt = run(
        "next",
        *cmd[1:3],
        "--approve-transfer",
        *intake[0],
        "--edit",
        "api",
        "--carry-check",
        "passed",
        "--carry-outcome",
    )
    with pytest.raises(ValueError):
        run(*query)
    carried = ["outcome", "--session", nxt["session"]]
    assert run(*carried) == record
    packet = json.loads(compose(nxt["session"], "handoff", 32000, 0, len)[0])
    result = packet["blocks"]["previous_verification"]
    assert result["observed_at"] == record["observed_at"] and result["verification_status"] == "observed"
    assert record["episode_id"] not in str(packet)
    file = Path(args[2]) / "main.py"
    before = file.read_bytes()
    file.write_bytes(before + b"\n# new")
    with pytest.raises(ValueError):
        run(*carried)
    file.write_bytes(before)
    intake[1].forget(intake[2].read_text(), {"memory_id": intake[4]})
    with pytest.raises(ValueError):
        run(*carried)


def test_no_retroactive_consent(register):
    cmd = register(PROGRAM)
    run(*cmd)
    run(*cmd, "--record-outcome")
    with pytest.raises(ValueError):
        run("outcome", *cmd[1:3])


def test_fail_not_gold(register):
    cmd = register("import os\ndef verify(payload): os._exit(0)")
    assert run(*cmd, "--record-outcome")["state"] == "failed"
    result = run("outcome", *cmd[1:3])
    assert result["outcome_status"] == "not_verified" and not result["training_allowed"]


def test_bad_stamp(register):
    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    bridge = _Bridge(cmd[2])
    with obs._store(obs.events(bridge.path.parent, bridge.c)) as db:
        db.execute("UPDATE regression_outcomes_v1 SET observed_at='2000-01-01T00:00:00+00:00'")
    with pytest.raises(ValueError):
        run("outcome", *cmd[1:3])


def test_atomic_failure(register, monkeypatch):
    from strata_memory.application import host_outcome

    cmd = register(PROGRAM)

    def reject(*a):
        raise ValueError

    monkeypatch.setattr(host_outcome, "record", reject)
    with pytest.raises(ValueError):
        run(*cmd, "--record-outcome")
    assert run("status", *cmd[1:3])["state"] == "checks_pending"
    with pytest.raises(ValueError):
        run("outcome", *cmd[1:3])


def test_grant_must_opt_in(register, intake):
    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    transfer = ["next", *cmd[1:3], "--approve-transfer", *intake[0]]
    with pytest.raises(ValueError):
        run(*transfer, "--carry-outcome")
    nxt = run(*transfer, "--carry-check", "passed")
    with pytest.raises(ValueError):
        run("outcome", "--session", nxt["session"])
    packet = json.loads(compose(nxt["session"], "handoff", 32000, 0, len)[0])
    assert "observed_at" not in packet["blocks"]["previous_verification"]


def test_no_stamp_no_transfer(register, intake):
    cmd = register(PROGRAM)
    run(*cmd)
    with pytest.raises(ValueError):
        run("next", *cmd[1:3], "--approve-transfer", *intake[0], "--carry-check", "passed", "--carry-outcome")
    assert run("status", *cmd[1:3])["state"] == "passed"


@pytest.mark.parametrize(
    ("body", "verdict"),
    [
        ("return True", "passed"),
        ("return False", "check_false"),
        ("return 0", "execution_error"),
        ("raise RuntimeError('private')", "execution_error"),
        ("print('noise');return False", "execution_error"),
        ("import os;os._exit(0)", "execution_error"),
    ],
)
def test_observed_verdict(register, intake, body, verdict):
    cmd = register("def verify(payload): " + body)
    state = "passed" if verdict == "passed" else "failed"
    assert run(*cmd, "--record-outcome")["state"] == state
    record = run("outcome", *cmd[1:3])
    assert record["verdict"] == verdict
    assert record["verification_status"] == ("inconclusive" if verdict == "execution_error" else "observed")
    assert record["outcome_status"] == ("not_verified" if verdict == "execution_error" else verdict)
    assert not record["training_allowed"]
    nxt = run("next", *cmd[1:3], "--approve-transfer", *intake[0], "--carry-check", state, "--carry-outcome")
    report = json.loads(compose(nxt["session"], "handoff", 32000, 0, len)[0])["blocks"]["previous_verification"]
    assert report["verdict"] == verdict and report["recheck_required"]
    assert "noise" not in str(report)
    assert run("outcome", "--session", nxt["session"]) == record


def test_timeout_verdict(register, monkeypatch):
    import subprocess

    cmd = register(PROGRAM)
    original = subprocess.run

    def timeout(command, *args, **kwargs):
        if "-ISB" in command:
            raise subprocess.TimeoutExpired(command, 30)
        return original(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert run(*cmd, "--record-outcome")["state"] == "failed"
    record = run("outcome", *cmd[1:3])
    assert record["verdict"] == "timed_out" and record["verification_status"] == "inconclusive"


def test_deleted_verdict(register):
    cmd = register(PROGRAM)
    run(*cmd, "--record-outcome")
    bridge = _Bridge(cmd[2])
    with obs._store(obs.events(bridge.path.parent, bridge.c)) as db:
        db.execute("DELETE FROM regression_verdicts_v2")
    with pytest.raises(ValueError):
        run("outcome", *cmd[1:3])


def test_legacy_grant(register, monkeypatch):
    from strata_memory.ops import handoff_verify

    environment = handoff_verify._environment
    with monkeypatch.context() as patch:
        patch.setattr(handoff_verify, "_environment", lambda d: environment(d, handoff_verify._HARNESS))
        cmd = register(PROGRAM.replace("==42", "==40"))
    assert run(*cmd, "--record-outcome")["state"] == "failed"
    old = run("outcome", *cmd[1:3])
    assert (
        old["type"] == "regression-outcome/1" and "verdict" not in old and old["verification_status"] == "inconclusive"
    )


# TASK-RESULTCLI-15 solo tests. The upstream resume backend (TASK-RESULT-15) is not merged here, so every
# dispatch below goes to a monkeypatched stand-in that only records the call. No client, model, check run
# or real session is touched, and no test depends on how the backend will implement the lookup.
_RESUME = ["resume", "--states", "/private-states", "--repo", "/repos/demo", "--project", "demo"]
_SESSION = "/private-states/0123456789abcdef0123456789abcdef.json"
_OTHER_REVIEWS = ("--review-saved", "--review-exit", "--review-changes")


def _historical_check():
    """Shape of the private cold lookup the resume backend returns for a carried historical outcome."""
    return dict(
        state="historical_check",
        observed_at="2026-12-15T00:00:00+00:00",
        verification_status="observed",
        outcome_status="not_verified",
        verdict="check_false",
        recheck_required=True,
        next_action="recheck_before_use",
    )


@pytest.fixture
def outcome_backend(monkeypatch):
    from strata_memory.ops import handoff_resume

    calls = []

    def resume(args):
        calls.append(args)
        return _historical_check()

    monkeypatch.setattr(handoff_resume, "resume", resume)
    return calls


def test_review_outcome_parser(outcome_backend):
    import argparse

    parser = handoff._parser()
    plain = parser.parse_args(_RESUME)
    assert plain.review_outcome is False and plain.review_saved is False and plain.review_exit is False
    assert plain.review_changes is False and plain.task is None and plain.brief is None
    assert plain.host is None and plain.guided_stdin is False
    flagged = parser.parse_args([*_RESUME, "--task", "repair", "--review-outcome"])
    assert flagged.review_outcome is True and flagged.task == "repair"
    assert flagged.review_saved is False and flagged.review_exit is False and flagged.review_changes is False
    assert flagged.brief is None and flagged.host is None and flagged.guided_stdin is False
    # Mutually exclusive with every other review flag, in either order.
    for other in _OTHER_REVIEWS:
        for pair in (["--review-outcome", other], [other, "--review-outcome"]):
            with pytest.raises(SystemExit):
                parser.parse_args([*_RESUME, "--task", "repair", *pair])
    # Offered for resume only; the session-path outcome command is unchanged and separate.
    for action in ("continue", "recover", "status", "changes", "inspect", "outcome"):
        with pytest.raises(SystemExit):
            parser.parse_args([action, "--review-outcome"])
    assert parser.parse_args(["outcome", "--session", _SESSION]).action == "outcome"
    sub = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)][0]
    resume_parser = sub.choices["resume"]
    (flag,) = [a for a in resume_parser._actions if "--review-outcome" in a.option_strings]
    assert isinstance(flag, argparse._StoreTrueAction) and flag.default is False and flag.required is False
    # Help: historical only, must recheck, private JSON only.
    for word in ("historical", "recheck", "JSON"):
        assert word in flag.help
    # All six review and measurement flags share one mutually exclusive group.
    (group,) = [g for g in resume_parser._mutually_exclusive_groups if flag in g._group_actions]
    names = {opt for a in group._group_actions for opt in a.option_strings}
    assert names == {
        "--review-saved",
        "--review-exit",
        "--review-changes",
        "--review-outcome",
        "--plan-budget",
        "--check-delivery",
    }
    # The local brief renderer never advertises this flag: it is private JSON only.
    (brief,) = [a for a in resume_parser._actions if "--brief" in a.option_strings]
    assert "--review-outcome" not in brief.help
    assert outcome_backend == []


def test_review_outcome_dispatch(outcome_backend, capsys):
    view = _historical_check()
    # Explicit task, no brief, host or guided input: exactly one dispatch, result returned untouched.
    assert run(*_RESUME, "--task", "repair", "--review-outcome") == view
    assert len(outcome_backend) == 1
    sent = outcome_backend[0]
    assert sent.review_outcome is True and sent.task == "repair" and sent.action == "resume"
    assert sent.review_saved is False and sent.review_exit is False and sent.review_changes is False
    assert sent.brief is None and sent.host is None and sent.guided_stdin is False
    # Selectors pass through for the backend to resolve, recheck or refuse.
    assert run(*_RESUME, "--task", "repair", "--session-id", Path(_SESSION).stem, "--review-outcome") == view
    assert run(*_RESUME, "--task", "repair", "--module", "demo", "--review-outcome") == view
    assert [a.session_id for a in outcome_backend[1:]] == [Path(_SESSION).stem, None]
    assert outcome_backend[2].module == "demo"
    # Refused before the backend. No fallback, no second handler, no brief renderer.
    for extra in (
        [],
        ["--brief", "en"],
        ["--host", "codex", "--o200k-file", _SESSION],
        ["--guided-stdin"],
    ):
        with pytest.raises(ValueError):
            run(*_RESUME, "--review-outcome", *extra)
    for extra in (
        ["--brief", "zh"],
        ["--brief", "en"],
        ["--host", "codex", "--o200k-file", _SESSION],
        ["--guided-stdin"],
        ["--host", "codex", "--o200k-file", _SESSION, "--guided-stdin"],
    ):
        with pytest.raises(ValueError):
            run(*_RESUME, "--task", "repair", "--review-outcome", *extra)
    assert len(outcome_backend) == 3
    # Private JSON only: main prints the lookup as JSON and exits 0; --brief is refused, never rendered.
    handoff.main([*_RESUME, "--task", "repair", "--review-outcome"])
    assert json.loads(capsys.readouterr().out) == view and len(outcome_backend) == 4
    with pytest.raises(SystemExit) as raised:
        handoff.main([*_RESUME, "--task", "repair", "--review-outcome", "--brief", "en"])
    assert raised.value.code == 1
    assert json.loads(capsys.readouterr().out) == {"state": "unavailable"} and len(outcome_backend) == 4
    # Other resume paths still reach the backend unchanged.
    assert run(*_RESUME) == view
    assert run(*_RESUME, "--task", "repair", "--review-exit") == view
    assert run(*_RESUME, "--task", "repair", "--review-changes") == view
    assert run(*_RESUME, "--task", "repair", "--review-saved", "--host", "codex", "--o200k-file", _SESSION) == view
    guided = ["--task", "repair", "--host", "codex", "--guided-stdin", "--plan-executable", "/bin/codex"]
    assert run(*_RESUME, *guided) == view
    assert [a.review_outcome for a in outcome_backend[4:]] == [False] * 5
    assert outcome_backend[-2].review_saved is True and outcome_backend[-2].host == "codex"
    assert outcome_backend[-3].review_changes is True and outcome_backend[-3].host is None
    assert outcome_backend[-4].review_exit is True and outcome_backend[-4].host is None
    assert outcome_backend[-1].guided_stdin is True and outcome_backend[-1].host == "codex"


# JOIN-15: the merged pipeline. The parsed-Namespace backend tests (test_handoff_resume.py) and the parser and
# dispatch tests above meet here through the real CLI alone: a carried failed check with an explicit recorded
# outcome is readable by task as a cold historical lookup, and only as that. No backend symbol is probed.
def test_join15_outcome(register, intake, args, monkeypatch):
    import subprocess

    cmd = register("def verify(payload): raise RuntimeError('private')")
    assert run(*cmd, "--record-outcome")["state"] == "failed"
    record = run("outcome", *cmd[1:3])
    assert record["verdict"] == "execution_error" and record["verification_status"] == "inconclusive"
    assert record["outcome_status"] == "not_verified" and record["training_allowed"] is False
    nxt = run(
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
    direct = run("outcome", "--session", nxt["session"])
    assert direct == record and direct["consent"] == "private_handoff_only"
    # The carried grant is bound to the same credentials as the transfer; discovery never guesses by project.
    selector = [
        "resume",
        "--states",
        str(Path(args[4]).parent),
        "--repo",
        args[2],
        "--project",
        "demo",
        "--task",
        "repair",
        "--review-outcome",
        *intake[0][:4],
    ]
    original = subprocess.run

    def cold(command, *a, **kw):
        assert "-ISB" not in command, "a historical lookup ran a check"
        return original(command, *a, **kw)

    monkeypatch.setattr(subprocess, "run", cold)
    view = run(*selector)
    # Decisive: without the resume backend this call is the plain not_started status.
    assert view["state"] == "historical_check"
    assert view == dict(
        state="historical_check",
        observed_at=direct["observed_at"],
        verification_status="inconclusive",
        outcome_status="not_verified",
        verdict="execution_error",
        recheck_required=True,
        next_action="recheck_before_use",
    )
    for private in ("session", "session_id", "episode_id", "evidence_ref", "consent", "training_allowed", "sources"):
        assert private not in view
    assert nxt["session"] not in str(view) and direct["episode_id"] not in str(view)
    # Repeating the selector is another cold read: same receipt, unchanged status, file and direct outcome.
    status = run("status", "--session", nxt["session"])
    assert status["state"] == "not_started"
    file = Path(args[2]) / "main.py"
    before = file.read_bytes()
    assert run(*selector) == view
    assert run("status", "--session", nxt["session"]) == status
    assert file.read_bytes() == before
    assert run("outcome", "--session", nxt["session"]) == record
    # Workspace drift is refused, the restored workspace reads the same receipt again, and a revoked
    # carried memory ends the lookup for both paths. Never a fallback, never a softer answer.
    file.write_bytes(before + b"\n# drift")
    with pytest.raises(ValueError):
        run(*selector)
    file.write_bytes(before)
    assert run(*selector) == view
    intake[1].forget(intake[2].read_text(), {"memory_id": intake[4]})
    with pytest.raises(ValueError):
        run(*selector)
    with pytest.raises(ValueError):
        run("outcome", "--session", nxt["session"])
    assert file.read_bytes() == before
