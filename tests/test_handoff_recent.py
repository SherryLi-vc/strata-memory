import json
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from strata_memory.application.host_bridge import _Bridge
from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run


def test_cold_recent(args, monkeypatch):
    session = run(*args)["session"]
    fake = Path(args[4]).parent / "claude"
    fake.write_text("inert")
    fake.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    seen = []

    def launch(exe, kind, options, *a):
        editor = _Delivery(*json.loads(options[2])["mcpServers"]["strata"]["args"][-5:])
        seen.append(json.loads(editor.recovery_context())["blocks"]["sync"])
        assert editor.save_checkpoint("work" + str(len(seen)), "verify", "private_decision")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    flags = ["--o200k-file", str(fake), "--total", "32000"]
    for i in range(2):
        current = ["--session", session]
        assert (
            run("run", *current, *flags, "--host", "claude-code", "--executable", str(fake), "--approve-launch")[
                "state"
            ]
            == "recorded"
        )
        saved = run("review-save", *current)
        opts = ["next", *current, "--approve-transfer", "--saved-sha256", saved["review_sha256"]]
        if i == 1:
            opts += ["--recent-steps", "1"]
        session = run(*opts)["session"]
    assert all("recent" not in s for s in seen)
    assert run("status", "--session", session)["recent_steps"] == 1

    def preview(name):
        return run("inspect", "--session", session, *flags, "--host", name)["packet"]["blocks"]

    cold = preview("codex")
    assert cold["checkpoint"]["completed"] == "work2"
    sync = cold["sync"]
    assert sync["state"] == "snapshot" and "private_decision" not in json.dumps(sync)
    assert sync["recent"] == dict(
        state="reported_history",
        steps=[dict(sequence=2, completed="work1", next_step="verify", grade="historical_report")],
    )
    assert preview("claude-code")["sync"]["recent"] == sync["recent"]
    with closing(_Bridge(session)._open()) as db, db:
        db.execute("UPDATE startup_receipts_v1 SET prefix=? WHERE consumed=1", ("0" * 64,))
    masked = preview("codex")
    assert masked["sync"]["recent"] == {"state": "unavailable"}
    assert "work1" not in json.dumps(masked)


@pytest.mark.parametrize("change", ["delete", "prefix", "visibility", "digest", "consumed", "event", "none"])
def test_exact_intermediate(change):
    import sqlite3

    from strata_memory.application.host_checkpoint import _hash
    from strata_memory.application.host_sync import _continuous

    rows = [(i, "key" + str(i), "d", "中文") for i in range(1, 6)]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE startup_receipts_v1(stream,consumed,event,visibility,prefix,digest)")
        for i in range(1, len(rows)):
            db.execute(
                "INSERT INTO startup_receipts_v1 VALUES(?,?,?,?,?,?)",
                ("s", i, rows[i][1], "allowed", _hash(rows[:i]), "f" * 64),
            )
        assert _continuous(db, "s", rows, 1, "allowed")
        if change == "delete":
            db.execute("DELETE FROM startup_receipts_v1 WHERE consumed=2")
        elif change != "none":
            # Fixed internal test enum, no user input.
            db.execute(
                f"UPDATE startup_receipts_v1 SET {change}=? WHERE consumed=2",
                (9 if change == "consumed" else "invalid",),
            )
        assert _continuous(db, "s", rows, 1, "allowed") is (change == "none")
        assert _continuous(db, "s", rows, 3, "allowed")
        assert not _continuous(db, "s", rows, 3, "different")
        assert not _continuous(db, "s", rows, 0, "allowed")


@pytest.mark.parametrize("n", ["-1", "0", "4", "one"])
def test_bad_count(n):
    with pytest.raises(SystemExit):
        handoff._parser().parse_args(["next", "--session", "/tmp/inert", "--approve-transfer", "--recent-steps", n])


