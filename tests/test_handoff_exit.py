import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from strata_memory.application import host_checkpoint
from strata_memory.application.host_pack_server import _Delivery
from strata_memory.ops import handoff, handoff_exit
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import intake as intake
from tests.test_handoff_cli import run
from tests.test_host_bridge import host as host


@pytest.fixture
def interrupted(args, monkeypatch):
    file = Path(args[2]) / "main.py"
    exe = Path(args[4]).parent / "claude"
    exe.write_text("inert")
    exe.chmod(0o700)
    monkeypatch.setattr(handoff, "local_meter", lambda _: len)

    def invoke(code, save=False):
        session = run(*args, "--python-syntax", "api")["session"]

        def launch(exe, kind, argv, *a):
            agent = _Delivery(*json.loads(argv[2])["mcpServers"]["strata"]["args"][-5:])
            agent.recovery_context()
            file.write_text("def fix(): pass")
            if save:
                assert agent.save_checkpoint("fixed", "verify", "none")["state"] == "new"
            if code is None:
                raise OSError
            return subprocess.CompletedProcess([], code)

        monkeypatch.setattr(handoff, "_foreground", launch)
        opts = ["--session", session]
        event = run(
            "run",
            *opts,
            "--approve-python-syntax",
            "--host",
            "claude-code",
            "--o200k-file",
            str(exe),
            "--total",
            "32000",
            "--approve-launch",
            "--executable",
            str(exe),
        )
        assert event["state"] == (
            "in_doubt" if code is None else "recorded" if save and code == 0 else "review_required"
        )
        return opts, file

    return invoke


@pytest.mark.parametrize("code,save", [(0, False), (-9, False), (1, True)])
def test_continue_after_exit(interrupted, args, code, save):
    opts, file = interrupted(code, save)
    with pytest.raises(ValueError):
        run("review-save", *opts)
    review = run("recover", "--state", args[4])
    assert review["exit_code"] == code and review["changed"] == ["api"]
    assert "def fix" not in json.dumps(review)
    params = ["next", *opts, "--approve-transfer", "--recover-sha256", review["review_sha256"]]
    file.write_text("# stale")
    with pytest.raises(ValueError):
        run(*params)
    file.write_text("def fix(): pass")
    successor = run(*params)["session"]
    assert file.read_text() == "def fix(): pass"
    view = run("inspect", "--session", successor, "--host", "codex", "--o200k-file", str(file), "--total", "32000")
    point = view["packet"]["blocks"]["checkpoint"]
    assert point["sequence"] == 2 and point["completed"] == ("fixed" if save else "interrupted")
    if not save:
        assert point["recovery"]["interval"] == "unknown"
    with pytest.raises(ValueError):
        run(*params)


@pytest.mark.parametrize("code,save", [(None, False), (0, True)])
def test_wrong_terminal(interrupted, code, save):
    opts, _ = interrupted(code, save)
    with pytest.raises(ValueError):
        run("recover", *opts)


def test_stage_change_denied(interrupted):
    opts, file = interrupted(-9)
    subprocess.run(["git", "add", "main.py"], cwd=file.parent, check=True)
    with pytest.raises(ValueError):
        run("recover", *opts)


def test_failed_rotation_after_journal(interrupted, monkeypatch):
    opts, _ = interrupted(1)
    review = run("recover", *opts)
    params = ["next", *opts, "--approve-transfer", "--recover-sha256", review["review_sha256"]]
    with monkeypatch.context() as scoped:

        def fail(*a, **k):
            raise ValueError

        scoped.setattr(handoff, "transfer", fail)
        with pytest.raises(ValueError):
            run(*params)
    assert run("recover", *opts) == review
    assert run(*params)["sequence"] == 2


def test_forget_during_exit_review(args, interrupted, intake):
    flags, service, writer, _, mid, _ = intake
    args.extend(flags)
    opts, _ = interrupted(1)
    digest = run("recover", *opts)["review_sha256"]
    service.forget(writer.read_text(), {"memory_id": mid})
    with pytest.raises(ValueError):
        run("next", *opts, "--approve-transfer", "--recover-sha256", digest)
    with pytest.raises(ValueError):
        run("recover", *opts)


