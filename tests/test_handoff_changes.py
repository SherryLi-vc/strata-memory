import subprocess
from pathlib import Path

import pytest

from strata_memory.ops import handoff, handoff_changes
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_handoff_exit import interrupted as interrupted
from tests.test_host_release import release as release
from tests.test_project_view import project as project


def git(root, *cmd):
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=A",
            "-c",
            "user.email=a@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *cmd,
        ],
        cwd=root,
        check=True,
    )


def update(args, *extra):
    session = run(*args, *extra)["session"]
    file = Path(args[2]) / "main.py"
    file.write_text("def sample(new_input): return new_input")
    return ["--session", session], file


@pytest.mark.parametrize("advance", [False, True])
def test_review(args, monkeypatch, advance):
    flags, file = update(args)
    if advance:
        git(file.parent, "commit", "-am", "external")
        file.write_text(file.read_text() + "\n# keep this local note")
    review = run("changes", *flags)
    assert review == run("changes", "--state", args[4])
    assert review["changes"]["direct"] == ["api"] and review["interval"] == "unknown"
    assert review["worktree"]["api"]["worktree"] == "differs_from_index"
    assert "new_input" not in str(review)
    if advance:
        assert review["changes"]["committed"] == ["api"]
    params = ["next", *flags, "--approve-transfer", "--refresh-sha256", review["review_sha256"], "--edit", "api"]
    current = file.read_bytes()
    new = run(*params)
    assert new["sequence"] == 2 and file.read_bytes() == current
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    packet = run(
        "inspect", "--session", new["session"], "--host", "codex", "--o200k-file", new["session"], "--total", "32000"
    )["packet"]
    assert packet["blocks"]["checkpoint"]["recovery"]["interval"] == "unknown"
    assert packet["blocks"]["checkpoint"]["completed"] == "workspace_changed"
    with pytest.raises(ValueError):
        run(*params)


def test_drift(args):
    flags, file = update(args)
    approval = run("changes", *flags)["review_sha256"]
    git(file.parent, "add", "main.py")
    with pytest.raises(ValueError):
        run("next", *flags, "--approve-transfer", "--refresh-sha256", approval)
    assert run("changes", *flags)["review_sha256"] != approval
    git(file.parent, "switch", "-c", "other")
    with pytest.raises(ValueError):
        run("changes", *flags)


def test_preserve_identity(args, intake):
    flags, _ = update(args, *intake[0])
    approval = run("changes", *flags)["review_sha256"]
    params = ["next", *flags, "--approve-transfer", "--refresh-sha256", approval]
    with pytest.raises(ValueError):
        run(*params)
    assert run(*params, *intake[0])["sequence"] == 2


def test_exact_retry_after_publication_failure(args, monkeypatch):
    flags, _ = update(args)
    before = run("changes", *flags)
    params = ["next", *flags, "--approve-transfer", "--refresh-sha256", before["review_sha256"]]

    def fail(*a, **kw):
        raise ValueError

    with monkeypatch.context() as m:
        m.setattr(handoff, "transfer", fail)
        with pytest.raises(ValueError):
            run(*params)
    assert run("changes", *flags) == before
    result = run("resume", "--repo", args[2], "--project", "demo", "--states", str(Path(args[4]).parent))
    assert result["checkpoint_state"] == "transfer_pending"
    assert run(*params)["sequence"] == 2


def test_already_dispatched(interrupted):
    flags, _ = interrupted(None)
    with pytest.raises(ValueError):
        run("changes", *flags)


def test_old_launch_cannot_claim_after_review(args, monkeypatch):
    flags = ["--session", run(*args)["session"]]
    controller = Path(args[4]).parent
    exe = controller / "claude"
    exe.write_text("inert")
    exe.chmod(0o700)
    old = handoff.supervisor._selection
    checked = []

    def selection(*a, **kw):
        result = old(*a, **kw)
        file = Path(args[2]) / "main.py"
        file.write_text("def sample(): return 45")
        approval = run("changes", *flags)["review_sha256"]

        def fail(*a, **kw):
            raise ValueError

        monkeypatch.setattr(handoff, "transfer", fail)
        with pytest.raises(ValueError):
            run("next", *flags, "--approve-transfer", "--refresh-sha256", approval)
        checked.append(True)
        return result

    monkeypatch.setattr(handoff.supervisor, "_selection", selection)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    monkeypatch.setattr(handoff, "_foreground", lambda *_: pytest.fail("unexpected launch"))
    result = run(
        "run",
        *flags,
        "--host",
        "claude-code",
        "--o200k-file",
        str(exe),
        "--executable",
        str(exe),
        "--approve-launch",
        "--total",
        "32000",
    )
    assert checked and result["state"] == "unavailable"
    assert run("changes", *flags)["state"] == "workspace_review"


