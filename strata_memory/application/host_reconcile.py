"""Manual reconciliation of unsaved changes, for an independently authorized local controller.

Only the trusted host can commit. Never register confirm as a model tool.
An interruption cannot prove which edits were intentional or who made them.
"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .host_actions import attach
from .host_bridge import _LABEL, _Bridge
from .host_checkpoint import _hash, _id, _Journal
from .host_grant import _control, _directory_lock
from .host_index import capture
from .project_view import _view


def _review(bridge, *, replay=False):
    c = bridge.c
    upper = c["upper"]
    baseline = c.get("catalog", {}).get("baseline")
    # A tracked transition has an authenticated journal prefix and a pinned
    # old structure. A standalone inspect grant must never create a checkpoint.
    transition = c["role"] == "inspect" and c.get("track") is True and "transition" in c["catalog"]
    if (c["role"] != "read" and not transition) or not baseline or not 0 < upper < 10000:
        raise ValueError("RECHECK")
    before = bridge._current()
    view = _view(c)
    attach(c["catalog"], view, {})
    with closing(bridge._open()) as db:
        journal = _Journal(db, bridge.scope)
        rows = journal._rows()
        if len(rows) != upper and not (replay and len(rows) == upper + 1):
            raise ValueError("RECHECK")
        # Validate every digest and sequence, including any committed retry.
        point = journal.resume(len(rows), bridge._current)
        if point.gaps or point.continuous != len(rows) or rows != journal._rows():
            raise ValueError("RECHECK")
        prefix = rows[:upper]
        saved = tuple(json.loads(prefix[-1][3])[0])
    if (
        saved == before
        or saved[1] != before[1]
        or (saved[0] != before[0] and view["changes"].get("basis") != "linear_forward")
        or saved[3:] != before[3:]
        or (baseline["head"], baseline["snapshot"]) != (saved[0], saved[2])
        or view["changes"]["state"] != "compared"
        or (view["head"], view["snapshot"]) != (before[0], before[2])
        or before != bridge._current()
    ):
        raise ValueError("RECHECK")
    report = dict(
        last_sequence=upper, interval="unknown", project=view, binding=_hash([bridge.pin, before, prefix[-1][2]])
    )
    if len(json.dumps(report).encode()) > 65536:
        raise ValueError("RECHECK")
    return report, before, prefix


def preview(config):
    """Return only current scoped facts. Never expose prior labels as current work."""
    path = Path(config).absolute()
    with _directory_lock(path.parent, shared=True):
        return _review(_Bridge(path))[0]


def confirm(directory, previous, review, *, event, completed, next_step, decision):
    """Host-only operation following an explicit review and fresh external write check."""
    directory = Path(directory).absolute()
    labels = (completed, next_step, decision)
    if type(review) is not dict or not _id(event) or not all(type(s) is str and _LABEL.fullmatch(s) for s in labels):
        raise ValueError("INVALID_CONFIRMATION")
    with _directory_lock(directory):
        prior = _control(directory, previous)
        if prior.get("enabled") is not True or len(prior["sessions"]) != 1:
            raise ValueError("STALE_CONTROL")
        name, pin = next(iter(prior["sessions"].items()))
        if Path(name).name != name:
            raise ValueError("INVALID_SESSION")
        bridge = _Bridge(directory / name, pin)
        actual, snapshot, prefix = _review(bridge, replay=True)
        if json.dumps(actual, sort_keys=True) != json.dumps(review, sort_keys=True):
            raise ValueError("STALE_REVIEW")
        seq = len(prefix) + 1
        # _review validated the private journal in read-only mode. This separate
        # controller transaction never changes the reader's own access mode.
        with closing(sqlite3.connect(bridge.store.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            journal = _Journal(db, bridge.scope)

            def guard():
                rows = db.execute(
                    "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (journal.scope,)
                ).fetchall()
                if len(rows) != seq or rows[:-1] != prefix or bridge._current() != snapshot:
                    raise ValueError("RECHECK")

            state = journal.record(
                event, seq, snapshot, ":".join(labels), "reported", guard=guard, index=capture(bridge.c, snapshot)
            )
            return dict(state=state, sequence=seq)
