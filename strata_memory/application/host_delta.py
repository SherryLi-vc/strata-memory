"""Local trusted subscriber. This module is intentionally not an MCP tool.

The host supplies the authenticated subscriber identity and a grant covering
all events of one filtered stream. Acknowledgements never confer authority.
"""

import json
import os
import secrets
import sqlite3
import stat
from contextlib import ExitStack, closing
from pathlib import Path

from strata_memory.algorithms.recovery_inputs import acknowledge_delta, action_states, visible_changes

from .host_bridge import _LABEL, _Bridge
from .host_checkpoint import _hash, _id, _Journal, provenance
from .host_grant import _directory_lock


def _store(path):
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        pass
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid() or st.st_nlink != 1:
        raise ValueError("UNAVAILABLE")
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)


def _labels(selected, total):
    changes = []
    for seq, _, _, body in selected:
        _, step, grade = json.loads(body)
        labels = step.split(":")
        if grade not in ("reported", "reconciled") or len(labels) != 3 or not all(map(_LABEL.fullmatch, labels)):
            raise ValueError("RECHECK")
        changes.append(
            dict(
                sequence=seq,
                completed=labels[0],
                next_step=labels[1],
                grade="reported" if seq == total else "historical_report",
                **provenance(grade),
            )
        )
    return changes


def _visibility(bridge, subscriber):
    c = bridge.c
    # Source fingerprints can advance normally. A different set of readable
    # facts, paths, diagnostics or rules requires explicit invalidation.
    catalog = {k: v for k, v in c.get("catalog", {}).items() if k != "baseline"}
    return _hash(
        [
            subscriber,
            sorted(c["paths"]),
            json.dumps(catalog, sort_keys=True),
            sorted(c.get("actions", [])),
            sorted(c.get("diagnostics", [])),
            c.get("environment"),
            c.get("mask_decision", False),
            *([sorted(c["compare_tests"])] if "compare_tests" in c else []),
        ]
    )


def _test_delta(db, subscriber, current, tests):
    if not current:
        return {}
    existing = db.execute("SELECT digest_map FROM trial_cursor_v1 WHERE subscriber=?", (subscriber,)).fetchone()
    if existing is None:
        return tests
    state, changed = visible_changes(json.loads(existing[0]), current)
    if state == "reset":
        raise ValueError("RECHECK")
    return {k: value for k, value in tests.items() if _hash(k)[:40] in changed}


def _commit_tests(db, subscriber, current):
    db.execute("INSERT OR REPLACE INTO trial_cursor_v1 VALUES(?,?)", (subscriber, json.dumps(current, sort_keys=True)))


