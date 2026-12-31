"""Trusted supervisor only. Never expose the ticket or the approval inputs to an agent."""

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .host_bridge import _LABEL, _Bridge
from .host_checkpoint import _fingerprint, _hash, _Journal
from .host_grant import _control, _directory_lock
from .host_index import capture, load_index, previous_change
from .host_observations import _results


def _grant(path, previous, labels):
    if type(previous) is not str or not all(type(s) is str and _LABEL.fullmatch(s) for s in labels):
        raise ValueError("INVALID_APPROVAL")
    grant = _control(path.parent, previous)
    bridge = _Bridge(path)
    c = bridge.c
    if (
        grant["sessions"] != {path.name: bridge.pin}
        or c["role"] != "continue"
        or c.get("track") is not True
        or not 0 < c["upper"] < 10000
    ):
        raise ValueError("INVALID_GRANT")
    return bridge


def _bind(bridge, previous, labels, prefix, work):
    prior = tuple(json.loads(prefix[-1][3])[0])
    stamp = _results(bridge, prefix, prior)[-1] if "actions" in bridge.c else None
    return _hash(
        [
            "exact-v1",
            previous,
            bridge.path.name,
            bridge.pin,
            _hash(prefix),
            bridge.observed[0],
            sorted(work.items()),
            stamp,
            labels,
        ]
    )


def arm(config, previous, *, expected, completed, next_step, decision):
    """Before launch, pin preapproved SHA256s by source ID. Never infer them after a crash."""
    path = Path(config).absolute()
    labels = completed, next_step, decision
    if type(expected) is not dict or not expected:
        raise ValueError("INVALID_TARGET")
    with _directory_lock(path.parent):
        bridge = _grant(path, previous, labels)
        c = bridge.c
        with closing(bridge._open()) as db:
            j = _Journal(db, bridge.scope)
            if "previous_index_pin" in c:
                previous_change(db, j.scope, c)
            rows = j._rows()
            before = bridge._current()
            point = j.resume(c["upper"], bridge._current)
            if (
                len(rows) != c["upper"]
                or point.state != "current"
                or point.report not in ("reported", "reconciled")
                or tuple(json.loads(rows[-1][3])[0]) != before
            ):
                raise ValueError("RECHECK")
            work = bridge.observed[1].copy()
            for ref, digest in expected.items():
                if (
                    type(ref) is not str
                    or ref not in c["catalog"]["sources"]
                    or type(digest) is not str
                    or not re.fullmatch("[0-9a-f]{64}", digest)
                ):
                    raise ValueError("INVALID_TARGET")
                source = c["catalog"]["sources"][ref]
                key = _hash(source)
                if key not in bridge.editable:
                    raise ValueError("INVALID_TARGET")
                mode, old = _fingerprint(bridge.root, source)
                if old == digest or work[key] != _hash((mode, old)):
                    raise ValueError("INVALID_TARGET")
                work[key] = _hash((mode, digest))
            if rows != j._rows() or before != bridge._current():
                raise ValueError("RECHECK")
            return _bind(bridge, previous, labels, rows, work)


def settle(config, previous, ticket, *, terminal, completed, next_step, decision):
    """After checking process exit and current external authority. Does not replay edits."""
    try:
        if terminal is not True or type(ticket) is not str:
            raise ValueError
        path = Path(config).absolute()
        labels = completed, next_step, decision
        with _directory_lock(path.parent):
            bridge = _grant(path, previous, labels)
            with closing(bridge._open()) as db:
                return _commit(db, bridge, previous, labels, ticket)
    except (ValueError, TypeError, OSError, KeyError, IndexError, AttributeError, sqlite3.Error):
        return {"state": "review_required"}


def _commit(db, bridge, previous, labels, ticket):
    c = bridge.c
    seq = c["upper"] + 1
    j = _Journal(db, bridge.scope)
    rows = j._rows()
    prefix = rows[: seq - 1]
    if len(rows) not in (seq - 1, seq):
        raise ValueError
    point = j.resume(len(rows), bridge._current)
    snapshot = bridge._current()
    if (
        point.gaps
        or point.continuous != len(rows)
        or j._rows() != rows
        or _bind(bridge, previous, labels, prefix, bridge.observed[1]) != ticket
    ):
        raise ValueError
    step = ":".join(labels)
    if len(rows) == seq:
        # A different payload for the same event is never an acknowledgement.
        if (
            rows[-1][1] != _hash(c["event"])
            or point.step != step
            or point.state != "current"
            or point.report not in ("reported", "reconciled")
            or tuple(json.loads(rows[-1][3])[0]) != snapshot
        ):
            raise ValueError
        load_index(db, j.scope, seq, c["catalog"], tuple(c["paths"]))
        if j._rows() != rows or bridge._current() != snapshot:
            raise ValueError
        return dict(state="recorded" if point.report == "reported" else "recovered", sequence=seq)
    if "previous_index_pin" in c:
        previous_change(db, j.scope, c)
    if point.state != "stale":
        raise ValueError

    def guard():
        current = db.execute(
            "SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? ORDER BY seq", (j.scope,)
        ).fetchall()
        if len(current) != seq or current[:-1] != prefix or bridge._current() != snapshot:
            raise ValueError("RECHECK")

    j.record(c["event"], seq, snapshot, step, "reconciled", guard=guard, index=capture(c, snapshot))
    return dict(state="recovered", sequence=seq)