def test_reapproved_goal_only(args, release, monkeypatch):
    import json

    from tests.test_host_release import sha

    obj, old, publish = release
    original = publish()
    session = run(*args, *original)["session"]
    repo = Path(args[2])
    new = b"private neighbor\nRecheck deployment before restart.\nLocal edits only.\n"
    (repo / "spec.md").write_bytes(new)
    git(repo, "commit", "-m", "revise goal", "--", "spec.md")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    approval = run("changes", "--session", session)["review_sha256"]
    params = ["next", "--session", session, "--refresh-sha256", approval, "--approve-transfer"]
    with pytest.raises(ValueError):
        run(*params, *original)
    obj["git_sources"]["revision"] = 2
    obj["facts"] = obj["facts"][:1]
    row = obj["facts"][0]
    row["digest"] = sha(new)
    row["evidence"].update(commit=head, section_sha256=sha(new.splitlines(keepends=True)[1]))
    row["evidence"]["section"]["blob_sha256"] = sha(new)
    manifest = old.with_name("second.json")
    manifest.write_text(json.dumps(obj))
    manifest.chmod(0o600)
    result = run(*params, "--source-release", str(manifest), "--release-sha256", sha(manifest.read_bytes()))
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    preview = run(
        "inspect", "--session", result["session"], "--host", "codex", "--o200k-file", str(old), "--total", "32000"
    )
    (goal,) = preview["packet"]["blocks"]["goal"]["items"]
    assert goal["text"] == "Recheck deployment before restart."
    assert goal["citation"]["commit"] == head
    assert "Local edits only" not in str(preview) and "private neighbor" not in str(preview)


def test_advance_then_save_exit_and_cleanup(args, monkeypatch):
    import json
    import sqlite3

    from strata_memory.application.host_pack_server import _Delivery

    flags, file = update(args)
    git(file.parent, "commit", "-am", "upgrade")
    approval = run("changes", *flags)["review_sha256"]
    new = run("next", *flags, "--approve-transfer", "--refresh-sha256", approval)
    exe = Path(args[4]).parent / "claude"
    exe.write_text("inert")
    exe.chmod(0o700)
    calls = []

    def launch(exe, kind, argv, *a):
        agent = _Delivery(*json.loads(argv[2])["mcpServers"]["strata"]["args"][-5:])
        agent.recovery_context()
        assert agent.save_checkpoint("done", "verify", "pending")["state"] == "new"
        calls.append(True)
        return subprocess.CompletedProcess([], 0)

    monkeypatch.setattr(handoff, "_foreground", launch)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    for sequence in (3, 4):
        params = [
            "run",
            "--session",
            new["session"],
            "--host",
            "claude-code",
            "--o200k-file",
            str(exe),
            "--executable",
            str(exe),
            "--approve-launch",
            "--total",
            "32000",
        ]
        result = run(*params)
        assert result["state"] == "recorded" and result["sequence"] == sequence
        assert run(*params) == result
        assert len(calls) == sequence - 2
        db = sqlite3.connect(Path(args[4]) / "journal.sqlite")
        try:
            assert [r[0] for r in db.execute("select seq from checkpoint_index_v1 order by seq")] == (
                [1, 2, 3] if sequence == 3 else [3, 4]
            )
        finally:
            db.close()
        new = run("next", "--session", new["session"], "--approve-transfer")


def merge_case(args, kind):
    repo = Path(args[2])
    git(repo, "commit", "-qam", "first")
    git(repo, "branch", "before")
    git(repo, "commit", "-q", "--allow-empty", "-m", "baseline")
    session = run(*args)["session"]
    git(repo, "switch", "-qc", "private-side", "before" if kind == "early" else "HEAD")
    if kind == "gap":
        git(repo, "rm", "-q", "main.py")
    else:
        (repo / "main.py").write_text("def sample(flag): pass")
    git(repo, "commit", "-qam", "unpublished title")
    git(repo, "revert", "--no-edit", "HEAD")
    git(repo, "switch", "-q", "-")
    git(repo, "commit", "-q", "--allow-empty", "-m", "other")
    git(repo, "merge", "-q", "--no-ff", "-m", "merged", "private-side")
    return ["--session", session]