def test_concurrent_approval(interrupted):
    from concurrent.futures import ThreadPoolExecutor

    opts, _ = interrupted(-15)
    digest = run("recover", *opts)["review_sha256"]

    def approve(_):
        try:
            return run("next", *opts, "--approve-transfer", "--recover-sha256", digest)["sequence"]
        except ValueError:
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(approve, range(2))) == [0, 2]


def test_noneditable_change(args, interrupted):
    start = args.index("--edit")
    del args[start : start + 2]
    opts, _ = interrupted(1)
    with pytest.raises(ValueError):
        run("recover", *opts)


# UX-POINT-32 SOLO: the trusted capture_point/recover_point (POINT-LOG-32) is
# absent until the supervisor merges it, so only that late lookup is replaced.
# The grant directory, config bytes, pin and Git repository are real.


_POINT_KEYS = ["state", "continuous", "gaps", "files", "client", "step", "kind"]


def _point_lookup(monkeypatch, calls, *, capture=None, recover=None):
    """Replace only the late lookup; record exactly what the SDK passed."""

    for name, outcome in (("capture_point", capture), ("recover_point", recover)):
        if outcome is None:
            continue

        def lookup(*args, _name=name, _outcome=outcome, **kwargs):
            calls.append((_name, args, kwargs))
            if isinstance(_outcome, BaseException):
                raise _outcome
            return _outcome() if callable(_outcome) else _outcome

        monkeypatch.setattr(host_checkpoint, name, lookup, raising=False)


def _point_grant(host):
    path = host[1]("write", 0)
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def _point_files(path):
    return {p.name: p.read_bytes() for p in path.parent.iterdir()}


def _point_found(state, continuous, gaps, *, client=None, step=None, kind=None, files=1):
    return dict(zip(_POINT_KEYS, (state, continuous, gaps, files, client, step, kind)))


def _point_unavailable(result):
    assert result == {"state": "unavailable"}


def _point_untouched(path, spool, repo, before):
    assert _point_files(path) == before
    assert not spool.exists()
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, check=True).stdout == b""


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize("state", ["new", "replay"])
def test_point_checkpoint_returns_exact_capture(host, tmp_path, monkeypatch, client, state):
    repo, _ = host
    path, pin = _point_grant(host)
    before = _point_files(path)
    spool = tmp_path / "spool"
    calls = []
    _point_lookup(monkeypatch, calls, capture=lambda *a, **k: dict(state=state, sequence=7))
    result = handoff_exit.checkpoint(
        path, pin, spool=spool, client=client, event="ev-7", sequence=7, step="edit_api", kind="edit"
    )
    assert result == dict(state=state, sequence=7) and list(result) == ["state", "sequence"]
    # Exactly one late lookup with the identical objects the host supplied.
    assert calls == [
        (
            "capture_point",
            (path, pin),
            dict(spool=spool, client=client, event="ev-7", sequence=7, step="edit_api", kind="edit"),
        )
    ]
    assert calls[0][1][0] is path and calls[0][2]["spool"] is spool
    _point_untouched(path, spool, repo, before)


def test_point_checkpoint_string_config_passthrough(host, tmp_path, monkeypatch):
    path, pin = _point_grant(host)
    calls = []
    _point_lookup(monkeypatch, calls, capture=lambda *a, **k: {"sequence": 1, "state": "new"})
    spool = tmp_path / "spool"
    result = handoff_exit.checkpoint(
        str(path), pin, spool=spool, client="codex", event="E_1-x", sequence=1, step="t", kind="test_failed"
    )
    assert result == dict(state="new", sequence=1)
    assert calls[0][1] == (str(path), pin)
    assert calls[0][2] == dict(spool=spool, client="codex", event="E_1-x", sequence=1, step="t", kind="test_failed")


