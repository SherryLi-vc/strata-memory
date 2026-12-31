from pathlib import Path

import pytest

from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_host_release import release as release
from tests.test_project_view import project as project


@pytest.mark.parametrize(
    "item",
    ["review=fact:goal:missing", "review=test:python_syntax", "review=decision:topic:guess", "review=fact:goal:goal"],
)
def test_invalid_requirement(args, release, item):
    *_, publish = release
    with pytest.raises(ValueError):
        run(*args, *publish(), "--require", "review=fact:goal:goal", "--require", item)
    assert not Path(args[4]).exists()


def test_evidence_order(args, release, monkeypatch):
    _, path, publish = release
    (Path(args[2]) / "main.py").write_text("syntax (")
    session = run(
        *args,
        *publish(),
        "--require",
        "verify=test:python_syntax",
        "--python-syntax",
        "api",
        "--require",
        "verify=fact:goal:goal",
        "--require",
        "repair=fact:constraint:constraint",
    )["session"]
    assert run("status", "--session", session)["checks_for_actions"] == ["verify", "repair"]
    opts = ["inspect", "--session", session, "--host", "codex", "--approve-python-syntax", "--o200k-file", str(path)]
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    assert run(*opts, "--total", "560") == {"state": "unavailable"}
    blocks = run(*opts, "--total", "32000")["packet"]["blocks"]
    assert blocks["actions"]["verify"]["state"] == "blocked"
    assert blocks["next_check"] == {
        "action": "repair",
        "state": "ready_for_host_check",
        "check": "check_live_permissions",
    }
    assert blocks["observations"]["tests"] == {"python_syntax": "failed"}
    assert "private" not in str(blocks["actions"])
    for extra in ([], ["--require", "repair=fact:goal:goal", "--clear-requirements"]):
        with pytest.raises(ValueError):
            run("next", "--session", session, "--approve-transfer", *extra)
    assert run("status", "--session", session)["state"] == "not_started"


def test_clear_is_deliberate(args, monkeypatch):
    import json
    import subprocess

    from strata_memory.application.host_pack_server import _Delivery

    session = run(*args, "--require", "check=test:python_syntax", "--python-syntax", "api")["session"]
    fake = Path(args[4]).parent / "claude"
    fake.write_text("inert")
    fake.chmod(0o700)

    def launch(exe, kind, options, *a):
        editor = _Delivery(*json.loads(options[2])["mcpServers"]["strata"]["args"][-5:])
        assert json.loads(editor.recovery_context())["blocks"]["actions"]["check"]["state"] == "ready_for_host_check"
        assert editor.save_checkpoint("edited", "verify", "pending")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "_foreground", launch)
    assert (
        run(
            "run",
            "--session",
            session,
            "--host",
            "claude-code",
            "--o200k-file",
            str(fake),
            "--executable",
            str(fake),
            "--approve-launch",
            "--approve-python-syntax",
            "--total",
            "32000",
        )["state"]
        == "recorded"
    )
    opts = ["next", "--session", session, "--approve-transfer"]
    with pytest.raises(ValueError):
        run(*opts)
    new = run(*opts, "--clear-requirements")["session"]
    assert run("status", "--session", new)["checks_for_actions"] == []


# UX-TASK-33: task_brief projects one host_pack.review_task answer. The upstream
# controller is absent here, so every test stubs it with raising=False and builds
# answers from the real compose envelope.


def _ux33_action_path(project):
    """Grant path whose filtered view has ready, verify and blocked actions."""
    from tests.test_project_view import _decision, _handoff

    catalog = project[3]["catalog"]
    catalog["decisions"] = [
        _decision(project[3], "permit"),
        _decision(project[3], "draft", "proposal", "pending"),
        _decision(project[3], "no", "destructive", "rejected"),
    ]
    catalog["action_requirements"] = {
        "inspect": ["fact:goal:g"],
        "migrate": ["fact:constraint:p", "decision:migration:private"],
        "ship": ["decision:format:permit", "test:check"],
        "wrong": ["decision:format:different"],
        "draft": ["decision:proposal:draft"],
        "erase": ["decision:destructive:no"],
        "unavailable": ["test:secret"],
    }
    rotate, pin = _handoff(project)
    path, _ = rotate(pin, environment="c" * 64, actions=("check",))
    return path


