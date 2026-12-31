"""Private trusted runner adapter. Never exposed as tools or a command runner."""

import json
import os
import re
import sqlite3
import stat
import subprocess
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from strata_memory.algorithms.recovery_inputs import failed_attempts

from .host_checkpoint import _hash, _id, _Journal
from .host_grant import _directory_lock
from .host_restore import events


def _validate(environment, actions):
    if (
        type(environment) is not str
        or not re.fullmatch("[0-9a-f]{64}", environment)
        or type(actions) is not tuple
        or not 1 <= len(actions) <= 64
        or any(type(a) is not str or not re.fullmatch("[A-Za-z0-9_.-]{1,40}", a) for a in actions)
        or len(set(actions)) != len(actions)
    ):
        raise ValueError("INVALID_OBSERVATIONS")


@dataclass(frozen=True)
class _Attempt:
    path: Path
    pin: str
    event: str
    action: str
    version: str


@contextmanager
def _store(directory, *, create=False, read=False):
    path = directory / "observations.sqlite"
    if create:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise ValueError("INVALID_STORE")
    with closing(sqlite3.connect(path.as_uri() + ("?mode=ro" if read else "?mode=rw"), uri=True, timeout=2)) as db:
        with db:
            if not read:
                db.execute("BEGIN IMMEDIATE")
            if create:
                db.execute("""CREATE TABLE IF NOT EXISTS trials_v1(
                    seq INTEGER PRIMARY KEY, event TEXT NOT NULL UNIQUE, version TEXT NOT NULL,
                    action TEXT NOT NULL, pin TEXT NOT NULL, code INTEGER CHECK(code BETWEEN 0 AND 255))""")
                db.execute("CREATE INDEX IF NOT EXISTS trials_latest_v1 ON trials_v1(version,action,seq)")
            yield db


def _version(bridge, rows, snapshot, action):
    key = [bridge.scope, rows[-1][2], snapshot, bridge.c["environment"]]
    catalog = bridge.c.get("catalog", {})
    if "test_sources" in catalog:
        from .host_index import _structure

        # Same alias with a new target is not the same test. Do not fall
        # back to an unbound historical result for a mapped action.
        structure = _structure(catalog, tuple(bridge.c["paths"]))
        key.extend(["mapped-v1", structure, sorted(catalog["test_sources"].get(action, ()))])
    return _hash(key)


@contextmanager
def _access(config, action, pin=None):
    from .host_bridge import _Bridge

    path = Path(config).absolute()
    with _directory_lock(path.parent):
        bridge = _Bridge(path, pin)
        if (
            bridge.c["role"] not in ("read", "continue")
            or type(action) is not str
            or action not in bridge.c.get("actions", [])
        ):
            raise ValueError("NOT_AUTHORIZED")
        _validate(bridge.c.get("environment"), tuple(bridge.c["actions"]))
        with closing(bridge._open()) as db:
            journal = _Journal(db, bridge.scope)
            rows = journal._rows()
            before = bridge._current()
            if not rows or journal.resume(bridge.c["upper"], bridge._current).state != "current":
                raise ValueError("RECHECK")
            with _store(events(path.parent, bridge.c), create=pin is None and "event_store" not in bridge.c) as store:
                yield bridge, store, _version(bridge, rows, before, action)
                if journal._rows() != rows or bridge._current() != before:
                    raise ValueError("RECHECK")


def begin(config, event, action):
    """Reserve a unique test event before the host runs it. Never retry on conflict."""
    if not _id(event):
        raise ValueError("INVALID_EVENT")
    with _access(config, action) as (bridge, db, version):
        key = _hash([bridge.scope, event])
        try:
            db.execute(
                "INSERT INTO trials_v1(event,version,action,pin) VALUES(?,?,?,?)",
                (key, version, _hash(action), bridge.pin),
            )
        except sqlite3.IntegrityError:
            raise ValueError("EVENT_CONFLICT") from None
        return _Attempt(bridge.path, bridge.pin, key, action, version)


_KINDS = ("extra_whitespace", "missing_whitespace", "whitespace_difference", "value_difference")


def _comparison(pair):
    if type(pair) is not tuple or len(pair) != 2 or any(type(v) is not str or len(v) > 4096 for v in pair):
        raise ValueError("INVALID_COMPARISON")
    expected, actual = pair
    if expected == actual:
        raise ValueError("INVALID_COMPARISON")
    if "".join(expected.split()) != "".join(actual.split()):
        return "value_difference"

    # A subsequence plus equal non-space characters proves whitespace-only
    # insertion or removal. Moved/replaced whitespace is less specific.
    def contains(left, right):
        it = iter(left)
        return all(c in it for c in right)

    if contains(actual, expected):
        return "extra_whitespace"
    if contains(expected, actual):
        return "missing_whitespace"
    return "whitespace_difference"


_LOCATIONS = ("leading", "trailing", "after_punctuation", "before_punctuation", "between_text")