@pytest.mark.parametrize("client", ["claude", "codex"])
@pytest.mark.parametrize(
    "kind,action", [("test_failed", "inspect_failure"), ("edit", "inspect_workspace"), ("exit", "inspect_workspace")]
)
def test_point_restart_current_hint(host, tmp_path, monkeypatch, client, kind, action):
    repo, _ = host
    path, pin = _point_grant(host)
    before = _point_files(path)
    spool = tmp_path / "spool"
    calls = []
    found = _point_found("current", 3, (), client="codex", step="edit_api", kind=kind, files=1)
    _point_lookup(monkeypatch, calls, recover=lambda *a, **k: dict(found))
    result = handoff_exit.restart(path, pin, spool=spool, client=client, upper=3)
    assert result == dict(
        state="current",
        continuous=3,
        gaps=(),
        files=1,
        client="codex",
        step="edit_api",
        kind=kind,
        recipient=client,
        next_action=action,
    )
    assert list(result) == _POINT_KEYS + ["recipient", "next_action"]
    # The recipient client is the SDK's own label and is never forwarded.
    assert calls == [("recover_point", (path, pin), dict(spool=spool, upper=3))]
    assert calls[0][1][0] is path and calls[0][2]["spool"] is spool
    # A current hint is still a hint: no exit code, verdict or authority field.
    assert not any(
        x in json.dumps(result) for x in ["exit_code", "success", "approve", "passed", str(repo), str(spool)]
    )
    _point_untouched(path, spool, repo, before)


@pytest.mark.parametrize(
    "found,action",
    [
        (_point_found("gap", 0, ((1, 4),), files=3), "locate_missing"),
        (_point_found("gap", 2, ((3, 3), (6, 7)), files=200), "locate_missing"),
        (_point_found("stale", 5, (), files=1), "inspect_changes"),
    ],
)
@pytest.mark.parametrize("client", ["claude", "codex"])
def test_point_restart_gap_and_stale_without_labels(host, tmp_path, monkeypatch, client, found, action):
    path, pin = _point_grant(host)
    spool = tmp_path / "spool"
    calls = []
    _point_lookup(monkeypatch, calls, recover=lambda *a, **k: dict(found))
    upper = max(found["continuous"], found["gaps"][-1][1] if found["gaps"] else 0)
    result = handoff_exit.restart(path, pin, spool=spool, client=client, upper=upper)
    assert result == dict(found, recipient=client, next_action=action)
    assert result["client"] is None and result["step"] is None and result["kind"] is None
    assert type(result["gaps"]) is tuple and calls[0][2] == dict(spool=spool, upper=upper)
    assert not spool.exists()