def _ux33_answer(path, purpose="review", total=32000, reserved=150, count=len, permissions=None, next_check=None):
    """A realistic ready answer whose payload is a real compose envelope."""
    import json

    from strata_memory.application.host_pack import compose

    payload, remaining = compose(path, purpose, total, reserved, count)
    packet = json.loads(payload)
    if next_check is not None:
        packet["blocks"]["next_check"] = next_check
        payload = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode()
        remaining = total - reserved - count(payload)
    advice = {}
    for alias, entry in packet["blocks"].get("actions", {}).items():
        if entry["state"] == "ready_for_host_check":
            advice[alias] = (permissions or {}).get(alias, "request_permission")
        else:
            advice[alias] = "verify_evidence" if entry["state"] == "verify" else "missing_evidence"
    return dict(
        state="ready", payload=payload, purpose=purpose, tokens=count(payload), remaining=remaining, advice=advice
    )


def _ux33_stub(monkeypatch, answer):
    from strata_memory.application import host_pack

    calls = []

    def review_task(config, **options):
        calls.append((config, options))
        return answer(config, **options) if callable(answer) else answer

    monkeypatch.setattr(host_pack, "review_task", review_task, raising=False)
    return calls


def _ux33_call(path, **changes):
    from strata_memory.ops.handoff_guide import task_brief

    options = dict(purpose="review", total=32000, reserved=150, count=len, permit=lambda alias: False)
    options.update(changes)
    return task_brief(path, **options)


_UX33_LYING_NEXT = dict(action="erase", state="ready_for_host_check", check="check_live_permissions")


@pytest.mark.parametrize("purpose", ["resume", "debug", "review", "handoff"])
def test_ux33_ready_steps_follow_advice_not_packet(project, monkeypatch, purpose):
    import json

    path = _ux33_action_path(project)

    def permit(alias):
        return False

    answer = _ux33_answer(path, purpose, permissions={"inspect": "request_permission"}, next_check=_UX33_LYING_NEXT)
    assert set(answer["advice"]) == set(json.loads(answer["payload"])["blocks"]["actions"])
    calls = _ux33_stub(monkeypatch, answer)
    result = _ux33_call(path, purpose=purpose, permit=permit)
    tokens = len(answer["payload"])
    # A denied action is only one step; verify and blocked actions still analyze.
    assert result == dict(
        state="ready",
        purpose=purpose,
        tokens=tokens,
        remaining=32000 - 150 - tokens,
        steps=[
            dict(action="draft", check="verify_evidence"),
            dict(action="erase", check="missing_evidence"),
            dict(action="inspect", check="request_permission"),
            dict(action="migrate", check="missing_evidence"),
            dict(action="ship", check="verify_evidence"),
            dict(action="unavailable", check="missing_evidence"),
            dict(action="wrong", check="missing_evidence"),
        ],
        next_action=None,
    )
    assert calls == [(path, dict(purpose=purpose, total=32000, reserved=150, count=len, permit=permit))]
    shown = json.dumps(result)
    for hidden in ("Require review", str(project[0]), "private", "binding", "payload", "blocks"):
        assert hidden not in shown

    def recheck(alias):
        return True

    again = _ux33_answer(
        path, purpose, permissions={"inspect": "recheck_before_execution"}, next_check=_UX33_LYING_NEXT
    )
    _ux33_stub(monkeypatch, again)
    result = _ux33_call(path, purpose=purpose, permit=recheck)
    assert result["next_action"] == "inspect"
    assert result["steps"][2] == dict(action="inspect", check="recheck_before_execution")
    assert result["steps"][1] == dict(action="erase", check="missing_evidence")


