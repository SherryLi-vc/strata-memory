"""Re-read memory rows under one immediate transaction before indexing."""

from contextlib import contextmanager
from datetime import datetime, timezone

_KEYS = (
    "id",
    "tenant_id",
    "user_id",
    "content_hash",
    "fact_claim",
    "created_at",
    "memory_type",
    "session_id",
    "room",
    "layer",
    "provenance",
    "status",
    "valid_to",
    "expires_at",
    "is_negative_schema",
    "is_scratch",
)


class SourceChanged(ValueError):
    def __init__(self):
        super().__init__("INDEX_SOURCE_CHANGED")


def _explicit_false(value):
    return value is False or type(value) is int and value == 0


def _expiry_open(value):
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return False
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return False
    # Compare aware values in place. astimezone() underflows year 1 and
    # overflows year 9999 when the UTC offset pushes outside the range.
    now = datetime.now(timezone.utc)
    try:
        return parsed > now
    except OverflowError:
        return parsed.year > now.year


def _snapshots(rows):
    if not isinstance(rows, list) or not rows or len(rows) > 128:
        raise SourceChanged()
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or any(key not in row for key in _KEYS):
            raise SourceChanged()
        ident = row["id"]
        if not isinstance(ident, str) or not ident or ident in seen:
            raise SourceChanged()
        seen.add(ident)


def _fresh(conn, snap, visible):
    found = conn.execute(
        "SELECT * FROM memories WHERE id = ?",
        (snap["id"],),
    ).fetchall()
    if len(found) != 1:
        raise SourceChanged()
    fresh = dict(found[0])
    if any(key not in fresh for key in _KEYS):
        raise SourceChanged()
    if any(fresh[key] != snap[key] for key in _KEYS):
        raise SourceChanged()
    if fresh["status"] != "active" or fresh["valid_to"] is not None:
        raise SourceChanged()
    if not _explicit_false(fresh["is_negative_schema"]) or not _explicit_false(fresh["is_scratch"]):
        raise SourceChanged()
    if not _expiry_open(fresh["expires_at"]):
        raise SourceChanged()
    if visible(conn, fresh) is not True:
        raise SourceChanged()


@contextmanager
def current_rows(store, rows, *, visible):
    with store._conn() as conn:
        if conn.in_transaction:
            raise SourceChanged()
        _snapshots(rows)
        conn.execute("BEGIN IMMEDIATE")
        for snap in rows:
            _fresh(conn, snap, visible)
        yield