@pytest.mark.parametrize(
    "bad",
    [
        "absent",
        "revoked",
        "crash",
        "not_dict",
        "list",
        "extra_key",
        "missing_key",
        "state",
        "bool_continuous",
        "continuous_above_upper",
        "continuous_below",
        "current_gaps",
        "stale_gaps",
        "gap_without_gaps",
        "gaps_list",
        "gap_pair_list",
        "gap_bool",
        "gap_zero",
        "gap_above_upper",
        "gap_inverted",
        "gap_prefix",
        "gap_overlap",
        "gap_adjacent",
        "files_zero",
        "files_201",
        "files_bool",
        "files_str",
        "stale_client",
        "stale_step",
        "stale_kind",
        "gap_client",
        "current_client_none",
        "current_client_other",
        "current_step_upper",
        "current_step_path",
        "current_step_none",
        "current_kind",
        "current_kind_none",
    ],
)
def test_point_restart_bad_dependency_output_fails_closed(host, tmp_path, monkeypatch, bad):
    path, pin = _point_grant(host)
    spool = tmp_path / "spool"
    calls = []
    found = _point_found("current", 4, (), client="claude", step="edit_api", kind="edit")
    if bad == "absent":
        monkeypatch.delattr(host_checkpoint, "recover_point", raising=False)
    elif bad == "revoked":
        _point_lookup(monkeypatch, calls, recover=ValueError("POINT_UNAVAILABLE"))
    elif bad == "crash":
        _point_lookup(monkeypatch, calls, recover=RuntimeError("secret diagnostic /private/spool " + str(spool)))
    else:
        if bad == "not_dict":
            found = None
        elif bad == "list":
            found = [found]
        elif bad == "extra_key":
            found["exit_code"] = 0
        elif bad == "missing_key":
            del found["kind"]
        elif bad == "state":
            found["state"] = "new"
        elif bad == "bool_continuous":
            found["continuous"] = True
            found["gaps"] = ()
        elif bad == "continuous_above_upper":
            found["continuous"] = 5
        elif bad == "continuous_below":
            found["continuous"] = 3
        elif bad == "current_gaps":
            found["gaps"] = ((5, 5),)
        elif bad == "stale_gaps":
            found = _point_found("stale", 4, ((5, 5),))
        elif bad == "gap_without_gaps":
            found = _point_found("gap", 4, ())
        elif bad == "gaps_list":
            found = _point_found("gap", 2, [(3, 4)])
        elif bad == "gap_pair_list":
            found = _point_found("gap", 2, ([3, 4],))
        elif bad == "gap_bool":
            found = _point_found("gap", 2, ((True, 4),))
        elif bad == "gap_zero":
            found = _point_found("gap", 0, ((0, 1),))
        elif bad == "gap_above_upper":
            found = _point_found("gap", 2, ((3, 5),))
        elif bad == "gap_inverted":
            found = _point_found("gap", 2, ((4, 3),))
        elif bad == "gap_prefix":
            # A hole that does not start right after the continuous prefix.
            found = _point_found("gap", 1, ((3, 3),))
        elif bad == "gap_overlap":
            found = _point_found("gap", 1, ((2, 3), (3, 4)))
        elif bad == "gap_adjacent":
            found = _point_found("gap", 1, ((2, 2), (3, 4)))
        elif bad == "files_zero":
            found["files"] = 0
        elif bad == "files_201":
            found["files"] = 201
        elif bad == "files_bool":
            found["files"] = True
        elif bad == "files_str":
            found["files"] = "1"
        elif bad == "stale_client":
            found = _point_found("stale", 4, (), client="claude")
        elif bad == "stale_step":
            found = _point_found("stale", 4, (), step="edit_api")
        elif bad == "stale_kind":
            found = _point_found("stale", 4, (), kind="edit")
        elif bad == "gap_client":
            found = _point_found("gap", 1, ((2, 4),), client="codex")
        elif bad == "current_client_none":
            found["client"] = None
        elif bad == "current_client_other":
            found["client"] = "claude-code"
        elif bad == "current_step_upper":
            found["step"] = "Edit_Api"
        elif bad == "current_step_path":
            found["step"] = "../edit"
        elif bad == "current_step_none":
            found["step"] = None
        elif bad == "current_kind":
            found["kind"] = "reported"
        elif bad == "current_kind_none":
            found["kind"] = None
        _point_lookup(monkeypatch, calls, recover=lambda *a, **k: dict(found) if type(found) is dict else found)
    raw = path.read_bytes()
    result = handoff_exit.restart(path, pin, spool=spool, client="codex", upper=4)
    _point_unavailable(result)
    text = json.dumps(result)
    assert not any(x in text for x in ["POINT_UNAVAILABLE", "secret", "private", "spool", "claude", "edit_api"])
    assert path.read_bytes() == raw and not spool.exists()
    # The lookup itself is attempted exactly once when it exists.
    assert len(calls) == (0 if bad == "absent" else 1)


@pytest.mark.parametrize(
    "bad",
    [
        "absent",
        "revoked",
        "crash",
        "not_dict",
        "list",
        "extra_key",
        "missing_key",
        "state",
        "state_stale",
        "sequence",
        "bool_sequence",
    ],
)
def test_point_checkpoint_bad_dependency_output_fails_closed(host, tmp_path, monkeypatch, bad):
    path, pin = _point_grant(host)
    spool = tmp_path / "spool"
    calls = []
    found = dict(state="new", sequence=7)
    if bad == "absent":
        monkeypatch.delattr(host_checkpoint, "capture_point", raising=False)
    elif bad == "revoked":
        _point_lookup(monkeypatch, calls, capture=ValueError("POINT_UNAVAILABLE"))
    elif bad == "crash":
        _point_lookup(monkeypatch, calls, capture=RuntimeError("secret diagnostic /private/spool"))
    else:
        if bad == "not_dict":
            found = None
        elif bad == "list":
            found = [found]
        elif bad == "extra_key":
            found["kind"] = "edit"
        elif bad == "missing_key":
            del found["sequence"]
        elif bad == "state":
            found["state"] = "current"
        elif bad == "state_stale":
            found["state"] = "stale"
        elif bad == "sequence":
            found["sequence"] = 8
        elif bad == "bool_sequence":
            found["sequence"] = True
        _point_lookup(monkeypatch, calls, capture=lambda *a, **k: dict(found) if type(found) is dict else found)
    raw = path.read_bytes()
    result = handoff_exit.checkpoint(
        path, pin, spool=spool, client="claude", event="ev-7", sequence=7, step="edit_api", kind="edit"
    )
    _point_unavailable(result)
    text = json.dumps(result)
    assert not any(x in text for x in ["POINT_UNAVAILABLE", "secret", "private", "spool", "claude", "edit_api"])
    assert path.read_bytes() == raw and not spool.exists()
    assert len(calls) == (0 if bad == "absent" else 1)