@pytest.mark.parametrize("purpose", ["overview", "new_task"])
def test_ux33_first_contact_without_rules(project, monkeypatch, purpose):
    import json

    path, _ = project[-1]()
    answer = _ux33_answer(path, purpose, total=8192, reserved=30)
    assert answer["advice"] == {} and "actions" not in json.loads(answer["payload"])["blocks"]
    _ux33_stub(monkeypatch, answer)
    result = _ux33_call(path, purpose=purpose, total=8192, reserved=30)
    assert result == dict(
        state="ready",
        purpose=purpose,
        tokens=len(answer["payload"]),
        remaining=8192 - 30 - len(answer["payload"]),
        steps=[],
        next_action=None,
    )


@pytest.mark.parametrize("purpose", ["overview", "new_task"])
def test_ux33_first_contact_with_rules(project, monkeypatch, purpose):
    project[3]["catalog"]["action_requirements"] = {"try": ["fact:constraint:p"], "inspect": ["fact:goal:g"]}
    path, _ = project[-1]()
    answer = _ux33_answer(path, purpose, total=8192, reserved=30, permissions={"inspect": "recheck_before_execution"})
    _ux33_stub(monkeypatch, answer)
    result = _ux33_call(path, purpose=purpose, total=8192, reserved=30, permit=lambda alias: True)
    assert result == dict(
        state="ready",
        purpose=purpose,
        tokens=len(answer["payload"]),
        remaining=8192 - 30 - len(answer["payload"]),
        steps=[
            dict(action="inspect", check="recheck_before_execution"),
            dict(action="try", check="request_permission"),
        ],
        next_action="inspect",
    )


def test_ux33_budget_blocked_and_unavailable_controller(project, monkeypatch):
    from strata_memory.application import host_pack

    path = _ux33_action_path(project)
    calls = _ux33_stub(monkeypatch, dict(state="budget_blocked"))
    assert _ux33_call(path, total=10, reserved=0) == dict(state="budget_blocked", next_action="review_budget")
    assert len(calls) == 1
    closed = dict(state="unavailable", next_action="recheck_access")
    for broken in (dict(state="budget_blocked", tokens=5), dict(state="unknown"), dict(state="ready"), None, []):
        _ux33_stub(monkeypatch, broken)
        assert _ux33_call(path) == closed

    def failing(config, **options):
        raise ValueError("TASK_UNAVAILABLE private detail")

    _ux33_stub(monkeypatch, failing)
    result = _ux33_call(path)
    assert result == closed and "private" not in str(result)
    monkeypatch.delattr(host_pack, "review_task", raising=False)
    assert _ux33_call(path) == closed


@pytest.mark.parametrize(
    "changes",
    [
        dict(purpose="interruption"),
        dict(purpose="Review"),
        dict(purpose=b"review"),
        dict(purpose=None),
        dict(total=True, reserved=0),
        dict(total=0, reserved=0),
        dict(reserved=32000),
        dict(total=2**63, reserved=0),
        dict(count=None),
        dict(permit="yes"),
    ],
)
def test_ux33_invalid_call_never_reaches_controller(project, monkeypatch, changes):
    path = _ux33_action_path(project)
    calls = _ux33_stub(monkeypatch, dict(state="budget_blocked"))
    assert _ux33_call(path, **changes) == dict(state="unavailable", next_action="recheck_access")
    assert calls == []


def _ux33_repacket(answer, mutate):
    import json

    packet = json.loads(answer["payload"])
    mutate(packet)
    answer["payload"] = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode()
    answer["tokens"] = len(answer["payload"])
    answer["remaining"] = 32000 - 150 - answer["tokens"]


def _ux33_duplicate_key(answer):
    old = answer["payload"]
    answer["payload"] = old.replace(b'{"purpose":"review",', b'{"purpose":"debug","purpose":"review",', 1)
    assert answer["payload"] != old
    answer["tokens"] = len(answer["payload"])
    answer["remaining"] = 32000 - 150 - answer["tokens"]


