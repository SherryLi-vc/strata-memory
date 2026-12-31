"""Private interval arithmetic; results convey no authority or record eligibility."""

from datetime import datetime, timezone


def interval_relation(
    *,
    start_kind: str,
    start_value: datetime | None,
    end_kind: str,
    end_value: datetime | None,
    point: datetime,
) -> str:
    """Return contains/outside/indeterminate for an explicit half-open interval.

    Unknown bounds are not open bounds. Validate every argument before evaluating
    containment, including bounds that would not be needed to prove exclusion.
    Only builtin datetimes with fixed-offset timezone objects are accepted, so
    untrusted subclasses or timezone callbacks cannot participate in comparison.
    """
    for kind in (start_kind, end_kind):
        if type(kind) is not str or kind not in ("instant", "unbounded", "unknown"):
            raise ValueError("INVALID_BOUND_KIND")

    for kind, value in ((start_kind, start_value), (end_kind, end_value)):
        if kind == "instant":
            if type(value) is not datetime or not isinstance(value.tzinfo, timezone):
                raise ValueError("INVALID_BOUND_VALUE")
        elif value is not None:
            raise ValueError("INVALID_BOUND_VALUE")

    if type(point) is not datetime or not isinstance(point.tzinfo, timezone):
        raise ValueError("INVALID_POINT")

    # Normalizing at datetime.min/max can overflow even with a valid offset.
    # Both payloads and point are shape-checked before normalization starts.
    try:
        start = start_value.astimezone(timezone.utc) if start_kind == "instant" else None
        end = end_value.astimezone(timezone.utc) if end_kind == "instant" else None
    except (OverflowError, ValueError):
        raise ValueError("INVALID_BOUND_VALUE") from None
    try:
        at = point.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        raise ValueError("INVALID_POINT") from None

    if start is not None and end is not None and start >= end:
        raise ValueError("INVALID_INTERVAL")

    # A known bound can rule out membership even when the other is unknown.
    if (start is not None and at < start) or (end is not None and at >= end):
        return "outside"
    if start_kind == "unknown" or end_kind == "unknown":
        return "indeterminate"
    return "contains"


def _filter_temporal(*, rows: tuple, as_of: datetime, known_at: datetime, max_rows: int) -> tuple[str, tuple]:
    """Filter synthetic version keys by two explicit time axes, never authority.

    Validate the entire bounded batch before choosing any candidates. A result
    of complete describes arithmetic only, not permission, approval or delivery.
    """
    if type(max_rows) is not int or not 0 <= max_rows <= 4096:
        raise ValueError("INVALID_LIMIT")
    if type(rows) is not tuple:
        raise ValueError("INVALID_TEMPORAL_INPUT")
    if len(rows) > max_rows:
        raise ValueError("INPUT_BUDGET")
    # Even an empty batch must reject invalid query times. Reuse the scalar
    # validator, including fixed-offset normalization and overflow rejection.
    for point in (as_of, known_at):
        interval_relation(start_kind="unbounded", start_value=None, end_kind="unbounded", end_value=None, point=point)

    checked = []
    previous = None
    for row in rows:
        if type(row) is not tuple or len(row) != 4:
            raise ValueError("INVALID_TEMPORAL_INPUT")
        memory_id, revision, valid, system = row
        if (
            type(memory_id) is not str
            or not 1 <= len(memory_id) <= 64
            or any(not ("a" <= c <= "z" or "A" <= c <= "Z" or "0" <= c <= "9" or c in "_-.") for c in memory_id)
            or type(revision) is not int
            or not 1 <= revision <= 2**63 - 1
        ):
            raise ValueError("INVALID_TEMPORAL_INPUT")
        relations = []
        for interval, point in ((valid, as_of), (system, known_at)):
            if type(interval) is not tuple or len(interval) != 4:
                raise ValueError("INVALID_TEMPORAL_INPUT")
            relations.append(
                interval_relation(
                    start_kind=interval[0],
                    start_value=interval[1],
                    end_kind=interval[2],
                    end_value=interval[3],
                    point=point,
                )
            )
        key = (memory_id, revision)
        if previous is not None and key <= previous:
            raise ValueError("INVALID_TEMPORAL_INPUT")
        previous = key
        checked.append((key, relations[0], relations[1], system[0], system[2]))

    candidates = []
    selected_ids = set()
    conflict = False
    uncertain = False
    for key, valid_relation, system_relation, system_start, system_end in checked:
        if valid_relation == "outside" or system_relation == "outside":
            continue
        if (
            valid_relation == "indeterminate"
            or system_relation == "indeterminate"
            or system_start != "instant"
            or system_end not in ("instant", "unbounded")
        ):
            uncertain = True
            continue
        if key[0] in selected_ids:
            conflict = True
        selected_ids.add(key[0])
        candidates.append(key)
    if conflict:
        return "conflict", ()
    if uncertain:
        return "indeterminate", ()
    return "complete", tuple(candidates)
