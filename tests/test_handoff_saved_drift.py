import json
import sqlite3
import subprocess
from pathlib import Path

import pytest

from strata_memory.ops import handoff
from tests.test_handoff_cli import args as args
from tests.test_handoff_cli import run
from tests.test_handoff_exit import interrupted as interrupted


def test_after_save(interrupted, args, monkeypatch):
    opts, file = interrupted(0, True)
    old = run("review-save", *opts)
    with pytest.raises(ValueError):
        run("changes", *opts)
    file.write_text("def fix(): pass\n# keep my local edit")
    before = file.read_bytes()
    assert run("status", *opts)["review_options"] == ["recover", "changes"]
    with pytest.raises(ValueError):
        run("review-save", *opts)
    view = run("changes", *opts)
    assert view["last_sequence"] == 2 and view["after_save"]
    assert view["changes"]["direct"] == ["api"] and "local edit" not in json.dumps(view)
    cmd = ["next", *opts, "--approve-transfer", "--refresh-sha256"]
    with pytest.raises(ValueError):
        run(*cmd, old["review_sha256"])
    file.write_text("def fix(): return 1")
    with pytest.raises(ValueError):
        run(*cmd, view["review_sha256"])
    file.write_bytes(before)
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
    successor = run(*cmd, view["review_sha256"])
    assert successor["sequence"] == 3
    packet = run(
        "inspect", "--session", successor["session"], "--host", "codex", "--o200k-file", str(file), "--total", "32000"
    )["packet"]
    point = packet["blocks"]["checkpoint"]
    assert point["completed"] == "workspace_changed" and point["recovery"]["interval"] == "unknown"
    assert file.read_bytes() == before
    with pytest.raises(ValueError):
        run(*cmd, view["review_sha256"])


@pytest.mark.parametrize("case", ["stage", "receipt", "nonzero", "unsaved"])
def test_refuse(interrupted, args, case):
    opts, file = interrupted(int(case == "nonzero"), case != "unsaved")
    file.write_text("def fix(): return 123")
    if case == "stage":
        subprocess.run(["git", "add", "main.py"], cwd=file.parent, check=True)
    elif case == "receipt":
        with sqlite3.connect(Path(args[4]) / "journal.sqlite") as db:
            db.execute("DELETE FROM startup_receipts_v1")
    with pytest.raises(ValueError):
        run("changes", *opts)