def _location(pair):
    """Only classify a single unambiguous whitespace run, never expose offsets."""
    short, long = sorted(pair, key=len)
    if not short or len(short) == len(long):
        return None
    left = next((i for i, c in enumerate(short) if c != long[i]), len(short))
    right = left + len(long) - len(short)
    if not long[left:right].isspace() or short[left:] != long[right:]:
        return None
    if (left and long[left - 1].isspace()) or (right < len(long) and long[right].isspace()):
        return None
    if not left:
        return "leading"
    if right == len(long):
        return "trailing"
    if unicodedata.category(long[left - 1]).startswith("P"):
        return "after_punctuation"
    if unicodedata.category(long[right]).startswith("P"):
        return "before_punctuation"
    return "between_text"


def finish(attempt, completed, *, comparison=None, record_outcome=False, verdict=None):
    """Trust only the local controller's own process result. Never store args or output."""
    if (
        (verdict is not None and not record_outcome)
        or type(record_outcome) is not bool
        or type(attempt) is not _Attempt
        or type(completed) is not subprocess.CompletedProcess
    ):
        raise ValueError("INVALID_RESULT")
    code = completed.returncode
    if type(code) is not int or not 0 <= code <= 255:
        raise ValueError("INVALID_RESULT")
    with _access(attempt.path, attempt.action, attempt.pin) as (bridge, db, version):
        kind = location = None
        if comparison is not None:
            if not code or attempt.action not in bridge.c.get("diagnostics", ()):
                raise ValueError("INVALID_COMPARISON")
            kind = _comparison(comparison)
            location = _location(comparison)
        db.execute("CREATE TABLE IF NOT EXISTS failure_location_v1(event TEXT PRIMARY KEY, label TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS failure_kind_v1(event TEXT PRIMARY KEY, kind TEXT NOT NULL)")
        old = db.execute(
            "SELECT code FROM trials_v1 WHERE event=? AND version=? AND action=? AND pin=?",
            (attempt.event, version, _hash(attempt.action), attempt.pin),
        ).fetchone()
        if version != attempt.version or not old or old[0] not in (None, code):
            raise ValueError("RESULT_CONFLICT")
        if old[0] is not None:
            saved = db.execute("SELECT kind FROM failure_kind_v1 WHERE event=?", (attempt.event,)).fetchone()
            place = db.execute("SELECT label FROM failure_location_v1 WHERE event=?", (attempt.event,)).fetchone()
            if saved != ((kind,) if kind else None) or place != ((location,) if location else None):
                raise ValueError("RESULT_CONFLICT")
            return "replay"
        if location:
            db.execute("INSERT INTO failure_location_v1 VALUES(?,?)", (attempt.event, location))
        if kind:
            db.execute("INSERT INTO failure_kind_v1 VALUES(?,?)", (attempt.event, kind))
        db.execute("UPDATE trials_v1 SET code=? WHERE event=?", (code, attempt.event))
        if record_outcome:
            from .host_outcome import record

            record(bridge, db, attempt, verdict)
        return "recorded"


def _streak(db, version, action):
    from strata_memory.algorithms.recovery_inputs import failure_streak

    rows = db.execute(
        """SELECT t.seq,t.code,f.kind FROM trials_v1 AS t
           LEFT JOIN failure_kind_v1 AS f ON f.event=t.event
           WHERE t.version=? AND t.action=? ORDER BY t.seq DESC LIMIT 64""",
        (version, _hash(action)),
    ).fetchall()
    # Global sequence numbers may have gaps from other actions. Pending
    # observations are included as barriers, not discarded as non-results.
    history = tuple(
        (seq, "unknown" if code is None else "failed" if code else "passed", "" if kind is None else kind)
        for seq, code, kind in rows
    )
    count, _ = failure_streak(history)
    return count


def _detail(db, version, action, event, located):
    item = {}
    count = _streak(db, version, action)
    if count > 1:
        item["streak"] = dict(count=count, window_full=count == 64)
    row = db.execute("SELECT kind FROM failure_kind_v1 WHERE event=?", (event,)).fetchone()
    if row and row[0] in _KINDS:
        item["kind"] = row[0]
        if located and row[0] in ("extra_whitespace", "missing_whitespace"):
            place = db.execute("SELECT label FROM failure_location_v1 WHERE event=?", (event,)).fetchone()
            if place and place[0] in _LOCATIONS:
                item["location"] = place[0]
    return item


