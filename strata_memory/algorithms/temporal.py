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
