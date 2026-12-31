import json
import subprocess
import threading
from pathlib import Path

import pytest

from strata_memory.application import host_pack
from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops import context, handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_host_release import release as release


@pytest.mark.parametrize("host,client,checked", [("claude-code", "claude", True), ("codex", "codex", False)])
def test_review_binding(args, monkeypatch, host, client, checked):
    calls = []
    observations = []
    original = handoff.syntax.run

    def compile_once(*a):
        observations.append(1)
        return original(*a)

    monkeypatch.setattr(handoff.syntax, "run", compile_once)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    session = run(*args, *(["--python-syntax", "api"] if checked else []))["session"]
    fake = Path(args[4]).parent / client
    fake.write_text("inert")
    fake.chmod(0o700)
    opts = ["--o200k-file", str(fake), "--host", host, "--total", "32000"]
    preview = ["inspect", "--state", args[4]]
    if checked:
        with pytest.raises(ValueError):
            run(*preview, *opts)
        opts.append("--approve-python-syntax")
    view = run(*preview, *opts)
    assert view["state"] == "inspected" and view["project"] == "demo" and view["task"] == "repair"
    assert "implement" in json.dumps(view["packet"])
    assert view["used"] + view["remaining"] == 32000 - 512
    assert run("inspect", "--session", session, *opts) == view
    assert run("status", "--session", session)["state"] == "not_started"

    def launch(exe, kind, options, *a):
        calls.append(kind)
        spec = (
            json.loads(options[2])["mcpServers"]["strata"]["args"]
            if kind == "claude"
            else json.loads(options[3].split("=", 1)[1])
        )
        editor = _Delivery(*spec[-5:])
        assert json.loads(editor.recovery_context()) == view["packet"]
        assert editor.save_checkpoint("edited", "verify", "pending")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    execute = ["run", "--session", session, "--executable", str(fake), "--approve-launch", "--review-sha256"]
    other = opts.copy()
    other[3] = "codex" if checked else "claude-code"
    wrong = run(*preview, *other)["review_sha256"]
    for digest, more in [(wrong, []), ("invalid", []), (view["review_sha256"], ["--reserved", "513"])]:
        assert run(*execute, digest, *opts, *more)["state"] == "unavailable"
        assert not calls
    for _ in range(2):
        assert run(*execute, view["review_sha256"], *opts)["state"] == "recorded"
    assert "packet" not in run(*preview, *opts)
    assert calls == [client]
    assert len(observations) == int(checked)


def test_changed_tree(args, monkeypatch):
    session = run(*args)["session"]
    file = Path(args[2]) / "main.py"
    opts = ["inspect", "--session", session, "--host", "codex", "--o200k-file", str(file), "--total", "32000"]

    def mutate(data):
        file.write_text("changed")
        return len(data)

    monkeypatch.setattr(handoff, "local_meter", lambda _: mutate)
    assert run(*opts) == {"state": "unavailable"}


@pytest.mark.parametrize("host,client", [("claude-code", "claude"), ("codex", "codex")])
def test_guided_handoff(args, monkeypatch, host, client):
    import io
    from types import SimpleNamespace

    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    extra = ["--python-syntax", "api"] if client == "claude" else []
    session = run(*args, *extra)["session"]
    exe = Path(args[4]).parent / client
    exe.write_text("inert")
    exe.chmod(0o700)
    flags = ["--session", session, "--host", host, "--o200k-file", str(exe), "--total", "32000"]
    if extra:
        flags.append("--approve-python-syntax")
    preview = ["inspect", *flags]
    calls = []
    task = "Review the checkout interface".encode()

    def invoke(*options, body=task):
        monkeypatch.setattr(handoff.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(body)))
        return run(*options)

    with pytest.raises(ValueError):
        invoke(*preview, "--plan-workspace-write")
    for bad in (b"", b"A" * 4096, b"sk-12345678901234567890"):
        with pytest.raises(ValueError):
            invoke(*preview, "--guided-stdin", body=bad)
    with pytest.raises(ValueError):
        invoke(*preview, "--guided-stdin", "--reserved", "1")
    plan = ["--plan-workspace-write"] if client == "codex" else []
    write = ["--approve-workspace-write"] if plan else []
    if not plan:
        with pytest.raises(ValueError):
            invoke(*preview, "--guided-stdin", "--plan-workspace-write")
    budget = ["--reserved", "2048"]
    view = invoke(*preview, "--guided-stdin", *plan, *budget)
    assert task.decode() not in json.dumps(view)
    guide = view["guide"]
    assert guide["write"] == bool(write) and guide["tokens"] <= 2048
    plain = invoke(*preview, *budget)
    assert "guide" not in plain and plain["review_sha256"] != view["review_sha256"]

    def launch(executable, kind, options, root, instruction, writable):
        calls.append(kind)
        assert instruction == guide["prefix"].encode() + task
        assert writable == bool(write)
        assert (b"mcp__strata__save_checkpoint" in instruction) == (kind == "claude")
        spec = (
            json.loads(options[2])["mcpServers"]["strata"]["args"]
            if kind == "claude"
            else json.loads(options[3].split("=", 1)[1])
        )
        editor = _Delivery(*spec[-5:])
        assert json.loads(editor.recovery_context()) == view["packet"]
        assert editor.save_checkpoint("reviewed", "verify", "pending")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    execute = ["run", *flags, "--executable", str(exe), "--approve-launch", *budget]
    with pytest.raises(ValueError):
        invoke(*execute, "--guided-stdin", *write)
    key = ["--review-sha256", view["review_sha256"]]
    assert invoke(*execute, *key)["state"] == "unavailable"
    assert (
        invoke(*execute, "--guided-stdin", *write, "--review-sha256", plain["review_sha256"])["state"] == "unavailable"
    )
    if write:
        assert invoke(*execute, "--guided-stdin", *key)["state"] == "unavailable"
    assert invoke(*execute, "--guided-stdin", *write, *key, body=task + b"!")["state"] == "unavailable"
    assert not calls
    for _ in range(2):
        assert invoke(*execute, "--guided-stdin", *write, *key)["state"] == "recorded"
    assert calls == [client]


