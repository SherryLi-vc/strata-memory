"""Local operator feedback and advisory value scores. Never a source of authority."""

import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from ..config import truth_db_path
from .duplicates import _eligible
from .lexical import lexical_scores, squash_lexical

_WEIGHTS = dict(N=15, I=25, U=15, E=25, R=20)
_DDL = """CREATE TABLE IF NOT EXISTS personal_value_v1(
 seq INTEGER PRIMARY KEY,
 event TEXT UNIQUE NOT NULL,
 mid TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
 revision TEXT NOT NULL, previous TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN ('retain','release','used','ineffective')),
 at TEXT NOT NULL)"""


def _require(ok):
    if not ok:
        raise ValueError("VALUE_UNAVAILABLE")


def _now():
    return datetime.now(timezone.utc)


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _revision(row):
    # Clicks must not invalidate operator intent or manufacture reinforcement.
    return _digest({k: v for k, v in row.items() if k not in ("last_accessed", "updated_at", "usage_count", "layer")})


def _open(config, user, session, write=False):
    _require(
        config.mode == "personal" and all(type(x) is str for x in (config.tenant_id, user, session)) and user.strip()
    )
    url = truth_db_path(Path(config.palace_path)).absolute().as_uri()
    db = sqlite3.connect(url + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def _exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='personal_value_v1'").fetchone()


def _history(db, row, now):
    created = datetime.fromisoformat(row["created_at"])
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    _require(created <= now)
    revision = _revision(row)
    watermark = _digest(["personal-value/1", revision])
    retained = False
    days = {}
    today = count = 0
    last = created
    if _exists(db):
        for ev in db.execute(
            "SELECT * FROM personal_value_v1 WHERE mid=? AND revision=? ORDER BY seq LIMIT 4097", (row["id"], revision)
        ):
            stamp = datetime.fromisoformat(ev["at"])
            _require(last <= stamp <= now and stamp.tzinfo == timezone.utc and ev["previous"] == watermark)
            last = stamp
            watermark = _digest([watermark, ev["event"], ev["action"], ev["at"]])
            count += 1
            _require(count <= 4096)
            day = stamp.date()
            today += int(day == now.date())
            action = ev["action"]
            if action in ("retain", "release"):
                retained = action == "retain"
            elif action == "ineffective":
                days[day] = None
            else:
                _require(action == "used")
                days.setdefault(day, stamp)
    effective = [at for at in days.values() if at]
    anchor = max(effective, default=None)
    return (
        dict(
            revision=revision,
            watermark=watermark,
            retained=retained,
            effective_days=len(effective),
            last_reinforced_at=anchor.isoformat() if anchor else None,
            feedback_days=len(days),
        ),
        today,
        count,
        (now - (anchor or created)).total_seconds() / 86400,
    )


def feedback(config, *, user_id, session_id, memory_id, revision, watermark, event_id, action):
    _require(type(action) is str and action in ("retain", "release", "used", "ineffective"))
    _require(type(event_id) is str and re.fullmatch("[a-f0-9]{32}", event_id))
    _require(
        type(memory_id) is str
        and all(type(x) is str and re.fullmatch("[a-f0-9]{64}", x) for x in (revision, watermark))
    )
    scope = (config.tenant_id, user_id, session_id)
    event = _digest([scope, event_id])
    with closing(_open(config, user_id, session_id, True)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        _require(
            not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name GLOB 'strata_guard_*'").fetchone()
        )
        row = next((r for r in _eligible(db, scope) if r["id"] == memory_id), None)
        _require(row and _revision(row) == revision)
        db.execute(_DDL)
        db.execute("CREATE INDEX IF NOT EXISTS personal_value_history ON personal_value_v1(mid,revision,seq)")
        now = _now()
        state, today, count, _ = _history(db, row, now)
        prior = db.execute(
            "SELECT mid,revision,previous,action FROM personal_value_v1 WHERE event=?", (event,)
        ).fetchone()
        payload = (memory_id, revision, watermark, action)
        if prior:
            _require(tuple(prior) == payload)
            return dict(duplicate=True)
        _require(state["watermark"] == watermark and today < 16 and count < 4096)
        # A hold must always have a remaining slot for an explicit release.
        if action == "retain" or (state["retained"] and action != "release"):
            _require(today < 15 and count < 4095)
        if action in ("retain", "release"):
            _require(state["retained"] != (action == "retain"))
        db.execute(
            "INSERT INTO personal_value_v1(event,mid,revision,previous,action,at) VALUES(?,?,?,?,?,?)",
            (event, *payload, now.isoformat()),
        )
        db.commit()
        return dict(duplicate=False)


def lifecycle(store, rows, now):
    result = {}
    with store._conn() as db:
        if not _exists(db):
            return result
        for row in rows:
            if not db.execute(
                "SELECT 1 FROM personal_value_v1 WHERE mid=? AND revision=?", (row["id"], _revision(row))
            ).fetchone():
                continue
            state, _, _, age = _history(db, row, now)
            result[row["id"]] = state, int(age)
    return result


def _score(features):
    valid = {k: v for k, v in features.items() if v is not None}
    _require(all(type(x) in (float, int) and 0 <= x <= 1 for x in valid.values()))
    if not valid:
        return None, "unknown"
    score = math.fsum(v * _WEIGHTS[k] for k, v in valid.items()) / sum(_WEIGHTS[k] for k in valid)
    return score, "high" if score >= 0.8 else "ordinary" if score >= 0.6 else "watch" if score >= 0.4 else "low"


def review(config, *, user_id, session_id, query=None, half_life=30):
    _require(type(half_life) is int and 1 <= half_life <= 36500)
    _require(query is None or (type(query) is str and query.strip() and len(query) <= 2000))
    with closing(_open(config, user_id, session_id)) as db:
        db.execute("BEGIN")
        rows = _eligible(db, (config.tenant_id, user_id, session_id))
        _require(all(0 < len(row["fact_claim"]) <= 4000 for row in rows))
        return _review_rows(db, rows, query, half_life)


def _review_rows(db, rows, query, half_life):
    now = _now()
    topics = [(r["room"], r["memory_type"]) for r in rows]
    claims = [(topic, unicodedata.normalize("NFC", r["fact_claim"])) for topic, r in zip(topics, rows, strict=True)]
    groups, counts = Counter(topics), Counter(claims)
    relevance = lexical_scores(query, [(r["id"], r["fact_claim"]) for r in rows]) if query else {}
    items = []
    for row, topic, claim in zip(rows, topics, claims, strict=True):
        state, _, _, age = _history(db, row, now)
        days = state["feedback_days"]
        features = dict(
            N=int(counts[claim] == 1) if groups[topic] > 1 else None,
            I=1 if state["retained"] else row["importance"],
            U=state["effective_days"] / days if days else None,
            E=None,
            R=squash_lexical(relevance[row["id"]]) if query else None,
        )
        score, band = _score(features)
        items.append(
            dict(
                id=row["id"],
                **state,
                features=features,
                missing_features=[k for k, v in features.items() if v is None],
                score=score,
                band=band,
                retention=2 ** (-age / half_life),
            )
        )
    items.sort(key=lambda r: (-(r["score"] if r["score"] is not None else -1), r["id"]))
    return dict(version="personal-value/1", advisory=True, half_life_days=half_life, items=items)
