import json
import sqlite3
from pathlib import Path

import pytest

from strata_memory.ops import handoff
from tests.test_handoff_changes import git
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_handoff_continue import cold as cold
from tests.test_handoff_exit import interrupted as interrupted
from tests.test_handoff_workspace import binding as binding


@pytest.mark.parametrize("dirty", [False, True])
def test_forward(interrupted, args, dirty, monkeypatch):
    opts, file = interrupted(0, True)
    saved = run("review-save", *opts)
    git(file.parent, "commit", "-am", "external")
    if dirty:
        file.write_text("def fix(): return 77\n# keep my edits")
    expected = file.read_bytes()
    view = run("changes", *opts)
    assert view["after_save"] and view["last_sequence"] == 2
    assert view["changes"]["basis"] == "linear_forward" and view["changes"]["committed"] == ["api"]
    assert view["worktree"]["api"]["worktree"] == ("differs_from_index" if dirty else "matches_index")
    assert view["checks"] == "revalidate"
    cmd = ["next", *opts, "--approve-transfer", "--refresh-sha256"]
    with pytest.raises(ValueError):
        run(*cmd, saved["review_sha256"])
    with monkeypatch.context() as m:

        def fail(*a, **kw):
            raise ValueError

        m.setattr(handoff, "transfer", fail)
        with pytest.raises(ValueError):
            run(*cmd, view["review_sha256"])
    with sqlite3.connect(Path(args[4]) / "journal.sqlite") as db:
        rows = db.execute("SELECT body FROM host_events_v1 ORDER BY seq").fetchall()
        assert len(rows) == 3 and json.loads(rows[1][0])[1] == "fixed:verify:none"
    assert run("changes", *opts) == view
    fresh = run(*cmd, view["review_sha256"])
    assert fresh["sequence"] == 3 and file.read_bytes() == expected
    packet = run(
        "inspect", "--session", fresh["session"], "--host", "codex", "--o200k-file", str(file), "--total", "32000"
    )["packet"]
    assert packet["blocks"]["checkpoint"]["completed"] == "workspace_changed"
    with pytest.raises(ValueError):
        run(*cmd, view["review_sha256"])


@pytest.mark.parametrize("case", ["seal", "branch", "later", "exit", "receipt"])
def test_fail_closed(interrupted, args, case):
    opts, file = interrupted(0, True)
    git(file.parent, "commit", "-am", "external")
    view = run("changes", *opts)
    if case in ("seal", "exit"):
        (path,) = Path(args[4]).parent.glob(".strata-events-*/launch-*." + ("saved" if case == "seal" else "exit"))
        path.unlink()
    elif case == "branch":
        git(file.parent, "switch", "-c", "different")
    elif case == "later":
        file.write_text("def fix(): return 1")
    else:
        with sqlite3.connect(Path(args[4]) / "journal.sqlite") as db:
            db.execute("DELETE FROM startup_receipts_v1")
    with pytest.raises(ValueError):
        run("next", *opts, "--approve-transfer", "--refresh-sha256", view["review_sha256"])
    if case != "later":
        with pytest.raises(ValueError):
            run("changes", *opts)


@pytest.mark.parametrize("code", [0, -9, None])
def test_workspace_recovery(args, binding, interrupted, code):
    cmd, flags, _ = binding
    opts, file = interrupted(code, True)
    run(*cmd)
    selected = [*flags, "--task", "repair"]
    if code is None:
        for verb in ("recover", "changes"):
            with pytest.raises(ValueError):
                run(verb, *selected)
        assert run("resume", *selected)["state"] == "in_doubt"
        return
    if code == 0:
        git(file.parent, "commit", "-am", "checkpoint")
    verb, key = ("changes", "--refresh-sha256") if not code else ("recover", "--recover-sha256")
    review = run(verb, *selected)
    assert review == run(verb, *opts)
    assert run("next", *selected, "--approve-transfer", key, review["review_sha256"])["sequence"] == (
        3 if not code else 2
    )


def test_saved_merge(interrupted):
    opts, file = interrupted(0, True)
    git(file.parent, "commit", "-qam", "saved")
    git(file.parent, "switch", "-qc", "side")
    file.write_text("def fix(): return 2")
    git(file.parent, "commit", "-qam", "peer")
    git(file.parent, "switch", "-q", "-")
    git(file.parent, "merge", "-q", "--no-ff", "-m", "merged", "side")
    with pytest.raises(ValueError):
        run("changes", *opts)
    view = run("changes", *opts, "--include-merges")
    assert view["changes"]["basis"] == "all_parents_forward"
    assert view["changes"]["committed"] == ["api"]
    cmd = ["next", *opts, "--approve-transfer", "--refresh-sha256", view["review_sha256"]]
    with pytest.raises(ValueError):
        run(*cmd)
    assert run(*cmd, "--include-merges")["sequence"] == 3


def test_seal_io_failure_no_reissue(args, interrupted, monkeypatch):
    original = handoff.supervisor._write

    def block(fd, name, row):
        if name.endswith(".saved"):
            raise OSError("private")
        original(fd, name, row)

    with monkeypatch.context() as patch:
        patch.setattr(handoff.supervisor, "_write", block)
        opts, file = interrupted(0, True)
    assert run("review-save", *opts)["state"] == "saved_review"
    git(file.parent, "commit", "-qam", "saved")
    with pytest.raises(ValueError):
        run("changes", *opts)
