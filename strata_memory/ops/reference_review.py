"""Reference review panel, operator checklist and search guidance builder.

Produces a small, plain (JSON-serializable) description of the differences
between candidate references so a human operator can check flagged conflicts
instead of blindly trusting a single top-ranked hit. The companion checklist
turns the same flagged pairs into a prioritized, pair-by-pair list of checks,
and the guidance list names the search-level steps an operator should take
when the visible slice is truncated, empty or disagrees.

Standard library only. No text content, identifiers, authority lookups, or
network access are involved beyond the flag labels handed in by the caller.
"""

_CANONICAL_FLAGS = ("number", "unit", "negation")
_FLAG_RANK = {name: rank for rank, name in enumerate(_CANONICAL_FLAGS)}
# Operator check for each canonical flag, in the same order.
_ACTIONS = ("verify_values", "verify_units", "verify_polarity")
_ACTION_BY_FLAG = dict(zip(_CANONICAL_FLAGS, _ACTIONS))
# Search-level guidance steps in their fixed output order. The first and the
# last depend on the slice itself (truncation / emptiness, presence of
# candidates); the three in between are driven by one canonical flag each.
_GUIDANCE_STEPS = (
    "refine_search",
    "check_permission_wording",
    "check_measurement_units",
    "check_numeric_values",
    "inspect_original_sources",
)
_GUIDANCE_STEP_BY_FLAG = {
    "negation": "check_permission_wording",
    "unit": "check_measurement_units",
    "number": "check_numeric_values",
}
_GUIDANCE_ORDER = {step: rank for rank, step in enumerate(_GUIDANCE_STEPS)}


def _exact_int(value):
    return type(value) is int


def _exact_str(value):
    return type(value) is str


def _validate(count, pairs, truncated):
    """Raise ValueError('INVALID_REVIEW') for any malformed input."""
    if not _exact_int(count) or not 0 <= count <= 3:
        raise ValueError("INVALID_REVIEW")
    if type(truncated) is not bool:
        raise ValueError("INVALID_REVIEW")
    if type(pairs) is not tuple:
        raise ValueError("INVALID_REVIEW")

    previous = None
    for pair in pairs:
        if type(pair) is not tuple or len(pair) != 3:
            raise ValueError("INVALID_REVIEW")
        i, j, flags = pair
        if not _exact_int(i) or not _exact_int(j):
            raise ValueError("INVALID_REVIEW")
        if not 0 <= i < j < count:
            raise ValueError("INVALID_REVIEW")
        if type(flags) is not tuple or not flags:
            raise ValueError("INVALID_REVIEW")

        ranks = []
        for flag in flags:
            if not _exact_str(flag) or flag not in _FLAG_RANK:
                raise ValueError("INVALID_REVIEW")
            ranks.append(_FLAG_RANK[flag])
        # flags must be an ordered (canonical order) unique subset
        if any(later <= earlier for earlier, later in zip(ranks, ranks[1:])):
            raise ValueError("INVALID_REVIEW")

        # pairs sequence must be strictly increasing tuples (implies unique)
        if previous is not None and not previous < (i, j):
            raise ValueError("INVALID_REVIEW")
        previous = (i, j)


def review_panel(count, pairs, *, truncated=False):
    """Build the review panel description.

    count:    exact int in 0..3
    pairs:    tuple of strictly increasing (i, j, flags) tuples with
              exact ints 0 <= i < j < count and a nonempty, ordered, unique
              exact tuple of flags drawn from ('number','unit','negation')
    truncated: exact bool

    Returns a plain dict with exactly: state, truncated, auto_select, rows.
    """
    _validate(count, pairs, truncated)

    if count == 0:
        state = "empty"
    elif pairs:
        state = "check_differences"
    elif count > 1:
        state = "compare"
    else:
        state = "verify"

    rows = []
    for index in range(count):
        compare_with = set()
        touching_ranks = set()
        for i, j, flags in pairs:
            if i == index:
                compare_with.add(j)
            if j == index:
                compare_with.add(i)
            if i == index or j == index:
                touching_ranks.update(_FLAG_RANK[flag] for flag in flags)
        rows.append(
            {
                "index": index,
                "compare_with": sorted(compare_with),
                "warnings": [_CANONICAL_FLAGS[rank] for rank in sorted(touching_ranks)],
            }
        )

    return {
        "state": state,
        "truncated": truncated,
        "auto_select": False,
        "rows": rows,
    }


def review_actions(count, pairs, *, truncated=False):
    """Build the prioritized pair-by-pair operator checklist.

    Accepts exactly the same validated inputs as review_panel (count, pairs,
    truncated) and raises ValueError('INVALID_REVIEW') for malformed input.

    Returns a plain list with one dict per flagged pair, ordered by priority:
    more checks first, then lower left index, then lower right index. Each dict
    has exactly: left, right (zero-based candidate indexes) and checks (the
    flag-to-action mapping in canonical flag order). No flagged pair yields an
    empty list. The result carries no text, authority or auto-selection; it
    only tells an operator what to verify by hand.
    """
    _validate(count, pairs, truncated)

    # Boundary: pairs arrive strictly increasing by (i, j); priority reorders
    # them by check count while keeping the (i, j) tie-break deterministic.
    prioritized = sorted(pairs, key=lambda pair: (-len(pair[2]), pair[0], pair[1]))
    return [{"left": i, "right": j, "checks": [_ACTION_BY_FLAG[flag] for flag in flags]} for i, j, flags in prioritized]


def review_guidance(count, pairs, *, truncated=False):
    """Build the search-level operator guidance as unique step codes.

    Accepts exactly the same validated inputs as review_panel (count, pairs,
    truncated) and raises ValueError('INVALID_REVIEW') for malformed input.

    Returns a plain list of unique step codes drawn from, and ordered by, the
    fixed sequence ('refine_search', 'check_permission_wording',
    'check_measurement_units', 'check_numeric_values',
    'inspect_original_sources'):

    - 'refine_search'            when the slice is truncated or empty
    - 'check_permission_wording' when any pair carries the negation flag
    - 'check_measurement_units'  when any pair carries the unit flag
    - 'check_numeric_values'     when any pair carries the number flag
    - 'inspect_original_sources' when at least one candidate is visible

    Flag-driven steps are collected across all pairs, so a flag raised by
    several pairs yields one step. Pair order never changes the output order.
    The result carries no text, no identifiers, no authority and makes no
    selection; it only tells an operator what to do next by hand.
    """
    _validate(count, pairs, truncated)

    steps = []
    if truncated or count == 0:
        steps.append("refine_search")
    # Boundary: pairs arrive in (i, j) order with canonical flags, but the
    # guidance order is fixed, so collect the codes and sort by GUIDANCE_ORDER.
    steps.extend(_GUIDANCE_STEP_BY_FLAG[flag] for _, _, flags in pairs for flag in flags)
    if count > 0:
        steps.append("inspect_original_sources")
    # dict.fromkeys keeps one copy of each code; sorting by GUIDANCE_ORDER (not
    # by pair order or flag frequency) restores the fixed output sequence.
    return sorted(dict.fromkeys(steps), key=_GUIDANCE_ORDER.__getitem__)
