"""Host snippets (uvx from git until PyPI) do not override a saved embedder."""

from __future__ import annotations

import json

import pytest

from strata_memory.ops.setup_host import render_setup


@pytest.mark.parametrize("host", ["cursor", "claude-code", "claude-desktop"])
def test_setup_snippet_is_json_and_does_not_pin_provider(host):
    text = render_setup(host)
    parsed = json.loads(text)
    args = parsed["mcpServers"]["strata-memory"]["args"]
    env = parsed["mcpServers"]["strata-memory"]["env"]
    assert args == ["--from", "git+https://github.com/SherryLi-vc/strata-memory", "strata-memory-mcp"]
    assert "STRATA_EMBEDDING_PROVIDER" not in env
    assert "sk-" not in text
    assert text.strip().startswith("{")


@pytest.mark.parametrize(
    "params,expected",
    [
        (["--host", "claude-code", "--session", "relative"], 2),
        (["--host", "codex", "--session", "/no/user/private.json", "--check"], 1),
        (["--host", "codex", "--session", "/no/user/private.json", "--host", "cursor"], 2),
        (["--host", "claude-code", "--check"], 2),
        (["--host", "cursor", "--session", "/no/user/private.json"], 2),
        (["--session=/no/user/private.json"], 2),
    ],
)
def test_reject_fallback_or_leaks(monkeypatch, capsys, params, expected):
    import sys

    from strata_memory.cli import cmd_setup

    monkeypatch.setattr(sys, "argv", ["strata-memory-mcp", "setup", *params])
    with pytest.raises(SystemExit) as err:
        cmd_setup()
    captured = capsys.readouterr()
    assert err.value.code == expected
    assert captured.out == "" and "private" not in captured.err


def test_temporary_setup(monkeypatch, capsys):
    import sys

    from strata_memory.application import host_session
    from strata_memory.cli import cmd_setup

    async def valid(client, path, check):
        assert client == "claude" and str(path) == "/a/b" and check is True
        return {"state": "read_only"}

    monkeypatch.setattr(host_session, "preflight", valid)
    monkeypatch.setattr(
        sys, "argv", ["strata-memory-mcp", "setup", "--check", "--session", "/a/b", "--host", "claude-code"]
    )
    cmd_setup()
    assert json.loads(capsys.readouterr().out) == {"state": "read_only"}


@pytest.mark.parametrize(
    "extra",
    [
        ["--purpose", "resume"],
        ["--o200k-file", "/tmp/file"],
        ["--reserved", "10"],
        ["--total", "20"],
        ["--purpose", "resume", "--total", "10", "--reserved", "10", "--o200k-file", "/x"],
        ["--purpose", "review", "--total", "100", "--reserved", "10", "--o200k-file", "relative"],
        ["--purpose", "debug", "--total", "100", "--reserved", "10", "--o200k-file", "/x", "--verify-save"],
    ],
)
def test_setup_no_implicit_budget(monkeypatch, capsys, extra):
    import sys

    from strata_memory.cli import cmd_setup

    monkeypatch.setattr(
        sys, "argv", ["strata-memory-mcp", "setup", "--host", "codex", "--session", "/private/config", *extra]
    )
    with pytest.raises(SystemExit) as exc:
        cmd_setup()
    output = capsys.readouterr()
    assert exc.value.code == 2 and not output.out and "private" not in output.err


def test_wrong_vocabulary_and_fifo(tmp_path):
    import os

    from strata_memory.application.host_meter import local_meter

    bad = tmp_path / "bad"
    bad.write_bytes(b"secret")
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    link = tmp_path / "link"
    link.symlink_to(bad)
    for path in (bad, pipe, link):
        with pytest.raises((ValueError, OSError)) as exc:
            local_meter(path)
        assert "secret" not in str(exc.value)


def test_no_fallback_when_budgeted(monkeypatch, capsys, tmp_path):
    import sys

    from strata_memory.cli import cmd_setup

    vocab = tmp_path / "private"
    vocab.write_bytes(b"bad")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "strata-memory-mcp",
            "setup",
            "--host",
            "claude-code",
            "--session",
            "/private/config",
            "--purpose",
            "handoff",
            "--reserved",
            "0",
            "--total",
            "512",
            "--o200k-file",
            str(vocab),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        cmd_setup()
    output = capsys.readouterr()
    assert exc.value.code == 1 and not output.out and output.err.strip() == "SESSION_UNAVAILABLE"


