"""Trusted supervisor startup. Manual notifications are not proof of a checkpoint save."""

import hashlib
import json
import re
from contextlib import closing

from .host_checkpoint import _hash
from .host_delta import _labels, _visibility


def subscriber_key(name):
    if name is None:
        return None
    if type(name) is not str or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name):
        raise ValueError("INVALID_SUBSCRIBER")
    return _hash(["startup-v1", name])


def _latest(db, stream, subscriber):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='startup_receipts_v1'").fetchone():
        return db.execute(
            """SELECT consumed,prefix,visibility,event FROM startup_receipts_v1
                WHERE stream=? AND subscriber=? ORDER BY consumed DESC LIMIT 1""",
            (stream, subscriber),
        ).fetchone()


def _continuous(db, stream, rows, base, visibility):
    """Require a receipt for every output, including any intervening host."""
    if type(base) is not int or not 0 < base < len(rows) <= base + 64:
        return False
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='startup_receipts_v1'").fetchone():
        return False
    signed = db.execute(
        """SELECT consumed,event,visibility,prefix,digest FROM startup_receipts_v1
           WHERE stream=? AND consumed>=? AND consumed<? ORDER BY consumed LIMIT 65""",
        (stream, base, len(rows)),
    ).fetchall()
    if len(signed) != len(rows) - base:
        return False
    # Same canonical array as _hash(rows[:n]), built once instead of rescanning
    # the entire journal for every intermediate receipt.
    prefix = hashlib.sha256(json.dumps(rows[:base], separators=(",", ":"), ensure_ascii=True).encode()[:-1])
    for i, (consumed, event, scope, proof, digest) in enumerate(signed, base):
        sealed = prefix.copy()
        sealed.update(b"]")
        if (
            consumed != i
            or event != rows[i][1]
            or scope != visibility
            or proof != sealed.hexdigest()
            or type(digest) is not str
            or not re.fullmatch("[a-f0-9]{64}", digest)
        ):
            return False
        prefix.update(b",")
        prefix.update(json.dumps(rows[i], separators=(",", ":"), ensure_ascii=True).encode())
    return True


def attach(bridge, report, subscriber):
    c = bridge.c
    rows = bridge.prefix
    if not (
        re.fullmatch("[0-9a-f]{64}", subscriber)
        and c["role"] == "continue"
        and c.get("track")
        and rows
        and len(rows) == c["upper"] == report["sequence"]
    ):
        raise ValueError("SYNC_UNAVAILABLE")
    info = bridge.root.stat()
    stream = _hash(bridge.scope)
    generation = _hash(
        [
            stream,
            info.st_dev,
            info.st_ino,
            c["policy"],
            c["deletion"],
            c.get("background_pin"),
            _hash(report.get("background")),
        ]
    )
    visibility = _visibility(bridge, generation)
    with closing(bridge._open(read_only=True)) as db:
        previous = _latest(db, stream, subscriber)
        continuous = previous and _continuous(db, stream, rows, previous[0], visibility)
        recent = c.get("recent_steps")
        if recent is not None:
            if type(recent) is not int or not 1 <= recent <= 3 or len(rows) < recent + 2:
                raise ValueError("SYNC_UNAVAILABLE")
            start = len(rows) - 1 - recent
            history_ok = _continuous(db, stream, rows, start, visibility)
    sync = {"state": "snapshot", "discard_previous": True, "through": len(rows)}
    if previous:
        base, prefix, scope, event = previous
        if (
            continuous
            and scope == visibility
            and type(base) is int
            and 0 < base < len(rows) <= base + 64
            and prefix == _hash(rows[:base])
            and rows[base][1] == event
        ):
            # The last save consumed the input prefix, not the checkpoint it produced.
            sync = dict(state="delta", after=base, through=len(rows), changes=_labels(rows[base:], len(rows)))
    if recent is not None:
        # Never disclose a partial window across a missing save or scope change.
        # Latest labels already live in checkpoint. Do not repeat delta labels.
        info = {"state": "unavailable"}
        if history_ok:
            stop = min(sync.get("after", len(rows) - 1), len(rows) - 1)
            history = _labels(rows[start:stop], len(rows))
            info = dict(state="reported_history", steps=history) if history else dict(state="covered_by_delta")
        sync["recent"] = info
    report["sync"] = sync
    bridge.sync_input = (subscriber, visibility, _hash(rows), previous)


def record(bridge, db, digest):
    """Inside the journal writer. A receipt cannot survive a failed or competing save."""
    subscriber, visibility, prefix, previous = bridge.sync_input
    stream = _hash(bridge.scope)
    event = _hash(bridge.c["event"])
    upper = bridge.c["upper"]
    db.execute("""CREATE TABLE IF NOT EXISTS startup_receipts_v1(
        stream TEXT NOT NULL, subscriber TEXT NOT NULL, consumed INTEGER NOT NULL,
        prefix TEXT NOT NULL, visibility TEXT NOT NULL, event TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(stream,subscriber,consumed), UNIQUE(stream,event))""")
    latest = _latest(db, stream, subscriber)
    if latest == (upper, prefix, visibility, event) and matches(db, bridge, subscriber, digest):
        return
    if latest != previous or (latest and latest[0] >= upper):
        raise ValueError("SYNC_CONFLICT")
    db.execute(
        "INSERT INTO startup_receipts_v1 VALUES(?,?,?,?,?,?,?)",
        (stream, subscriber, upper, prefix, visibility, event, digest),
    )


def matches(db, bridge, subscriber, digest):
    upper = bridge.c["upper"]
    stream = _hash(bridge.scope)
    saved = db.execute(
        """SELECT prefix FROM startup_receipts_v1 WHERE stream=? AND subscriber=? AND consumed=?
            AND event=? AND digest=?""",
        (stream, subscriber, upper, _hash(bridge.c["event"]), digest),
    ).fetchone()
    if not saved:
        return False
    rows = db.execute(
        """SELECT seq,event,digest,body FROM host_events_v1 WHERE stream=? AND seq<=?
        ORDER BY seq""",
        (stream, upper),
    ).fetchall()
    return len(rows) == upper and _hash(rows) == saved[0]
