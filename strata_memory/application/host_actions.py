"""Host-provided requirements evaluated only against the current filtered view."""

from strata_memory.algorithms.recovery_inputs import action_states

from .project_view import _label

_CHECKS = {
    "blocked": "request_review",
    "verify": "recheck_evidence",
    "ready_for_host_check": "check_live_permissions",
}


def selected_verification(blocks):
    """Project only the selected action's authorized verification hints."""
    if type(blocks) is not dict or any(type(key) is not str for key in blocks) or "interruption" in blocks:
        return None
    actions = blocks.get("actions")
    first = blocks.get("next_check")
    if (
        type(actions) is not dict
        or any(type(key) is not str for key in actions)
        or type(first) is not dict
        or any(type(key) is not str for key in first)
        or set(first) != {"action", "state", "check"}
    ):
        return None

    action = first["action"]
    state = first["state"]
    check = first["check"]
    if (
        not _label(action)
        or not action.isascii()
        or type(state) is not str
        or state not in ("verify", "blocked")
        or type(check) is not str
        or check != _CHECKS[state]
    ):
        return None

    selected = actions.get(action)
    if (
        type(selected) is not dict
        or any(type(key) is not str for key in selected)
        or set(selected) != {"state", "next_check", "verification"}
        or type(selected["state"]) is not str
        or selected["state"] != state
        or type(selected["next_check"]) is not str
        or selected["next_check"] != check
    ):
        return None
    verification = selected["verification"]
    if (
        type(verification) is not dict
        or any(type(key) is not str for key in verification)
        or set(verification) != {"review", "tests"}
        or type(verification["review"]) is not bool
    ):
        return None

    review = verification["review"]
    tests = verification["tests"]
    if (
        type(tests) is not list
        or len(tests) > 200
        or any(not _label(alias) or not alias.isascii() or len(alias) > 40 for alias in tests)
        or any(left >= right for left, right in zip(tests, tests[1:]))
        or (not tests and review is False)
    ):
        return None
    # No requirement enumeration: only the already-public, validated aliases.
    return review, tuple(tests)


def validate(rules):
    if type(rules) is not dict or not 1 <= len(rules) <= 200:
        raise ValueError("INVALID_REQUIREMENTS")
    edges = 0
    keys = set()
    for action, refs in rules.items():
        if not _label(action) or type(refs) is not list or not refs:
            raise ValueError("INVALID_REQUIREMENTS")
        edges += len(refs)
        if edges > 1000:
            raise ValueError("INVALID_REQUIREMENTS")
        for item in refs:
            if type(item) is not str or len(item) > 150:
                raise ValueError("INVALID_REQUIREMENTS")
            parts = item.split(":")
            if not all(map(_label, parts)):
                raise ValueError("INVALID_REQUIREMENTS")
            valid = (
                (parts[0] == "fact" and len(parts) == 3 and parts[1] in ("goal", "stage", "constraint", "risk"))
                or (parts[0] == "decision" and len(parts) == 3)
                or (parts[0] == "test" and len(parts) == 2)
            )
            if not valid:
                raise ValueError("INVALID_REQUIREMENTS")
            keys.add(item)
        if len(set(refs)) != len(refs) or len(keys) > 200:
            raise ValueError("INVALID_REQUIREMENTS")
    return keys


def _state(item, view, tests):
    kind, *parts = item.split(":")
    if kind == "test":
        return {"passed": "current", "unknown": "stale"}.get(tests.get(parts[0]), "unavailable")
    groups = view["fields"] if kind == "fact" else view.get("decisions", {})
    group = groups.get(parts[0], {})
    state = group.get("state")
    if state in ("pending", "disputed", "verify"):
        return "stale"
    expected = "known" if kind == "fact" else "approved"
    if state == expected and any(entry["ref"] == parts[1] for entry in group["items"]):
        return "current"
    return "unavailable"


def validate_order(catalog):
    order = catalog["action_order"]
    rules = catalog.get("action_requirements")
    if (
        type(rules) is not dict
        or type(order) is not list
        or not 1 <= len(order) <= 200
        or len(order) != len(rules)
        or not all(map(_label, order))
        or set(order) != rules.keys()
    ):
        raise ValueError("INVALID_ORDER")


def attach(catalog, view, tests, *, suggest=False):
    if "action_requirements" not in catalog:
        return
    rules = catalog["action_requirements"]
    keys = validate(rules)
    evidence = {k: _state(k, view, tests) for k in keys}
    result = action_states({a: tuple(refs) for a, refs in rules.items()}, evidence)
    view["actions"] = {a: {"state": state, "next_check": _CHECKS[state]} for a, state in result}
    if "hint_tests" in catalog:
        from strata_memory.algorithms.recovery_inputs import verification_hints

        allowed = set(catalog["hint_tests"]).intersection(tests)
        for action, refs in rules.items():
            # Never reveal the name or number of restricted requirements.
            rows = tuple((evidence[k], k[5:] if k.startswith("test:") and k[5:] in allowed else "") for k in refs)
            review, public = verification_hints(rows)
            view["actions"][action]["verification"] = dict(review=review, tests=list(public))

    if suggest and "action_order" in catalog and view["changes"]["state"] in ("initial", "compared"):
        from strata_memory.algorithms.recovery_inputs import first_check

        # Checkpoint labels are history. Only the fresh host ordering and
        # evidence influence this advisory, which is never an execution grant.
        validate_order(catalog)
        action, state = first_check(tuple(catalog["action_order"]), dict(result))
        view["next_check"] = dict(action=action, state=state, check=_CHECKS[state])