# --- UX-HANDOVER-34 (SOLO). Appended imports and tests only; no existing body changes. ---
# The upstream compare_handoff is merged later by the supervisor, so these tests late-bind a
# realistic stand-in over the real release fixture and the real compose_required.
import hashlib  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

from strata_memory.application import host_checkpoint, host_pack, host_session  # noqa: E402
from strata_memory.application.host_bridge import _Bridge  # noqa: E402
from strata_memory.ops import doctor, setup_host  # noqa: E402
from tests.test_handoff_cli import args as args  # noqa: E402
from tests.test_handoff_cli import run  # noqa: E402
from tests.test_host_release import release as release  # noqa: E402

_UNAVAILABLE = {"state": "unavailable"}


def _compare(monkeypatch, *, mutate=None):
    """Late-bind a realistic compare_handoff: real release, real compose_required, D34 shape."""

    calls = []

    def compare(config, *, previous, total, reserved, count):
        calls.append((config, previous, total, reserved))
        payload, remaining = host_pack.compose_required(
            config,
            required_fields=("goal", "constraint"),
            total=total,
            reserved=reserved,
            count=count,
            cancel=threading.Event(),
        )
        blocks = json.loads(payload)["blocks"]
        fields = {
            name: host_checkpoint._hash(
                ["requirements-v1", name, sorted(item["citation"]["section_sha256"] for item in blocks[name]["items"])]
            )
            for name in ("goal", "constraint")
        }
        bridge = _Bridge(config)
        argv = host_session._stdio("strata_memory.application.host_pack_server", bridge)
        argv.extend(["handoff", hashlib.sha256(payload).hexdigest()])
        tools = ["recovery_context"] + (["save_checkpoint"] if bridge.c["role"] == "continue" else [])
        prior = None if previous is None else [previous["goal"], previous["constraint"]]
        result = dict(
            payload=payload,
            fields=fields,
            changed=[] if previous is None else sorted(name for name in fields if fields[name] != previous[name]),
            review=host_checkpoint._hash(["handover-v1", bridge.pin, prior, argv[-1], total, reserved, remaining]),
            tools=tools,
            remaining=remaining,
            args=argv,
        )
        return mutate(result) if mutate else result

    monkeypatch.setattr(host_session, "compare_handoff", compare, raising=False)
    return calls


def _budget(session, **override):
    return dict(host="claude-code", previous=None, total=16000, reserved=0, count=len) | override


def test_handoff_doctor_first_review(args, release, monkeypatch, capsys):
    _compare(monkeypatch)
    session = run(*args, *release[2]())["session"]
    report = doctor.handoff_doctor(session, **_budget(session))
    keys = {"state", "host", "fields", "changed", "review", "tools", "tokens", "remaining"}
    assert set(report) == keys and set(doctor.handoff_doctor(Path(session), **_budget(session))) == keys
    assert report["state"] == "needs_review" and report["host"] == "claude-code"
    assert report["changed"] == [] and type(report["changed"]) is list
    assert set(report["fields"]) == {"goal", "constraint"} and all(doctor._hex64(v) for v in report["fields"].values())
    assert doctor._hex64(report["review"]) and report["tools"] == ["recovery_context", "save_checkpoint"]
    assert type(report["tokens"]) is int and 0 < report["tokens"] and report["tokens"] + report["remaining"] == 16000
    assert report["fields"]["goal"] != report["fields"]["constraint"]
    # Neither the packet, nor command paths, nor claims leave the doctor.
    text = json.dumps(report)
    assert "Make deployments reversible" not in text and session not in text and sys.executable not in text
    codex = doctor.handoff_doctor(session, **_budget(session, host="codex"))
    assert codex == dict(report, host="codex")
    assert capsys.readouterr() == ("", "")