def _results(bridge, rows, snapshot, *, proofs=None, history=None, past_diagnostics=None):
    """Read under the same host directory lock as the checkpoint, latest start wins."""
    actions = tuple(bridge.c["actions"])
    _validate(bridge.c["environment"], actions)
    results = dict.fromkeys(actions, "unknown")
    kinds = {}
    locations = {}
    streaks = {}
    observed = {}
    past = {}
    details = {}
    compare = bridge.c.get("catalog", {}).get("compare_diagnostics", ())
    selected = bridge.c.get("compare_tests", ())
    if selected:
        if len(rows) < 2 or not set(selected) <= set(actions) or "previous_index_pin" not in bridge.c:
            raise ValueError("INVALID_TEST_HISTORY")
        previous = tuple(json.loads(rows[-2][3])[0])
        if history is not None:
            history.update(dict.fromkeys(selected, "unknown"))
    if proofs is not None:
        proofs.update({a: _hash(None) for a in actions})
    directory = events(bridge.path.parent, bridge.c)
    if "event_store" not in bridge.c and not os.path.lexists(directory / "observations.sqlite"):
        return results, [], kinds, locations, streaks, _hash([observed, kinds, locations, streaks])
    with _store(directory, read=True) as db:
        permitted = bridge.c.get("diagnostics", ())
        registered = (
            permitted
            and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='failure_kind_v1'").fetchone()
        )
        located = (
            registered
            and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='failure_location_v1'").fetchone()
        )
        # These hints never feed current outcomes or action eligibility.
        for action in selected:
            prior = _version(bridge, rows[:-1], previous, action)
            last = db.execute(
                "SELECT code,event,seq FROM trials_v1 WHERE version=? AND action=? ORDER BY seq DESC LIMIT 1",
                (prior, _hash(action)),
            ).fetchone()
            if last:
                past[action] = last
                if registered and last[0] and action in permitted and action in compare:
                    detail = _detail(db, prior, action, last[1], located)
                    if detail:
                        details[action] = detail
                if history is not None and last[0] is not None:
                    history[action] = "failed" if last[0] else "passed"
        for action in actions:
            version = _version(bridge, rows, snapshot, action)
            last = db.execute(
                "SELECT code,event,seq FROM trials_v1 WHERE version=? AND action=? ORDER BY seq DESC LIMIT 1",
                (version, _hash(action)),
            ).fetchone()
            # Keep the attempt identity private. A same-outcome rerun and a
            # newly pending trial both supersede the reader's prior evidence.
            if last:
                observed[action] = last
            if last and last[0] is not None:
                results[action] = "passed" if last[0] == 0 else "failed"
                if registered and last[0] and action in permitted:
                    detail = _detail(db, version, action, last[1], located)
                    for key, destination in (("kind", kinds), ("location", locations), ("streak", streaks)):
                        if key in detail:
                            destination[action] = detail[key]
    # Comparing outcomes is not evidence of causation. Bind every displayed
    # historical hint even on validation calls without an output collector.
    for action, detail in details.items():
        detail["retest"] = {"passed": "now_passing", "failed": "still_failing", "unknown": "pending_check"}[
            results[action]
        ]
        past[action] = (past[action], detail)
    if past_diagnostics is not None:
        past_diagnostics.update(details)
    if proofs is not None:
        # Do not leak attempt order or records from outside this grant.
        for action, last in observed.items():
            proofs[action] = _hash([last, kinds.get(action), locations.get(action), streaks.get(action)])
        for action, last in past.items():
            proofs[action] = _hash([proofs[action], last])
    # Never expose database-wide sequence numbers, only the authorized
    # subset with one current measured outcome per action.
    env = bridge.c["environment"]
    # All per-action mapping checks have already happened at lookup.
    version = rows[-1][2]
    measured = tuple(
        (i, name, env, version, outcome) for i, (name, outcome) in enumerate(results.items(), 1) if outcome != "unknown"
    )
    return (
        results,
        [name for name, _ in failed_attempts(measured, env, version)],
        kinds,
        locations,
        streaks,
        _hash([observed, kinds, locations, streaks, past] if past else [observed, kinds, locations, streaks]),
    )


def verification_row(db, pin, version):
    row = db.execute(
        "SELECT seq,event,code FROM trials_v1 WHERE version=? AND action=? AND pin=? ORDER BY seq DESC LIMIT 1",
        (version, _hash("project_regression"), pin),
    ).fetchone()
    if not row or row[2] not in (None, 0, 1):
        raise ValueError("RECHECK")
    return row


def carried(bridge):
    """Read-only historical evidence for exactly one successor grant."""
    c = bridge.c
    item = c["catalog"]["prior_check"]
    if (
        c["role"] != "continue"
        or item["reader"] != c["background_pin"]
        or item["index"] != c["index_pin"]
        or item["display"]["sequence"] != c["upper"]
    ):
        raise ValueError("RECHECK")
    with _store(events(bridge.path.parent, c), read=True) as db:
        row = verification_row(db, item["previous"], item["version"])
        if _hash(row) != item["trial"]:
            raise ValueError("RECHECK")
        if "outcome_digest" in item:
            from .host_outcome import load

            receipt = load(bridge, db, item["previous"], item["version"], row, item["display"])
            if receipt["episode_id"] != item["outcome_digest"]:
                raise ValueError("RECHECK")
            result = dict(
                item["display"], observed_at=receipt["observed_at"], verification_status=receipt["verification_status"]
            )
            if "verdict" in receipt:
                result["verdict"] = receipt["verdict"]
            return result
    return item["display"]