def _ux33_rename(answer, old, new):
    advice = answer["advice"]
    advice[new] = advice.pop(old)


def _ux33_state(answer, alias, value):
    _ux33_repacket(answer, lambda p: p["blocks"]["actions"][alias].update(state=value))


_UX33_BREAKS = {
    "purpose": lambda a: a.update(purpose="debug"),
    "extra_key": lambda a: a.update(extra=1),
    "missing_key": lambda a: a.pop("advice"),
    "tokens_bool": lambda a: a.update(tokens=True),
    "tokens_zero": lambda a: a.update(tokens=0, remaining=31850),
    "tokens_negative": lambda a: a.update(tokens=-1, remaining=31851),
    "tokens_over_budget": lambda a: a.update(tokens=31851, remaining=-1),
    "remaining_mismatch": lambda a: a.update(remaining=a["remaining"] - 1),
    "payload_str": lambda a: a.update(payload=a["payload"].decode()),
    "payload_empty": lambda a: a.update(payload=b"", tokens=0, remaining=31850),
    "payload_not_json": lambda a: a.update(payload=b"not json", tokens=8, remaining=31842),
    "advice_not_dict": lambda a: a.update(advice=()),
    "advice_empty_with_actions": lambda a: a.update(advice={}),
    "advice_value_not_str": lambda a: a["advice"].update(inspect=1),
    "advice_value_unknown": lambda a: a["advice"].update(inspect="run"),
    "advice_alias_unsafe": lambda a: _ux33_rename(a, "inspect", "bad/key"),
    "advice_alias_not_str": lambda a: _ux33_rename(a, "inspect", 1),
    "advice_alias_missing": lambda a: a["advice"].pop("inspect"),
    "advice_alias_extra": lambda a: a["advice"].update(extra="request_permission"),
    "ready_as_verify": lambda a: a["advice"].update(inspect="verify_evidence"),
    "ready_as_missing": lambda a: a["advice"].update(inspect="missing_evidence"),
    "blocked_as_permission": lambda a: a["advice"].update(erase="request_permission"),
    "blocked_as_recheck": lambda a: a["advice"].update(erase="recheck_before_execution"),
    "verify_as_permission": lambda a: a["advice"].update(ship="request_permission"),
    "verify_as_missing": lambda a: a["advice"].update(ship="missing_evidence"),
    "packet_purpose": lambda a: _ux33_repacket(a, lambda p: p.update(purpose="debug")),
    "packet_read_only": lambda a: _ux33_repacket(a, lambda p: p.update(read_only=False)),
    "packet_recheck_int": lambda a: _ux33_repacket(a, lambda p: p.update(recheck_before_action=1)),
    "packet_extra_key": lambda a: _ux33_repacket(a, lambda p: p.update(extra=1)),
    "packet_missing_key": lambda a: _ux33_repacket(a, lambda p: p.pop("omitted")),
    "packet_omits_actions": lambda a: _ux33_repacket(a, lambda p: p.update(omitted=["actions"])),
    "packet_actions_missing": lambda a: _ux33_repacket(a, lambda p: p["blocks"].pop("actions")),
    "packet_actions_not_dict": lambda a: _ux33_repacket(a, lambda p: p["blocks"].update(actions=[])),
    "packet_state_unsupported": lambda a: _ux33_state(a, "inspect", "pending"),
    "packet_state_not_str": lambda a: _ux33_state(a, "inspect", 1),
    "packet_entry_not_dict": lambda a: _ux33_repacket(
        a, lambda p: p["blocks"]["actions"].update(inspect="ready_for_host_check")
    ),
    "packet_duplicate_key": _ux33_duplicate_key,
}