def test_handoff_doctor_comparison(args, release, monkeypatch):
    _compare(monkeypatch)
    session = run(*args, *release[2]())["session"]
    first = doctor.handoff_doctor(session, **_budget(session))
    fields = first["fields"]
    same = doctor.handoff_doctor(session, **_budget(session, previous=fields))
    assert same["changed"] == [] and same["fields"] == fields and same["review"] != first["review"]
    goal = doctor.handoff_doctor(session, **_budget(session, previous=dict(fields, goal="0" * 64)))
    both = doctor.handoff_doctor(session, **_budget(session, previous={"goal": "0" * 64, "constraint": "1" * 64}))
    assert goal["changed"] == ["goal"] and both["changed"] == ["constraint", "goal"]
    assert goal["fields"] == both["fields"] == fields
    # The review binds the prior fingerprints, the packet digest and the budget.
    bridge = _Bridge(session)
    payload, remaining = host_pack.compose_required(
        session, required_fields=("goal", "constraint"), total=16000, reserved=0, count=len, cancel=threading.Event()
    )
    digest = hashlib.sha256(payload).hexdigest()
    assert same["review"] == host_checkpoint._hash(
        ["handover-v1", bridge.pin, [fields["goal"], fields["constraint"]], digest, 16000, 0, same["remaining"]]
    )
    assert first["review"] == host_checkpoint._hash(["handover-v1", bridge.pin, None, digest, 16000, 0, remaining])
    for bad in (
        {"goal": fields["goal"]},
        dict(fields, extra=fields["goal"]),
        dict(fields, goal=fields["goal"].upper()),
        dict(fields, constraint=1),
        dict(fields, goal=fields["goal"] + " "),
        [fields["goal"], fields["constraint"]],
        "previous",
        True,
    ):
        assert doctor.handoff_doctor(session, **_budget(session, previous=bad)) == _UNAVAILABLE
        assert setup_host.setup_handoff(session, **_budget(session, previous=bad), approved_review=first["review"]) == (
            _UNAVAILABLE
        )


@pytest.mark.parametrize(
    "case",
    [
        "payload",
        "payload_empty",
        "payload_str",
        "fields",
        "fields_upper",
        "changed",
        "changed_dup",
        "changed_order",
        "changed_unknown",
        "review",
        "review_upper",
        "tools",
        "tools_extra",
        "tools_str",
        "remaining",
        "remaining_negative",
        "remaining_over",
        "remaining_bool",
        "args_module",
        "args_interpreter",
        "args_config",
        "args_pin",
        "args_pin_upper",
        "args_purpose",
        "args_digest",
        "args_extra",
        "args_short",
        "extra_key",
        "missing_key",
        "list",
        "raises",
    ],
)
def test_handoff_doctor_rejects_malformed(args, release, monkeypatch, capsys, case):
    both = {"goal": "0" * 64, "constraint": "1" * 64}

    def mutate(result):
        out = dict(
            result,
            fields=dict(result["fields"]),
            changed=list(result["changed"]),
            tools=list(result["tools"]),
            args=list(result["args"]),
        )
        if case == "payload":
            out["payload"] = out["payload"] + b" "
        if case == "payload_empty":
            out["payload"] = b""
        if case == "payload_str":
            out["payload"] = out["payload"].decode()
        if case == "fields":
            out["fields"] = {"goal": out["fields"]["goal"]}
        if case == "fields_upper":
            out["fields"]["goal"] = out["fields"]["goal"].upper()
        if case == "changed":
            out["changed"] = ["goal"]
        if case == "changed_dup":
            out["changed"] = ["goal", "goal"]
        if case == "changed_order":
            out["changed"] = ["goal", "constraint"]
        if case == "changed_unknown":
            out["changed"] = ["stage"]
        if case == "review":
            out["review"] = "0" * 64
        if case == "review_upper":
            out["review"] = out["review"].upper()
        if case == "tools":
            out["tools"] = ["save_checkpoint", "recovery_context"]
        if case == "tools_extra":
            out["tools"] = ["recovery_context", "save_checkpoint", "project_context"]
        if case == "tools_str":
            out["tools"] = "recovery_context"
        if case == "remaining":
            out["remaining"] = 16000
        if case == "remaining_negative":
            out["remaining"] = -1
        if case == "remaining_over":
            out["remaining"] = 16001
        if case == "remaining_bool":
            out["remaining"] = True
        if case == "args_module":
            out["args"][7] = "strata_memory.application.host_bridge"
        if case == "args_interpreter":
            out["args"][3] = "/usr/bin/python3"
        if case == "args_config":
            out["args"][8] = out["args"][8] + ".json"
        if case == "args_pin":
            out["args"][9] = "f" * 64
        if case == "args_pin_upper":
            out["args"][9] = out["args"][9].upper()
        if case == "args_purpose":
            out["args"][10] = "resume"
        if case == "args_digest":
            out["args"][11] = "0" * 64
        if case == "args_extra":
            out["args"].append("subscriber")
        if case == "args_short":
            out["args"] = out["args"][:-1]
        if case == "extra_key":
            out["extra"] = 1
        if case == "missing_key":
            del out["review"]
        if case == "list":
            out = [out]
        if case == "raises":
            raise ValueError("secret packet text")
        return out

    session = run(*args, *release[2]())["session"]
    _compare(monkeypatch, mutate=mutate)
    previous = both if case == "changed_order" else None
    assert doctor.handoff_doctor(session, **_budget(session, previous=previous)) == _UNAVAILABLE
    setup = setup_host.setup_handoff(session, **_budget(session, previous=previous), approved_review="a" * 64)
    assert setup == _UNAVAILABLE
    assert capsys.readouterr() == ("", "")