_POINT_BAD_COMMON = [
    ("config", None),
    ("config", 1),
    ("config", b"/grant/write0.json"),
    ("config", ""),
    ("config", " "),
    ("pin", None),
    ("pin", 7),
    ("pin", b"0" * 64),
    ("pin", "0" * 63),
    ("pin", "0" * 65),
    ("pin", "A" * 64),
    ("pin", "g" * 64),
    ("pin", ""),
    ("spool", None),
    ("spool", 1),
    ("spool", b"/spool"),
    ("spool", "spool"),
    ("spool", "/spool"),
    ("spool", "relative/spool"),
    ("client", None),
    ("client", "Claude"),
    ("client", "claude-code"),
    ("client", ""),
    ("client", 1),
    ("client", b"claude"),
]


@pytest.mark.parametrize(
    "field,value",
    _POINT_BAD_COMMON
    + [("event", e) for e in [None, 1, b"ev", "", "ev 1", "ev/1", "e" * 65, "é", "ev.", "ev:1"]]
    + [("sequence", s) for s in [None, 0, -1, 10001, True, 7.0, "7", b"7"]]
    + [("step", s) for s in [None, 1, b"edit", "", "Edit", "edit api", "edit/x", "-edit", "e" * 33, "edit.", "edité"]]
    + [("kind", k) for k in [None, 1, b"edit", "", "Edit", "reported", "exit ", "test-passed"]],
)
def test_point_checkpoint_rejects_bad_arguments_before_lookup(host, tmp_path, monkeypatch, field, value):
    path, pin = _point_grant(host)
    spool = tmp_path / "spool"
    calls = []
    _point_lookup(monkeypatch, calls, capture=ValueError("must not be called"))
    args = dict(
        config=path, pin=pin, spool=spool, client="claude", event="ev-7", sequence=7, step="edit_api", kind="edit"
    )
    args[field] = value
    keyword = args.pop("pin")
    config = args.pop("config")
    _point_unavailable(handoff_exit.checkpoint(config, keyword, **args))
    assert calls == [] and not spool.exists()


@pytest.mark.parametrize(
    "field,value",
    _POINT_BAD_COMMON + [("upper", u) for u in [None, 0, -1, 10001, True, 4.0, "4", b"4"]],
)
def test_point_restart_rejects_bad_arguments_before_lookup(host, tmp_path, monkeypatch, field, value):
    path, pin = _point_grant(host)
    spool = tmp_path / "spool"
    calls = []
    _point_lookup(monkeypatch, calls, recover=ValueError("must not be called"))
    args = dict(config=path, pin=pin, spool=spool, client="codex", upper=4)
    args[field] = value
    keyword = args.pop("pin")
    config = args.pop("config")
    _point_unavailable(handoff_exit.restart(config, keyword, **args))
    assert calls == [] and not spool.exists()


def test_point_restart_holes_after_later_observed_points(host, tmp_path, monkeypatch):
    path, pin = _point_grant(host)
    spool = tmp_path / "spool"
    calls = []
    # Observed {1, 4} under upper 4: one hole between observed points.
    _point_lookup(monkeypatch, calls, recover=lambda *a, **k: _point_found("gap", 1, ((2, 3),), files=1))
    result = handoff_exit.restart(path, pin, spool=spool, client="claude", upper=4)
    assert result["next_action"] == "locate_missing" and result["continuous"] == 1
    assert result["gaps"] == ((2, 3),) and result["recipient"] == "claude"
    assert not spool.exists()


# JOIN-32: the SDK entries against the real trusted point store (POINT-LOG-32).
# Real host fixture, real Git and a private sibling spool; no mocks.