def test_merge_review(args, monkeypatch):
    flags = merge_case(args, "reverted")
    with pytest.raises(ValueError):
        run("changes", *flags)
    review = run("changes", *flags, "--include-merges")
    assert review["changes"]["basis"] == "all_parents_forward"
    assert review["changes"]["committed"] == ["api"] and review["changes"]["workspace"] == []
    assert "private-side" not in str(review) and "unpublished" not in str(review)
    rotate = ["next", *flags, "--approve-transfer", "--refresh-sha256", review["review_sha256"]]
    with pytest.raises(ValueError):
        run(*rotate)
    path = run(*rotate, "--include-merges")["session"]
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)
    blocks = run("inspect", "--session", path, "--host", "codex", "--o200k-file", path, "--total", "32000")["packet"][
        "blocks"
    ]
    assert blocks["previous_change"]["changes"] == review["changes"]


@pytest.mark.parametrize("kind", ["gap", "early"])
def test_merge_incomplete(args, kind):
    flags = merge_case(args, kind)
    with pytest.raises(ValueError):
        run("changes", *flags, "--include-merges")


def test_merge_stale(args):
    flags = merge_case(args, "reverted")
    digest = run("changes", *flags, "--include-merges")["review_sha256"]
    (Path(args[2]) / "main.py").write_text("pass")
    with pytest.raises(ValueError):
        run("next", *flags, "--approve-transfer", "--include-merges", "--refresh-sha256", digest)
    assert run("status", *flags)["state"] == "not_started"


@pytest.mark.parametrize("kind", ["shallow", "over", "limit"])
def test_all_parent_boundaries(args, kind):
    root = Path(args[2])
    path = run(*args)["session"]
    for _ in range(17 if kind == "over" else 16 if kind == "limit" else 1):
        git(root, "commit", "-q", "--allow-empty", "-m", "advance")
    if kind == "shallow":
        boundary = subprocess.check_output(["git", "rev-parse", "HEAD~1"], cwd=root)
        (root / ".git" / "shallow").write_bytes(boundary)
    query = ["changes", "--session", path, "--include-merges"]
    if kind == "limit":
        assert run(*query)["changes"]["committed"] == []
    else:
        with pytest.raises(ValueError):
            run(*query)


# UX-DELIVERY-37: local SDK operator alerts over DELTA-DELIVERY-37 (SOLO stubs).
_RESET = {"state": "reset", "next_action": "discard_and_reauthorize"}
_CURRENT = {"state": "current", "next_action": "none"}


def _token(char="a"):
    return char * 64


def _stub_delta(monkeypatch, delivery, acknowledge=None):
    """Replace the absent upstream entry points and record every call."""
    from strata_memory.application import host_delta

    calls = []

    def run_delivery(config, consumer, *, mode="poll", expected=None):
        calls.append(("delivery", config, consumer, mode, expected))
        if isinstance(delivery, BaseException):
            raise delivery
        return delivery(config, consumer, mode=mode, expected=expected) if callable(delivery) else delivery

    def run_acknowledge(config, consumer, token):
        calls.append(("acknowledge", config, consumer, token))
        if isinstance(acknowledge, BaseException):
            raise acknowledge
        return acknowledge(config, consumer, token) if callable(acknowledge) else acknowledge

    monkeypatch.setattr(host_delta, "delivery", run_delivery, raising=False)
    monkeypatch.setattr(host_delta, "acknowledge", run_acknowledge, raising=False)
    return calls


def _page(state="pending", **extra):
    return dict(
        {"state": state, "token": _token(), "through": 7, "more": True, "alerts": ["changes", "confirm"]}, **extra
    )