def test_setup_handoff_configured(args, release, monkeypatch, capsys):
    calls = _compare(monkeypatch)
    session = run(*args, *release[2]())["session"]
    first = doctor.handoff_doctor(session, **_budget(session))
    assert len(calls) == 1
    configured = setup_host.setup_handoff(session, **_budget(session), approved_review=first["review"])
    # The acknowledgement alone is never enough: setup_handoff reruns the guarded comparison.
    assert len(calls) == 2
    assert set(configured) == {"state", "argv"} and configured["state"] == "configured"
    # Only the pinned stdio args and the reviewed tools reach the host options.
    spec = json.loads(configured["argv"][2])["mcpServers"]["strata"]
    argv = host_session._stdio("strata_memory.application.host_pack_server", _Bridge(session)) + [
        "handoff",
        spec["args"][-1],
    ]
    assert spec == {"command": "/usr/bin/env", "args": argv}
    assert configured["argv"] == host_session._arguments("claude", argv, first["tools"])
    assert configured["argv"][3:] == ["--allowedTools", "mcp__strata__recovery_context,mcp__strata__save_checkpoint"]
    codex = setup_host.setup_handoff(session, **_budget(session, host="codex"), approved_review=first["review"])
    assert codex == {"state": "configured", "argv": host_session._arguments("codex", argv, first["tools"])}
    assert len(calls) == 3 and capsys.readouterr() == ("", "")

    # The review binds exactly these bytes: the pinned delivery reads the same packet.
    from strata_memory.application.host_pack_server import _Delivery

    editor = _Delivery(*argv[-4:])
    data = editor.recovery_context()
    assert hashlib.sha256(data.encode()).hexdigest() == argv[-1] and "Make deployments reversible." in data
    assert json.loads(data)["blocks"]["constraint"]["items"][0]["text"] == "Only local edits."

    # The acknowledgement must be the exact fresh review hash.
    for bad in (
        "0" * 64,
        first["review"].upper(),
        first["review"][:-1],
        first["review"] + "0",
        None,
        5,
        [first["review"]],
    ):
        assert setup_host.setup_handoff(session, **_budget(session), approved_review=bad) == _UNAVAILABLE
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "override",
    [
        {"host": "cursor"},
        {"host": "claude"},
        {"host": "Claude-code"},
        {"host": None},
        {"total": 0},
        {"total": True},
        {"total": "16000"},
        {"reserved": 16000},
        {"reserved": -1},
        {"count": None},
    ],
)
def test_handoff_rejects_unknown_host_and_budget(args, release, monkeypatch, override):
    _compare(monkeypatch)
    session = run(*args, *release[2]())["session"]
    first = doctor.handoff_doctor(session, **_budget(session))
    assert doctor.handoff_doctor(session, **_budget(session, **override)) == _UNAVAILABLE
    setup = setup_host.setup_handoff(session, **_budget(session, **override), approved_review=first["review"])
    assert setup == _UNAVAILABLE
    # A relative or non-path config never reaches the comparison.
    for config in ("relative/session.json", Path("relative"), None, 5, b"/tmp/x"):
        assert doctor.handoff_doctor(config, **_budget(session)) == _UNAVAILABLE
    setup = setup_host.setup_handoff(
        "/nonexistent/private/session.json", **_budget(session), approved_review=first["review"]
    )
    assert setup == _UNAVAILABLE