def _cursor(db, subscriber, rows, version, token, *, slot, visibility, rebuilding, tests, proofs):
    # Do not store test labels, values or raw events in the cursor database.
    current = {_hash(k)[:40]: digest for k, digest in proofs.items()}
    if len(current) != len(proofs):
        raise ValueError("RECHECK")
    db.execute("CREATE TABLE IF NOT EXISTS trial_cursor_v1(subscriber TEXT PRIMARY KEY,digest_map TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS consumer_v1 (
        subscriber TEXT PRIMARY KEY, committed INTEGER NOT NULL, prefix TEXT NOT NULL,
        tip INTEGER, snapshot TEXT, pending TEXT, confirmed TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS scope_v2 (
        slot TEXT PRIMARY KEY, active TEXT, pending TEXT, version TEXT)""")
    state = db.execute("SELECT active,pending,version FROM scope_v2 WHERE slot=?", (slot,)).fetchone()
    if state is None:
        existing = db.execute("SELECT 1 FROM consumer_v1 WHERE subscriber=?", (subscriber,)).fetchone()
        # No scope proof for legacy cursor rows. Never silently adopt them.
        active = None if existing else visibility
        db.execute("INSERT INTO scope_v2(slot,active) VALUES(?,?)", (slot, active))
        state = (active, None, None)
    db.execute("INSERT OR IGNORE INTO consumer_v1(subscriber,committed,prefix) VALUES(?,0,?)", (subscriber, _hash([])))
    base, prefix, tip, snapshot, pending, confirmed = db.execute(
        "SELECT committed,prefix,tip,snapshot,pending,confirmed FROM consumer_v1 WHERE subscriber=?", (subscriber,)
    ).fetchone()
    if not 0 <= base <= len(rows) or prefix != _hash(rows[:base]):
        raise ValueError("RECHECK")
    active, refresh, expected = state
    if active != visibility:
        # This latch also covers a scope narrowing followed by a return to
        # the former scope. The previous token cannot become valid again.
        if active is not None:
            db.execute("UPDATE scope_v2 SET active=NULL,pending=NULL,version=NULL WHERE slot=?", (slot,))
            refresh = expected = None
        if rebuilding:
            if not rows:
                raise ValueError("RECHECK")
            if not refresh or version != expected:
                refresh = secrets.token_hex(32)
                db.execute("UPDATE scope_v2 SET pending=?,version=? WHERE slot=?", (refresh, version, slot))
            result = dict(state="snapshot", checkpoint=_labels(rows[-1:], len(rows))[0], token=refresh)
            if tests:
                result["tests"] = tests
            return result
        if not token or token != refresh or expected != version:
            return {"state": "reset"}
        _commit_tests(db, subscriber, current)
        db.execute("UPDATE scope_v2 SET active=?,pending=NULL,version=NULL WHERE slot=?", (visibility, slot))
        db.execute(
            """UPDATE consumer_v1 SET committed=?,prefix=?,confirmed=?,
            pending=NULL,tip=NULL,snapshot=NULL WHERE subscriber=?""",
            (len(rows), _hash(rows), token, subscriber),
        )
        return {"state": "acknowledged"}
    if rebuilding:
        return {"state": "reset"}
    # Test transitions also need an acknowledgement when the journal
    # tip did not advance. Only the last page carries current test status.
    delta = _test_delta(db, subscriber, current, tests) if base == len(rows) else tests
    if token is not None:
        if token == confirmed:
            return {"state": "duplicate"}
        if token != pending or version != snapshot:
            raise ValueError("RECHECK")
        if delta and base == tip == len(rows):
            end = tip
        else:
            status, end = acknowledge_delta(base, (base, tip), tip)
            if status != "advance" or end > len(rows):
                raise ValueError("RECHECK")
        if end == len(rows):
            _commit_tests(db, subscriber, current)
        db.execute(
            """UPDATE consumer_v1 SET committed=?,prefix=?,confirmed=pending,
                    pending=NULL,tip=NULL,snapshot=NULL WHERE subscriber=?""",
            (end, _hash(rows[:end]), subscriber),
        )
        return {"state": "acknowledged"}
    if base == len(rows) and not delta:
        return {"state": "current", "changes": []}
    end = min(len(rows), base + 64)
    if version != snapshot or end != tip or not pending:
        pending = secrets.token_hex(32)
        db.execute(
            "UPDATE consumer_v1 SET tip=?,snapshot=?,pending=? WHERE subscriber=?", (end, version, pending, subscriber)
        )
    changes = _labels(rows[base:end], len(rows))
    result = dict(state="pending", changes=changes, token=pending, more=end < len(rows))
    if end == len(rows) and delta:
        result["tests"] = delta
    return result


def _invalidate(directory, slot):
    # Persist observed authority loss even if the old policy is later restored.
    with closing(_store(directory / "cursor.sqlite")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scope_v2'").fetchone():
            db.execute("UPDATE scope_v2 SET active=NULL,pending=NULL,version=NULL WHERE slot=?", (slot,))


def _read(config, consumer, token=None, actions=None, *, rebuilding=False, expiring=False):
    try:
        if not _id(consumer):
            raise ValueError("INVALID_SUBSCRIBER")
        directory = Path(config).absolute().parent
        with _directory_lock(directory):
            bridge = _Bridge(config)
            bridge._require_lineage()
            if "local_release" in bridge.c.get("catalog", {}):
                raise ValueError("HANDOFF_ONLY")
            if bridge.c["role"] not in ("read", "continue"):
                raise ValueError("NO_READ")
            before = bridge._current()
            info = bridge.root.stat()
            with closing(bridge._open()) as events:
                journal = _Journal(events, bridge.scope)
                rows = journal._rows()
                point = journal.resume(bridge.c["upper"], bridge._current)
                if point.state != "current" or rows != journal._rows():
                    raise ValueError("RECHECK")
                # Never mix historical visibility generations in a single response.
                for _, _, _, body in rows:
                    prior = json.loads(body)[0]
                    if (prior[1], prior[3], prior[4]) != (before[1], before[3], before[4]):
                        raise ValueError("RECHECK")
                subscriber = _hash([journal.scope, consumer, info.st_dev, info.st_ino, before[1], *before[3:]])
                visibility = _visibility(bridge, subscriber)
                # Two separately issued grants can contain identical bytes.
                # Include the random session name authenticated by control.json.
                proofs = {}
                tests = {}
                if "actions" in bridge.c and actions is None:
                    from .host_observations import _results

                    tests = _results(bridge, rows, before, proofs=proofs)[0]
                from .host_background import _LostAccess, guard_references

                slot = _hash(["consumer", consumer])
                try:
                    with ExitStack() as guards:
                        recheck = None
                        if "background_pin" in bridge.c or "reference_floor" in bridge.c:
                            live, recheck = guards.enter_context(guard_references(bridge))
                            visibility = _hash([visibility, live])
                        version = _hash([visibility, bridge.path.name, bridge.pin, before, rows, proofs])
                        if actions is not None:
                            requirements, evidence = actions
                            result = {"state": "checked", "actions": action_states(requirements, evidence)}
                            if before != bridge._current() or rows != journal._rows():
                                raise ValueError("RECHECK")
                            if recheck is not None:
                                recheck()
                            return result
                        with closing(_store(directory / "cursor.sqlite")) as db, db:
                            db.execute("BEGIN IMMEDIATE")
                            result = _cursor(
                                db,
                                subscriber,
                                rows,
                                version,
                                token,
                                slot=slot,
                                visibility=visibility,
                                rebuilding=rebuilding,
                                tests=tests,
                                proofs=proofs,
                            )
                            if expiring:
                                # Expire only the scoped grant receipt after normal poll staging.
                                # The consumer offset and pending page remain untouched, so this
                                # can neither advance the cursor nor implicitly acknowledge it.
                                db.execute(
                                    "UPDATE scope_v2 SET active=NULL,pending=NULL,version=NULL WHERE slot=?",
                                    (slot,),
                                )
                                result = {"state": "reset"}
                            if before != bridge._current() or rows != journal._rows():
                                raise ValueError("RECHECK")
                            if recheck is not None:
                                recheck()
                            return result
                except _LostAccess:
                    _invalidate(directory, slot)
                    return {"state": "reset"}
    except (OSError, ValueError, TypeError, KeyError, IndexError, sqlite3.Error):
        return {"state": "reset"}


def poll(config, consumer):
    return _read(config, consumer)


def rebuild(config, consumer):
    """After reset and fresh host authorization, stage a current snapshot for explicit ack."""
    return _read(config, consumer, rebuilding=True)


def acknowledge(config, consumer, token):
    if type(token) is not str or len(token) != 64:
        return {"state": "reset"}
    return _read(config, consumer, token)


def delivery(config, consumer, *, mode="poll", expected=None):
    """Project one authorized delta page into opaque local operator alerts."""
    reset = {"state": "reset"}

    def token(value):
        return type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value)

    if (
        type(mode) is not str
        or mode not in ("poll", "rebuild", "expire")
        or (mode == "expire" and expected is not None)
        or (expected is not None and not token(expected))
    ):
        return reset
    try:
        if mode == "expire":
            # _read owns the sole directory lock, cursor transaction and final revalidation.
            _read(config, consumer, expiring=True)
            return reset

        result = _read(config, consumer, rebuilding=mode == "rebuild")
        if type(result) is not dict:
            return reset
        state = result.get("state")
        if state == "reset":
            return reset
        if (mode == "rebuild" and state != "snapshot") or (mode == "poll" and state == "snapshot"):
            return reset
        if state == "current":
            return {"state": "current"} if expected is None else reset
        if state not in ("pending", "snapshot") or not token(result.get("token")):
            return reset
        if expected is not None and result["token"] != expected:
            return reset

        tests = result.get("tests", {})
        if type(tests) is not dict or any(value not in ("failed", "passed", "unknown") for value in tests.values()):
            return reset
        if state == "snapshot":
            checkpoints = [result["checkpoint"]]
            through = checkpoints[0]["sequence"]
            changed = True
            more = False
        else:
            checkpoints = result["changes"]
            if type(checkpoints) is not list or any(type(item) is not dict for item in checkpoints):
                return reset
            changed = bool(checkpoints)
            through = checkpoints[-1]["sequence"] if changed else None
            more = result["more"]
            if type(more) is not bool or (not changed and (more or not tests)):
                return reset
        if type(through) is not int and through is not None:
            return reset
        if through is not None and through <= 0:
            return reset

        alerts = []
        if changed:
            alerts.append("changes")
        if any("recovery" in checkpoint for checkpoint in checkpoints):
            alerts.append("recovery")
        if "failed" in tests.values():
            alerts.append("test_failed")
        if "passed" in tests.values():
            alerts.append("test_passed")
        if "unknown" in tests.values():
            alerts.append("verify")
        alerts.append("confirm")
        return dict(state=state, token=result["token"], through=through, more=more, alerts=alerts)
    except Exception:
        return reset


def check_actions(config, consumer, requirements, evidence):
    """Only for caller-filtered actions and already validated evidence statuses."""
    return _read(config, consumer, actions=(requirements, evidence))
