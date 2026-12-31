"""Advisory projection of decision revisions into validity windows.

Local advisory only. This does not authorize a decision or production use.
"""

from datetime import datetime, timezone

_MAX_ROWS = 256
_UNAVAILABLE = "DECISION_UNAVAILABLE"


def revision_windows(rows, *, as_of, known_at):
    """Project ``rows`` into ``(revision, status, valid_to)`` in input order.

    Each input revision is an exact ``(revision, effective_from, recorded_at)``
    tuple. Revisions are consecutive integers starting at 1. Recorded times are
    strictly increasing and no later than ``known_at``. Every timestamp,
    including both cutoffs, is an exact ``datetime`` with ``tzinfo`` of
    ``timezone.utc``.

    The latest revision owns each ``effective_from``. Earlier revisions at that
    same time are shadowed: status ``"shadowed"`` and ``valid_to is None``.
    Every other revision is a winner. Its window ends at the next distinct
    effective start, or stays open (``valid_to is None``). Status is
    ``"future"`` when ``as_of`` is before the start, ``"past"`` when a finite
    end is at or before ``as_of``, and ``"active"`` otherwise. An older
    effective time never replaces the winner of a later effective time.
    """
    parsed = _validated_rows(rows, as_of, known_at)
    winners = _winning_windows(parsed, as_of)
    projected = []
    for revision, _effective_from, _recorded_at in parsed:
        projected.append(winners.get(revision, (revision, "shadowed", None)))
    return tuple(projected)


def _validated_rows(rows, as_of, known_at):
    if type(rows) is not tuple or not 1 <= len(rows) <= _MAX_ROWS:
        _reject()
    if not _is_utc(as_of) or not _is_utc(known_at):
        _reject()

    parsed = []
    previous_recorded = None
    for expected, row in enumerate(rows, start=1):
        if type(row) is not tuple or len(row) != 3:
            _reject()
        revision, effective_from, recorded_at = row
        if type(revision) is not int or revision != expected:
            _reject()
        if not _is_utc(effective_from) or not _is_utc(recorded_at):
            _reject()
        if recorded_at > known_at:
            _reject()
        if previous_recorded is not None and recorded_at <= previous_recorded:
            _reject()
        previous_recorded = recorded_at
        parsed.append((revision, effective_from, recorded_at))
    return parsed


def _winning_windows(parsed, as_of):
    """Map winning revision -> ``(revision, status, valid_to)``.

    One pass keeps the latest revision for each effective time. Sorting those
    distinct starts is O(n log n).
    """
    by_start = {}
    for revision, effective_from, _recorded_at in parsed:
        current = by_start.get(effective_from)
        if current is None or revision > current[0]:
            by_start[effective_from] = (revision, effective_from)

    ordered = sorted(by_start.values(), key=lambda item: item[1])
    winners = {}
    last = len(ordered) - 1
    for index, (revision, start) in enumerate(ordered):
        valid_to = None if index == last else ordered[index + 1][1]
        winners[revision] = (revision, _status(as_of, start, valid_to), valid_to)
    return winners


def _status(as_of, start, valid_to):
    if as_of < start:
        return "future"
    if valid_to is not None and valid_to <= as_of:
        return "past"
    return "active"


def _is_utc(value):
    return type(value) is datetime and value.tzinfo is timezone.utc


def _reject():
    raise ValueError(_UNAVAILABLE)