@pytest.mark.parametrize("name", sorted(_UX33_BREAKS))
def test_ux33_malformed_ready_answer_is_unavailable(project, monkeypatch, name):
    path = _ux33_action_path(project)
    answer = _ux33_answer(path, permissions={"inspect": "request_permission"})
    _UX33_BREAKS[name](answer)
    calls = _ux33_stub(monkeypatch, answer)
    assert _ux33_call(path) == dict(state="unavailable", next_action="recheck_access")
    assert len(calls) == 1


# JOIN-33: the real handoff_guide.task_brief runs on top of the real
# host_pack.review_task against a real scoped grant. No stubs: the live permit
# callback is the only host input, and every symbol is imported locally.


def test_join33_tasks(project):
    import json

    from strata_memory.application.host_grant import revoke_session
    from strata_memory.ops.handoff_guide import task_brief

    repo, host, _, params, grant = project
    # Ordered rules: migrate and inspect have current evidence, research does not.
    params["catalog"].update(
        action_order=["migrate", "inspect", "research"],
        action_requirements={
            "migrate": ["fact:constraint:p"],
            "inspect": ["fact:goal:g"],
            "research": ["fact:goal:missing"],
        },
    )
    path, pin = grant()
    asked = []

    def permit(alias):
        asked.append(alias)
        # The host denies migration; inspect is only flagged for a live recheck.
        return alias == "inspect"

    result = task_brief(path, purpose="overview", total=100000, reserved=0, count=len, permit=permit)
    assert result["state"] == "ready"
    assert type(result["tokens"]) is int and result["tokens"] > 0
    assert result == dict(
        state="ready",
        purpose="overview",
        tokens=result["tokens"],
        remaining=100000 - result["tokens"],
        steps=[
            dict(action="migrate", check="request_permission"),
            dict(action="inspect", check="recheck_before_execution"),
            dict(action="research", check="missing_evidence"),
        ],
        # A denied migration does not freeze analysis: inspect is still next.
        next_action="inspect",
    )
    # Each ready action is asked once per policy phase; research never reaches permit.
    assert asked == ["migrate", "inspect", "migrate", "inspect"]

    # The brief is a pure projection of the real controller answer for this grant.
    from strata_memory.application import host_pack

    control = host_pack.review_task(path, purpose="overview", total=100000, reserved=0, count=len, permit=permit)
    assert control["state"] == "ready"
    packet = json.loads(control["payload"])
    assert packet["purpose"] == "overview" and packet["read_only"] is True
    assert {alias: entry["state"] for alias, entry in packet["blocks"]["actions"].items()} == {
        "migrate": "ready_for_host_check",
        "inspect": "ready_for_host_check",
        "research": "blocked",
    }
    assert control["tokens"] == result["tokens"]
    assert [dict(action=a, check=v) for a, v in control["advice"].items()] == result["steps"]

    # No packet bytes, bindings, requirement prose or repository paths are echoed.
    shown = json.dumps(result)
    for hidden in (
        "Require review",
        "Restore work safely",
        "private instruction",
        "policy text",
        str(repo),
        str(host),
        "payload",
        "binding",
        "blocks",
    ):
        assert hidden not in shown

    # Exact budget keeps the full action evidence and the same steps.
    asked.clear()
    exact = task_brief(path, purpose="overview", total=result["tokens"], reserved=0, count=len, permit=permit)
    assert exact == dict(result, remaining=0)
    assert asked == ["migrate", "inspect", "migrate", "inspect"]

    # Insufficient budget cannot drop or shrink action evidence to fit.
    asked.clear()
    tight = task_brief(path, purpose="overview", total=1, reserved=0, count=len, permit=permit)
    assert tight == dict(state="budget_blocked", next_action="review_budget")
    assert asked == ["migrate", "inspect", "migrate", "inspect"]

    # A revoked grant fails closed without exposing the error text.
    revoke_session(host, pin)
    asked.clear()
    closed = task_brief(path, purpose="overview", total=100000, reserved=0, count=len, permit=permit)
    assert closed == dict(state="unavailable", next_action="recheck_access")
    assert "TASK_UNAVAILABLE" not in str(closed)
    assert "research" not in asked