# TASK-COLDUI-12: a grant that explicitly enables recent_steps may leave every requested row inside
# the delta changes. host_sync.attach then emits recent.state covered_by_delta with no count. The only
# count is the live grant's recent_steps, forwarded by the personal CLI to context_brief.render as the
# keyword-only recent_limit. The upstream host_pack.covered_labels (TASK-COVERED-12, absent until the
# supervisor merges it) owns every packet check and is stubbed here with raising=False.
_COLDUI12_WORD = {"en": "Earlier report", "zh": "早期自述"}
_COLDUI12_SOURCE = {"en": "Reported", "zh": "自述"}
_COLDUI12_HINT = {"en": "Earlier reports in full handoff packet", "zh": "早期步骤见完整交接包"}
_COLDUI12_SUFFIX = ((2, "work1", "verify"),)


def _coldui12_stub(monkeypatch, result):
    from strata_memory.application import host_pack

    calls = []

    def covered_labels(blocks, limit):
        calls.append((blocks, limit))
        return result

    monkeypatch.setattr(host_pack, "covered_labels", covered_labels, raising=False)
    return calls


def _coldui12_packet(recent=None, sync=None, interruption=None):
    """Sync-shaped A -> B -> A delta: #1 base, #2 historical, #3 reported current. Window covered."""
    point = dict(grade="reported", sequence=3, completed="work2", next_step="verify", decision="private_decision")
    if sync is None:
        sync = dict(
            state="delta",
            after=1,
            through=3,
            changes=[
                dict(sequence=2, completed="work1", next_step="verify", grade="historical_report"),
                dict(sequence=3, completed="work2", next_step="verify", grade="reported"),
            ],
            recent=recent if recent is not None else {"state": "covered_by_delta"},
        )
    blocks = dict(project={"module": "demo"}, checkpoint=point, sync=sync)
    if interruption is not None:
        blocks["interruption"] = interruption
    return {"blocks": blocks}


def _coldui12_rows(view):
    return [line for line in view.splitlines() if line.startswith(("#1 ", "#2 ", "#3 ", "#4 "))]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_task_coldui12_covered_by_delta_renders_only_the_granted_suffix(monkeypatch, language):
    import copy

    from strata_memory.ops.context_brief import render

    packet = _coldui12_packet()
    before = copy.deepcopy(packet)
    calls = _coldui12_stub(monkeypatch, _COLDUI12_SUFFIX)
    view = render(packet, language, recent_limit=1)
    # Exactly the authorized suffix from the helper, in the existing earlier-report line form, right
    # before the current checkpoint. Nothing is rebuilt from the delta rows and no decision is shown.
    assert _coldui12_rows(view) == [
        f'#2 {_COLDUI12_WORD[language]}  "work1" → "verify"',
        f'#3 {_COLDUI12_SOURCE[language]}  "work2" → "verify"',
    ]
    assert view.count('"work2"') == 1
    assert _COLDUI12_HINT[language] not in view and "private_decision" not in view
    assert calls == [(packet["blocks"], 1)] and calls[0][0] is packet["blocks"]
    assert packet == before