def test_handoff_unbound_or_revoked(args, release, monkeypatch):
    # Without the upstream comparison (or with a dead config) only "unavailable" is returned.
    assert doctor.handoff_doctor("/nonexistent/private/session.json", **_budget(None)) == _UNAVAILABLE
    setup = setup_host.setup_handoff("/nonexistent/private/session.json", **_budget(None), approved_review="a" * 64)
    assert setup == _UNAVAILABLE
    _compare(monkeypatch)
    session = run(*args, *release[2]())["session"]
    first = doctor.handoff_doctor(session, **_budget(session))
    assert first["state"] == "needs_review"
    assert run("close", "--session", session)["state"] == "revoked"
    assert doctor.handoff_doctor(session, **_budget(session)) == _UNAVAILABLE
    setup = setup_host.setup_handoff(session, **_budget(session), approved_review=first["review"])
    assert setup == _UNAVAILABLE


# --- JOIN-34: cold read through the real merged compare_handoff. No mocks, no stand-in. ---
def test_join34_cold(args, release):
    import hashlib
    import threading
    from pathlib import Path

    from strata_memory.application import host_checkpoint, host_pack, host_session
    from strata_memory.application.host_bridge import _Bridge
    from strata_memory.ops import doctor, setup_host

    obj, path, publish = release
    session = run(*args, *publish())["session"]
    budget = dict(host="claude-code", previous=None, total=16000, reserved=100, count=len)
    control = Path(session).parent
    untouched = sorted(p.name for p in control.iterdir())
    released = path.read_bytes()

    # Cold read: no prior fingerprints, the technical meter and the real guarded comparison.
    view = doctor.handoff_doctor(session, **budget)
    assert view["state"] == "needs_review"
    assert set(view) == {"state", "host", "fields", "changed", "review", "tools", "tokens", "remaining"}
    assert view["host"] == "claude-code" and view["changed"] == []
    assert set(view["fields"]) == {"goal", "constraint"} and all(doctor._hex64(v) for v in view["fields"].values())
    assert view["fields"]["goal"] != view["fields"]["constraint"] and doctor._hex64(view["review"])
    assert view["tools"] == ["recovery_context", "save_checkpoint"]
    assert type(view["tokens"]) is int and type(view["remaining"]) is int
    assert view["tokens"] > 0 and view["tokens"] + view["remaining"] + 100 == 16000

    # The fingerprints cover the current approved release citations, order independent.
    payload, remaining = host_pack.compose_required(
        session, required_fields=("goal", "constraint"), total=16000, reserved=100, count=len, cancel=threading.Event()
    )
    blocks = json.loads(payload)["blocks"]
    for name in ("goal", "constraint"):
        items = blocks[name]["items"]
        assert items and all(item["citation"]["verification"] == "git_line_match" for item in items)
        assert view["fields"][name] == host_checkpoint._hash(
            ["requirements-v1", name, sorted(item["citation"]["section_sha256"] for item in items)]
        )
    assert view["remaining"] == remaining and view["tokens"] == len(payload)
    pin = _Bridge(session).pin
    digest = hashlib.sha256(payload).hexdigest()
    argv = host_session._stdio("strata_memory.application.host_pack_server", _Bridge(session)) + ["handoff", digest]
    assert view["review"] == host_checkpoint._hash(["handover-v1", pin, None, digest, 16000, 100, remaining])

    # Comparison: a differing goal digest with the same constraint changes only "goal".
    stale = dict(view["fields"], goal="0" * 64)
    compared = doctor.handoff_doctor(session, **dict(budget, previous=stale))
    assert compared["state"] == "needs_review" and compared["changed"] == ["goal"]
    assert compared["fields"] == view["fields"] and compared["review"] != view["review"]
    assert compared["review"] == host_checkpoint._hash(
        ["handover-v1", pin, [stale["goal"], stale["constraint"]], digest, 16000, 100, remaining]
    )
    same = doctor.handoff_doctor(session, **dict(budget, previous=view["fields"]))
    assert same["state"] == "needs_review" and same["changed"] == [] and same["fields"] == view["fields"]
    assert same["review"] != view["review"] and same["review"] != compared["review"]

    # A stale acknowledgement never configures: each review binds one comparison basis.
    for approved in ("0" * 64, compared["review"], same["review"], view["review"].upper()):
        assert setup_host.setup_handoff(session, **budget, approved_review=approved) == _UNAVAILABLE

    # Approved setup: the fresh review yields the expected options for both hosts.
    for host, client in (("claude-code", "claude"), ("codex", "codex")):
        configured = setup_host.setup_handoff(session, **dict(budget, host=host), approved_review=view["review"])
        assert configured == {"state": "configured", "argv": host_session._arguments(client, argv, view["tools"])}
        if client == "claude":
            spec = json.loads(configured["argv"][2])["mcpServers"]["strata"]
            assert spec == {"command": "/usr/bin/env", "args": argv}
            assert configured["argv"][3:] == [
                "--allowedTools",
                "mcp__strata__recovery_context,mcp__strata__save_checkpoint",
            ]
        else:
            options = configured["argv"][1::2]
            assert configured["argv"][0::2] == ["-c"] * len(options)
            assert 'mcp_servers.strata.command="/usr/bin/env"' in options
            assert "mcp_servers.strata.args=" + json.dumps(argv, ensure_ascii=False) in options
            assert "mcp_servers.strata.enabled_tools=" + json.dumps(view["tools"]) in options
            assert 'mcp_servers.strata.tools.save_checkpoint.approval_mode="approve"' in options
    # No accidental launch or write: the session is still unstarted and nothing changed on disk.
    assert run("status", "--session", session)["state"] == "not_started"
    assert sorted(p.name for p in control.iterdir()) == untouched and path.read_bytes() == released

    # Revocation ends the grant: the doctor and the setup are unavailable afterwards.
    assert run("close", "--session", session)["state"] == "revoked"
    assert doctor.handoff_doctor(session, **budget) == _UNAVAILABLE
    assert setup_host.setup_handoff(session, **budget, approved_review=view["review"]) == _UNAVAILABLE