def test_join32_restart(host, tmp_path):
    import sqlite3

    from strata_memory.ops import handoff_exit

    repo, config = host
    paths = ("code.py", *(f"part{i}.py" for i in range(6)))

    def git(*args):
        subprocess.run(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            cwd=repo,
            check=True,
        )

    def status():
        return subprocess.check_output(["git", "status", "--porcelain"], cwd=repo).decode().splitlines()

    # Seven tracked files in total, all modified in the worktree without staging.
    for name in paths[1:]:
        (repo / name).write_text("value=1\n")
    git("add", "--", *paths[1:])
    git("commit", "-qm", "seven files")
    assert subprocess.check_output(["git", "ls-files"], cwd=repo).decode().split() == list(paths)
    for name in paths:
        (repo / name).write_text("def unfinished(\n")
    assert status() == sorted(f" M {name}" for name in paths)

    path = config("write", 0, paths=list(paths))
    pin = hashlib.sha256(path.read_bytes()).hexdigest()
    spool = tmp_path / "points"
    spool.mkdir(mode=0o700)
    grants = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    work = {name: (repo / name).read_bytes() for name in paths}

    saved = handoff_exit.checkpoint(
        path, pin, spool=spool, client="claude", event="ev-1", sequence=1, step="repair", kind="test_failed"
    )
    # First decisive check: the real store accepted this hint as new.
    assert saved["state"] == "new"
    assert saved == dict(state="new", sequence=1)

    replay = handoff_exit.checkpoint(
        path, pin, spool=spool, client="claude", event="ev-1", sequence=1, step="repair", kind="test_failed"
    )
    assert replay == dict(state="replay", sequence=1)

    # Another recipient reads the uninterrupted snapshot of the same grant.
    current = handoff_exit.restart(path, pin, spool=spool, client="codex", upper=1)
    assert current == dict(
        state="current",
        continuous=1,
        gaps=(),
        files=7,
        client="claude",
        step="repair",
        kind="test_failed",
        recipient="codex",
        next_action="inspect_failure",
    )

    # The host's last expected ordinal is 2: one trailing hole hides every label.
    trailing = handoff_exit.restart(path, pin, spool=spool, client="codex", upper=2)
    assert trailing == dict(
        state="gap",
        continuous=1,
        gaps=((2, 2),),
        files=7,
        client=None,
        step=None,
        kind=None,
        recipient="codex",
        next_action="locate_missing",
    )

    # A later exit hint skips the hole; the hole is still reported, labels hidden.
    exited = handoff_exit.checkpoint(
        path, pin, spool=spool, client="codex", event="ev-3", sequence=3, step="repair", kind="exit"
    )
    assert exited == dict(state="new", sequence=3)
    hidden = handoff_exit.restart(path, pin, spool=spool, client="codex", upper=3)
    assert hidden == dict(
        state="gap",
        continuous=1,
        gaps=((2, 2),),
        files=7,
        client=None,
        step=None,
        kind=None,
        recipient="codex",
        next_action="locate_missing",
    )
    # An upper below the stream maximum is never a diagnosis.
    assert handoff_exit.restart(path, pin, spool=spool, client="codex", upper=2) == {"state": "unavailable"}

    # No byte changed: grant, worktree, index and no official journal anywhere.
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == grants
    assert not (path.parent / "journal.sqlite").exists()
    assert {name: (repo / name).read_bytes() for name in paths} == work
    assert status() == sorted(f" M {name}" for name in paths)
    assert not (repo / "journal.sqlite").exists()
    # Only the private hint store exists, holding exactly the two new hints.
    assert sorted(p.name for p in spool.iterdir()) == ["points.sqlite"]
    database = spool / "points.sqlite"
    assert database.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute("SELECT seq FROM host_events_v1 ORDER BY seq").fetchall()
    assert rows == [(1,), (3,)]

    # Revocation: neither the old nor the new pin may read or append anything.
    revoked = config("write", 0, enabled=False, paths=list(paths))
    for bad in (pin, hashlib.sha256(revoked.read_bytes()).hexdigest()):
        assert handoff_exit.restart(revoked, bad, spool=spool, client="codex", upper=3) == {"state": "unavailable"}
        assert handoff_exit.checkpoint(
            revoked, bad, spool=spool, client="claude", event="ev-4", sequence=4, step="repair", kind="exit"
        ) == {"state": "unavailable"}
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        assert db.execute("SELECT seq FROM host_events_v1 ORDER BY seq").fetchall() == rows
    assert sorted(p.name for p in spool.iterdir()) == ["points.sqlite"]
    assert {name: (repo / name).read_bytes() for name in paths} == work
