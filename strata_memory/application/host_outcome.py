"""Consent-bound local observations. Not facts, predictions, or training labels."""

from contextlib import closing
from datetime import datetime, timezone

from . import host_observations as obs
from .host_background import guard_references
from .host_checkpoint import _hash, _Journal
from .host_grant import _directory_lock
from .host_restore import events

_ACTION = "project_regression"


def _require(ok):
    if not ok:
        raise ValueError("OUTCOME_UNAVAILABLE")


def _key(bridge, pin, version, row, display, stamp, verdict=None):
    c = bridge.c
    _require(row[1] == _hash([bridge.scope, "verify-" + pin]) and row[2] in (0, 1))
    _require(c.get("protect_restore") and c.get("track") and c["upper"] == display["sequence"])
    episode = dict(
        type="regression-outcome/1",
        scope_sha256=_hash(bridge.scope),
        sequence=c["upper"],
        state_ref=version,
        action_description=_ACTION,
        source_event_id=row[1],
        verifier_sha256=display["verifier_sha256"],
        environment_sha256=display["environment_sha256"],
        sources=display["sources"],
        observed_at=stamp,
        consent="private_handoff_only",
        training_allowed=False,
        recheck_required=True,
        # Nonzero includes timeouts and failed harnesses. Never infer a negative label.
        outcome_status="passed" if row[2] == 0 else "not_verified",
        verification_status="observed" if row[2] == 0 else "inconclusive",
        evidence_ref=_hash([pin, row, c["index_pin"], c["background_pin"]]),
    )
    if verdict is not None:
        _require(type(verdict) is str and verdict in ("passed", "check_false", "timed_out", "execution_error"))
        _require((verdict == "passed") == (row[2] == 0))
        episode.update(type="regression-outcome/2", verdict=verdict)
        if verdict == "check_false":
            episode.update(verification_status="observed", outcome_status="check_false")
    return dict(episode, episode_id=_hash(episode))


def _display(c):
    catalog = c["catalog"]
    return dict(
        sequence=c["upper"],
        verifier_sha256=catalog["verification_sha256"],
        environment_sha256=c["environment"],
        sources=catalog["test_sources"][_ACTION],
    )


def _guard(bridge):
    items = bridge.c["catalog"]["project_memory"]["items"]
    return guard_references(bridge, tuple((k, v["sha256"]) for k, v in sorted(items.items())))


def record(bridge, db, attempt, verdict=None):
    """Called only inside finish's original transaction, never on a replay."""
    _require(db.in_transaction and bridge.c["role"] == "read" and attempt.action == _ACTION)
    row = obs.verification_row(db, bridge.pin, attempt.version)
    _require(row[1] == attempt.event and row[2] is not None)
    stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    item = _key(bridge, bridge.pin, attempt.version, row, _display(bridge.c), stamp, verdict)
    bridge._release(file_only=True)
    with _guard(bridge) as (_, check):
        db.execute("""CREATE TABLE IF NOT EXISTS regression_outcomes_v1(
            event TEXT PRIMARY KEY, observed_at TEXT NOT NULL, digest TEXT NOT NULL)""")
        if verdict is not None:
            db.execute(
                "CREATE TABLE IF NOT EXISTS regression_verdicts_v2(event TEXT PRIMARY KEY, verdict TEXT NOT NULL)"
            )
            db.execute("INSERT INTO regression_verdicts_v2 VALUES(?,?)", (row[1], verdict))
        db.execute("INSERT INTO regression_outcomes_v1 VALUES(?,?,?)", (row[1], stamp, item["episode_id"]))
        check()


def load(bridge, db, pin, version, row, display):
    try:
        stamp, digest = db.execute(
            "SELECT observed_at,digest FROM regression_outcomes_v1 WHERE event=?", (row[1],)
        ).fetchone()
        detail = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='regression_verdicts_v2'").fetchone():
            detail = db.execute("SELECT verdict FROM regression_verdicts_v2 WHERE event=?", (row[1],)).fetchone()
        # Digest covers the version too. Missing v2 detail must not downgrade to v1.
        item = _key(bridge, pin, version, row, display, stamp, detail[0] if detail else None)
        _require(item["episode_id"] == digest and datetime.fromisoformat(stamp) <= datetime.now(timezone.utc))
        _require(obs.verification_row(db, pin, version) == row)
        return item
    except Exception:
        raise ValueError("OUTCOME_UNAVAILABLE") from None


def read(bridge):
    try:
        with _directory_lock(bridge.path.parent, shared=True):
            c = bridge.c
            bridge._release(file_only=True)
            with _guard(bridge) as (_, check), closing(bridge._open(read_only=True)) as journal_db:
                journal = _Journal(journal_db, bridge.scope)
                rows = journal._rows()
                snapshot = bridge._current()
                _require(len(rows) == c["upper"] and journal.resume(len(rows), bridge._current).state == "current")
                if c["role"] == "read":
                    display = _display(c)
                    pin = bridge.pin
                    version = obs._version(bridge, rows, snapshot, _ACTION)
                else:
                    display = obs.carried(bridge)
                    prior = c["catalog"]["prior_check"]
                    pin, version = prior["previous"], prior["version"]
                with obs._store(events(bridge.path.parent, c), read=True) as db:
                    row = obs.verification_row(db, pin, version)
                    _require(row[2] is not None)
                    item = load(bridge, db, pin, version, row, display)
                    if c["role"] != "read":
                        _require(prior.get("outcome_digest") == item["episode_id"])
                _require(bridge._current() == snapshot and journal._rows() == rows)
                bridge._release(file_only=True)
                check()
                return dict(state="observed", **item)
    except Exception:
        raise ValueError("OUTCOME_UNAVAILABLE") from None