@pytest.mark.parametrize("host,client", [("claude-code", "claude"), ("codex", "codex")])
@pytest.mark.parametrize("change", ["content", "permissions"])
def test_launch_installation_drift_after_cold_guard(args, monkeypatch, host, client, change):
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    session = run(*args)["session"]
    exe = Path(args[4]).parent / client
    exe.write_text("inert")
    exe.chmod(0o700)
    before = exe.stat()
    guards = []
    foreground = []

    def cold_guard():
        guards.append(len(guards))
        if len(guards) == 2:
            if change == "content":
                exe.write_text("other")
                handoff.os.utime(exe, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
            else:
                exe.chmod(0o600)

    monkeypatch.setattr(handoff, "_foreground", lambda *a: foreground.append(a))
    params = handoff._parser().parse_args(
        [
            "run",
            "--session",
            session,
            "--host",
            host,
            "--executable",
            str(exe),
            "--approve-launch",
            "--o200k-file",
            str(exe),
            "--total",
            "32000",
        ]
    )
    result = handoff._execute(params, cold_guard=cold_guard)
    after = exe.stat()
    assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    assert len(guards) == 2
    assert not foreground
    assert result["state"] == "in_doubt"
    assert run("status", "--session", session)["state"] == "in_doubt"


@pytest.mark.parametrize("host,client", [("claude-code", "claude"), ("codex", "codex")])
def test_launch_installation_recheck_unchanged(args, monkeypatch, host, client):
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    session = run(*args)["session"]
    exe = Path(args[4]).parent / client
    exe.write_text("inert")
    exe.chmod(0o700)
    before = exe.stat()
    installation_calls = []
    original_installation = handoff._installation

    def installation(*call):
        installation_calls.append(call)
        return original_installation(*call)

    guards = []
    foreground = []

    def launch(executable, kind, options, root, instruction, write):
        foreground.append(kind)
        spec = (
            json.loads(options[2])["mcpServers"]["strata"]["args"]
            if kind == "claude"
            else json.loads(options[3].split("=", 1)[1])
        )
        editor = _Delivery(*spec[-5:])
        assert "blocks" in json.loads(editor.recovery_context())
        assert editor.save_checkpoint("reviewed", "verify", "pending")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_installation", installation)
    monkeypatch.setattr(handoff, "_foreground", launch)
    params = handoff._parser().parse_args(
        [
            "run",
            "--session",
            session,
            "--host",
            host,
            "--executable",
            str(exe),
            "--approve-launch",
            "--o200k-file",
            str(exe),
            "--total",
            "32000",
        ]
    )
    result = handoff._execute(params, cold_guard=lambda: guards.append(len(guards)))
    after = exe.stat()
    assert len(installation_calls) == 2, (result, installation_calls)
    assert foreground == [client], (result, foreground)
    assert result["state"] == "recorded"
    assert len(guards) == 2
    for value, selected_client, root, private in installation_calls:
        assert Path(value) == exe
        assert selected_client == client
        assert root == Path(args[2])
        assert private == Path(session).parent
    assert (
        after.st_dev,
        after.st_ino,
        after.st_uid,
        after.st_mode,
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ) == (
        before.st_dev,
        before.st_ino,
        before.st_uid,
        before.st_mode,
        before.st_size,
        before.st_mtime_ns,
        before.st_ctime_ns,
    )


# UX-RECOVER-27: strict local SDK recovery wrapper. The upstream engine is
# absent in this solo phase, so each test replaces only the late lookup.
_UNAVAILABLE = {"state": "unavailable", "next_action": "recheck_access"}
_STOPPED = {"state": "cancelled", "next_action": "stop"}


@pytest.fixture
def recover27_packet(args, release):
    """One real authorized release, composed once; its canonical bytes are reused read-only."""
    _, _, publish = release
    session = run(*args, *publish())["session"]
    payload, remaining = host_pack.compose(session, "handoff", 16000, 0, len)
    return session, payload, remaining


def test_recover27_ready_returns_engine_bytes_without_metering(recover27_packet, monkeypatch):
    session, payload, remaining = recover27_packet
    calls = []
    metered = []

    def engine(config, *, required_fields, total, reserved, count, cancel):
        calls.append((config, required_fields, total, reserved, count, cancel))
        return payload, remaining

    def count(data):
        metered.append(data)
        return len(data)

    monkeypatch.setattr(host_pack, "compose_required", engine, raising=False)
    cancel = threading.Event()
    result = context.recover_required(
        session, required_fields=("goal", "constraint"), total=16000, reserved=0, count=count, cancel=cancel
    )
    assert result == dict(state="ready", packet=payload, remaining=remaining)
    assert type(result) is dict and set(result) == {"state", "packet", "remaining"}
    assert result["packet"] is payload and type(result["remaining"]) is int and 0 <= remaining < 16000
    assert calls == [(session, ("goal", "constraint"), 16000, 0, count, cancel)]
    assert not metered and not cancel.is_set()
    # A PathLike config and the reserved budget reach the engine unchanged.
    again = context.recover_required(
        Path(session), required_fields=("goal",), total=16000, reserved=512, count=len, cancel=cancel
    )
    assert again == dict(state="ready", packet=payload, remaining=remaining)
    assert calls[1] == (Path(session), ("goal",), 16000, 512, len, cancel)
    # An optional field the real packet does not carry as known evidence never passes.
    assert (
        context.recover_required(
            session, required_fields=("goal", "stage"), total=16000, reserved=0, count=len, cancel=cancel
        )
        == _UNAVAILABLE
    )


@pytest.mark.parametrize(
    "case",
    [
        "config_none",
        "config_bytes",
        "fields_list",
        "fields_empty",
        "fields_duplicate",
        "fields_unknown",
        "fields_bytes",
        "fields_int",
        "total_bool",
        "total_float",
        "total_zero",
        "total_huge",
        "reserved_negative",
        "reserved_total",
        "count_int",
        "cancel_none",
        "cancel_object",
        "cancel_subclass",
    ],
)
def test_recover27_argument_gates_never_reach_engine(args, monkeypatch, case):
    calls = []

    def engine(*a, **k):
        calls.append((a, k))
        return b"{}", 0

    class Subclass(threading.Event):
        pass

    values = dict(
        config=args[4], required_fields=("goal",), total=16000, reserved=0, count=len, cancel=threading.Event()
    )
    changes = {
        "config_none": dict(config=None),
        "config_bytes": dict(config=b"/tmp/session"),
        "fields_list": dict(required_fields=["goal"]),
        "fields_empty": dict(required_fields=()),
        "fields_duplicate": dict(required_fields=("goal", "goal")),
        "fields_unknown": dict(required_fields=("goal", "summary")),
        "fields_bytes": dict(required_fields=(b"goal",)),
        "fields_int": dict(required_fields=(1,)),
        "total_bool": dict(total=True),
        "total_float": dict(total=16000.0),
        "total_zero": dict(total=0, reserved=0),
        "total_huge": dict(total=2**63),
        "reserved_negative": dict(reserved=-1),
        "reserved_total": dict(reserved=16000),
        "count_int": dict(count=5),
        "cancel_none": dict(cancel=None),
        "cancel_object": dict(cancel=object()),
        "cancel_subclass": dict(cancel=Subclass()),
    }
    values.update(changes[case])
    monkeypatch.setattr(host_pack, "compose_required", engine, raising=False)
    config = values.pop("config")
    assert context.recover_required(config, **values) == _UNAVAILABLE
    assert not calls


def test_recover27_cancellation_before_and_after_engine(args, release, monkeypatch):
    _, _, publish = release
    session = run(*args, *publish())["session"]
    payload, remaining = host_pack.compose(session, "handoff", 16000, 0, len)
    cancel = threading.Event()
    calls = []

    def engine(config, *, required_fields, total, reserved, count, cancel):
        calls.append(cancel.is_set())
        return payload, remaining

    monkeypatch.setattr(host_pack, "compose_required", engine, raising=False)
    cancel.set()
    assert (
        context.recover_required(session, required_fields=("goal",), total=16000, reserved=0, count=len, cancel=cancel)
        == _STOPPED
    )
    assert not calls
    cancel.clear()

    def late(config, *, required_fields, total, reserved, count, cancel):
        cancel.set()
        return payload, remaining

    monkeypatch.setattr(host_pack, "compose_required", late, raising=False)
    assert (
        context.recover_required(session, required_fields=("goal",), total=16000, reserved=0, count=len, cancel=cancel)
        == _STOPPED
    )
    cancel.clear()

    def failing(*a, **k):
        cancel.set()
        raise ValueError("PACK_EVIDENCE")

    monkeypatch.setattr(host_pack, "compose_required", failing, raising=False)
    assert (
        context.recover_required(session, required_fields=("goal",), total=16000, reserved=0, count=len, cancel=cancel)
        == _STOPPED
    )


@pytest.mark.parametrize(
    "code,state,action",
    [
        ("PACK_EVIDENCE", "missing_evidence", "review_sources"),
        ("PACK_BUDGET", "over_budget", "review_budget"),
        ("PACK_CANCELLED", "cancelled", "stop"),
    ],
)
def test_recover27_fixed_codes_become_actionable_states(args, monkeypatch, code, state, action):
    def engine(config, *, required_fields, total, reserved, count, cancel):
        assert cancel.is_set() is False
        raise ValueError(code)

    monkeypatch.setattr(host_pack, "compose_required", engine, raising=False)
    result = context.recover_required(
        args[4], required_fields=("goal",), total=16000, reserved=0, count=len, cancel=threading.Event()
    )
    assert result == {"state": state, "next_action": action} and type(result) is dict


@pytest.mark.parametrize(
    "error",
    [
        ValueError("PACK_EVIDENCE: /private/release.json secret"),
        ValueError("PACK_BUDGET secret"),
        ValueError("PACK_UNAVAILABLE secret"),
        ValueError(),
        ValueError(["PACK_EVIDENCE"]),
        ValueError(1),
        RuntimeError("secret-token"),
        OSError("secret path"),
        KeyError("PACK_EVIDENCE"),
        TypeError("secret"),
    ],
)
def test_recover27_engine_errors_are_redacted(args, monkeypatch, error):
    def engine(*a, **k):
        raise error

    monkeypatch.setattr(host_pack, "compose_required", engine, raising=False)
    result = context.recover_required(
        args[4], required_fields=("goal",), total=16000, reserved=0, count=len, cancel=threading.Event()
    )
    assert result == _UNAVAILABLE and type(result) is dict
    text = repr(result)
    assert all(word not in text for word in ("secret", "private", "PACK_", "release"))


def test_recover27_missing_engine_is_unavailable(args, monkeypatch):
    monkeypatch.delattr(host_pack, "compose_required", raising=False)
    assert (
        context.recover_required(
            args[4], required_fields=("goal",), total=16000, reserved=0, count=len, cancel=threading.Event()
        )
        == _UNAVAILABLE
    )


_RECOVER27_CASES = (
    "list",
    "short",
    "long",
    "payload_str",
    "payload_bytearray",
    "payload_empty",
    "payload_huge",
    "payload_invalid_utf8",
    "payload_trailing_newline",
    "payload_pretty",
    "payload_duplicate_key",
    "payload_nan",
    "remaining_negative",
    "remaining_equal",
    "remaining_bool",
    "remaining_float",
    "no_blocks",
    "purpose",
    "read_only",
    "recheck",
    "binding_upper",
    "binding_short",
    "binding_nonhex",
    "order_missing",
    "order_duplicate",
    "order_extra",
    "order_reversed",
    "order_swapped",
    "omitted_overlap",
    "omitted_nonstr",
    "no_checkpoint",
    "no_goal",
    "goal_unknown",
    "goal_disputed",
    "goal_empty",
    "goal_no_citation",
    "goal_citation_other",
    "goal_no_text",
    "goal_blank_text",
    "block_not_dict",
)


def _recover27_edits(payload, remaining):
    """Derive every malformed engine result from one canonical packet."""
    total, reserved = 16000, 0

    def edit(change):
        obj = json.loads(payload)
        change(obj)
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()

    def drop(obj, name):
        obj["blocks"].pop(name)
        obj["order"].remove(name)
        obj["omitted"].append(name)

    def item(obj, change):
        change(obj["blocks"]["goal"]["items"][0])

    def swap_first_two(obj):
        obj["order"][0], obj["order"][1] = obj["order"][1], obj["order"][0]

    results = {
        "list": lambda: [payload, remaining],
        "short": lambda: (payload,),
        "long": lambda: (payload, remaining, None),
        "payload_str": lambda: (payload.decode(), remaining),
        "payload_bytearray": lambda: (bytearray(payload), remaining),
        "payload_empty": lambda: (b"", remaining),
        "payload_huge": lambda: (b" " * 65537, remaining),
        "payload_invalid_utf8": lambda: (b"\xff" + payload, remaining),
        "payload_trailing_newline": lambda: (payload + b"\n", remaining),
        "payload_pretty": lambda: (json.dumps(json.loads(payload)), remaining),
        "payload_duplicate_key": lambda: (payload[:-1] + b',"purpose":"handoff"}', remaining),
        "payload_nan": lambda: (
            edit(lambda obj: obj["blocks"]["project"].update(module=float("nan"))),
            remaining,
        ),
        "remaining_negative": lambda: (payload, -1),
        "remaining_equal": lambda: (payload, total - reserved),
        "remaining_bool": lambda: (payload, True),
        "remaining_float": lambda: (payload, float(remaining)),
        "no_blocks": lambda: (edit(lambda obj: obj.pop("blocks")), remaining),
        "purpose": lambda: (edit(lambda obj: obj.update(purpose="resume")), remaining),
        "read_only": lambda: (edit(lambda obj: obj.update(read_only=False)), remaining),
        "recheck": lambda: (edit(lambda obj: obj.update(recheck_before_action=False)), remaining),
        "binding_upper": lambda: (edit(lambda obj: obj.update(binding=obj["binding"].upper())), remaining),
        "binding_short": lambda: (edit(lambda obj: obj.update(binding=obj["binding"][:63])), remaining),
        "binding_nonhex": lambda: (edit(lambda obj: obj.update(binding="z" * 64)), remaining),
        "order_missing": lambda: (edit(lambda obj: obj["order"].remove("goal")), remaining),
        "order_duplicate": lambda: (edit(lambda obj: obj["order"].append(obj["order"][0])), remaining),
        "order_extra": lambda: (edit(lambda obj: obj["order"].append("actions")), remaining),
        # Same name set as blocks, different sequence: must never qualify.
        "order_reversed": lambda: (edit(lambda obj: obj["order"].reverse()), remaining),
        "order_swapped": lambda: (edit(swap_first_two), remaining),
        "omitted_overlap": lambda: (edit(lambda obj: obj["omitted"].append("goal")), remaining),
        "omitted_nonstr": lambda: (edit(lambda obj: obj["omitted"].append(1)), remaining),
        "no_checkpoint": lambda: (edit(lambda obj: drop(obj, "checkpoint")), remaining),
        "no_goal": lambda: (edit(lambda obj: drop(obj, "goal")), remaining),
        "goal_unknown": lambda: (edit(lambda obj: obj["blocks"]["goal"].update(state="unknown")), remaining),
        "goal_disputed": lambda: (edit(lambda obj: obj["blocks"]["goal"].update(state="disputed")), remaining),
        "goal_empty": lambda: (edit(lambda obj: obj["blocks"]["goal"].update(items=[])), remaining),
        "goal_no_citation": lambda: (edit(lambda obj: item(obj, lambda row: row.pop("citation"))), remaining),
        "goal_citation_other": lambda: (
            edit(lambda obj: item(obj, lambda row: row["citation"].update(verification="manual"))),
            remaining,
        ),
        "goal_no_text": lambda: (edit(lambda obj: item(obj, lambda row: row.pop("text"))), remaining),
        "goal_blank_text": lambda: (edit(lambda obj: item(obj, lambda row: row.update(text=" "))), remaining),
        "block_not_dict": lambda: (edit(lambda obj: obj["blocks"].update(goal=[])), remaining),
    }
    assert tuple(results) == _RECOVER27_CASES
    return results


def test_recover27_malformed_engine_results_never_ready(recover27_packet, monkeypatch):
    # One real Git release and one real compose feed every subcase below.
    session, payload, remaining = recover27_packet
    edits = _recover27_edits(payload, remaining)
    for case in _RECOVER27_CASES:
        factory = edits[case]
        monkeypatch.setattr(host_pack, "compose_required", lambda *a, factory=factory, **k: factory(), raising=False)
        outcome = context.recover_required(
            session, required_fields=("goal",), total=16000, reserved=0, count=len, cancel=threading.Event()
        )
        assert outcome == _UNAVAILABLE and type(outcome) is dict, case
        assert "reversible" not in repr(outcome), case
    # Regression: reordered names keep the equal set, so the sequence itself is
    # the discriminator. The same engine returning the untouched bytes is ready.
    reversed_bytes = edits["order_reversed"]()[0]
    assert json.loads(reversed_bytes)["order"] != json.loads(payload)["order"]
    assert set(json.loads(reversed_bytes)["order"]) == set(json.loads(reversed_bytes)["blocks"])
    for candidate, expected in ((reversed_bytes, _UNAVAILABLE), (payload, "ready")):
        monkeypatch.setattr(
            host_pack, "compose_required", lambda *a, candidate=candidate, **k: (candidate, remaining), raising=False
        )
        outcome = context.recover_required(
            session, required_fields=("goal",), total=16000, reserved=0, count=len, cancel=threading.Event()
        )
        if expected == "ready":
            assert outcome == dict(state="ready", packet=payload, remaining=remaining)
        else:
            assert outcome == expected and type(outcome) is dict


# UX-CITATION-45: the SDK boundary checks every required citation against the
# stated contract. The upstream engine is absent in this solo phase, so each
# test feeds the real release packet, or a corrupt derivative of it, from a
# replaced late lookup only.
_RECOVER45_FIELDS = ("goal", "constraint")

_RECOVER45_CASES = (
    "item_path",
    "citation_path",
    "commit_missing",
    "commit_upper",
    "commit_short",
    "commit_long",
    "commit_nonhex",
    "commit_int",
    "line_missing",
    "line_zero",
    "line_negative",
    "line_bool",
    "line_float",
    "line_str",
    "line_huge",
    "revision_missing",
    "revision_zero",
    "revision_bool",
    "revision_float",
    "revision_huge",
    "sha_missing",
    "sha_upper",
    "sha_short",
    "sha_nonhex",
    "sha_int",
    "commit_mixed_fields",
    "commit_mixed_items",
    "revision_mixed_fields",
    "revision_mixed_items",
)


def test_recover45_real_packet_citations_satisfy_contract(recover27_packet, release, monkeypatch):
    session, payload, remaining = recover27_packet
    envelope = json.loads(payload)
    # The real release cites the whole contract: lowercase 40-hex commit, exact
    # positive line and revision, lowercase 64-hex section digest, no path.
    root = release[0]["root"]
    head = subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"]).decode().strip()
    seen = set()
    for name in _RECOVER45_FIELDS:
        for item in envelope["blocks"][name]["items"]:
            citation = item["citation"]
            assert citation["verification"] == "git_line_match" and item["text"].strip()
            assert "path" not in item and "path" not in citation
            assert citation["commit"] == head and len(head) == 40
            assert type(citation["line"]) is int and citation["line"] > 0
            assert type(citation["source_revision"]) is int and citation["source_revision"] > 0
            assert len(citation["section_sha256"]) == 64 and citation["section_sha256"].islower()
            seen.add((citation["commit"], citation["source_revision"]))
    assert len(seen) == 1

    def engine(config, *, required_fields, total, reserved, count, cancel):
        return payload, remaining

    monkeypatch.setattr(host_pack, "compose_required", engine, raising=False)

    def forbidden(data):
        raise AssertionError("the SDK boundary must never meter")

    cancel = threading.Event()
    result = context.recover_required(
        session, required_fields=_RECOVER45_FIELDS, total=16000, reserved=0, count=forbidden, cancel=cancel
    )
    assert result == dict(state="ready", packet=payload, remaining=remaining)
    assert type(result) is dict and set(result) == {"state", "packet", "remaining"}
    assert result["packet"] is payload and not cancel.is_set()
    # Cancellation before the engine still wins over an otherwise ready reply.
    cancel.set()
    assert (
        context.recover_required(
            session, required_fields=_RECOVER45_FIELDS, total=16000, reserved=0, count=forbidden, cancel=cancel
        )
        == _STOPPED
    )
    cancel.clear()

    # The boundary cannot certify HEAD: any exact lowercase 40/64-hex commit
    # and any exact positive revision shared by the whole set are accepted.
    for commit in ("f" * 40, "0" * 64):
        for revision in (1, 2**63 - 1):
            edited = json.loads(payload)
            for name in _RECOVER45_FIELDS:
                for item in edited["blocks"][name]["items"]:
                    item["citation"].update(commit=commit, source_revision=revision)
            candidate = json.dumps(edited, ensure_ascii=False, separators=(",", ":")).encode()
            monkeypatch.setattr(
                host_pack, "compose_required", lambda *a, c=candidate, **k: (c, remaining), raising=False
            )
            outcome = context.recover_required(
                session, required_fields=_RECOVER45_FIELDS, total=16000, reserved=0, count=forbidden, cancel=cancel
            )
            assert outcome == dict(state="ready", packet=candidate, remaining=remaining), (commit, revision)


@pytest.mark.parametrize("case", _RECOVER45_CASES)
def test_recover45_corrupt_citations_are_unavailable(recover27_packet, monkeypatch, case):
    session, payload, remaining = recover27_packet

    # Every corrupt reply is derived from the real canonical packet only.
    def goal(obj):
        return obj["blocks"]["goal"]["items"][0]

    def constraint(obj):
        return obj["blocks"]["constraint"]["items"][0]

    def cite(row, **changes):
        row["citation"].update(changes)

    def edit(change):
        obj = json.loads(payload)
        change(obj)
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()

    def second_item(change):
        def apply(obj):
            obj["blocks"]["goal"]["items"].append(dict(goal(obj), citation=dict(goal(obj)["citation"])))
            change(obj["blocks"]["goal"]["items"][1])

        return apply

    edits = {
        "item_path": lambda: edit(lambda obj: goal(obj).update(path="spec.md")),
        "citation_path": lambda: edit(lambda obj: cite(goal(obj), path="spec.md")),
        "commit_missing": lambda: edit(lambda obj: goal(obj)["citation"].pop("commit")),
        "commit_upper": lambda: edit(lambda obj: cite(goal(obj), commit="A" * 40)),
        "commit_short": lambda: edit(lambda obj: cite(goal(obj), commit="a" * 39)),
        "commit_long": lambda: edit(lambda obj: cite(goal(obj), commit="a" * 41)),
        "commit_nonhex": lambda: edit(lambda obj: cite(goal(obj), commit="g" * 40)),
        "commit_int": lambda: edit(lambda obj: cite(goal(obj), commit=5)),
        "line_missing": lambda: edit(lambda obj: goal(obj)["citation"].pop("line")),
        "line_zero": lambda: edit(lambda obj: cite(goal(obj), line=0)),
        "line_negative": lambda: edit(lambda obj: cite(goal(obj), line=-1)),
        "line_bool": lambda: edit(lambda obj: cite(goal(obj), line=True)),
        "line_float": lambda: edit(lambda obj: cite(goal(obj), line=2.0)),
        "line_str": lambda: edit(lambda obj: cite(goal(obj), line="2")),
        "line_huge": lambda: edit(lambda obj: cite(goal(obj), line=2**63)),
        "revision_missing": lambda: edit(lambda obj: goal(obj)["citation"].pop("source_revision")),
        "revision_zero": lambda: edit(lambda obj: cite(goal(obj), source_revision=0)),
        "revision_bool": lambda: edit(lambda obj: cite(goal(obj), source_revision=True)),
        "revision_float": lambda: edit(lambda obj: cite(goal(obj), source_revision=1.0)),
        "revision_huge": lambda: edit(lambda obj: cite(goal(obj), source_revision=2**63)),
        "sha_missing": lambda: edit(lambda obj: goal(obj)["citation"].pop("section_sha256")),
        "sha_upper": lambda: edit(lambda obj: cite(goal(obj), section_sha256="F" * 64)),
        "sha_short": lambda: edit(lambda obj: cite(goal(obj), section_sha256="a" * 63)),
        "sha_nonhex": lambda: edit(lambda obj: cite(goal(obj), section_sha256="z" * 64)),
        "sha_int": lambda: edit(lambda obj: cite(goal(obj), section_sha256=0)),
        "commit_mixed_fields": lambda: edit(lambda obj: cite(constraint(obj), commit="b" * 40)),
        "commit_mixed_items": lambda: edit(second_item(lambda row: cite(row, commit="b" * 40))),
        "revision_mixed_fields": lambda: edit(lambda obj: cite(constraint(obj), source_revision=2)),
        "revision_mixed_items": lambda: edit(second_item(lambda row: cite(row, source_revision=2))),
    }
    assert tuple(edits) == _RECOVER45_CASES
    candidate = edits[case]()
    # Fault injection really changed the real packet; the corruption is not a no-op.
    assert candidate != payload, case
    metered = []

    def count(data):
        metered.append(data)
        return len(data)

    monkeypatch.setattr(host_pack, "compose_required", lambda *a, **k: (candidate, remaining), raising=False)
    outcome = context.recover_required(
        session, required_fields=_RECOVER45_FIELDS, total=16000, reserved=0, count=count, cancel=threading.Event()
    )
    assert outcome == _UNAVAILABLE and type(outcome) is dict, case
    assert "packet" not in outcome and "remaining" not in outcome and session not in repr(outcome), case
    # The boundary never meters: no count call, no data carried.
    assert not metered, case


# JOIN-27: the real engine (host_pack.compose_required) behind the real SDK
# wrapper (ops.context.recover_required), on a real release. Nothing is patched.
def test_join27_required(args, release):
    _, path, publish = release
    session = run(*args, *publish())["session"]
    cancel = threading.Event()
    total, reserved = 32000, 512
    fields = ("goal", "constraint")

    def recover(**changes):
        values = dict(required_fields=fields, total=total, reserved=reserved, count=len, cancel=cancel)
        values.update(changes)
        return context.recover_required(session, **values)

    def failure(result, state, action):
        assert result == dict(state=state, next_action=action) and type(result) is dict
        assert "packet" not in result and session not in repr(result) and str(path) not in repr(result)

    # Authorized handoff carrying the whole requirement under budget.
    result = recover()
    assert result["state"] == "ready"
    assert type(result) is dict and set(result) == {"state", "packet", "remaining"}
    packet = result["packet"]
    assert type(packet) is bytes and 0 < len(packet) <= 65536
    # count is len, so the budget must reconcile exactly with the chosen bytes.
    assert type(result["remaining"]) is int and result["remaining"] == total - reserved - len(packet)
    envelope = json.loads(packet)
    assert envelope["purpose"] == "handoff"
    assert envelope["read_only"] is True and envelope["recheck_before_action"] is True
    head = subprocess.check_output(["git", "-C", args[2], "rev-parse", "HEAD"]).decode().strip()
    blocks = envelope["blocks"]
    for name in fields:
        field = blocks[name]
        assert field["state"] == "known" and field["items"]
        for item in field["items"]:
            citation = item["citation"]
            assert citation["verification"] == "git_line_match" and citation["commit"] == head
            assert "path" not in item and "path" not in citation
    assert blocks["goal"]["items"][0]["text"] == "Make deployments reversible."
    assert blocks["constraint"]["items"][0]["citation"]["line"] == 3
    checkpoint = blocks["checkpoint"]
    assert checkpoint["completed"] == "begin" and checkpoint["next_step"] == "implement"
    # The start-time "unverified" label is not an approved decision: nothing is carried.
    assert checkpoint["decision"] is None
    assert set(fields) <= set(envelope["order"]) and not set(fields) & set(envelope["omitted"])
    assert not cancel.is_set()
    # The same authority yields the same bytes again.
    assert recover() == result

    # The release carries no known risk: actionable evidence review, no packet.
    failure(recover(required_fields=("goal", "risk")), "missing_evidence", "review_sources")
    # Complete coverage that cannot fit: actionable budget review, no packet.
    failure(recover(total=1, reserved=0), "over_budget", "review_budget")

    # Cancellation before the engine and during metering both stop.
    cancel.set()
    failure(recover(), "cancelled", "stop")
    cancel.clear()
    calls = []

    def meter(data):
        calls.append(data)
        cancel.set()
        return len(data)

    failure(recover(count=meter), "cancelled", "stop")
    assert len(calls) == 1 and cancel.is_set()
    cancel.clear()
    assert recover() == result

    # Revocation during metering: the pinned approval file disappears. Loss of
    # authority outranks every other result, before and after this call.
    def revoke(data):
        calls.append(data)
        path.unlink()
        return len(data)

    calls.clear()
    failure(recover(count=revoke), "unavailable", "recheck_access")
    assert not path.exists()
    failure(recover(), "unavailable", "recheck_access")


# JOIN-45: the real engine behind the real SDK wrapper on a real release. Only
# the variant generator is wrapped: every variant then cites one uniform,
# contract-valid source revision that is not the approved catalog revision.
# Validation and the grant stay real, so both offline boundaries see the same
# corrupt reply and neither may accept it.
def test_join45_revision(args, release, monkeypatch):
    _, path, publish = release
    session = run(*args, *publish())["session"]
    cancel = threading.Event()
    total, reserved = 32000, 512
    fields = ("goal", "constraint")

    def recover(count):
        return context.recover_required(
            session, required_fields=fields, total=total, reserved=reserved, count=count, cancel=cancel
        )

    def failure(result, state, action):
        assert result == dict(state=state, next_action=action) and type(result) is dict
        assert "packet" not in result and "remaining" not in result
        assert session not in repr(result) and str(path) not in repr(result)

    # Real good recovery: the real engine cited the approved catalog revision.
    result = recover(len)
    assert result["state"] == "ready" and set(result) == {"state", "packet", "remaining"}
    assert recover(len) == result and not cancel.is_set()
    revisions = {
        item["citation"]["source_revision"]
        for name in fields
        for item in json.loads(result["packet"])["blocks"][name]["items"]
    }
    assert len(revisions) == 1
    revision = revisions.pop()
    assert type(revision) is int and 0 < revision < 2**63
    # Exact positive int below 2**63: the wrong reply breaks no shape rule,
    # only the equality with the live catalog revision.
    wrong = revision + 1 if revision < 2**63 - 1 else revision - 1

    def canonical(envelope):
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()

    real_variants = host_pack._variants
    offered = []

    def restamp(bridge, purpose, report, *, optimize=False):
        for payload in real_variants(bridge, purpose, report, optimize=optimize):
            envelope = json.loads(payload)
            # Canonical bytes are preserved: the unedited envelope reproduces
            # the real bytes, and restoring the revision reproduces them again.
            same = canonical(envelope) == payload
            for name in fields:
                for item in envelope["blocks"].get(name, {}).get("items", ()):
                    item["citation"]["source_revision"] = wrong
            candidate = canonical(envelope)
            restored = json.loads(candidate)
            for name in fields:
                for item in restored["blocks"].get(name, {}).get("items", ()):
                    item["citation"]["source_revision"] = revision
            offered.append((payload, candidate, same, canonical(restored) == payload))
            yield candidate

    monkeypatch.setattr(host_pack, "_variants", restamp)
    metered = []

    def count(data):
        metered.append(data)
        return len(data)

    outcome = recover(count)
    # Decisive: a uniform wrong revision is an evidence gap. It is never a
    # packet, and never "unavailable": the grant is intact and the shape valid.
    assert outcome["state"] == "missing_evidence"
    failure(outcome, "missing_evidence", "review_sources")
    # The fault injection ran on every real variant and changed only the revision.
    assert offered and all(same and back for _, _, same, back in offered)
    assert all(before != after for before, after, _, _ in offered)
    assert all(
        {item["citation"]["source_revision"] for name in fields for item in json.loads(after)["blocks"][name]["items"]}
        == {wrong}
        for _, after, _, _ in offered
    )
    # Invalid variants are never metered and nothing is carried.
    assert not metered and not cancel.is_set() and path.exists()
    # Neither validation nor the grant was patched: the real revision recovers again.
    monkeypatch.undo()
    assert recover(len) == result