@pytest.mark.parametrize("language", ["en", "zh"])
def test_task_coldui12_keeps_generic_fallback_without_limit_or_helper(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    hint = _COLDUI12_HINT[language]
    current = [f'#3 {_COLDUI12_SOURCE[language]}  "work2" → "verify"']
    packet = _coldui12_packet()
    calls = _coldui12_stub(monkeypatch, _COLDUI12_SUFFIX)
    # No forwarded limit: the two-argument call is unchanged and no count is inferred from the packet.
    for view in (render(packet, language), render(packet, language, recent_limit=None)):
        assert hint in view and _coldui12_rows(view) == current
    # Only a plain int 1..3 from the trusted caller is an explicit limit.
    for limit in (0, 4, -1, True, False, "1", 1.0, (1,)):
        view = render(packet, language, recent_limit=limit)
        assert hint in view and _coldui12_rows(view) == current
    assert calls == []
    # Valid limit, helper absent: generic hint, no failure.
    monkeypatch.delattr(host_pack, "covered_labels", raising=False)
    view = render(packet, language, recent_limit=3)
    assert hint in view and _coldui12_rows(view) == current
    # Valid limit, helper rejects the projection: generic hint, no failure.
    calls = _coldui12_stub(monkeypatch, ())
    view = render(packet, language, recent_limit=2)
    assert hint in view and _coldui12_rows(view) == current and calls == [(packet["blocks"], 2)]
    # Interruption skips the whole checkpoint branch: no helper call, no timeline.
    view = render(_coldui12_packet(interruption={}), language, recent_limit=1)
    assert ("Unknown interruption" if language == "en" else "中断区间未知") in view
    assert _coldui12_rows(view) == [] and len(calls) == 1


@pytest.mark.parametrize("language", ["en", "zh"])
def test_task_coldui12_limit_never_redirects_snapshot_or_split_windows(monkeypatch, language):
    from strata_memory.application import host_pack
    from strata_memory.ops.context_brief import render

    covered_calls = _coldui12_stub(monkeypatch, _COLDUI12_SUFFIX)
    earlier = f'#2 {_COLDUI12_WORD[language]}  "work1" → "verify"'
    step = dict(sequence=2, completed="work1", next_step="verify", grade="historical_report")
    # 04 snapshot window: still recent_labels, never covered_labels.
    snapshot_calls = []

    def recent_labels(blocks):
        snapshot_calls.append(blocks)
        return _COLDUI12_SUFFIX

    monkeypatch.setattr(host_pack, "recent_labels", recent_labels, raising=False)
    snapshot = dict(
        state="snapshot", discard_previous=True, through=3, recent=dict(state="reported_history", steps=[step])
    )
    view = render(_coldui12_packet(sync=snapshot), language, recent_limit=1)
    assert _coldui12_rows(view)[0] == earlier and len(snapshot_calls) == 1
    # 11 split window: still returning_labels, never covered_labels.
    returning_calls = []

    def returning_labels(blocks):
        returning_calls.append(blocks)
        return _COLDUI12_SUFFIX

    monkeypatch.setattr(host_pack, "returning_labels", returning_labels, raising=False)
    view = render(_coldui12_packet(recent=dict(state="reported_history", steps=[step])), language, recent_limit=1)
    assert _coldui12_rows(view)[0] == earlier and len(returning_calls) == 1
    assert covered_calls == []


def test_task_coldui12_cli_forwards_only_the_live_grant_limit_to_brief(args, capsys, monkeypatch):
    session = run(*args)["session"]
    parent = Path(args[4]).parent
    fake = {}
    for name in ("claude", "codex"):
        fake[name] = parent / name
        fake[name].write_text("inert")
        fake[name].chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    seen = []

    def launch(exe, kind, options, *a):
        # Inert fake client: decode the Strata MCP arguments from the per-host argv shape only.
        # claude: --strict-mcp-config --mcp-config <json> ...; codex: -c command -c args=<json> ...
        config = (
            json.loads(options[2])["mcpServers"]["strata"]["args"]
            if kind == "claude"
            else json.loads(options[3].split("args=", 1)[1])
        )
        editor = _Delivery(*config[-5:])
        seen.append(json.loads(editor.recovery_context())["blocks"]["sync"])
        assert editor.save_checkpoint("work" + str(len(seen)), "verify", "private_decision")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    flags = ["--o200k-file", str(fake["claude"]), "--total", "32000"]
    hosts = ("claude-code", "codex")
    hint = _COLDUI12_HINT["en"]
    calls = _coldui12_stub(monkeypatch, _COLDUI12_SUFFIX)
    for i in range(2):
        current = ["--session", session]
        host = hosts[i]
        assert (
            run(
                "run",
                *current,
                *flags,
                "--host",
                host,
                "--executable",
                str(fake[host.removesuffix("-code")]),
                "--approve-launch",
            )["state"]
            == "recorded"
        )
        saved = run("review-save", *current)
        opts = ["next", *current, "--approve-transfer", "--saved-sha256", saved["review_sha256"]]
        if i == 1:
            opts += ["--recent-steps", "1"]
        session = run(*opts)["session"]
        if i == 0:
            # Caller without grant context: the live grant has no recent_steps, so even a covered
            # packet keeps the generic hint and no count is inferred from the packet.
            real = handoff.supervisor.preview

            def covered(*a, **k):
                view = real(*a, **k)
                view["packet"]["blocks"]["sync"]["recent"] = {"state": "covered_by_delta"}
                return view

            monkeypatch.setattr(handoff.supervisor, "preview", covered)
            handoff.main(["inspect", "--session", session, *flags, "--host", "claude-code", "--brief", "en"])
            out = capsys.readouterr().out
            # The current #2 checkpoint line (work1) stays; no earlier-report line and no helper call.
            assert hint in out and "_recent_limit" not in out
            assert _coldui12_rows(out) == ['#2 Reported  "work1" → "verify"']
            assert calls == []
            monkeypatch.setattr(handoff.supervisor, "preview", real)
    assert run("status", "--session", session)["recent_steps"] == 1
    # The returning host A finds its own older receipt behind B: the packet carries covered_by_delta
    # with no count. JSON output is unchanged and never carries the transient key.
    plain = run("inspect", "--session", session, *flags, "--host", "claude-code")
    assert plain["state"] == "inspected"
    assert plain["packet"]["blocks"]["sync"]["recent"] == {"state": "covered_by_delta"}
    assert "_recent_limit" not in plain and "_recent_limit" not in json.dumps(plain)
    assert calls == []
    # Personal CLI brief, both languages: only the live grant count reaches the renderer.
    for language, word in (("en", "Earlier report"), ("zh", "早期自述")):
        handoff.main(["inspect", "--session", session, *flags, "--host", "claude-code", "--brief", language])
        out = capsys.readouterr().out
        assert f'#2 {word}  "work1" → "verify"' in out and out.count("#2 ") == 1
        assert _COLDUI12_HINT["en"] not in out and _COLDUI12_HINT["zh"] not in out
        assert "_recent_limit" not in out and not out.lstrip().startswith("{")
        assert "private_decision" not in out
    assert [(blocks["checkpoint"]["completed"], limit) for blocks, limit in calls] == [("work2", 1)] * 2
    # Nested resume --brief forwards the same live grant through the personal CLI.
    resume = [
        "resume",
        "--task",
        "repair",
        "--session-id",
        Path(session).stem,
        "--project",
        "demo",
        "--states",
        str(parent),
        "--repo",
        args[2],
        "--host",
        "claude-code",
        *flags,
    ]
    # The same nested inspect without --brief stays JSON and never carries the transient key.
    nested = run(*resume)
    assert nested["state"] == "inspected" and "_recent_limit" not in json.dumps(nested)
    assert nested["packet"]["blocks"]["sync"]["recent"] == {"state": "covered_by_delta"} and len(calls) == 2
    handoff.main([*resume, "--brief", "zh"])
    out = capsys.readouterr().out
    assert '#2 早期自述  "work1" → "verify"' in out and "_recent_limit" not in out
    assert len(calls) == 3 and calls[-1][1] == 1
    assert all("recent" not in s for s in seen)


def test_join12_return(args, capsys, monkeypatch):
    """JOIN-12: the whole A -> B -> A path through the real personal CLI and the real projection.

    Host A (claude-code) saves and is reviewed into the next session; host B (codex) saves and is
    reviewed into the next session with the explicit --recent-steps 1 grant. Host A then returns and
    its own older receipt lies behind B, so every requested row is inside the delta and the packet
    emits covered_by_delta with no count. Nothing is mocked: the only count is the live grant carried
    by the personal CLI to the renderer, and host_pack.covered_labels decides what may be shown.
    """
    from strata_memory.application import host_pack

    projection = host_pack.covered_labels
    assert callable(projection)
    session = run(*args)["session"]
    parent = Path(args[4]).parent
    fake = {}
    for name in ("claude", "codex"):
        fake[name] = parent / name
        fake[name].write_text("inert")
        fake[name].chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    seen = []

    def launch(exe, kind, options, *a):
        # Inert fake client. Decode the Strata MCP arguments from the per-client argv shape only:
        # claude: --strict-mcp-config --mcp-config <json> ...; codex: -c command -c args=<json> ...
        spec = (
            json.loads(options[2])["mcpServers"]["strata"]["args"]
            if kind == "claude"
            else json.loads(options[3].split("=", 1)[1])
        )
        editor = _Delivery(*spec[-5:])
        seen.append((kind, json.loads(editor.recovery_context())["blocks"]))
        assert editor.save_checkpoint("work" + str(len(seen)), "verify", "private_decision")["state"] == "new"
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    flags = ["--o200k-file", str(fake["claude"]), "--total", "32000"]
    reviews = []
    for i, host in enumerate(("claude-code", "codex")):
        current = ["--session", session]
        assert (
            run(
                "run",
                *current,
                *flags,
                "--host",
                host,
                "--executable",
                str(fake[host.removesuffix("-code")]),
                "--approve-launch",
            )["state"]
            == "recorded"
        )
        saved = run("review-save", *current)
        reviews.append((saved["source_host"], saved["report"]))
        opts = ["next", *current, "--approve-transfer", "--saved-sha256", saved["review_sha256"]]
        if i == 1:
            opts += ["--recent-steps", "1"]
        session = run(*opts)["session"]
    # Both hosts' confirmed saves: A reported work1, B reported work2, each reviewed before transfer.
    assert [kind for kind, _ in seen] == ["claude", "codex"]
    assert [(host, report["completed"], report["next_step"]) for host, report in reviews] == [
        ("claude-code", "work1", "verify"),
        ("codex", "work2", "verify"),
    ]
    # The running clients held no grant, so their packets never carried a recent window.
    assert all("recent" not in blocks["sync"] for _, blocks in seen)
    assert run("status", "--session", session)["recent_steps"] == 1
    status = run("status", "--session", session)
    host_a = ["--session", session, *flags, "--host", "claude-code"]

    # JSON output is unchanged: the returning host's packet carries covered_by_delta and no count,
    # and never the transient key.
    plain = run("inspect", *host_a)
    assert plain["state"] == "inspected"
    sync = plain["packet"]["blocks"]["sync"]
    assert sync["state"] == "delta" and sync["recent"] == {"state": "covered_by_delta"}
    assert "_recent_limit" not in json.dumps(plain) and "recent_steps" not in sync
    # Decisive: the real CLI brief shows exactly the single authorized earlier report (host A's
    # confirmed save) followed by exactly one current row (host B's confirmed save).
    handoff.main(["inspect", *host_a, "--brief", "en"])
    out = capsys.readouterr().out
    assert _coldui12_rows(out) == [
        '#2 Earlier report  "work1" → "verify"',
        '#3 Reported  "work2" → "verify"',
    ]
    assert out.count("#3 ") == 1 and out.count('"work2"') == 1
    assert _COLDUI12_HINT["en"] not in out and _COLDUI12_HINT["zh"] not in out
    assert "private_decision" not in out and not out.lstrip().startswith("{")
    assert "_recent_limit" not in out
    handoff.main(["inspect", *host_a, "--brief", "zh"])
    out = capsys.readouterr().out
    assert _coldui12_rows(out) == [
        '#2 早期自述  "work1" → "verify"',
        '#3 自述  "work2" → "verify"',
    ]
    assert out.count("#3 ") == 1 and "private_decision" not in out and "_recent_limit" not in out

    # Nested resume --brief selects the same session by exact ID and forwards the same live grant.
    resume = [
        "resume",
        "--task",
        "repair",
        "--session-id",
        Path(session).stem,
        "--project",
        "demo",
        "--states",
        str(parent),
        "--repo",
        args[2],
        "--host",
        "claude-code",
        *flags,
    ]
    nested = run(*resume)
    assert nested["state"] == "inspected" and "_recent_limit" not in json.dumps(nested)
    assert nested["packet"] == plain["packet"]
    handoff.main([*resume, "--brief", "zh"])
    out = capsys.readouterr().out
    assert _coldui12_rows(out) == [
        '#2 早期自述  "work1" → "verify"',
        '#3 自述  "work2" → "verify"',
    ]
    assert out.count("#3 ") == 1 and "private_decision" not in out and "_recent_limit" not in out
    assert not out.lstrip().startswith("{")
    # Previews never launched or saved anything, the session is untouched, and the projection that
    # decided the slice is the real merged helper, never a stub.
    assert len(seen) == 2 and run("status", "--session", session) == status
    assert host_pack.covered_labels is projection