def test_notification_realistic_pages_over_live_cursor(project, monkeypatch):
    from strata_memory.application import host_delta
    from tests.test_project_view import _handoff

    rotate, pin = _handoff(project)
    path, pin = rotate(pin)

    def delivery(config, consumer, *, mode, expected):
        if mode == "expire":
            return {"state": "reset"}
        raw = host_delta.poll(config, consumer) if mode == "poll" else host_delta.rebuild(config, consumer)
        if raw["state"] in ("current", "reset"):
            return {"state": raw["state"]}
        alerts = ["changes"]
        if raw.get("tests"):
            alerts[1:1] = ["test_failed" if any(v == "failed" for v in raw["tests"].values()) else "test_passed"]
        return dict(
            state="pending",
            token=raw["token"],
            through=raw["changes"][-1]["sequence"],
            more=raw["more"],
            alerts=[*alerts, "confirm"],
        )

    calls = _stub_delta(monkeypatch, delivery, host_delta.acknowledge)
    first = handoff_changes.notifications(path, "client")
    assert first == dict(
        state="pending",
        token=first["token"],
        through=1,
        more=False,
        alerts=["changes", "confirm"],
        next_action="confirm_after_read",
    )
    assert handoff_changes.notifications(path, "client", expected=first["token"]) == first
    assert handoff_changes.notifications(path, "client", mode="expire") == _RESET
    assert handoff_changes.notifications(path, "client", mode="rebuild") == _RESET
    other = handoff_changes.notifications(path, "operator-2")
    assert other["state"] == "pending" and other["token"] != first["token"]
    # A token confirmed by nobody yet but not the one expected is still stale.
    assert handoff_changes.notifications(path, "client", expected=other["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "client", token=first["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert calls[-1] == ("acknowledge", path, "client", first["token"])
    assert handoff_changes.notifications(path, "client") == _CURRENT
    assert handoff_changes.notifications(path, "client", expected=first["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "client", token=first["token"], consumed=True) == {
        "state": "duplicate"
    }
    before = len(calls)
    assert handoff_changes.confirm_notification(path, "client", token=first["token"], consumed=False) == {
        "state": "reset"
    }
    assert len(calls) == before and handoff_changes.notifications(path, "client") == _CURRENT
    assert [c[3] for c in calls if c[0] == "delivery"] == [
        "poll",
        "poll",
        "expire",
        "rebuild",
        "poll",
        "poll",
        "poll",
        "poll",
        "poll",
    ]


def test_notification_rebuild_offers_only_a_confirmed_snapshot(monkeypatch):
    snapshot = _page("snapshot", through=1, more=False)
    calls = _stub_delta(monkeypatch, lambda config, consumer, mode, expected: snapshot)
    rebuild = dict(snapshot, next_action="confirm_after_read")
    assert handoff_changes.notifications("cfg", "client", mode="rebuild") == rebuild
    assert handoff_changes.notifications("cfg", "client", mode="rebuild", expected=_token()) == rebuild
    assert handoff_changes.notifications("cfg", "client", mode="rebuild", expected=_token("b")) == _RESET
    assert calls[-1] == ("delivery", "cfg", "client", "rebuild", _token("b"))
    assert handoff_changes.notifications("cfg", "client") == _RESET
    assert handoff_changes.notifications("cfg", "client", mode="expire") == _RESET
    pending = _page("pending", more=False)
    _stub_delta(monkeypatch, lambda config, consumer, mode, expected: pending)
    assert handoff_changes.notifications("cfg", "client", mode="poll") == dict(
        pending, next_action="confirm_after_read"
    )
    for mode in ("rebuild", "expire"):
        assert handoff_changes.notifications("cfg", "client", mode=mode) == _RESET


def test_notification_tests_only_page_has_no_through_and_no_more(monkeypatch):
    page = _page("pending", through=None, more=False, alerts=["test_passed", "confirm"])
    calls = _stub_delta(monkeypatch, lambda config, consumer, mode, expected: page)
    result = handoff_changes.notifications("cfg", "client")
    assert result == dict(page, next_action="confirm_after_read")
    assert calls == [("delivery", "cfg", "client", "poll", None)]
    for bad in (
        dict(page, through=0),
        dict(page, more=True),
        dict(page, alerts=["recovery", "test_failed", "confirm"]),
        dict(page, alerts=[]),
        dict(page, alerts=["test_passed"]),
    ):
        _stub_delta(monkeypatch, lambda config, consumer, mode, expected, bad=bad: bad)
        assert handoff_changes.notifications("cfg", "client") == _RESET


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        "pending",
        {"state": "pending"},
        dict(_page(), token=_token("A")),
        dict(_page(), token="a" * 63),
        dict(_page(), token=1),
        dict(_page(), through=True),
        dict(_page(), through=0),
        dict(_page(), through=-3),
        dict(_page(), through="7"),
        dict(_page(), through=None),
        dict(_page(), more=1),
        dict(_page(), more=None),
        dict(_page(), alerts="changes,confirm"),
        dict(_page(), alerts=("changes", "confirm")),
        dict(_page(), alerts=["changes", "changes", "confirm"]),
        dict(_page(), alerts=["confirm", "changes"]),
        dict(_page(), alerts=["test_passed", "recovery", "changes", "confirm"]),
        dict(_page(), alerts=["changes", "verify", "recovery", "confirm"]),
        dict(_page(), alerts=["changes", "renew"]),
        dict(_page(), alerts=["changes", "confirm", "verify"]),
        dict(_page(), alerts=["changes"]),
        dict(_page(), alerts=["changes", "confirm"], payload="secret"),
        dict(_page(), extra=1),
        dict(_page(), state="acknowledged"),
        {"state": "current", "token": _token()},
        {"state": "reset", "reason": "revoked"},
        {"state": "reset", "next_action": "none"},
    ],
)
def test_notification_rejects_malformed_upstream_pages(monkeypatch, bad):
    _stub_delta(monkeypatch, lambda config, consumer, mode, expected: bad)
    assert handoff_changes.notifications("cfg", "client") == _RESET
    assert handoff_changes.notifications("cfg", "client", mode="rebuild") == _RESET
    assert handoff_changes.notifications("cfg", "client", mode="expire") == _RESET
    _stub_delta(monkeypatch, lambda config, consumer, mode, expected: bad, {"state": "acknowledged"})
    assert handoff_changes.notifications("cfg", "client") == _RESET


def test_notification_current_and_reset_are_bare(monkeypatch):
    _calls = _stub_delta(monkeypatch, lambda config, consumer, mode, expected: {"state": "current"})
    assert handoff_changes.notifications("cfg", "client") == _CURRENT
    assert handoff_changes.notifications("cfg", "client", expected=_token()) == _RESET
    _stub_delta(monkeypatch, lambda config, consumer, mode, expected: {"state": "reset"})
    assert handoff_changes.notifications("cfg", "client") == _RESET
    assert handoff_changes.notifications("cfg", "client", mode="expire") == _RESET
    for result in (ValueError("RECHECK"), RuntimeError("boom"), OSError("x")):
        _stub_delta(monkeypatch, result, result)
        assert handoff_changes.notifications("cfg", "client") == _RESET
        assert handoff_changes.confirm_notification("cfg", "client", token=_token(), consumed=True) == {
            "state": "reset"
        }


def test_notification_bad_arguments_never_reach_upstream(monkeypatch):
    calls = _stub_delta(monkeypatch, lambda config, consumer, mode, expected: _page(), {"state": "acknowledged"})
    for consumer in ("", " ", "a\0b", 5, None, ["client"]):
        assert handoff_changes.notifications("cfg", consumer) == _RESET
        assert handoff_changes.confirm_notification("cfg", consumer, token=_token(), consumed=True) == {
            "state": "reset"
        }
    for mode in ("Poll", "poll ", "", None, "acknowledge", ["poll"], 1):
        assert handoff_changes.notifications("cfg", "client", mode=mode) == _RESET
    for expected in (_token("A"), "a" * 63, "a" * 65, "g" * 64, "", 7, [_token()], True):
        assert handoff_changes.notifications("cfg", "client", expected=expected) == _RESET
    for token in (_token("A"), "a" * 63, "g" * 64, "", 7, None, [_token()]):
        assert handoff_changes.confirm_notification("cfg", "client", token=token, consumed=True) == {"state": "reset"}
    for consumed in (False, 1, "true", None, [True]):
        assert handoff_changes.confirm_notification("cfg", "client", token=_token(), consumed=consumed) == {
            "state": "reset"
        }
    with pytest.raises(TypeError):
        handoff_changes.notifications("cfg", "client", mode="poll", expected=None, extra=1)
    with pytest.raises(TypeError):
        handoff_changes.confirm_notification("cfg", "client", token=_token())
    with pytest.raises(TypeError):
        handoff_changes.confirm_notification("cfg", "client", consumed=True)
    assert calls == []


def test_notification_absent_upstream_entry_points(monkeypatch):
    from strata_memory.application import host_delta

    monkeypatch.delattr(host_delta, "delivery", raising=False)
    monkeypatch.delattr(host_delta, "acknowledge", raising=False)
    assert handoff_changes.notifications("cfg", "client") == _RESET
    assert handoff_changes.confirm_notification("cfg", "client", token=_token(), consumed=True) == {"state": "reset"}


def test_confirm_notification_accepts_only_exact_upstream_states(monkeypatch):
    accepted = {"state": "acknowledged"}, {"state": "duplicate"}
    for result in accepted:
        upstream = dict(result)
        calls = _stub_delta(monkeypatch, None, upstream)
        confirmed = handoff_changes.confirm_notification("cfg", "client", token=_token("b"), consumed=True)
        assert confirmed == result and confirmed is not upstream
        confirmed["state"] = "tampered"
        assert upstream == result and calls == [("acknowledge", "cfg", "client", _token("b"))]
    for result in (
        {"state": "reset"},
        {"state": "Acknowledged"},
        {"state": "acknowledged", "token": _token()},
        {"state": "acknowledged", "extra": None},
        {},
        None,
        ["state"],
        "acknowledged",
    ):
        _stub_delta(monkeypatch, None, result)
        assert handoff_changes.confirm_notification("cfg", "client", token=_token(), consumed=True) == {
            "state": "reset"
        }


def test_notification_unknown_tests_only_page_is_valid(monkeypatch):
    # begin() reserves a test before finish(): no journal change, status unknown.
    unknown = _page("pending", through=None, more=False, alerts=["verify", "confirm"])
    calls = _stub_delta(monkeypatch, lambda config, consumer, mode, expected: unknown)
    assert handoff_changes.notifications("cfg", "client") == dict(unknown, next_action="confirm_after_read")
    assert handoff_changes.notifications("cfg", "client", expected=_token()) == dict(
        unknown, next_action="confirm_after_read"
    )
    assert calls[-1] == ("delivery", "cfg", "client", "poll", _token())
    for bad in (
        dict(unknown, through=1),
        dict(unknown, more=True),
        dict(unknown, alerts=["verify"]),
        dict(unknown, alerts=["verify", "verify", "confirm"]),
        dict(unknown, alerts=["verify", "test_passed", "confirm"], through=None),
    ):
        _stub_delta(monkeypatch, lambda config, consumer, mode, expected, bad=bad: bad)
        assert handoff_changes.notifications("cfg", "client") == _RESET


def test_notification_unknown_tests_only_page_over_live_cursor(project, monkeypatch):
    from strata_memory.application import host_delta
    from strata_memory.application.host_observations import begin
    from tests.test_project_view import _handoff

    rotate, pin = _handoff(project)
    path, pin = rotate(pin, actions=("testA",), environment="a" * 64)

    def alert(tests):
        # No label, value or path: only the worst coarse status of the page.
        if not tests:
            return []
        if "failed" in tests.values():
            return ["test_failed"]
        return ["verify"] if "unknown" in tests.values() else ["test_passed"]

    def delivery(config, consumer, *, mode, expected):
        if mode == "expire":
            return {"state": "reset"}
        raw = host_delta.poll(config, consumer) if mode == "poll" else host_delta.rebuild(config, consumer)
        if raw["state"] in ("current", "reset"):
            return {"state": raw["state"]}
        tests = raw.get("tests", {})
        return dict(
            state="pending",
            token=raw["token"],
            through=raw["changes"][-1]["sequence"] if raw["changes"] else None,
            more=raw["more"],
            alerts=[*(["changes"] if raw["changes"] else []), *alert(tests), "confirm"],
        )

    _calls = _stub_delta(monkeypatch, delivery, host_delta.acknowledge)
    first = handoff_changes.notifications(path, "client")
    assert first == dict(
        state="pending",
        token=first["token"],
        through=1,
        more=False,
        alerts=["changes", "verify", "confirm"],
        next_action="confirm_after_read",
    )
    assert handoff_changes.confirm_notification(path, "client", token=first["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.notifications(path, "client") == _CURRENT
    begin(path, "first", "testA")
    unknown = handoff_changes.notifications(path, "client")
    assert unknown == dict(
        state="pending",
        token=unknown["token"],
        through=None,
        more=False,
        alerts=["verify", "confirm"],
        next_action="confirm_after_read",
    )
    assert unknown["token"] != first["token"]
    assert handoff_changes.notifications(path, "client", expected=unknown["token"]) == unknown
    # The page is deliverable, so the operator can still acknowledge it.
    assert handoff_changes.confirm_notification(path, "client", token=unknown["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.notifications(path, "client") == _CURRENT
    assert "testA" not in str(first) + str(unknown)


def test_notification_current_only_from_plain_initial_poll(monkeypatch):
    # current is a complete answer only for a fresh poll without a belief.
    _stub_delta(monkeypatch, lambda config, consumer, mode, expected: {"state": "current"})
    assert handoff_changes.notifications("cfg", "client") == _CURRENT
    assert handoff_changes.notifications("cfg", "client", expected=_token()) == _RESET
    for mode in ("rebuild", "expire"):
        assert handoff_changes.notifications("cfg", "client", mode=mode) == _RESET

    # A str subclass, extra key or non-str state is not a plain current.
    class State(str):
        pass

    for bad in ({"state": State("current")}, {"state": "current", "changes": []}, {"state": True}, {"state": 1}):
        _stub_delta(monkeypatch, lambda config, consumer, mode, expected, bad=bad: bad)
        assert handoff_changes.notifications("cfg", "client") == _RESET


def test_notification_expire_with_expected_never_reaches_upstream(monkeypatch):
    calls = _stub_delta(monkeypatch, lambda config, consumer, mode, expected: {"state": "reset"})
    for expected in (_token(), _token("b"), "A" * 64, "", 7, [_token()]):
        assert handoff_changes.notifications("cfg", "client", mode="expire", expected=expected) == _RESET
    assert calls == []


def test_confirm_notification_requires_plain_exact_state(monkeypatch):
    class State(str):
        pass

    class Dict(dict):
        pass

    for bad in ({"state": State("acknowledged")}, Dict(state="duplicate")):
        _stub_delta(monkeypatch, None, bad)
        assert handoff_changes.confirm_notification("cfg", "client", token=_token(), consumed=True) == {
            "state": "reset"
        }


# JOIN-37: UX-DELIVERY-37 over DELTA-DELIVERY-37 on one real scoped cursor. No stubs.
def test_join37_offline(project):
    from strata_memory.application.host_grant import revoke_session
    from strata_memory.application.host_observations import begin, finish
    from tests.test_project_view import _done, _handoff

    rotate, pin = _handoff(project)
    path, pin = rotate(pin, actions=("check",), environment="a" * 64)
    reset_ui = {"state": "reset", "next_action": "discard_and_reauthorize"}
    current_ui = {"state": "current", "next_action": "none"}
    page_keys = {"state", "token", "through", "more", "alerts", "next_action"}
    pages = []

    def page(result, through, alerts):
        # Opaque page: lowercase 64-hex token, no payload, label or path.
        assert set(result) == page_keys and result["next_action"] == "confirm_after_read"
        token = result["token"]
        assert type(token) is str and len(token) == 64 and token == token.lower()
        assert all(c in "0123456789abcdef" for c in token)
        assert type(result["more"]) is bool and result["more"] is False
        assert result["through"] == through and result["alerts"] == alerts
        assert "check" not in str(result) and "api.py" not in str(result) and "goal.md" not in str(result)
        pages.append(token)
        return result

    first = handoff_changes.notifications(path, "A")
    assert first["state"] == "pending"
    page(first, 1, ["changes", "verify", "confirm"])
    assert handoff_changes.notifications(path, "A", expected=first["token"]) == first

    # B holds the same visible page under its own token; nobody else's belief matters.
    second = handoff_changes.notifications(path, "B")
    assert second["state"] == "pending"
    page(second, 1, ["changes", "verify", "confirm"])
    assert len(set(pages)) == 2
    assert handoff_changes.notifications(path, "A", expected=second["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "A", token=second["token"], consumed=True) == {"state": "reset"}
    assert handoff_changes.notifications(path, "A", expected=first["token"]) == first

    # A consumes once; the same token again is only a duplicate.
    assert handoff_changes.confirm_notification(path, "A", token=first["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.confirm_notification(path, "A", token=first["token"], consumed=True) == {
        "state": "duplicate"
    }
    assert handoff_changes.notifications(path, "A") == current_ui
    assert handoff_changes.notifications(path, "A", expected=first["token"]) == _RESET

    # Unconfirmed B replays the identical page until it consumes or the world changes.
    assert handoff_changes.notifications(path, "B") == second
    assert handoff_changes.notifications(path, "B", expected=second["token"]) == second

    assert finish(begin(path, "join37-failed", "check"), _done(1)) == "recorded"

    # C was offline: its first poll already carries the recorded failure.
    third = handoff_changes.notifications(path, "C")
    assert third["state"] == "pending"
    page(third, 1, ["changes", "test_failed", "confirm"])
    assert len(set(pages)) == 3
    assert handoff_changes.notifications(path, "C", expected=third["token"]) == third

    # B's older page is stale after the newer test change; its old ACK is no permission.
    assert handoff_changes.notifications(path, "B", expected=second["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "B", token=second["token"], consumed=True) == {"state": "reset"}
    fresh_b = handoff_changes.notifications(path, "B")
    assert fresh_b["state"] == "pending"
    page(fresh_b, 1, ["changes", "test_failed", "confirm"])
    assert handoff_changes.notifications(path, "B", expected=fresh_b["token"]) == fresh_b
    assert handoff_changes.confirm_notification(path, "B", token=fresh_b["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.notifications(path, "B") == current_ui

    # A is current on changes but must still see the fresh failed alert until acknowledged.
    failed = handoff_changes.notifications(path, "A")
    assert failed["state"] == "pending"
    page(failed, None, ["test_failed", "confirm"])
    assert handoff_changes.notifications(path, "A", expected=failed["token"]) == failed
    assert handoff_changes.confirm_notification(path, "A", token=failed["token"], consumed=False) == {"state": "reset"}
    assert handoff_changes.notifications(path, "A", expected=failed["token"]) == failed
    assert handoff_changes.confirm_notification(path, "A", token=failed["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.notifications(path, "A") == current_ui

    # Foreign tokens never confirm C's page; its own token still replays.
    assert handoff_changes.notifications(path, "C", expected=fresh_b["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "C", token=fresh_b["token"], consumed=True) == {"state": "reset"}
    assert handoff_changes.notifications(path, "C", expected=third["token"]) == third
    assert handoff_changes.confirm_notification(path, "C", token=third["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.notifications(path, "C") == current_ui

    # Explicit expiry: bare reset for poll, belief and old ACK; nothing auto-acknowledged.
    assert handoff_changes.notifications(path, "A", mode="expire") == reset_ui
    assert handoff_changes.notifications(path, "A") == reset_ui
    assert handoff_changes.notifications(path, "A", expected=failed["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "A", token=failed["token"], consumed=True) == {"state": "reset"}
    assert handoff_changes.notifications(path, "B") == current_ui and handoff_changes.notifications(path, "C") == (
        current_ui
    )

    # Fresh authorized rebuild offers one snapshot until it is confirmed.
    snapshot = handoff_changes.notifications(path, "A", mode="rebuild")
    assert snapshot["state"] == "snapshot"
    page(snapshot, 1, ["changes", "test_failed", "confirm"])
    assert handoff_changes.notifications(path, "A", mode="rebuild") == snapshot
    assert handoff_changes.notifications(path, "A", mode="rebuild", expected=snapshot["token"]) == snapshot
    assert handoff_changes.notifications(path, "A", expected=snapshot["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "A", token=snapshot["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.confirm_notification(path, "A", token=snapshot["token"], consumed=True) == {
        "state": "duplicate"
    }
    assert handoff_changes.notifications(path, "A") == current_ui

    # Renewal after a second expiry is a different snapshot, never the retired one.
    assert handoff_changes.notifications(path, "A", mode="expire") == reset_ui
    renewed = handoff_changes.notifications(path, "A", mode="rebuild")
    assert renewed["state"] == "snapshot" and renewed["token"] != snapshot["token"]
    assert handoff_changes.notifications(path, "A", mode="rebuild", expected=snapshot["token"]) == _RESET
    assert handoff_changes.confirm_notification(path, "A", token=renewed["token"], consumed=True) == {
        "state": "acknowledged"
    }
    assert handoff_changes.notifications(path, "A") == current_ui

    # Revocation collapses every consumer and mode to the same bare reset UI.
    revoke_session(project[1], pin)
    for consumer in ("A", "B", "C"):
        assert handoff_changes.notifications(path, consumer) == reset_ui
        assert handoff_changes.notifications(path, consumer, mode="rebuild") == reset_ui
        assert handoff_changes.notifications(path, consumer, mode="expire") == reset_ui
        assert handoff_changes.confirm_notification(path, consumer, token=renewed["token"], consumed=True) == {
            "state": "reset"
        }
    assert "test_failed" not in str(reset_ui) and "check" not in str(reset_ui)