# --- OWNER RETURN D34: packet data validation is independent of digest/review consistency. ---
def test_owner_return34_packet_data_and_exact_host(args, release, monkeypatch, capsys):
    """A malformed packet stays unavailable even with a recomputed digest and review.

    One real release fixture: the positive path runs the real comparison, then a late
    stub of ``compare_handoff`` returns a mutated packet whose digest (``args[-1]``)
    and review hash are recomputed, so only the data validation can reject it.
    """

    real_compare = host_session.compare_handoff
    session = run(*args, *release[2]())["session"]
    budget = _budget(session)
    view = doctor.handoff_doctor(session, **budget)
    assert view["state"] == "needs_review"
    assert setup_host.setup_handoff(session, **budget, approved_review=view["review"])["state"] == "configured"
    payload = host_pack.compose_required(
        session, required_fields=("goal", "constraint"), total=16000, reserved=0, count=len, cancel=threading.Event()
    )[0]
    text = payload.decode()
    assert text.count('"blocks":{') == 1 and text.count('"read_only":true') == 1

    # Exact plain str host at both entry points: a str subclass never reaches the comparison.
    class _Host(str):
        pass

    seen = []

    def record(config, *, previous, total, reserved, count):
        seen.append(config)
        return real_compare(config, previous=previous, total=total, reserved=reserved, count=count)

    monkeypatch.setattr(host_session, "compare_handoff", record, raising=False)
    for host in (_Host("claude-code"), _Host("codex"), b"claude-code", ["claude-code"], "claude-code\n"):
        assert doctor.handoff_doctor(session, **dict(budget, host=host)) == _UNAVAILABLE
        setup = setup_host.setup_handoff(session, **dict(budget, host=host), approved_review=view["review"])
        assert setup == _UNAVAILABLE
    assert seen == [] and capsys.readouterr() == ("", "")

    class _Name(str):
        pass

    def dumps(envelope):
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()

    def with_flag(envelope, key, value):
        out = dict(envelope)
        out[key] = value
        return out

    def without(envelope, key):
        out = dict(envelope)
        del out[key]
        return out

    # Each case produces a syntactically plausible packet; checksums are recomputed below.
    cases = [
        ("purpose", lambda e: dumps(with_flag(e, "purpose", "resume"))),
        ("purpose_missing", lambda e: dumps(without(e, "purpose"))),
        ("purpose_type", lambda e: dumps(with_flag(e, "purpose", ["handoff"]))),
        ("read_only_false", lambda e: dumps(with_flag(e, "read_only", False))),
        ("read_only_int", lambda e: dumps(with_flag(e, "read_only", 1))),
        ("read_only_zero", lambda e: dumps(with_flag(e, "read_only", 0))),
        ("read_only_str", lambda e: dumps(with_flag(e, "read_only", "true"))),
        ("read_only_missing", lambda e: dumps(without(e, "read_only"))),
        ("recheck_false", lambda e: dumps(with_flag(e, "recheck_before_action", False))),
        ("recheck_int", lambda e: dumps(with_flag(e, "recheck_before_action", 1))),
        ("recheck_zero", lambda e: dumps(with_flag(e, "recheck_before_action", 0))),
        ("recheck_str", lambda e: dumps(with_flag(e, "recheck_before_action", "true"))),
        ("recheck_none", lambda e: dumps(with_flag(e, "recheck_before_action", None))),
        ("recheck_missing", lambda e: dumps(without(e, "recheck_before_action"))),
        ("nan", lambda e: dumps(with_flag(e, "binding", float("nan")))),
        ("duplicate_key", lambda e: b'{"purpose":"handoff","read_only":true,' + dumps(e)[1:]),
        (
            "nested_duplicate_key",
            lambda e: dumps(e).replace(b'"blocks":{', b'"blocks":{"binding":"a","binding":"b",', 1),
        ),
        ("float_overflow", lambda e: text.encode().replace(b'"read_only":true', b'"read_only":1e999', 1)),
        ("top_level_list", lambda e: b"[" + dumps(e)[1:-1] + b"]"),
        ("top_level_scalar", lambda e: b"null"),
        ("invalid_utf8", lambda e: dumps(e)[:-1] + b"\xff"),
        ("tools_subclass", None),
        ("fields_key_subclass", None),
    ]
    current = {}
    returned = []

    def stub(config, *, previous, total, reserved, count):
        result = dict(real_compare(config, previous=previous, total=total, reserved=reserved, count=count))
        name, mutate = current["case"]
        if name == "tools_subclass":
            result["tools"] = [_Name("recovery_context"), "save_checkpoint"]
        elif name == "fields_key_subclass":
            result["fields"] = {_Name("goal"): result["fields"]["goal"], "constraint": result["fields"]["constraint"]}
        else:
            result["payload"] = mutate(json.loads(result["payload"]))
            result["args"] = list(result["args"])
            result["args"][11] = hashlib.sha256(result["payload"]).hexdigest()
            prior = None if previous is None else [previous["goal"], previous["constraint"]]
            result["review"] = host_checkpoint._hash(
                ["handover-v1", result["args"][9], prior, result["args"][11], total, reserved, result["remaining"]]
            )
        returned.append(result)
        return result

    monkeypatch.setattr(host_session, "compare_handoff", stub, raising=False)
    for case in cases:
        current["case"] = case
        returned.clear()
        assert doctor.handoff_doctor(session, **budget) == _UNAVAILABLE, case[0]
        # The controller acknowledges exactly the fresh (consistent) review hash: still unavailable.
        setup = setup_host.setup_handoff(session, **budget, approved_review=returned[-1]["review"])
        assert setup == _UNAVAILABLE, case[0]
        assert setup_host.setup_handoff(
            session, **dict(budget, host="codex"), approved_review=returned[-1]["review"]
        ) == (_UNAVAILABLE), case[0]
        assert capsys.readouterr() == ("", ""), case[0]

    # The positive path is intact once the real comparison is back.
    monkeypatch.setattr(host_session, "compare_handoff", real_compare, raising=False)
    assert doctor.handoff_doctor(session, **budget) == view
    assert setup_host.setup_handoff(session, **budget, approved_review=view["review"])["state"] == "configured"
    assert capsys.readouterr() == ("", "")
